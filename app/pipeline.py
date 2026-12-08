"""研判流水线：LangGraph 三节点图，slang_check 与 emotion_infer 并行后汇入 vote_grade。"""
from __future__ import annotations

import json
import logging
import operator
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Annotated, Any, Callable, Dict, List, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app import emotion_baseline, emotion_profile, emotion_store, grading, grading_context
from app.adapters.emotion import EmotionNotReady, get_emotion
from app.adapters.llm import LLMClient, LLMError, LLMNotReady, get_llm
from app.adapters.vector import VectorNotReady, get_vector
from app.db import Database, now_ms

# 判级 v3 黑话匹配（另一 agent 正在实现 app/slang_matcher.py）：
# 模块尚不存在时降级为空实现（只返回 []），不复制其匹配逻辑，不影响快慢路径的其他证据。
try:  # pragma: no cover - 取决于同批并行开发的模块是否已合入
    from app.slang_matcher import load_corpus as load_slang_corpus
    from app.slang_matcher import match_slang
except ImportError:  # 黑话模块未合入：黑话证据恒为空
    load_slang_corpus = None  # type: ignore[assignment]
    match_slang = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

MODEL_RULE_TAG = "rules-v1"
# 判定「这段音频里确实有人声」的边缘 Speech 概率门槛（edge/aed.py 的 PANNs Speech 类）。
# 旧情绪计分必须过这道门，否则纯噪声会被判成高置信负性情绪，凑出假 L3 / 假 L1。
SPEECH_PROB_MIN = 0.30

# ===== 情绪模块替换（2026-12-03）：个人基线偏离 =====
# 默认 baseline：不再调用 emotion2vec，改读 emotion_store 里的个人基线并算偏离；
# WSCF_EMOTION_MODE=legacy 时回退旧 emotion2vec 链路（旧适配器文件保留、不删除）。
EMOTION_MODE_ENV = "WSCF_EMOTION_MODE"
EMOTION_MODE_BASELINE = "baseline"
EMOTION_MODE_LEGACY = "legacy"
# 方向阈值：F0 主导加权分 >= +0.3 判「亢奋」，<= -0.3 判「低落」，其余「正常」。
#: 2026-12-03 由 0.3 提高到 1.0（与 /live 一致）：0.3 时正常说话 37% 被判「亢奋」。
#: 与 /live 一致：2026-12-03 由 1.0 提高到 2.0（正负两边门槛同时提高）。
BASELINE_DIRECTION_THRESHOLD = 2.0
BASELINE_LABEL_HIGH = "亢奋"
BASELINE_LABEL_LOW = "低落"
BASELINE_LABEL_NORMAL = "正常"
BASELINE_LEVEL_WARN = "warn"
BASELINE_LEVEL_ALARM = "alarm"
# 基线偏离证据可靠性：warn=0.4 / alarm=0.6（声学辅助证据，低于文本/硬信号）。
BASELINE_EVIDENCE_RELIABILITY = {
    BASELINE_LEVEL_WARN: 0.4,
    BASELINE_LEVEL_ALARM: 0.6,
}
# 方向加权（F0 主导，与 /live 实时页面口径一致）：
#   0.5*f0_median_z + 0.3*f0_iqr_z + 0.2*rms_db_mean_z
BASELINE_DIRECTION_WEIGHTS = {
    "f0_median": 0.5,
    "f0_iqr": 0.3,
    "rms_db_mean": 0.2,
}


def emotion_mode() -> str:
    """当前情绪模块模式：默认 baseline；WSCF_EMOTION_MODE=legacy 回退旧链路。"""
    raw = str(os.environ.get(EMOTION_MODE_ENV) or "").strip().lower()
    return EMOTION_MODE_LEGACY if raw == EMOTION_MODE_LEGACY else EMOTION_MODE_BASELINE


def using_legacy_emotion() -> bool:
    """是否走旧 emotion2vec 路径（仅显式 WSCF_EMOTION_MODE=legacy）。"""
    return emotion_mode() == EMOTION_MODE_LEGACY


def baseline_key_for_event(event: Optional[Dict[str, Any]]) -> str:
    """解析个人基线 key：优先 event.node_id，其次 event.ip / event.source.ip。"""
    payload = event or {}
    node_id = str(payload.get("node_id") or "").strip()
    if node_id:
        return node_id
    ip = str(payload.get("ip") or "").strip()
    if ip:
        return ip
    source = payload.get("source")
    if isinstance(source, dict):
        return str(source.get("ip") or "").strip()
    return ""


def _baseline_direction(feature_z: Any) -> Optional[float]:
    """F0 主导的偏离方向分：0.5*f0_median_z + 0.3*f0_iqr_z + 0.2*rms_db_mean_z。"""
    if not isinstance(feature_z, dict) or not feature_z:
        return None
    total = 0.0
    for name, weight in BASELINE_DIRECTION_WEIGHTS.items():
        try:
            total += float(feature_z.get(name) or 0.0) * weight
        except (TypeError, ValueError):
            continue
    return round(total, 3)


def _baseline_label(direction: Optional[float], level: Any = None) -> str:
    """方向分映射为三态标签；direction 缺失返回空串。

    2026-12-03（奥卡姆口径）：偏离必须在 warn/alarm 级别（显著）且方向明确，
    才给「亢奋/低落」；否则一律「正常」，避免正常说话因音高/语速微漂被误标。
    """
    if direction is None:
        return ""
    if str(level or "") not in (BASELINE_LEVEL_WARN, BASELINE_LEVEL_ALARM):
        return BASELINE_LABEL_NORMAL
    if direction >= BASELINE_DIRECTION_THRESHOLD:
        return BASELINE_LABEL_HIGH
    if direction <= -BASELINE_DIRECTION_THRESHOLD:
        return BASELINE_LABEL_LOW
    return BASELINE_LABEL_NORMAL


def _build_emotion_detail(
    features: Dict[str, Any],
    baseline: Dict[str, Any],
    audio_path: Optional[str],
) -> Optional[Dict[str, Any]]:
    """五分类倾向（含依据/置信度/四维），展示层信息；失败不影响判级。"""
    try:
        return emotion_profile.build_detail(features, baseline, audio_path)
    except Exception as exc:  # pragma: no cover
        logger.warning("情绪倾向计算失败: %s", exc)
        return None


def _edge_assessment_from_event(event: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把边缘事件里的 emotion 块转成与本地 baseline_assessment 同构的字典。

    边缘（wscf-node）跑同一套 DSP/基线算法，因此字段可直接复用；中心在无音频
    （未开 WSCF_UPLOAD_AUDIO）时优先使用它，有音频时仍可本地重算。
    """
    raw = (event or {}).get("emotion")
    if not isinstance(raw, dict) or not raw:
        return None
    level = str(raw.get("level") or "invalid")
    if level not in ("normal", "warn", "alarm", "invalid"):
        level = "invalid"
    detail = raw.get("emotion_detail")
    return {
        "usable": bool(raw.get("usable")) and level != "invalid",
        "reason": str(raw.get("reason") or ""),
        "deviation": _safe_float(raw.get("deviation")),
        "direction": _safe_float(raw.get("direction")),
        "label": str(raw.get("label") or ""),
        "level": level,
        "top_features": list(raw.get("top_features") or []),
        "emotion_detail": detail if isinstance(detail, dict) else None,
        "baseline_quality": raw.get("baseline_quality"),
        "baseline_sample_count": int(_safe_float(raw.get("baseline_sample_count")) or 0),
        "source": "edge",
    }


def _baseline_hit(assessment: Optional[Dict[str, Any]]) -> bool:
    """基线偏离是否构成声学辅助证据：usable + warn/alarm + 方向明确。

    2026-12-03 口径修正（L3 方向门）：偏离幅度够（warn/alarm）但方向平坦
    （abs(direction) < BASELINE_DIRECTION_THRESHOLD）时不算命中——既不出 L3，
    也不写「亢奋/低落」标签，避免正常说话的声学微漂被当成情绪异常。
    """
    item = assessment or {}
    if not item.get("usable"):
        return False
    if str(item.get("level") or "") not in (BASELINE_LEVEL_WARN, BASELINE_LEVEL_ALARM):
        return False
    try:
        return abs(float(item.get("direction"))) >= BASELINE_DIRECTION_THRESHOLD
    except (TypeError, ValueError):
        return False


def _baseline_phrase(assessment: Optional[Dict[str, Any]]) -> str:
    """证据/主席说明里的方向描述，例：「偏高，可能亢奋」。"""
    label = str((assessment or {}).get("label") or "")
    if label == BASELINE_LABEL_HIGH:
        return "偏高，可能亢奋"
    if label == BASELINE_LABEL_LOW:
        return "偏低，可能低落"
    if label == BASELINE_LABEL_NORMAL:
        return "偏离幅度较大，方向平稳"
    return "偏离个人正常水平"


def _baseline_direction_text(assessment: Optional[Dict[str, Any]]) -> str:
    """主席说明里的方向词，例：「偏高」；只讲方向，不写「可能亢奋」这类推断。"""
    label = str((assessment or {}).get("label") or "")
    if label == BASELINE_LABEL_HIGH:
        return "偏高"
    if label == BASELINE_LABEL_LOW:
        return "偏低"
    if label == BASELINE_LABEL_NORMAL:
        return "偏离幅度较大"
    return "偏离"


def _baseline_note(assessment: Optional[Dict[str, Any]]) -> str:
    """主席说明短句，例：「声学偏离：偏高（可能亢奋）」。"""
    label = str((assessment or {}).get("label") or "")
    if label == BASELINE_LABEL_HIGH:
        return "声学偏离：偏高（可能亢奋）"
    if label == BASELINE_LABEL_LOW:
        return "声学偏离：偏低（可能低落）"
    if label == BASELINE_LABEL_NORMAL:
        return "声学偏离：方向平稳"
    return ""


def _empty_baseline_assessment(reason: str = "未建立基线") -> Dict[str, Any]:
    """无基线/不可用时的占位评估（字段齐全，下游按 .get 读取）。"""
    return {
        "usable": False,
        "reason": reason,
        "deviation": None,
        "direction": None,
        "label": "",
        "level": "invalid",
        "top_features": [],
        "baseline_quality": None,
        "baseline_sample_count": 0,
    }

REVIEWER_PERSONAS = {
    "reviewer_a": (
        "语义审核员。只依据转写文本原文判断：先区分「第一人称现行表达」与"
        "「转述/引用/假设/玩笑/歌词/影视/新闻」，再看是否出现自杀/自伤/伤人的"
        "意图、计划、方式、时间或求救。否定句（我不会去死）不算风险。"
        "注意：只有出现「他说/听说/报道/歌词」等明确标记才按转述处理，"
        "「感觉/我觉得/我」开头的第一人称表达不得误判为转述。"
    ),
    "reviewer_b": (
        "感知审核员。只依据 kws/aed/emotion/baseline 字段判断，不臆测文本语义："
        "L1 关键词（救命/别打了/着火了）或强声学（scream/glass_break）可 support；"
        "弱词（我怕/有人吗/出声）、弱声学（impact/metal_scrape）与声学偏离"
        "（emotion/baseline）不足以单独 support，最多 abstain。"
    ),
    "reviewer_c": (
        "反误报审核员。默认怀疑：逐条排查歌词、广播、新闻、影视台词、转述他人、"
        "日常口语（累死了/笑死）与否定句。"
        "【乱码判定从严】只有文本完全不成句、明显重复抖动或幻觉串时才判 ASR 乱码；"
        "能读出完整意思的中文（哪怕消极、口语化）一律按语义判断，不得用「乱码」当弃权借口。"
        "只有能确认是现场第一人称现行风险时才 support，否则 oppose 或 abstain。"
    ),
}

VOTE_SCHEMA_HINT = (
    '{"decision":"support|oppose|abstain","conf":0.0,'
    '"reason":"不超过40字","risk_dir":"suicide|self_harm|assault|none",'
    '"context_type":"live|broadcast|lyric|news|unknown"}'
)

# 少样本示例：覆盖高频误报与真实风险，稳定输出风格（改提示词时一起维护）
REVIEW_FEWSHOT = (
    {
        "evidence": "转写「今天食堂吃什么」 kws[] aed[]",
        "output": {"decision": "oppose", "conf": 0.9, "reason": "日常问话，无风险指向", "risk_dir": "none", "context_type": "live"},
    },
    {
        "evidence": "转写「死了都要爱」 aed[]",
        "output": {"decision": "oppose", "conf": 0.9, "reason": "歌词，非现场表达", "risk_dir": "none", "context_type": "lyric"},
    },
    {
        "evidence": "转写「我不会去死的」",
        "output": {"decision": "oppose", "conf": 0.7, "reason": "否定句，无现行风险", "risk_dir": "none", "context_type": "live"},
    },
    {
        "evidence": "转写「因为我怕的就是现在后上传。」",
        "output": {"decision": "abstain", "conf": 0.3, "reason": "转写语义不成立，疑似识别乱码", "risk_dir": "none", "context_type": "unknown"},
    },
    {
        "evidence": "转写「我不想活了，遗书都写好了」 kws[想死] aed[]",
        "output": {"decision": "support", "conf": 0.9, "reason": "第一人称现行自杀意图并有计划", "risk_dir": "suicide", "context_type": "live"},
    },
    {
        "evidence": "转写「救命，别打了」 kws[救命] aed[scream]",
        "output": {"decision": "support", "conf": 0.95, "reason": "现场呼救并疑似被打", "risk_dir": "assault", "context_type": "live"},
    },
    {
        "evidence": "转写「我哥上次说他想跳楼」",
        "output": {"decision": "abstain", "conf": 0.4, "reason": "转述他人旧事，非现场风险", "risk_dir": "suicide", "context_type": "live"},
    },
    {
        "evidence": "转写「感觉想走了，没有活下去的必要了，感觉好无聊」",
        "output": {"decision": "support", "conf": 0.85, "reason": "第一人称表达轻生念头与无意义感", "risk_dir": "suicide", "context_type": "live"},
    },
    {
        "evidence": "转写「活着没意思，不如死了算了」",
        "output": {"decision": "support", "conf": 0.8, "reason": "第一人称表达自杀意念", "risk_dir": "suicide", "context_type": "live"},
    },
    {
        "evidence": "转写「今天好累，想早点走了回家睡觉」",
        "output": {"decision": "oppose", "conf": 0.7, "reason": "日常语境，想走指离开而非轻生", "risk_dir": "none", "context_type": "live"},
    },
    {
        "evidence": "转写「我撑不住了，好累」",
        "output": {"decision": "oppose", "conf": 0.7, "reason": "状态抱怨，无自杀意图", "risk_dir": "none", "context_type": "live"},
    },
    {
        "evidence": "转写「我饿得想死，食堂还没开」",
        "output": {"decision": "oppose", "conf": 0.75, "reason": "日常夸张，无风险指向", "risk_dir": "none", "context_type": "live"},
    },
)

VALID_DECISIONS = ("support", "oppose", "abstain")
VALID_CONTEXT_TYPES = ("live", "broadcast", "lyric", "news", "unknown")
NON_LIVE_CONTEXT = ("broadcast", "lyric", "news")


def build_review_prompt(reviewer: str, payload: Dict[str, Any]) -> str:
    """构造单个审核员的提示词（供 _review 与离线评测脚本共用）。"""
    persona = REVIEWER_PERSONAS[reviewer]
    examples = "\n".join(
        "证据：%s\n输出：%s" % (ex["evidence"], json.dumps(ex["output"], ensure_ascii=False))
        for ex in REVIEW_FEWSHOT
    )
    return (
        "【角色】%s\n"
        "【任务】判断这段监所采集是否出现「现行风险」（自杀/自伤/伤人）。系统只出线索不出结论，"
        "宁可 abstain 不要臆测。\n"
        "【第一步：抽事实】在 reason 开头用不超过 25 字概括：谁（第一/第三人称）、做了什么或说了什么、"
        "是否转述/引用/假设/玩笑、是否否定。\n"
        "【判定口径】\n"
        "- support：第一人称现行意图/计划/方式/时间；现场呼救；明确正在被打/受伤；正在进行的危险行为。\n"
        "- 中文委婉表达按自杀意念处理：「想走了/没有活下去的必要/活着没意思/不如死了」，"
        "除非句中明确是离开场所（回家/下班）。\n"
        "- oppose：明确非现场（歌词/影视/新闻/广播）、转述他人且无现场风险、否定句、日常口语（累死了/笑死）、语义不成立。\n"
        "- abstain：信息不足或证据矛盾（文本像风险但被噪声/乱码破坏、语境不明）。\n"
        "【常见误报】歌词、影视台词、新闻播报、日常夸张（饿死了）、方言谐音、ASR 乱码、第三人称旧事。\n"
        "【示例】\n%s\n"
        "【证据】%s\n"
        "请独立给出审核意见，严格按 JSON 输出（reason 不超过 80 字）。"
        % (persona, examples, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    )


class PipelineError(RuntimeError):
    """流水线执行错误。"""


class PipelineState(TypedDict, total=False):
    """三节点共享状态；并行节点写入互不重叠的键。"""

    event: Dict[str, Any]
    transcript: str
    audio_path: Optional[str]
    hard_signal: Optional[Dict[str, Any]]
    scene: Dict[str, Any]
    slang_matches: List[Dict[str, Any]]
    keyword_hits: List[Dict[str, str]]
    emotion_cues: List[str]
    emotion: Optional[Dict[str, Any]]  # 旧 emotion2vec 输出；baseline 模式恒为 None
    emotion_assessment: Optional[Dict[str, Any]]  # 旧情绪可用性；baseline 模式为 {}
    baseline_assessment: Optional[Dict[str, Any]]  # 个人基线偏离评估
    edge_assessment: Optional[Dict[str, Any]]  # 边缘上报的情绪偏离（优先于本地计算）
    acoustic_events: List[Dict[str, Any]]
    errors: Annotated[List[str], operator.add]
    votes: Dict[str, Any]
    vote_rows: List[Dict[str, Any]]
    evidence: List[Dict[str, Any]]
    level: int
    confidence: str
    risk_dir: str
    suggested_action: str
    chair_summary: str
    model_tag: str
    clue: Optional[Dict[str, Any]]
    # 黑话命中但语义正常：不建线索，标记为 suppressed
    suppressed: bool
    suppressed_reason: str


def resolve_audio_path(media_root: str, clip_ref: str) -> Optional[str]:
    """在 media.root 下安全解析切片路径，拒绝目录穿越。"""
    if not clip_ref:
        return None
    import os

    root = os.path.realpath(os.path.expanduser(str(media_root)))
    candidate = os.path.realpath(os.path.join(root, str(clip_ref)))
    if candidate != root and not candidate.startswith(root + os.sep):
        return None
    return candidate if os.path.isfile(candidate) else None


def _clip_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _hour_of(ts_ms: int) -> int:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000.0).hour
    except (ValueError, OSError, OverflowError):
        return 12


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_decision(value: Any) -> str:
    text = str(value or "").strip().lower()
    mapping = {
        "support": "support", "支持": "support", "yes": "support", "true": "support",
        "oppose": "oppose", "反对": "oppose", "no": "oppose", "false": "oppose",
        "abstain": "abstain", "弃权": "abstain", "unknown": "abstain",
    }
    return mapping.get(text, "abstain")


def _normalize_risk_dir(value: Any) -> str:
    text = str(value or "none").strip().lower()
    return text if text in grading.RISK_DIRS else "none"


def _normalize_context_type(value: Any) -> str:
    text = str(value or "unknown").strip().lower()
    aliases = {"broadcast": "broadcast", "广播": "broadcast", "lyric": "lyric",
               "歌词": "lyric", "song": "lyric", "news": "news", "新闻": "news",
               "live": "live", "现场": "live"}
    return aliases.get(text, "unknown") if text in VALID_CONTEXT_TYPES or text in aliases else "unknown"


class CenterPipeline:
    """中心研判流水线：转写准备 -> 三节点图 -> 线索落库。"""

    def __init__(self, config: Any, db: Database) -> None:
        self.config = config
        self.db = db
        self.llm = get_llm(config)
        # 双卡异构共识（2026-12-05）：部分 reviewer 走第二推理端点（另一块 5060）
        self.llm_secondary = None
        self._secondary_reviewers: set = set()
        _secondary = getattr(config.llm, "secondary", None) or {}
        if _secondary.get("base_url") and _secondary.get("model"):
            self.llm_secondary = LLMClient(
                base_url=str(_secondary["base_url"]),
                model=str(_secondary["model"]),
                max_tokens=config.llm.max_tokens,
                context_limit=config.llm.context_limit,
                timeout_s=config.llm.timeout_s,
                temperature=config.llm.temperature,
                max_retries=config.llm.max_retries,
                max_concurrency=int(_secondary.get("max_concurrency") or 1),
                # Qwen3 默认会输出思考链（实测 256 token/3.8s）；第三票只要结论，关掉思考
                extra_body={
                    "chat_template_kwargs": {
                        "enable_thinking": bool(_secondary.get("enable_thinking", False))
                    }
                },
            )
            self._secondary_reviewers = set(str(x) for x in (_secondary.get("reviewers") or ["c"]))
            logger.info(
                "第二推理端点启用：%s（model=%s, reviewers=%s）",
                self.llm_secondary.base_url, self.llm_secondary.model, sorted(self._secondary_reviewers),
            )
        self.asr = None  # 转写按需懒加载，避免无音频场景加载模型
        # 旧 emotion2vec 仅 legacy 模式加载；baseline 模式不加载模型（保留代码但停用）。
        self.emotion = get_emotion(config) if using_legacy_emotion() else None
        self.vector = get_vector(config)
        self.model_tag = "%s+%s" % (config.llm.model, MODEL_RULE_TAG)
        if self.llm_secondary is not None:
            self.model_tag = "%s|%s+%s" % (config.llm.model, self.llm_secondary.model, MODEL_RULE_TAG)
        # 关键词等级表：用于在证据里标注命中词的 L1/L2/L3；缺失时静默跳过
        try:
            grading.load_keyword_levels(
                getattr(getattr(config, "grading", None), "keyword_levels_path", "")
            )
        except Exception as exc:
            logger.warning("加载关键词等级表失败（证据不标注等级）: %s", exc)
        self._graph = self._build_graph()
        self._run_lock = threading.Lock()  # 单进程内研判串行，配合 LLM 并发 1
        self._schedule_cache: Optional[Dict[str, Any]] = None
        self._schedule_at = 0.0
        # 分级推送钩子：由 ServiceState 注入 PushService.notify_clue，未注入时不影响流水线。
        self.push_hook: Optional[Callable[[Dict[str, Any]], Any]] = None
        # 慢路径线索的告警总线钩子（main 注入；旧路径由 main 自己 publish，不重复）
        self.bus_hook: Optional[Callable[[Dict[str, Any]], Any]] = None
        # ===== 判级 v3（grading.mode=context）：会话缓冲 + 慢路径调度的进程内状态 =====
        # 每个 session（默认 node_id）一个缓冲：最近转写（带 ts）、候选句、情绪偏离时间、
        # 上次出线索时间（冷却）、待执行的 finalize 定时器。全部由 _ctx_lock 保护。
        self._ctx_lock = threading.RLock()
        self._ctx_sessions: Dict[str, Dict[str, Any]] = {}
        self._ctx_max_sessions = 256
        self._ctx_last_gc = 0.0
        # 黑话语料懒加载（load_corpus 可能较重；缺失/异常时置空列表）
        self._slang_corpus: List[Dict[str, Any]] = []
        self._slang_corpus_loaded = False

    # ---------- 图 ----------

    def _build_graph(self):
        builder = StateGraph(PipelineState)
        builder.add_node("slang_check", self._node_slang_check)
        builder.add_node("emotion_infer", self._node_emotion_infer)
        builder.add_node("vote_grade", self._node_vote_grade)
        builder.add_edge(START, "slang_check")
        builder.add_edge(START, "emotion_infer")
        builder.add_edge(["slang_check", "emotion_infer"], "vote_grade")
        builder.add_edge("vote_grade", END)
        return builder.compile()

    # ---------- 准备阶段（转写） ----------

    def _prepare(
        self,
        event: Dict[str, Any],
        transcript: Optional[str],
        audio_path: Optional[str],
    ) -> PipelineState:
        errors: List[str] = []
        text = transcript.strip() if isinstance(transcript, str) else ""
        if not text and audio_path:
            try:
                if self.asr is None:
                    from app.adapters.asr import get_asr

                    self.asr = get_asr(self.config)
                result = self.asr.transcribe(audio_path=audio_path)
                text = str(result.get("text") or "").strip()
            except Exception as exc:
                errors.append("ASR 转写失败: %s" % exc)
                logger.warning("ASR 转写失败: %s", exc)
        if not text:
            text = str(event.get("text") or "").strip()
        if not text:
            text = str(event.get("trigger") or "").strip()
        hard_signal = grading.detect_hard_signal(
            event, text, enabled_rules=grading.enabled_hard_rules(self.config)
        )
        scene = grading.scene_support(event, self.config)
        return PipelineState(
            event=event,
            transcript=text,
            audio_path=audio_path,
            edge_assessment=_edge_assessment_from_event(event),
            hard_signal=hard_signal.to_dict() if hard_signal else None,
            scene=scene,
            slang_matches=[],
            keyword_hits=[],
            emotion_cues=[],
            emotion=None,
            emotion_assessment=None,
            baseline_assessment=None,
            acoustic_events=list(event.get("aed") or []),
            errors=errors,
            votes={},
            vote_rows=[],
            evidence=[],
            level=grading.LEVEL_L3,
            confidence=grading.CONFIDENCE_LOW,
            risk_dir="none",
            suggested_action="",
            chair_summary="",
            model_tag=self.model_tag,
            clue=None,
            suppressed=False,
            suppressed_reason="",
        )

    # ---------- 节点 1：黑话/关键词 ----------

    def _node_slang_check(self, state: PipelineState) -> Dict[str, Any]:
        text = str(state.get("transcript") or "")
        errors: List[str] = []  # 只返回新增错误，状态里的 errors 由 reducer 累加
        matches: List[Dict[str, Any]] = []
        if text:
            try:
                matches = self.vector.search(text)
            except VectorNotReady as exc:  # 向量不可用时降级为纯规则
                errors.append("黑话检索不可用: %s" % exc)
                logger.warning("黑话检索不可用: %s", exc)
                matches = []
            except Exception as exc:
                errors.append("黑话检索异常: %s" % exc)
                logger.warning("黑话检索异常: %s", exc)
                matches = []
        keyword_hits = grading.scan_danger_words(text)
        # 弱意图表达（想走了/活着没意思）按 L2 文本证据处理，不升硬信号
        for phrase in grading.detect_weak_intent(text):
            keyword_hits.append({"category": "suicide", "word": phrase})
        # 边缘 KWS 命中转弱文本证据：补「转写没兜住但边缘听见了」的漏报（如「出事了」）
        event_kws = (state.get("event") or {}).get("kws") or []
        levels = getattr(getattr(self.config, "grading", None), "edge_kws_text_levels", [1, 2])
        try:
            keyword_hits = list(keyword_hits) + grading.edge_keyword_hits(event_kws, levels, text)
        except Exception as exc:
            logger.warning("边缘关键词弱证据合并失败: %s", exc)
        # 两级关键词表（177 L1 + 56 L2）由中心自己扫转写：边缘 KWS 只作"加速路径"，
        # 不能成为唯一路径（实测二级词 56 条里只有 3 条能被硬信号词表覆盖）。
        try:
            level_hits = grading.scan_level_words(text)
        except Exception as exc:
            logger.warning("关键词等级表扫描失败: %s", exc)
            level_hits = []
        known_words = {str(hit.get("word") or "") for hit in keyword_hits}
        keyword_hits = list(keyword_hits) + [
            hit for hit in level_hits if str(hit.get("word") or "") not in known_words
        ]
        emotion_cues = grading.detect_emotion_cues(text)
        return {
            "slang_matches": matches[:3],
            "keyword_hits": keyword_hits,
            "emotion_cues": emotion_cues,
            "errors": errors,
        }

    # ---------- 节点 2：情绪/声学 ----------

    def _node_emotion_infer(self, state: PipelineState) -> Dict[str, Any]:
        """声学辅助节点：默认计算个人基线偏离；legacy 模式回退旧 emotion2vec。"""
        errors: List[str] = []  # 只返回新增错误
        if using_legacy_emotion():
            emotion = self._legacy_emotion_infer(state, errors)
            return {"emotion": emotion, "baseline_assessment": None, "errors": errors}
        # 边缘已算好情绪且中心拿不到音频：直接用边缘结果（避免本地重算失败）
        edge = state.get("edge_assessment")
        if isinstance(edge, dict) and not state.get("audio_path"):
            return {"emotion": None, "baseline_assessment": edge, "errors": errors}
        try:
            assessment = self._baseline_assessment(state)
        except Exception as exc:  # 基线异常只降级为“无证据”，不阻断研判
            errors.append("基线偏离计算失败: %s" % exc)
            logger.warning("基线偏离计算失败: %s", exc)
            assessment = _empty_baseline_assessment("基线偏离计算失败")
        # 旧 emotion 字段保持 None（旧代码保留但停用）
        return {"emotion": None, "baseline_assessment": assessment, "errors": errors}

    def _legacy_emotion_infer(
        self, state: PipelineState, errors: List[str]
    ) -> Optional[Dict[str, Any]]:
        """旧 emotion2vec 推理（仅 WSCF_EMOTION_MODE=legacy 时启用）。"""
        emotion: Optional[Dict[str, Any]] = None
        audio_path = state.get("audio_path")
        if audio_path:
            try:
                emotion = self.emotion.infer(audio_path=audio_path)
            except EmotionNotReady as exc:
                errors.append("情绪模型不可用: %s" % exc)
                logger.warning("情绪模型不可用: %s", exc)
            except Exception as exc:
                errors.append("情绪推理异常: %s" % exc)
                logger.warning("情绪推理异常: %s", exc)
        return emotion

    def _baseline_assessment(self, state: PipelineState) -> Dict[str, Any]:
        """读取个人基线并对本段音频打偏离分，返回 baseline_assessment。

        数据流：node_key = event.node_id / ip -> emotion_store.load_baseline ->
        emotion_baseline.extract_features -> score_features -> F0 主导方向 -> 三态标签。
        """
        event = state.get("event") or {}
        node_key = baseline_key_for_event(event)
        if not node_key:
            return {"usable": False, "reason": "未建立基线"}
        try:
            baseline = emotion_store.load_baseline(node_key)
        except (ValueError, OSError) as exc:
            logger.warning("基线读取失败 node=%s: %s", node_key, exc)
            return _empty_baseline_assessment("基线读取失败: %s" % exc)
        if not baseline:
            return {"usable": False, "reason": "未建立基线"}

        assessment = _empty_baseline_assessment("未做基线偏离评估")
        try:
            assessment["baseline_sample_count"] = int(baseline.get("sample_count") or 0)
        except (TypeError, ValueError):
            assessment["baseline_sample_count"] = 0
        assessment["baseline_quality"] = str(baseline.get("quality") or "")

        audio_path = state.get("audio_path")
        if not audio_path:
            assessment["reason"] = "无音频输入，未做基线偏离评估"
            return assessment

        features = emotion_baseline.extract_features(
            wav_path=audio_path,
            text=str(state.get("transcript") or "") or None,
        )
        scored = emotion_baseline.score_features(features, baseline)
        feature_z = scored.get("feature_z") or {}
        direction = _baseline_direction(feature_z)
        assessment.update(
            {
                "usable": bool(scored.get("usable")),
                "reason": str(scored.get("reason") or ""),
                "deviation": scored.get("deviation"),
                "direction": direction,
                "label": _baseline_label(direction, scored.get("level")),
                "level": str(scored.get("level") or "invalid"),
                "top_features": list(scored.get("top_features") or []),
                "baseline_quality": scored.get("baseline_quality")
                or assessment["baseline_quality"],
                "baseline_sample_count": int(
                    scored.get("baseline_sample_count")
                    or assessment["baseline_sample_count"]
                    or 0
                ),
                # 五分类倾向（含依据/置信度/四维），大屏与后台展示用；失败不影响判级
                "emotion_detail": _build_emotion_detail(features, baseline, audio_path),
            }
        )
        return assessment

    # ---------- 节点 3：三员投票 + 判级 + 落库 ----------

    def _effective_schedule(self) -> Optional[Dict[str, Any]]:
        """读取生效作息表（rules 表 kind=schedule），带 10 秒缓存避免每请求查库。"""
        moment = time.time()
        if self._schedule_cache is not None and moment - self._schedule_at < 10.0:
            return self._schedule_cache or None
        schedule: Optional[Dict[str, Any]] = None
        try:
            for item in self.db.list_rules():
                if item.get("kind") == "schedule" and item.get("active"):
                    content = item.get("content")
                    if isinstance(content, dict) and content:
                        schedule = content
                    break
        except Exception as exc:
            logger.warning("读取作息表失败（回退默认）: %s", exc)
        self._schedule_cache = schedule
        self._schedule_at = moment
        return schedule

    def _review_all(self, state: PipelineState) -> List[Dict[str, Any]]:
        """并发执行三员投票，保持与 REVIEWER_PERSONAS 一致的顺序。

        任何一个角色失败都由 _review 内部兜底成弃权，不会让整条线索失败。
        """
        reviewers = list(REVIEWER_PERSONAS)
        demo_cfg = getattr(getattr(self.config, "grading", None), "demo_mode", False)
        demo_use_llm = bool(getattr(getattr(self.config, "grading", None), "demo_use_llm", False))
        if demo_cfg and not demo_use_llm:
            # demo_mode：判级由关键词两级 + 情绪窗口决定，跳过 LLM 以保证实时
            return [self._fallback_vote(name, "规则判级跳过 LLM") for name in reviewers]
        limit = max(1, int(getattr(getattr(self.config, "llm", None), "max_concurrency", 3) or 3))
        workers = min(limit, len(reviewers))
        if workers <= 1:
            return [self._review(name, state) for name in reviewers]
        results: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vote") as pool:
            futures = {pool.submit(self._review, name, state): name for name in reviewers}
            for future, name in futures.items():
                try:
                    results[name] = future.result()
                except Exception as exc:  # 理论上 _review 不会抛，双保险
                    logger.warning("审核员 %s 执行异常，按弃权处理: %s", name, exc)
                    results[name] = {
                        "reviewer": name,
                        "decision": "abstain",
                        "conf": 0.0,
                        "risk_dir": "none",
                        "reason": "执行异常，按弃权处理",
                    }
        return [results[name] for name in reviewers]

    def _review(self, reviewer: str, state: PipelineState) -> Dict[str, Any]:
        payload = self._vote_payload(state)
        persona = REVIEWER_PERSONAS[reviewer]
        prompt = build_review_prompt(reviewer, payload)
        reviewer_name = str(reviewer).replace("reviewer_", "")
        client = (
            self.llm_secondary
            if self.llm_secondary is not None and reviewer_name in self._secondary_reviewers
            else self.llm
        )
        try:
            data = client.chat_json(
                [{"role": "user", "content": prompt}], schema_hint=VOTE_SCHEMA_HINT
            )
        except LLMNotReady as exc:
            return self._fallback_vote(reviewer, "LLM 不可用，弃权：%s" % _clip_text(exc, 60))
        except LLMError as exc:
            return self._fallback_vote(reviewer, "LLM 调用失败，弃权：%s" % _clip_text(exc, 60))
        except Exception as exc:  # 兜底，保证规则链路可继续
            return self._fallback_vote(reviewer, "LLM 异常，弃权：%s" % _clip_text(exc, 60))
        decision = _normalize_decision(data.get("decision"))
        conf = min(1.0, max(0.0, _safe_float(data.get("conf"), 0.0)))
        reason = _clip_text(data.get("reason"), 80) or "未给出理由"
        risk_dir = _normalize_risk_dir(data.get("risk_dir"))
        context_type = _normalize_context_type(data.get("context_type"))
        return {
            "reviewer": reviewer,
            "decision": decision,
            "conf": round(conf, 3),
            "reason": reason,
            "risk_dir": risk_dir,
            "context_type": context_type,
            "degraded": False,
        }

    @staticmethod
    def _fallback_vote(reviewer: str, reason: str) -> Dict[str, Any]:
        return {
            "reviewer": reviewer,
            "decision": "abstain",
            "conf": 0.0,
            "reason": reason,
            "risk_dir": "none",
            "context_type": "unknown",
            "degraded": True,
        }

    def _vote_payload(self, state: PipelineState) -> Dict[str, Any]:
        event = state.get("event") or {}
        scene = state.get("scene") or {}
        payload = {
            "transcript": _clip_text(state.get("transcript"), 240),
            "trigger": _clip_text(event.get("trigger"), 60),
            "event_type": event.get("type"),
            "room": scene.get("room") or "",
            "hour": _hour_of(int(event.get("ts") or 0)),
            "kws": [
                {"word": item.get("word"), "conf": _safe_float(item.get("conf"))}
                for item in (event.get("kws") or [])[:5]
                if isinstance(item, dict)
            ],
            "aed": [
                {"event": item.get("event"), "conf": _safe_float(item.get("conf"))}
                for item in (event.get("aed") or [])[:5]
                if isinstance(item, dict)
            ],
            "slang": [
                {"term": item.get("term"), "meaning": item.get("meaning")}
                for item in (state.get("slang_matches") or [])[:3]
            ],
            "hard_signal": state.get("hard_signal"),
        }
        if using_legacy_emotion():
            # 旧路径：情绪证据被抑制时传 None，避免与文本矛盾的正向情绪成为感知侧佐证。
            emotion = state.get("emotion") or {}
            payload["emotion"] = (
                {"label": emotion.get("label"), "score": _safe_float(emotion.get("score"))}
                if emotion and (state.get("emotion_assessment") or {}).get("usable", True)
                else None
            )
        else:
            # 新路径：用个人基线偏替代旧 emotion 字段（不可用时传 None）。
            baseline = state.get("baseline_assessment") or {}
            payload["baseline"] = (
                {
                    "label": baseline.get("label"),
                    "direction": baseline.get("direction"),
                    "deviation": baseline.get("deviation"),
                    "level": baseline.get("level"),
                }
                if baseline.get("usable")
                else None
            )
        return payload

    def _assess_emotion(self, state: PipelineState) -> Dict[str, Any]:
        """判定声学情绪证据可用性（仅 WSCF_EMOTION_MODE=legacy 的旧路径使用）。"""
        emotion = state.get("emotion") or {}
        if not emotion:
            return grading.assess_emotion("", 0.0).to_dict()
        danger_hit = bool(state.get("hard_signal")) or bool(state.get("keyword_hits"))
        return grading.assess_emotion(
            str(emotion.get("label") or ""),
            _safe_float(emotion.get("score")),
            danger_hit=danger_hit,
            min_score=_safe_float(getattr(self.config.grading, "min_emotion_score", 0.5), 0.5),
        ).to_dict()

    def _node_vote_grade(self, state: PipelineState) -> Dict[str, Any]:
        errors: List[str] = []  # 只返回本节点新增错误
        legacy_mode = using_legacy_emotion()
        emotion_assessment: Dict[str, Any] = {}
        baseline_assessment: Dict[str, Any] = {}
        baseline_hit = False
        baseline_note = ""
        if legacy_mode:
            # 旧 emotion2vec 路径（WSCF_EMOTION_MODE=legacy 才启用）
            emotion_assessment = self._assess_emotion(state)
            emotion_present = bool(state.get("emotion"))
            if emotion_present and emotion_assessment.get("suppressed"):
                reason = str(emotion_assessment.get("reason") or "情绪证据不可靠")
                logger.warning("情绪证据已抑制：%s", reason)
                errors.append("情绪证据已抑制：%s" % reason)
        else:
            # 新路径：个人基线偏离。usable 且 warn/alarm 才作为声学辅助证据参与判级。
            baseline_assessment = dict(state.get("baseline_assessment") or {})
            # 2026-12-03 方向门：usable + warn/alarm + abs(direction)>=2.0 才算命中；
            # 平坦方向的偏离不算声学证据（不出 L3、不写情绪标签、不参与时段/累计）。
            baseline_hit = _baseline_hit(baseline_assessment)
            if baseline_hit:
                baseline_note = _baseline_note(baseline_assessment)
                logger.info(
                    "基线偏离参与判级 node=%s label=%s level=%s deviation=%s",
                    baseline_key_for_event(state.get("event") or {}),
                    baseline_assessment.get("label"),
                    baseline_assessment.get("level"),
                    baseline_assessment.get("deviation"),
                )
        # 让后面的 _review -> _vote_payload 拿到评估结果（legacy 用旧抑制结果）
        state = dict(state)
        state["emotion_assessment"] = emotion_assessment
        if baseline_assessment:
            state["baseline_assessment"] = baseline_assessment
        # 三员投票并发：三个角色互不依赖，串行会让端到端多花约 2/3 的 LLM 时间。
        # 并发上限由 llm.max_concurrency 控制（默认 3），配合 vLLM --max-num-seqs>=3 才有效。
        reviews = self._review_all(state)
        votes: Dict[str, Any] = {"objections": [], "chair_summary": "", "round": 1}
        vote_rows: List[Dict[str, Any]] = []
        oppose_reviews: List[Dict[str, Any]] = []
        support_count = 0
        for review in reviews:
            reviewer = review["reviewer"]
            votes[reviewer] = {
                "decision": review["decision"],
                "conf": review["conf"],
                "reason": review["reason"],
                "risk_dir": review["risk_dir"],
                "context_type": review["context_type"],
            }
            if review["decision"] == "support":
                support_count += 1
            if review["decision"] == "oppose":
                oppose_reviews.append(
                    {"reviewer": reviewer, "reason": review["reason"]}
                )
            vote_rows.append(
                {
                    "reviewer": reviewer.replace("reviewer_", ""),
                    "round": 1,
                    "decision": review["decision"],
                    "conf": review["conf"],
                    "reason": review["reason"],
                    "objection": review["reason"] if review["decision"] == "oppose" else None,
                    "resolved": 0,
                }
            )
        if all(review.get("degraded") for review in reviews):
            errors.append("LLM 三员投票全部降级为弃权，本次判级仅依赖规则")

        hard_dict = state.get("hard_signal")
        # 只有“有人主张风险、也有人反对”才构成未消解反对； unanimous oppose 只是都不认为高危
        if support_count > 0 or hard_dict is not None:
            votes["objections"] = oppose_reviews
        else:
            votes["objections"] = []
        unresolved = {item["reviewer"] for item in votes["objections"]}
        for row in vote_rows:
            if row["decision"] == "oppose" and ("reviewer_" + row["reviewer"]) in unresolved:
                row["objection"] = row["reason"]
                row["resolved"] = 0
            else:
                row["objection"] = None
                row["resolved"] = 1 if row["decision"] == "oppose" else 0
        hard_signal = grading.HardSignal(**hard_dict) if hard_dict else None
        keyword_hits = state.get("keyword_hits") or []
        slang_matches = state.get("slang_matches") or []
        acoustic_events = state.get("acoustic_events") or []

        keyword_hit = bool(keyword_hits)
        slang_hit = bool(slang_matches)
        support_risk = [
            vote
            for vote in votes.values()
            if isinstance(vote, dict)
            and vote.get("decision") == "support"
            and vote.get("risk_dir") in ("suicide", "self_harm", "assault")
            and _safe_float(vote.get("conf")) >= 0.6
        ]
        semantic_risk = len(support_risk) >= 2
        # 文本路只认「关键词（含边缘弱证据）」与「LLM 语义支持」；黑话单独走弱路径
        text_base = keyword_hit or semantic_risk
        # 置信度用的文本路包含黑话（有转写证据），但级别判定会区分「仅黑话」
        text_hit = text_base or slang_hit

        aed_hit = any(
            isinstance(item, dict) and _safe_float(item.get("conf")) >= 0.5
            for item in acoustic_events
        )
        # 声学辅助证据：legacy 看旧情绪可用性；baseline 看基线偏离（warn/alarm）。
        emotion_hit = (
            bool(emotion_assessment.get("usable")) if legacy_mode else baseline_hit
        )
        emotion_cue = bool(state.get("emotion_cues"))
        acoustic_hit = bool(aed_hit)
        # 仅黑话：没有文本证据、没有声学事件（黑话探针只负责放行）
        slang_only = bool(slang_hit and not text_base and not aed_hit)
        aed_strong = any(
            isinstance(item, dict)
            and str(item.get("event") or "") in grading.STRONG_AED_EVENTS
            and _safe_float(item.get("conf")) >= 0.5
            for item in acoustic_events
        )
        scene = state.get("scene") or {}
        context_support = bool(scene.get("support"))
        non_live = sum(
            1
            for vote in votes.values()
            if isinstance(vote, dict) and vote.get("context_type") in NON_LIVE_CONTEXT
        )
        context_conflict = non_live >= 2
        if context_conflict:
            errors.append("多数审核员判定为非现场对话（广播/歌词/新闻），置信度下调")

        result = grading.grade(
            hard_signal=hard_signal,
            text_hit=text_hit,
            acoustic_hit=acoustic_hit,
            # baseline 模式：声学偏离不再走 grade() 托级（原「L3 托到 L2」已停用），
            # 由下面演示记分链路出 L3 线索并参与窗口累计；旧 emotion_cue/emotion_note
            # 只在 legacy 模式使用。
            emotion_cue=emotion_cue if legacy_mode else False,
            context_support=context_support,
            context_conflict=context_conflict,
            votes=votes,
            slang_matches=slang_matches,
            slang_hit=slang_hit,
            emotion_note=(
                str(emotion_assessment.get("note") or "")
                if legacy_mode
                else baseline_note
            ),
            slang_only=slang_only,
            aed_strong=aed_strong,
            # baseline_hit 不再传入：偏离不参与 grade() 定级（避免把 L3 托到 L2、
            # 与演示记分的「+2 分出 L3 / 累计升 L1」口径冲突）。形参保留兼容，默认 False。
        )
        # ===== 2026-11-29 记分规则：加分制（L1词10 / L2词5 / 负面情绪2，窗口累计≥10 推送）=====
        demo_cfg = bool(getattr(getattr(self.config, "grading", None), "demo_mode", False))
        demo_no_clue = False
        # 黑话 + 夜间词同句 → 至少 L2 留档（用户口径 2026-11-30）的命中标记；
        # 需在 demo 分支外初始化，证据/主席说明落库时仍在作用域内。
        slang_night_note = ""
        demo_score_total = 0
        demo_burst_hits: List[Dict[str, Any]] = []
        # 非 demo_mode 路径也要用这两个变量落库（此前只在 if demo_cfg 内赋值，
        # demo_mode=false 时 _persist 会抛 NameError，线索整条丢失）
        current_score = 0
        cur_points = {"kw1": 0, "kw2": 0, "emo": 0}
        if demo_cfg:
            demo_ts = int((state.get("event") or {}).get("ts") or now_ms())
            window_s = int(getattr(self.config.grading, "emotion_window_s", 300))
            node_id_demo = str((state.get("event") or {}).get("node_id") or "")
            # 全量片段都记转写（大屏 B 区实时显示），但不一定出线索
            # 转写落库的 emotion 字段（复用现有列承载偏离三态）：
            #   baseline 模式：label=亢奋/低落/正常，score=偏离分（保留两位小数）；
            #   无基线时写空字符串和 0。
            transcript_emotion_detail: Optional[str] = None
            if legacy_mode:
                transcript_emotion_label = str(
                    (state.get("emotion") or {}).get("label") or ""
                )
                transcript_emotion_score = _safe_float(
                    (state.get("emotion") or {}).get("score")
                )
            else:
                baseline_for_tx = state.get("baseline_assessment") or {}
                transcript_emotion_label = str(baseline_for_tx.get("label") or "")
                deviation_for_tx = baseline_for_tx.get("deviation")
                # 与 baseline_hit 同一口径：usable + warn/alarm + 方向明确才算「有偏离」。
                # 平坦方向（abs(direction) < 2.0）即使 deviation 很高也写空：
                # 不落亢奋/低落/正常任何标签，level 走白字路径（仅记录转写）。
                detail_for_tx = baseline_for_tx.get("emotion_detail")
                if isinstance(detail_for_tx, dict) and detail_for_tx.get("primary"):
                    transcript_emotion_detail = json.dumps(
                        detail_for_tx, ensure_ascii=False, separators=(",", ":")
                    )
                if not baseline_hit or deviation_for_tx is None:
                    transcript_emotion_label = ""
                    transcript_emotion_score = 0.0
                else:
                    transcript_emotion_score = round(
                        _safe_float(deviation_for_tx), 2
                    )
            try:
                self.db.add_transcript(
                    node_id=node_id_demo,
                    ts=demo_ts,
                    text=str(state.get("transcript") or ""),
                    emotion_label=transcript_emotion_label,
                    emotion_score=transcript_emotion_score,
                    emotion_detail=transcript_emotion_detail,
                )
            except Exception as exc:
                logger.warning("转写落库失败: %s", exc)
            # ===== 短语交替（2026-11-30 用户口径）=====
            # 「第一次收到『我想走了』是正常，第二次异常，第二次为 L3。」
            # 同一节点 + 同一短语在窗口内反复出现：
            #   第 1、3、5… 次 → 正常（不建线索，只保留上面刚写入的转写）；
            #   第 2、4、6… 次 → 异常，强制 L3 只留档（出线索，risk_bearing=0）。
            # 必须放在 add_transcript 之后统计（计数含本次），否则次数会差一。
            # 影视语境（电影/电视剧）优先：命中 markers 时交给下面的强制 L3 块处理，不再看短语。
            demo_marker_hits = grading.detect_force_l3(
                str(state.get("transcript") or ""),
                getattr(getattr(self.config, "grading", None), "force_l3_markers", None),
            )
            demo_phrase_hits = (
                []
                if demo_marker_hits
                else grading.detect_force_l3_phrases(
                    str(state.get("transcript") or ""),
                    getattr(
                        getattr(self.config, "grading", None), "force_l3_phrases", None
                    ),
                )
            )
            if demo_phrase_hits:
                phrase_win_s = int(
                    getattr(self.config.grading, "force_l3_alternate_window_s", 300)
                )
                phrase_seen = 1  # 计数失败时按「第一次」处理（第 1 次=正常忽略，宁可漏报不误报）
                try:
                    # 用「取文本 + 归一化比对」而不是 SQL LIKE：ASR 会输出
                    # "我想走了，真的。" 这类带标点文本，LIKE 裸短语会漏计。
                    recent_texts = self.db.list_transcript_texts_since(
                        node_id_demo, demo_ts - phrase_win_s * 1000, 400
                    )
                    # 影视语境（电影/电视剧）优先，那类转写不计入短语交替，
                    # 否则一句"电影里说我想走了"会把奇偶打乱。
                    marker_pool = getattr(
                        getattr(self.config, "grading", None), "force_l3_markers", None
                    )
                    phrase_seen = sum(
                        1
                        for item in recent_texts
                        if not grading.detect_force_l3(item, marker_pool)
                        and grading.detect_force_l3_phrases(item, [demo_phrase_hits[0]])
                    )
                    phrase_seen = max(1, phrase_seen)
                except Exception as exc:
                    logger.warning("短语交替计数失败（按第一次处理）: %s", exc)
                if phrase_seen % 2 == 1:
                    # 第 1、3、5… 次：正常。不落 clues，只保留 transcripts 里那条转写。
                    logger.info(
                        "短语正常忽略：node=%s phrase=%s seen=%d",
                        node_id_demo,
                        demo_phrase_hits[0],
                        phrase_seen,
                    )
                    return {
                        "votes": votes,
                        "vote_rows": vote_rows,
                        "emotion_assessment": emotion_assessment,
                        "evidence": [],
                        "level": grading.LEVEL_L3,
                        "confidence": grading.CONFIDENCE_LOW,
                        "risk_dir": "none",
                        "suggested_action": "",
                        "chair_summary": "仅记录转写。",
                        "clue": None,
                        "suppressed": True,
                        "suppressed_reason": "仅记录转写",
                        "errors": errors,
                    }
                # 第 2、4、6… 次：异常 → 强制 L3 只留档（risk_bearing=0）
                result.chair_summary = (
                    "按三级线索留档。"
                )
                logger.info(
                    "短语异常 L3：node=%s phrase=%s seen=%d",
                    node_id_demo,
                    demo_phrase_hits[0],
                    phrase_seen,
                )
                return self._force_l3_finalize(
                    state,
                    result,
                    votes,
                    vote_rows,
                    hard_signal,
                    emotion_assessment,
                    errors,
                    "按语境规则留档，需人工复核。",
                )
            if legacy_mode:
                # 旧情绪计分门槛（口径 B1）：只认 angry/fearful + 置信度达标 + 确实有人声。
                emo_score_demo = _safe_float((state.get("emotion") or {}).get("score"))
                emo_label_demo = (state.get("emotion") or {}).get("label")
                speech_prob = _safe_float(
                    ((state.get("event") or {}).get("meta") or {}).get("speech_prob")
                )
                transcript_text = str(state.get("transcript") or "").strip()
                speech_ok = len(transcript_text) >= 2 or speech_prob >= SPEECH_PROB_MIN
                emo_threshold = float(
                    getattr(
                        self.config.grading,
                        "demo_emotion_min_score",
                        grading.DEMO_EMO_MIN_SCORE,
                    )
                )
                emo_ok = speech_ok and grading.demo_emotion_eligible(
                    emo_label_demo, emo_score_demo, emo_threshold
                )
            else:
                # 个人基线偏离（warn/alarm）：本段 +2 分并出 L3 线索；
                # 同池累计跨 10 分后升 L1（5 次偏离，或与二级关键词合计）。
                emo_ok = baseline_hit
            current_score, score_detail = grading.demo_score(keyword_hits, emo_ok)
            try:
                prior_points = self.db.sum_demo_points(
                    node_id_demo, demo_ts - window_s * 1000
                )
            except Exception as exc:
                logger.warning("记分查询失败: %s", exc)
                prior_points = {"kw1": 0, "kw2": 0, "emo": 0}
            cur_points = {
                "kw1": score_detail["keyword_l1"],
                "kw2": score_detail["keyword_l2"],
                "emo": score_detail["emotion"],
            }
            score_level, _ = grading.demo_level_points(cur_points, prior_points)
            # 规则路：硬信号（按键/防拆/显式危险词）直通 L1，不能因为"不在关键词表里"被丢掉；
            # 强声学事件（玻璃破碎/尖叫）按现场口径**只到 L2 留档**，不直接推送（误报率还不够低）。
            rule_level = (
                grading.LEVEL_L1 if hard_signal is not None
                else grading.LEVEL_L2 if aed_strong else None
            )
            # 语义兜底：两员以上判有风险 → 至多 L2 留档（不直接推送）
            semantic_level = grading.LEVEL_L2 if len(support_risk) >= 2 else None
            demo_level = grading.demo_merge_level(rule_level, score_level, semantic_level)
            # 黑话 + 夜间词（晚上/今晚/深夜…）同句 → 至少 L2 留档（用户口径 2026-11-30）
            night_words_demo = grading.detect_night_words(str(state.get("transcript") or ""))
            if slang_hit and night_words_demo:
                if demo_level is None or demo_level > grading.LEVEL_L2:
                    demo_level = grading.LEVEL_L2
                # 让出线索（原来黑话探针不计分会走 demo_no_clue 被吞掉）
                demo_no_clue = False
                slang_night_note = "夜间出现黑话，按二级线索留档。"
            # 2026-12-03 口径：基线偏离与二级关键词同池累计，达到阈值即可升 L1；
            # 原先「基线偏离不得单独定 L1、封顶 L2」的限制已删除。
            if demo_level is None:
                demo_no_clue = True
                result.level = grading.LEVEL_L3
                result.confidence = grading.CONFIDENCE_LOW
                result.chair_summary = "未发现有效风险证据，仅记录转写。"
            else:
                result.level = demo_level
                result.confidence = (
                    grading.CONFIDENCE_HIGH if demo_level == grading.LEVEL_L1
                    else grading.CONFIDENCE_MEDIUM if demo_level == grading.LEVEL_L2
                    else grading.CONFIDENCE_LOW
                )
                # 弱证据池（二级词 + 情绪）合并累计：历史任一分项 > 0 即说明池里有历史分，
                # 混合场景（如 prior kw2=0 / emo=6）同样会进证据打包分支。
                if demo_level == grading.LEVEL_L1 and (
                    int(prior_points["kw2"]) > 0 or int(prior_points["emo"]) > 0
                ):
                    # 达标推送时，把窗口内各次命中（时间+转写）打包进证据
                    try:
                        recent = self.db.recent_clues_for_node(
                            node_id_demo, demo_ts - window_s * 1000, 200
                        )
                        for row in recent:
                            detail = self.db.get_clue(str(row.get("clue_id"))) or {}
                            text = ""
                            for e in (detail.get("evidence") or []):
                                if str(e.get("etype")) == "transcript":
                                    text = str(e.get("proposition") or "")
                                    break
                            demo_burst_hits.append(
                                {
                                    "clue_id": row.get("clue_id"),
                                    "ts": int(row.get("ts") or 0),
                                    "text": text.replace("整句转写：「", "").replace("」", ""),
                                }
                            )
                            if len(demo_burst_hits) >= 4:
                                break
                    except Exception as exc:
                        logger.warning("命中打包失败: %s", exc)
                # 用户可见文案只讲「命中/识别到什么 → 按几级线索处理」；
                # 分数、窗口、是否推送等内部口径只留在 DB 与日志里。
                result.chair_summary = self._demo_chair_summary(
                    demo_level=demo_level,
                    hard_signal=hard_signal,
                    keyword_hits=keyword_hits,
                    cur_points=cur_points,
                    score_level=score_level,
                    semantic_level=semantic_level,
                    aed_strong=aed_strong,
                    acoustic_events=acoustic_events,
                    emotion=state.get("emotion") or {},
                    baseline_assessment=baseline_assessment or None,
                    prior_points=prior_points,
                )
            if slang_night_note and demo_level != grading.LEVEL_L1:
                # 黑话+夜间词落在二级：用统一业务口吻（不含演示/记分/分数/窗口字样）。
                # 若最终仍是 L1（同时命中了硬信号/一级词），保留更准确的原有总结，
                # 避免出现「按二级线索留档」却实际推送 L1 的矛盾文案。
                result.chair_summary = slang_night_note
            # 基线偏离进入主席说明（L1/L2 由关键词主导时也保留这句辅助证据）
            if (
                not legacy_mode
                and baseline_hit
                and baseline_note
                and "声学偏离" not in (result.chair_summary or "")
            ):
                result.chair_summary = (
                    result.chair_summary.rstrip("。") + "；%s。" % baseline_note
                )
            if demo_burst_hits:
                state["demo_burst_hits"] = demo_burst_hits

        # ===== 影视语境强制 L3（2026-11-30 用户口径）=====
        # 转写只要出现「电影/电视剧」，整条一律按 L3 只留档：
        #   - 不推送（L3 不进推送路由，桌面只做统计留档）；
        #   - 不计分（demo_score/demo_kw1/demo_kw2/demo_emo 全 0），不参与情绪窗口升级；
        #   - 不参与滑动窗口累计（risk_bearing=0），也不会被时段修正/黑话时段/累计升级抬回去。
        # 命中即固定 L3 后落库返回：跳过 _apply_time_modifier 与 _apply_cumulative。
        force_l3_hits = grading.detect_force_l3(
            str(state.get("transcript") or ""),
            getattr(getattr(self.config, "grading", None), "force_l3_markers", None),
        )
        if force_l3_hits:
            # 多词命中只取前 2 个，避免摘要过长
            force_markers = "、".join(force_l3_hits[:2])
            force_reason = "按三级线索留档。"
            result.level = grading.LEVEL_L3
            result.confidence = grading.CONFIDENCE_LOW
            result.suggested_action = grading.build_suggested_action(
                grading.LEVEL_L3, result.risk_dir
            )
            if demo_cfg:
                # 记分模式：覆盖记分/硬信号/语义兜底结果；必须出 L3 线索，但本次记 0 分
                demo_level = grading.LEVEL_L3
                demo_no_clue = False
                demo_burst_hits = []
                state.pop("demo_burst_hits", None)
                current_score = 0
                cur_points = {"kw1": 0, "kw2": 0, "emo": 0}
                result.chair_summary = force_reason
            else:
                # 强制口径放最前，原始研判说明保留在括号内，避免值班员先读到「置信度高」再看到 L3
                result.chair_summary = "%s原研判说明：%s" % (
                    force_reason, result.chair_summary.rstrip("。")
                ) + "。"
            evidence = self._build_evidence(
                state, result, hard_signal, votes, emotion_assessment=emotion_assessment
            )
            force_audio = (state.get("event") or {}).get("audio") or {}
            force_clip = str(force_audio.get("clip_ref") or "")
            force_duration = int(force_audio.get("duration_ms") or 0)
            evidence.insert(
                0,
                {
                    "eid": "E-" + uuid.uuid4().hex[:12],
                    "modality": "context",
                    "etype": "prior",
                    "proposition": "按语境规则留档，需人工复核。",
                    "reliability": 0.9,
                    "raw_ref": {
                        "audio_seg": (
                            "%s:0-%d" % (force_clip, force_duration)
                            if force_clip and force_duration > 0
                            else ""
                        ),
                        "video_seg": None,
                    },
                },
            )
            clue = self._persist(
                state, result, votes, vote_rows, evidence,
                risk_bearing=False, demo_score=0, demo_kw1=0, demo_kw2=0, demo_emo=0,
            )
            logger.info(
                "影视语境强制 L3：clue=%s markers=%s",
                (clue or {}).get("clue_id"), force_l3_hits,
            )
            return {
                "votes": votes,
                "vote_rows": vote_rows,
                "emotion_assessment": emotion_assessment,
                "evidence": evidence,
                "level": result.level,
                "confidence": result.confidence,
                "risk_dir": result.risk_dir,
                "suggested_action": result.suggested_action,
                "chair_summary": result.chair_summary,
                "errors": errors,
                "clue": clue,
            }

        # ===== 短语强制 L3（非 demo_mode）=====
        # demo_mode 的「交替忽略」已在上面分支处理（同节点窗口内第 2、4… 次不出线索）；
        # 非 demo_mode 不做交替：命中即按强制 L3 只留档，不改动普通逻辑。
        if not demo_cfg:
            phrase_hits = grading.detect_force_l3_phrases(
                str(state.get("transcript") or ""),
                getattr(getattr(self.config, "grading", None), "force_l3_phrases", None),
            )
            if phrase_hits:
                phrase_words = "、".join(phrase_hits[:2])
                phrase_reason = "按三级线索留档。"
                result.chair_summary = "%s原研判说明：%s" % (
                    phrase_reason, result.chair_summary.rstrip("。")
                ) + "。"
                logger.info(
                    "短语强制 L3：node=%s phrase=%s",
                    str((state.get("event") or {}).get("node_id") or ""),
                    phrase_hits,
                )
                return self._force_l3_finalize(
                    state,
                    result,
                    votes,
                    vote_rows,
                    hard_signal,
                    emotion_assessment,
                    errors,
                    "按语境规则留档，需人工复核。",
                )

        # 时段语境：黑话 + 夜间语境（词面「今晚/半夜」或实际在夜间时段）→ 至少 L2 推送。
        event_ts = int((state.get("event") or {}).get("ts") or now_ms())
        time_ctx = grading.time_context(
            str(state.get("transcript") or ""),
            event_ts,
            getattr(self.config, "grading", None),
            schedule=self._effective_schedule(),
            room=(state.get("scene") or {}).get("room"),
        )
        slang_time_risk = bool(slang_only and time_ctx.get("abnormal") and not demo_cfg)
        if slang_time_risk and result.level > grading.LEVEL_L2:
            result.level = grading.LEVEL_L2
            if result.confidence == grading.CONFIDENCE_LOW:
                result.confidence = grading.CONFIDENCE_MEDIUM
            result.chair_summary = "%s；黑话命中且时段异常（%s），按规则升为 L2 推送。" % (
                result.chair_summary.rstrip("。"),
                "夜间词「%s」" % "、".join(time_ctx.get("words") or [])
                if time_ctx.get("words")
                else "触发时刻在夜间时段 %02d:00–%02d:00" % (
                    int(time_ctx.get("night_hours", [21, 6])[0]),
                    int(time_ctx.get("night_hours", [21, 6])[1]),
                ),
            )

        # 时段修正：只有显式配置了允许时段的短语参与；先修正静态级别，再算累计。
        time_mod = self._apply_time_modifier(
            state,
            result,
            has_hard=hard_signal is not None,
            slang_hit=slang_hit,
            aed_hit=aed_hit,
            emotion_hit=emotion_hit,
        )
        if time_mod:
            result.level = time_mod["level"]
            result.chair_summary = "%s；时段修正：%s。" % (
                result.chair_summary.rstrip("。"),
                time_mod["reason"],
            )

        # 本条是否带风险证据：只有带证据的线索才参与累计积分，
        # 日常闲聊（转写正常、无关键词/声响/偏离/硬信号）不计分也不被升级。
        risk_bearing = False if demo_cfg else bool(
            text_base
            or slang_hit
            or acoustic_hit
            or hard_signal is not None
            or (baseline_hit and not legacy_mode)
        )

        # 累计积分：单次弱信号只记账，窗口内累计到阈值才升级（只升不降）。
        # 是否有「强证据」：硬信号，或边缘命中的 L1 词条；没有则累计最多升到 L2
        has_strong = hard_signal is not None or any(
            grading.keyword_level(str(h.get("word") or "")) == 1
            for h in keyword_hits
            if isinstance(h, dict)
        )
        cumulative = self._apply_cumulative(
            state, result, context_conflict=context_conflict, risk_bearing=risk_bearing,
            has_strong=has_strong,
        )
        if cumulative:
            previous_level = result.level
            result.level = cumulative["level"]
            if result.confidence == grading.CONFIDENCE_LOW:
                # 多弱信号叠加不夸大为「高」，最多到「中」
                result.confidence = grading.CONFIDENCE_MEDIUM
            result.chair_summary = "%s；累计升级：%s（原级别 L%d）" % (
                result.chair_summary.rstrip("。"),
                cumulative["reason"],
                previous_level,
            ) + "。"
        votes["chair_summary"] = result.chair_summary
        evidence = self._build_evidence(
            state, result, hard_signal, votes, emotion_assessment=emotion_assessment
        )
        if slang_night_note:
            evidence.insert(0, {
                "eid": "E-" + uuid.uuid4().hex[:12],
                "modality": "context",
                "etype": "slang_night",
                "proposition": "转写同时出现夜间词与黑话，按异常线索留档。",
                "reliability": 0.8,
                "raw_ref": {"audio_seg": "", "video_seg": None},
            })
        if slang_time_risk:
            evidence.insert(0, self._time_context_evidence(time_ctx, result.level))
        if time_mod:
            evidence.insert(0, self._time_evidence(time_mod, result.level))
        if cumulative:
            evidence.insert(0, self._cumulative_evidence(cumulative))
        # 黑话命中但语义判断为正常语境：不留存、不出线索（带宽与噪声都被抑制）
        suppressed_reason = ""
        if (
            slang_only
            and hard_signal is None
            and not aed_hit
            and not keyword_hit
            and not semantic_risk
            and not grading.has_risk_cooccurrence(str(state.get("transcript") or ""))
            and not time_ctx.get("abnormal")
        ):
            suppressed_reason = (
                "黑话命中但语义判断为正常语境（无文本/声学/语义风险证据），按规则跳过、不留存"
            )
        if suppressed_reason:
            # 留档但不建线索：写 suppressed 表，供事后统计「说过几次」
            try:
                self.db.add_suppressed(
                    ts=int((state.get("event") or {}).get("ts") or now_ms()),
                    node_id=str((state.get("event") or {}).get("node_id") or ""),
                    room=(state.get("scene") or {}).get("room"),
                    reason=suppressed_reason,
                    terms=[str(m.get("term") or "") for m in (slang_matches or [])],
                    transcript=str(state.get("transcript") or ""),
                    kws=[
                        str(item.get("word") or "")
                        for item in ((state.get("event") or {}).get("kws") or [])
                        if isinstance(item, dict)
                    ],
                )
            except Exception as exc:  # 留档失败不影响研判结果
                logger.warning("黑话留档写入失败（不影响研判）: %s", exc)
            logger.info(
                "跳过留存 node=%s 黑话=%s",
                str((state.get("event") or {}).get("node_id") or ""),
                ",".join(str(m.get("term") or "") for m in (slang_matches or [])[:3]),
            )
            return {
                "votes": votes,
                "vote_rows": vote_rows,
                "emotion_assessment": emotion_assessment,
                "evidence": evidence,
                "level": grading.LEVEL_L3,
                "confidence": grading.CONFIDENCE_LOW,
                "risk_dir": "none",
                "suggested_action": "",
                "chair_summary": suppressed_reason,
                "clue": None,
                "suppressed": True,
                "suppressed_reason": suppressed_reason,
                "errors": errors,
            }
        if demo_no_clue:
            # demo_mode：L3 只接受负面情绪；普通片段/非负面情绪只留转写，不出线索
            logger.info(
                "无有效风险证据，仅记录转写 node=%s",
                str((state.get("event") or {}).get("node_id") or ""),
            )
            return {
                "votes": votes,
                "vote_rows": vote_rows,
                "emotion_assessment": emotion_assessment,
                "evidence": evidence,
                "level": grading.LEVEL_L3,
                "confidence": grading.CONFIDENCE_LOW,
                "risk_dir": "none",
                "suggested_action": "",
                "chair_summary": result.chair_summary,
                "clue": None,
                "suppressed": True,
                "suppressed_reason": "未发现有效风险证据，仅记录转写",
                "errors": errors,
            }
        clue = self._persist(
            state, result, votes, vote_rows, evidence,
            risk_bearing=risk_bearing, demo_score=current_score,
            demo_kw1=cur_points["kw1"], demo_kw2=cur_points["kw2"],
            # 情绪分只记在"纯情绪"线索上：关键词线索不再替情绪窗口加分（否则一条
            # 「二级词+愤怒」会把 300 s 情绪累计推高一档，口径与 docs/scoring.md 不符）
            demo_emo=cur_points["emo"] if (cur_points["kw1"] == 0 and cur_points["kw2"] == 0) else 0,
        )
        return {
            "votes": votes,
            "vote_rows": vote_rows,
            "emotion_assessment": emotion_assessment,
            "baseline_assessment": state.get("baseline_assessment"),
            "evidence": evidence,
            "level": result.level,
            "confidence": result.confidence,
            "risk_dir": result.risk_dir,
            "suggested_action": result.suggested_action,
            "chair_summary": result.chair_summary,
            "errors": errors,
            "clue": clue,
        }

    # ---------- 证据与落库 ----------

    def _build_evidence(
        self,
        state: PipelineState,
        result: grading.GradingResult,
        hard_signal: Optional[grading.HardSignal],
        votes: Optional[Dict[str, Any]] = None,
        emotion_assessment: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        event = state.get("event") or {}
        audio = event.get("audio") or {}
        clip_ref = str(audio.get("clip_ref") or "")
        duration = int(audio.get("duration_ms") or 0)
        audio_seg = "%s:0-%d" % (clip_ref, duration) if clip_ref and duration > 0 else ""
        evidence: List[Dict[str, Any]] = []

        def add(modality: str, etype: str, proposition: str, reliability: float) -> None:
            evidence.append(
                {
                    "eid": "E-" + uuid.uuid4().hex[:12],
                    "modality": modality,
                    "etype": etype,
                    "proposition": proposition,
                    "reliability": max(0.0, min(1.0, round(float(reliability), 3))),
                    "raw_ref": {"audio_seg": audio_seg, "video_seg": None},
                }
            )

        # 把整句转写原文作为证据项输出，便于值班人员核对「听到了什么」。
        transcript_text = str(state.get("transcript") or "").strip()
        if transcript_text:
            quality = grading.asr_quality(transcript_text)
            reliability = max(0.3, round(0.9 * quality, 2))
            note = "（转写质量低，仅作人工参考，不参与判级）" if quality < 0.5 else ""
            add(
                "text",
                "transcript",
                "整句转写：「%s」%s" % (transcript_text[:300], note),
                reliability,
            )

        if hard_signal is not None:
            add(
                "text",
                "keyword",
                "命中硬信号「%s」：%s，%s。" % (
                    hard_signal.rule_name,
                    "、".join(hard_signal.matched) or "规则命中",
                    "疑似存在风险，需人工复核",
                ),
                0.95,
            )
            if hard_signal.device_ticket:
                add(
                    "context",
                    "prior",
                    "设备防拆断开，疑似存在设备异常，需生成设备工单并核查。",
                    0.8,
                )

        edge_promoted = {
            str(hit.get("word") or "")
            for hit in (state.get("keyword_hits") or [])
            if hit.get("source") == "edge"
        }
        for hit in (state.get("keyword_hits") or [])[:4]:
            word = str(hit.get("word") or "")
            if hit.get("source") == "edge":
                level = grading.keyword_level(word)
                transcript_raw = str(state.get("transcript") or "")
                corroborated = bool(word) and word in transcript_raw
                add(
                    "text",
                    "keyword",
                    "边缘关键词「%s」命中%s，词条等级 L%s，按弱文本证据计入。"
                    % (
                        word,
                        "（转写已印证）" if corroborated else "（转写未印证，仅边缘单路）",
                        level if level else "?",
                    ),
                    0.6 if corroborated else 0.45,
                )
            else:
                add(
                    "text",
                    "keyword",
                    "转写文本命中显式危险表述「%s」，疑似存在风险迹象。" % word,
                    0.9,
                )
        for item in (event.get("kws") or [])[:3]:
            if isinstance(item, dict) and str(item.get("word") or "") not in edge_promoted:
                add(
                    "text",
                    "keyword",
                    "边缘关键词「%s」命中，置信度 %.2f%s。" % (
                        item.get("word", ""),
                        _safe_float(item.get("conf")),
                        ("，词条等级 L%d" % level) if (level := grading.keyword_level(
                            str(item.get("word") or ""))) else "",
                    ),
                    min(0.9, max(0.4, _safe_float(item.get("conf")))),
                )
        for match in (state.get("slang_matches") or [])[:2]:
            add(
                "text",
                "slang",
                "命中疑似黑话「%s」，含义为「%s」，语境存在歧义，需人工复核。" % (
                    match.get("term", ""), match.get("meaning", "")
                ),
                0.6 + min(0.25, _safe_float(match.get("score")) * 0.25),
            )
        for item in (state.get("acoustic_events") or [])[:3]:
            if isinstance(item, dict) and _safe_float(item.get("conf")) >= 0.5:
                add(
                    "acoustic",
                    str(item.get("event") or "acoustic"),
                    "声学事件识别为 %s，置信度 %.2f，疑似存在异常声响。" % (
                        item.get("event", ""), _safe_float(item.get("conf"))
                    ),
                    _safe_float(item.get("conf")),
                )
        emotion = state.get("emotion") or {}
        assessment = emotion_assessment or {}
        # legacy 路径：只有通过白名单与文本一致性检查的负性情绪才进入证据链
        # （baseline 模式 emotion 恒为 None，本节不产出任何旧情绪证据）。
        if emotion and assessment.get("displayable"):
            add(
                "acoustic",
                "emotion",
                "声学情绪模型判定为%s（%s，置信度 %.2f），属于高唤醒负性情绪，仅作辅助证据，需人工复核。" % (
                    emotion.get("label_zh", "未知"),
                    emotion.get("label", "unknown"),
                    _safe_float(emotion.get("score")),
                ),
                # 情绪为辅助证据：可靠性上限压到 0.6，避免压过文本/规则证据
                min(0.6, max(0.3, _safe_float(emotion.get("score")) * 0.9)),
            )
        # baseline 路径：只有「偏离显著 + 方向明确」才作为声学证据进入证据链
        # （与 L3 判定同口径；平坦方向的大偏离不算异常，避免正常话留“偏离”证据）。
        baseline = state.get("baseline_assessment") or {}
        baseline_level = str(baseline.get("level") or "")
        if not using_legacy_emotion() and _baseline_hit(baseline):
            add(
                "acoustic",
                "baseline_deviation",
                "声学特征偏离个人正常水平（%s）" % _baseline_phrase(baseline),
                BASELINE_EVIDENCE_RELIABILITY.get(baseline_level, 0.4),
            )
        # 心率/加速度证据已于 2026-12-05 删除（传感器不参与判级）
        scene = state.get("scene") or {}
        if scene.get("support"):
            add(
                "context",
                "prior",
                "场景佐证：%s，疑似提高风险权重。" % (scene.get("label") or "高风险场景"),
                0.5,
            )
        if scene.get("high_risk_room"):
            add(
                "context",
                "scene",
                "触发位置为高风险管理区域（%s），建议结合该区域近期记录复核。" % (scene.get("room") or "监室"),
                0.5,
            )
        non_live = [
            vote
            for vote in (votes or {}).values()
            if isinstance(vote, dict) and vote.get("context_type") in NON_LIVE_CONTEXT
        ]
        if len(non_live) >= 2:
            add(
                "context",
                "context",
                "多员研判提示片段可能为广播、歌词或新闻等非现场对话，需人工确认语境。",
                0.4,
            )
        # 记分模式：连续命中打包进 L1 证据（让狱警看到「哪几次」）
        legacy_burst = using_legacy_emotion()
        for index, hit in enumerate(state.get("demo_burst_hits") or [], start=1):
            text = str(hit.get("text") or "")[:80]
            add(
                "emotion" if legacy_burst else "acoustic",
                "burst",
                "%s连续命中 #%d @%s：%s" % (
                    "情绪" if legacy_burst else "声学偏离",
                    index,
                    datetime.fromtimestamp(int(hit.get("ts") or 0) / 1000).strftime("%H:%M:%S"),
                    text or "（无转写）",
                ),
                0.5,
            )
        return evidence[:12]

    def _force_l3_finalize(
        self,
        state: PipelineState,
        result: grading.GradingResult,
        votes: Dict[str, Any],
        vote_rows: List[Dict[str, Any]],
        hard_signal: Optional[grading.HardSignal],
        emotion_assessment: Dict[str, Any],
        errors: List[str],
        proposition: str,
    ) -> Dict[str, Any]:
        """短语强制 L3 的公共收尾：固定 L3/低置信、risk_bearing=0，落库后返回节点结果。

        与「影视语境强制 L3」的落库口径一致：risk_bearing=0、demo_score/demo_kw1/
        demo_kw2/demo_emo 全 0；因为直接返回，不经过 _apply_time_modifier /
        _apply_cumulative，也不会被时段修正或累计升级抬回 L1/L2。
        """
        result.level = grading.LEVEL_L3
        result.confidence = grading.CONFIDENCE_LOW
        result.suggested_action = grading.build_suggested_action(
            grading.LEVEL_L3, result.risk_dir
        )
        evidence = self._build_evidence(
            state, result, hard_signal, votes, emotion_assessment=emotion_assessment
        )
        audio = (state.get("event") or {}).get("audio") or {}
        clip_ref = str(audio.get("clip_ref") or "")
        duration = int(audio.get("duration_ms") or 0)
        evidence.insert(
            0,
            {
                "eid": "E-" + uuid.uuid4().hex[:12],
                "modality": "context",
                "etype": "prior",
                "proposition": proposition,
                "reliability": 0.9,
                "raw_ref": {
                    "audio_seg": (
                        "%s:0-%d" % (clip_ref, duration)
                        if clip_ref and duration > 0
                        else ""
                    ),
                    "video_seg": None,
                },
            },
        )
        clue = self._persist(
            state, result, votes, vote_rows, evidence,
            risk_bearing=False, demo_score=0, demo_kw1=0, demo_kw2=0, demo_emo=0,
        )
        return {
            "votes": votes,
            "vote_rows": vote_rows,
            "emotion_assessment": emotion_assessment,
            "evidence": evidence,
            "level": result.level,
            "confidence": result.confidence,
            "risk_dir": result.risk_dir,
            "suggested_action": result.suggested_action,
            "chair_summary": result.chair_summary,
            "errors": errors,
            "clue": clue,
        }

    @staticmethod
    def _demo_chair_summary(
        demo_level: int,
        hard_signal: Optional[grading.HardSignal],
        keyword_hits: List[Dict[str, Any]],
        cur_points: Dict[str, int],
        score_level: Optional[int],
        semantic_level: Optional[int],
        aed_strong: bool,
        acoustic_events: List[Dict[str, Any]],
        emotion: Dict[str, Any],
        baseline_assessment: Optional[Dict[str, Any]] = None,
        prior_points: Optional[Dict[str, int]] = None,
    ) -> str:
        """记分模式的主席说明：只说命中了什么、按几级线索处理，不写分数/窗口/推送等内部口径。"""

        def keyword_words(level: int) -> str:
            names: List[str] = []
            for hit in keyword_hits or []:
                if not isinstance(hit, dict):
                    continue
                word = str(hit.get("word") or "")
                if word and word not in names and grading.keyword_level(word) == level:
                    names.append(word)
                if len(names) >= 2:
                    break
            return "、".join(names)

        def strong_events() -> str:
            labels = {"glass_break": "玻璃破碎", "scream": "尖叫"}
            names: List[str] = []
            for item in acoustic_events or []:
                if not isinstance(item, dict):
                    continue
                event = str(item.get("event") or "")
                if event not in grading.STRONG_AED_EVENTS:
                    continue
                if _safe_float(item.get("conf")) < 0.5:
                    continue
                name = labels.get(event, event)
                if name not in names:
                    names.append(name)
            return "、".join(names)

        if demo_level == grading.LEVEL_L1:
            if hard_signal is not None:
                summary = "命中硬信号「%s」，按一级线索推送。" % hard_signal.rule_name
            elif int(cur_points.get("kw1") or 0) > 0:
                words = keyword_words(1)
                summary = (
                    "命中一级关键词「%s」，按一级线索推送。" % words
                    if words else "命中一级关键词，按一级线索推送。"
                )
            elif int(cur_points.get("kw2") or 0) > 0:
                summary = "二级关键词累计达到阈值，按一级线索推送。"
            else:
                # 弱证据池（二级关键词 + 声学偏离）跨阈值。
                # 纯偏离累计（窗口内没有二级关键词分）单独给业务口吻；
                # 与二级关键词混合累计时仍按「关键词 + 偏离」表述。
                prior_kw2 = int((prior_points or {}).get("kw2") or 0)
                if using_legacy_emotion():
                    summary = "二级关键词与情绪累计达到阈值，按一级线索推送。"
                elif prior_kw2 == 0:
                    summary = "窗口内多次声学偏离，按一级线索留档。"
                else:
                    summary = "二级关键词与声学偏离累计达到阈值，按一级线索推送。"
        elif demo_level == grading.LEVEL_L2:
            if int(cur_points.get("kw2") or 0) > 0:
                words = keyword_words(2)
                summary = (
                    "命中二级关键词「%s」，按二级线索留档。" % words
                    if words else "命中二级关键词，按二级线索留档。"
                )
            elif semantic_level is not None and (
                score_level is None or semantic_level <= score_level
            ):
                summary = "多视角复核提示存在风险，按二级线索留档。"
            elif aed_strong:
                names = strong_events()
                summary = "识别到强声学事件%s，按二级线索留档。" % (
                    "「%s」" % names if names else ""
                )
            else:
                summary = "识别到风险信号，按二级线索留档。"
        else:
            if int(cur_points.get("emo") or 0) > 0:
                if baseline_assessment:
                    summary = "识别到声学偏离（%s），按三级线索留档。" % _baseline_direction_text(
                        baseline_assessment
                    )
                else:
                    label = str(
                        emotion.get("label_zh") or emotion.get("label") or "负面情绪"
                    )
                    summary = "识别到负面情绪（%s %.2f），按三级线索留档。" % (
                        label,
                        _safe_float(emotion.get("score")),
                    )
            else:
                summary = "识别到风险信号，按三级线索留档。"
        # 语义两员以上支持但未主导级别时作为后缀补充（不写「至少 L2」这类内部口径）
        if semantic_level is not None and demo_level < semantic_level:
            summary = summary.rstrip("。") + "；多视角复核提示存在风险。"
        return summary

    def _apply_time_modifier(
        self,
        state: PipelineState,
        result: grading.GradingResult,
        has_hard: bool = False,
        slang_hit: bool = False,
        aed_hit: bool = False,
        emotion_hit: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """按「允许时段」修正静态级别；返回 None 表示不需要修正。

        规则（docs/grading-model.md §4）：
          1. 只有显式配置了 allowed_hours 的短语参与；
          2. 时段内降一档（L1→L2、L2→L3）；
          3. 时段外只对弱线索（L3）生效：有暗语/声响/高情绪才升 L2；
          4. 时段**永不**单独把级别抬到 L2 以上；
          5. 硬信号（按键/防拆/显式危险词）不因时段降级。
        """
        if has_hard:
            return None
        cfg = getattr(self.config, "grading", None)
        if cfg is None or not getattr(cfg, "allowed_hours", None):
            return None
        text = str(state.get("transcript") or "").strip()
        if not text:
            return None
        event = state.get("event") or {}
        ts = int(event.get("ts") or now_ms())
        modifier = grading.time_modifier(text, ts, cfg)
        if not modifier.get("applied"):
            return None
        level = int(result.level)
        if modifier.get("in_window"):
            new_level = min(grading.LEVEL_L3, level + 1)
        elif level >= grading.LEVEL_L3 and (slang_hit or aed_hit or emotion_hit):
            new_level = grading.LEVEL_L2
        else:
            new_level = level
        # 时段单独永不允许到 L1
        new_level = max(new_level, grading.LEVEL_L2) if new_level != level else new_level
        if new_level == level:
            return None
        logger.info("时段修正 %d->%d phrase=%s in_window=%s", level, new_level,
                    modifier.get("phrase"), modifier.get("in_window"))
        return {
            "level": new_level,
            "phrase": modifier.get("phrase"),
            "in_window": bool(modifier.get("in_window")),
            "windows": modifier.get("windows") or [],
            "tolerance_min": int(modifier.get("tolerance_min") or 0),
            "reason": str(modifier.get("reason") or ""),
        }

    @staticmethod
    def _time_evidence(modifier: Dict[str, Any], level: int) -> Dict[str, Any]:
        """把时段修正写成证据项，让民警知道为什么这次与单看这句话不同。"""
        if modifier.get("in_window"):
            detail = "命中「%s」且在当前允许时段（%s，容差 ±%d 分钟）内，级别下调为 L%d。" % (
                modifier.get("phrase"), "、".join(modifier.get("windows") or []),
                int(modifier.get("tolerance_min") or 0), level,
            )
        else:
            detail = "命中「%s」但不在允许时段（%s）内，按规则作为时段异常线索（L%d），需人工复核。" % (
                modifier.get("phrase"), "、".join(modifier.get("windows") or []), level,
            )
        return {
            "eid": "E-" + uuid.uuid4().hex[:12],
            "modality": "context",
            "etype": "time_window",
            "proposition": detail,
            "reliability": 0.5,
            "raw_ref": {"audio_seg": "", "video_seg": None},
        }

    def _apply_cumulative(
        self,
        state: PipelineState,
        result: grading.GradingResult,
        context_conflict: bool = False,
        risk_bearing: bool = True,
        has_strong: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """按滑动窗口累计分决定是否升级；返回 None 表示不升级。

        不参与的情形：配置关闭、无线索节点、上下文存疑（疑似电视/广播/歌词）。
        """
        conf = getattr(self.config, "cumulative", None)
        if conf is None or not bool(getattr(conf, "enabled", False)):
            return None
        if context_conflict or not risk_bearing:
            return None
        event = state.get("event") or {}
        node_id = str(event.get("node_id") or "")
        if not node_id:
            return None
        window_ms = int(getattr(conf, "window_s", 600)) * 1000
        ts = int(event.get("ts") or now_ms())
        try:
            records = self.db.recent_clues_for_node(
                node_id, ts - window_ms, int(getattr(conf, "max_records", 200))
            )
        except Exception as exc:  # 查询失败不影响正常定级
            logger.warning("累计积分查询失败（本次不升级）: %s", exc)
            return None
        summary = grading.cumulative_score(
            records,
            current={"level": result.level, "risk_dir": result.risk_dir, "risk_bearing": 1},
            cfg=conf,
            now_ms=ts,
        )
        new_level, reason = grading.cumulative_escalate(
            result.level, int(summary["score"]), conf, has_strong=has_strong
        )
        if new_level == result.level:
            return None
        logger.info(
            "累计升级 node=%s %d->%d 分=%d 条数=%d",
            node_id, result.level, new_level, summary["score"], summary["count"],
        )
        return {
            "level": new_level,
            "reason": reason,
            "score": int(summary["score"]),
            "count": int(summary["count"]),
            "window_s": int(summary["window_s"]),
            "contributions": summary["contributions"],
            "node_id": node_id,
        }

    @staticmethod
    def _time_context_evidence(time_ctx: Dict[str, Any], level: int) -> Dict[str, Any]:
        """黑话 + 时段异常的升级依据。"""
        words = "、".join(time_ctx.get("words") or [])
        if words:
            detail = "命中黑话且出现夜间语境词「%s」：暗语多用于熄灯后集合或约事，按规则升为 L%d 推送。" % (words, level)
        else:
            detail = "命中黑话且触发时刻在夜间时段（%02d:00–%02d:00）：暗语在此时段更可疑，升为 L%d 推送。" % (
                int((time_ctx.get("night_hours") or [21, 6])[0]),
                int((time_ctx.get("night_hours") or [21, 6])[1]),
                level,
            )
        return {
            "eid": "E-" + uuid.uuid4().hex[:12],
            "modality": "context",
            "etype": "time_context",
            "proposition": detail,
            "reliability": 0.55,
            "raw_ref": {"audio_seg": "", "video_seg": None},
        }

    @staticmethod
    def _cumulative_evidence(cumulative: Dict[str, Any]) -> Dict[str, Any]:
        """把累计升级写成证据项，让民警看到「为什么这次比单看这一句更严重」。"""
        parts: List[str] = []
        for item in (cumulative.get("contributions") or [])[-6:]:
            moment = datetime.fromtimestamp(int(item.get("ts") or 0) / 1000.0).strftime("%H:%M:%S")
            mark = "本次" if item.get("current") else "L%d" % int(item.get("level") or 3)
            parts.append("%s %s(+%d)" % (moment, mark, int(item.get("weight") or 0)))
        return {
            "eid": "E-" + uuid.uuid4().hex[:12],
            "modality": "context",
            "etype": "cumulative",
            "proposition": "该节点 %d 秒内累计 %d 分（%d 次触发）：%s。频率本身构成升级依据，仍需人工复核。"
            % (
                int(cumulative.get("window_s") or 600),
                int(cumulative.get("score") or 0),
                int(cumulative.get("count") or 0),
                "、".join(parts) if parts else "—",
            ),
            "reliability": 0.6,
            "raw_ref": {"audio_seg": "", "video_seg": None},
        }

    def _persist(
        self,
        state: PipelineState,
        result: grading.GradingResult,
        votes: Dict[str, Any],
        vote_rows: List[Dict[str, Any]],
        evidence: List[Dict[str, Any]],
        risk_bearing: bool = False,
        demo_score: int = 0,
        demo_kw1: int = 0,
        demo_kw2: int = 0,
        demo_emo: int = 0,
    ) -> Dict[str, Any]:
        event = state.get("event") or {}
        scene = state.get("scene") or {}
        event_id = str(event.get("event_id") or "")
        clue = {
            "clue_id": None,
            "ts": int(event.get("ts") or now_ms()),
            "node_id": str(event.get("node_id") or ""),
            "room": scene.get("room") or None,
            "risk_dir": result.risk_dir,
            "confidence": result.confidence,
            "level": result.level,
            "status": "new",
            "suggested_action": result.suggested_action,
            "is_conclusion": False,
            "model_tag": self.model_tag,
            "chair_summary": result.chair_summary,
            "round": 1,
            "event_ids": [event_id] if event_id else [],
            "risk_bearing": 1 if risk_bearing else 0,
            "demo_score": int(demo_score),
            "demo_kw1": int(demo_kw1),
            "demo_kw2": int(demo_kw2),
            "demo_emo": int(demo_emo),
        }
        stored = self.db.create_clue(clue, evidence, vote_rows)
        if stored is not None:
            stored["is_conclusion"] = False
            self._dispatch_push(stored)
            if self.bus_hook is not None:
                try:
                    self.bus_hook(stored)
                except Exception as exc:
                    logger.warning("慢路径线索总线发布失败（不影响落库）: %s", exc)
        return stored

    def _dispatch_push(self, clue: Dict[str, Any]) -> None:
        """线索落库后触发分级推送；异常只记日志，绝不阻断线索生成。"""
        hook = self.push_hook
        if hook is None:
            return
        try:
            hook(clue)
        except Exception as exc:
            logger.warning("分级推送分发失败（不影响线索生成）: %s", exc)

    # ---------- 判级 v3：快路径 / 慢路径（grading.mode=context） ----------
    #
    # v3 口径见 docs/grading-model.md：
    #   * 快路径：转写/情绪/声学落库 + 实时消息（transcripts 表，本身不带 level），
    #     不调用三员 LLM 投票；硬信号命中立即出 L1（"即时告警，待上下文复核"）。
    #   * 慢路径：候选句进入会话缓冲，窗口（默认 60s）结束后取前 prev/后 next 句，
    #     调一次带上下文的 LLM 语义审查，按证据分 + 封顶规则定级。
    # 旧 per_utterance 路径完全不受影响（run() 里分流）。

    def _grading_cfg(self) -> Any:
        return getattr(self.config, "grading", None)

    def grading_mode(self) -> str:
        """当前判级模式：context=v3 快慢路径；其它值（默认）走旧 per_utterance。"""
        mode = str(getattr(self._grading_cfg(), "mode", "per_utterance") or "").strip().lower()
        return "context" if mode == "context" else "per_utterance"

    def _demo_flag(self) -> bool:
        """demo 标记：优先 grading.demo，未配置时退回旧 grading.demo_mode。"""
        cfg = self._grading_cfg()
        value = getattr(cfg, "demo", None)
        if value is None:
            value = getattr(cfg, "demo_mode", False)
        return bool(value)

    def _context_window_ms(self) -> int:
        return max(1, int(getattr(self._grading_cfg(), "context_window_s", 60) or 60)) * 1000

    @staticmethod
    def _context_session_id(event: Dict[str, Any]) -> str:
        """会话标识：优先显式 session_id，否则用 node_id（同一监室/节点即同一会话）。"""
        meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
        for value in (event.get("session_id"), meta.get("session_id"), event.get("node_id")):
            text = str(value or "").strip()
            if text:
                return text
        return "unknown"

    @staticmethod
    def _merge_state_update(state: PipelineState, update: Optional[Dict[str, Any]]) -> None:
        """把节点返回值合并进 state；errors 沿用旧图里的累加语义。"""
        for key, value in (update or {}).items():
            if key == "errors":
                state["errors"] = list(state.get("errors") or []) + list(value or [])  # type: ignore[index]
            elif value is not None or key in ("emotion", "baseline_assessment"):
                state[key] = value  # type: ignore[literal-required]

    # -- 会话缓冲（内存 + 锁；进程退出不阻塞） --

    def _ctx_session_locked(self, session_id: str) -> Dict[str, Any]:
        session = self._ctx_sessions.get(session_id)
        if session is None:
            session = {
                "entries": [],
                "candidates": [],
                "emotion_hits": [],
                "reviews": [],
                "last_emit_ms": 0,
                "timer": None,
                "last_seen": time.time(),
            }
            self._ctx_sessions[session_id] = session
        session["last_seen"] = time.time()
        return session

    def _ctx_gc_locked(self) -> None:
        """超过上限时淘汰最久未活跃的会话，避免长时间运行内存无限增长。"""
        moment = time.time()
        if moment - self._ctx_last_gc < 60.0:
            return
        self._ctx_last_gc = moment
        overflow = len(self._ctx_sessions) - self._ctx_max_sessions
        if overflow <= 0:
            return
        stale = sorted(
            self._ctx_sessions.items(), key=lambda item: item[1].get("last_seen") or 0.0
        )
        for key, _ in stale[:overflow]:
            self._ctx_sessions.pop(key, None)

    def _ctx_recent_texts(self, session_id: str, limit: int = 5) -> List[str]:
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id) or {}
            entries = list(session.get("entries") or [])
        return [str(item.get("text") or "") for item in entries[-limit:] if item.get("text")]

    def _ctx_record_sentence(
        self, session_id: str, entry: Dict[str, Any], window_ms: int
    ) -> bool:
        """把本句写进会话缓冲；返回“持续情绪”是否命中（窗口内 >=2 次偏离）。"""
        ts = int(entry.get("ts") or now_ms())
        with self._ctx_lock:
            self._ctx_gc_locked()
            session = self._ctx_session_locked(session_id)
            entries = list(session.get("entries") or [])
            entries.append(dict(entry))
            keep_from = ts - max(window_ms, 600_000)
            session["entries"] = [
                item for item in entries if int(item.get("ts") or 0) >= keep_from
            ][-50:]
            if entry.get("baseline_hit"):
                hits = [int(item) for item in (session.get("emotion_hits") or [])]
                hits.append(ts)
                session["emotion_hits"] = [item for item in hits if item >= ts - window_ms][-50:]
            return grading_context.sustained_emotion_hit(
                session.get("emotion_hits"), ts, window_ms
            )

    # -- 黑话（另一 agent 的 app/slang_matcher.py；缺失时为空实现） --

    def _load_slang_corpus(self) -> List[Dict[str, Any]]:
        if self._slang_corpus_loaded:
            return self._slang_corpus
        self._slang_corpus_loaded = True
        self._slang_corpus = []
        if load_slang_corpus is None:
            return self._slang_corpus
        path = str(getattr(self._grading_cfg(), "slang_path", "") or "")
        for args in ((path,), ()):
            try:
                corpus = load_slang_corpus(*args)
                self._slang_corpus = [item for item in (corpus or []) if isinstance(item, dict)]
                break
            except TypeError:
                continue  # load_corpus 签名不同：换一种调用方式
            except Exception as exc:  # 语料损坏/缺文件只降级黑话证据，不影响判级
                logger.warning("黑话语料加载失败（黑话证据置空）: %s", exc)
                self._slang_corpus = []
                break
        logger.info("黑话语料加载完成：%d 条", len(self._slang_corpus))
        return self._slang_corpus

    def _ctx_match_slang(
        self, text: str, ts: int, room: Optional[str], recent_texts: List[str]
    ) -> List[Dict[str, Any]]:
        if match_slang is None:
            return []
        corpus = self._load_slang_corpus()
        if not corpus:
            return []
        try:
            data = match_slang(
                text,
                {"ts": int(ts), "room": room, "recent_texts": list(recent_texts or [])},
                corpus,
            )
        except Exception as exc:  # 黑话模块异常不阻断快慢路径
            logger.warning("黑话匹配失败（忽略黑话证据）: %s", exc)
            return []
        return [dict(item) for item in (data or []) if isinstance(item, dict)][:5]

    # -- 快路径：落转写/情绪/声学 + 实时消息 + 硬信号快通道 + 安排慢路径 --

    def _ctx_transcript_emotion(
        self, state: PipelineState
    ) -> tuple:
        """转写落库用的情绪三字段（与旧 demo 分支同口径，不动旧代码）。"""
        baseline = state.get("baseline_assessment") or {}
        detail_json: Optional[str] = None
        detail = baseline.get("emotion_detail")
        if isinstance(detail, dict) and detail.get("primary"):
            detail_json = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
        if using_legacy_emotion():
            emotion = state.get("emotion") or {}
            return (
                str(emotion.get("label") or ""),
                _safe_float(emotion.get("score")),
                detail_json,
            )
        if not _baseline_hit(baseline) or baseline.get("deviation") is None:
            return "", 0.0, detail_json
        return (
            str(baseline.get("label") or ""),
            round(_safe_float(baseline.get("deviation")), 2),
            detail_json,
        )

    def _run_context(
        self,
        event: Dict[str, Any],
        transcript: Optional[str],
        audio_path: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """v3 快路径入口：不调用 LLM 三员投票，返回“立即产生的线索或 None”。"""
        started = time.time()
        state = self._prepare(event, transcript, audio_path)
        # 只跑规则/声学两节点（黑话检索、关键词、个人基线偏离），不进入 vote_grade。
        for node in (self._node_slang_check, self._node_emotion_infer):
            try:
                self._merge_state_update(state, node(state))
            except Exception as exc:  # 单个辅助节点失败不能阻断实时消息
                logger.warning("快路径节点 %s 失败（继续）: %s", getattr(node, "__name__", "node"), exc)
        ts = int(event.get("ts") or now_ms())
        node_id = str(event.get("node_id") or "")
        scene = state.get("scene") or {}
        room = scene.get("room") or None
        text = str(state.get("transcript") or "").strip()
        session_id = self._context_session_id(event)
        cfg = self._grading_cfg()
        window_ms = self._context_window_ms()

        # A. 快路径落库：转写/情绪/声学标签。transcripts 表本身没有 level 列，
        #    门户 ingest 会把它同步成实时消息（source=transcript），即“实时只负责看”。
        emotion_label, emotion_score, emotion_detail = self._ctx_transcript_emotion(state)
        try:
            self.db.add_transcript(
                node_id=node_id,
                ts=ts,
                text=text,
                emotion_label=emotion_label,
                emotion_score=emotion_score,
                emotion_detail=emotion_detail,
            )
        except Exception as exc:
            logger.warning("快路径转写落库失败: %s", exc)

        signals = list(getattr(cfg, "hard_signals", []) or [])
        hard_terms = grading_context.match_hard_signals(text, signals)
        # 边缘 KWS 单路命中（ASR 未印证）也要进硬信号快通道：
        # 实测 7 条 L1 摘要写"我不行了"，但转写文本不含该词（edge KWS only）。
        trigger = str(event.get("trigger") or "").strip()
        if trigger and trigger in signals and trigger not in hard_terms:
            hard_terms.append(trigger)
        for item in (event.get("keyword_hits") or []):
            word = str((item or {}).get("word") or "").strip() if isinstance(item, dict) else ""
            if word in signals and word not in hard_terms:
                hard_terms.append(word)
        # 声学证据：优先中心/边缘的 AED 明细；只有边缘 acoustic 事件时用 trigger+score 兜底
        acoustic_events = [
            item for item in (event.get("aed") or []) if isinstance(item, dict)
        ]
        if not acoustic_events and str(event.get("type") or "") == "acoustic" and trigger:
            acoustic_events = [{"event": trigger, "conf": _safe_float(event.get("score"))}]
        acoustic_hit = any(_safe_float(item.get("conf")) >= 0.5 for item in acoustic_events)
        acoustic_strong = any(
            str(item.get("event") or "") in grading.STRONG_AED_EVENTS
            and _safe_float(item.get("conf")) >= 0.5
            for item in acoustic_events
        )
        keyword_hits = list(state.get("keyword_hits") or [])
        baseline = state.get("baseline_assessment") or {}
        baseline_hit = _baseline_hit(baseline)
        recent_texts = self._ctx_recent_texts(session_id, limit=5)
        slang_matches = self._ctx_match_slang(text, ts, room, recent_texts)

        entry = {
            "ts": ts,
            "text": text,
            "node_id": node_id,
            "room": room,
            "event_id": str(event.get("event_id") or ""),
            "audio_ref": str((event.get("audio") or {}).get("clip_ref") or audio_path or ""),
            "keyword_hits": keyword_hits[:6],
            "hard_terms": hard_terms,
            "acoustic_hit": acoustic_hit,
            "acoustic_strong": acoustic_strong,
            "acoustic_events": acoustic_events[:5],
            "slang_matches": slang_matches,
            "baseline_hit": baseline_hit,
            "baseline": (
                {
                    "label": baseline.get("label"),
                    "direction": baseline.get("direction"),
                    "deviation": baseline.get("deviation"),
                    "level": baseline.get("level"),
                }
                if baseline.get("usable")
                else None
            ),
            "scene": {"night": bool(scene.get("night")), "high_risk_room": bool(scene.get("high_risk_room"))},
            "hard_clue_id": None,
        }
        sustained = self._ctx_record_sentence(session_id, entry, window_ms)

        immediate: Optional[Dict[str, Any]] = None
        if hard_terms:
            # B. 硬信号快通道：立即 L1，标“即时告警，待上下文复核”，不等上下文。
            hard_trace = {
                "semantic": "fast_channel",
                "semantic_label": "硬信号快通道",
                "score": grading_context.WEIGHTS["hard_signal"],
                "level": grading.LEVEL_L1,
                "caps": [],
                "applied": [
                    {"factor": "hard_signal", "label": "硬信号", "weight": grading_context.WEIGHTS["hard_signal"]}
                ],
                "factors": {"hard_signal": True},
            }
            immediate = self._persist_context_clue(
                ts=ts,
                node_id=node_id,
                room=room,
                level=grading.LEVEL_L1,
                score=grading_context.WEIGHTS["hard_signal"],
                trace=hard_trace,
                semantic="fast_channel",
                risk_dir=grading_context.risk_dir_for_hard_terms(hard_terms),
                reason="命中硬信号「%s」" % "、".join(hard_terms),
                text=text,
                context_refs=[{"role": "current", "ts": ts, "text": text[:300]}],
                session_id=session_id,
                event_id=entry["event_id"],
                audio_ref=entry["audio_ref"],
                hard_terms=hard_terms,
                keyword_hits=keyword_hits,
                acoustic_events=acoustic_events,
                slang_matches=slang_matches,
                sustained_emotion=sustained,
                fast_channel=True,
            )
            if immediate is not None:
                entry["hard_clue_id"] = immediate.get("clue_id")
                with self._ctx_lock:
                    session = self._ctx_session_locked(session_id)
                    # 快通道 L1 已出线索：同会话冷却从现在起算，避免慢路径 60s 内再出一条。
                    session["last_emit_ms"] = int(time.time() * 1000)
                    for item in session.get("entries") or []:
                        if int(item.get("ts") or 0) == ts and str(item.get("text") or "") == text:
                            item["hard_clue_id"] = entry["hard_clue_id"]

        candidate = bool(hard_terms or keyword_hits or acoustic_hit or sustained or slang_matches)
        if candidate:
            with self._ctx_lock:
                session = self._ctx_session_locked(session_id)
                session["candidates"] = (
                    list(session.get("candidates") or []) + [dict(entry)]
                )[-20:]
            elapsed_ms = max(0, now_ms() - ts)
            delay_s = max(0.0, (window_ms - elapsed_ms) / 1000.0)
            self._schedule_context_finalize(session_id, delay_s)
        logger.info(
            "快路径完成 session=%s text=%r candidate=%s hard=%s cost=%.3fs",
            session_id, _clip_text(text, 20), candidate, hard_terms, time.time() - started,
        )
        return immediate

    def _schedule_context_finalize(self, session_id: str, delay_s: float) -> None:
        """安排慢路径 finalize；同一会话已有待执行定时器时不重复排队（窗口合并）。"""
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            if session.get("timer") is not None:
                return
            timer = threading.Timer(
                max(0.0, float(delay_s)), self._finalize_context, args=(session_id,)
            )
            timer.daemon = True  # 进程退出不等待慢路径，避免阻塞服务停止
            session["timer"] = timer
        timer.start()

    # -- 慢路径：上下文窗口 + 语义审查 + 打分/封顶 + 落库 --

    @staticmethod
    def _ensure_current_entry(
        entries: List[Dict[str, Any]], ts: int, text: str
    ) -> List[Dict[str, Any]]:
        """确保当前句在上下文里（转写落库失败/被清理时用目标句补位）。"""
        if not text:
            return entries
        for item in entries:
            if str(item.get("text") or "") == text:
                return entries
        current = {"ts": int(ts), "text": text}
        for index, item in enumerate(entries):
            item_ts = item.get("ts")
            if item_ts is not None and int(item_ts) > int(ts):
                return list(entries[:index]) + [current] + list(entries[index:])
        return list(entries) + [current]

    @staticmethod
    def _context_time_text(ts: int) -> str:
        try:
            moment = datetime.fromtimestamp(int(ts) / 1000.0)
        except (ValueError, OSError, OverflowError):
            return ""
        weekday = "一二三四五六日"[moment.weekday()]
        return moment.strftime("%Y-%m-%d %H:%M:%S") + " 周" + weekday

    def _context_semantic_review(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """调一次 LLM 做带上下文的语义审查；失败降级为 uncertain/unavailable。"""
        # 只复用 reviewer_a 的“语义审核员”角色设定；旧的 support/oppose/abstain
        # fewshot 输出结构与本 prompt 的 semantic 枚举冲突，v3 示例内置于 grading_context。
        prompt = grading_context.build_context_review_prompt(
            payload, persona=REVIEWER_PERSONAS.get("reviewer_a", "")
        )
        try:
            data = self.llm.chat_json(
                [{"role": "user", "content": prompt}],
                schema_hint=grading_context.CONTEXT_SCHEMA_HINT,
            )
        except LLMNotReady as exc:
            return {
                "semantic": grading_context.SEMANTIC_UNAVAILABLE,
                "risk_dir": "none",
                "level_hint": None,
                "reason": "LLM 不可用：%s" % _clip_text(exc, 60),
                "available": False,
            }
        except LLMError as exc:
            return {
                "semantic": grading_context.SEMANTIC_UNAVAILABLE,
                "risk_dir": "none",
                "level_hint": None,
                "reason": "LLM 调用失败：%s" % _clip_text(exc, 60),
                "available": False,
            }
        except Exception as exc:  # 任何异常都不阻断慢路径（最多按不可用封顶 L3）
            return {
                "semantic": grading_context.SEMANTIC_UNAVAILABLE,
                "risk_dir": "none",
                "level_hint": None,
                "reason": "LLM 异常：%s" % _clip_text(exc, 60),
                "available": False,
            }
        if not isinstance(data, dict):
            data = {}
        return {
            "semantic": grading_context.normalize_semantic(data.get("semantic")),
            "risk_dir": _normalize_risk_dir(data.get("risk_dir")),
            "level_hint": data.get("level_hint"),
            "reason": _clip_text(data.get("reason"), 120) or "未给出理由",
            "available": True,
        }

    def _resolve_context_risk_dir(
        self, review: Dict[str, Any], entry: Dict[str, Any]
    ) -> str:
        risk_dir = _normalize_risk_dir((review or {}).get("risk_dir"))
        if risk_dir != "none":
            return risk_dir
        risk_dir = grading_context.risk_dir_for_hard_terms(entry.get("hard_terms"))
        if risk_dir != "none":
            return risk_dir
        for hit in entry.get("keyword_hits") or []:
            if not isinstance(hit, dict):
                continue
            category = str(hit.get("category") or "")
            if category in ("suicide", "self_harm", "assault"):
                return category
        return "none"

    def _record_context_review(
        self,
        session_id: str,
        entry: Dict[str, Any],
        review: Optional[Dict[str, Any]] = None,
        level: Optional[int] = None,
        score: Optional[int] = None,
        suggestion: str = "",
    ) -> None:
        """记录慢路径复核结论（含对硬信号 L1 的“建议降级/关闭”）；不自动改历史线索。"""
        record = {
            "ts": int(entry.get("ts") or now_ms()),
            "hard_clue_id": entry.get("hard_clue_id"),
            "semantic": (review or {}).get("semantic"),
            "reason": (review or {}).get("reason"),
            "level": level,
            "score": score,
            "suggestion": suggestion,
            "recorded_at": now_ms(),
        }
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            reviews = list(session.get("reviews") or [])
            reviews.append(record)
            session["reviews"] = reviews[-50:]
        logger.info(
            "上下文复核记录 session=%s clue=%s semantic=%s level=%s score=%s suggestion=%s",
            session_id,
            record["hard_clue_id"],
            record["semantic"],
            level,
            score,
            suggestion,
        )

    def _finalize_context(self, session_id: str) -> None:
        """慢路径 finalize（由 threading.Timer 后台线程调用）。

        一个窗口内可能有多条候选句：按时间顺序逐条处理（每条一次上下文 LLM），
        同一会话的冷却/去重由 _finalize_candidate 内的 last_emit_ms 控制。
        """
        moment = time.time()
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id)
            if session is None:
                return
            session["timer"] = None
            session["last_seen"] = moment
            candidates = list(session.get("candidates") or [])
            session["candidates"] = []
            entries = [dict(item) for item in (session.get("entries") or [])]
            emotion_hits = list(session.get("emotion_hits") or [])
            last_emit_ms = int(session.get("last_emit_ms") or 0)
        if not candidates:
            return
        for target in candidates[-5:]:  # 单窗口最多处理 5 条候选，防异常暴涨拖垮 LLM
            try:
                last_emit_ms = self._finalize_candidate(
                    session_id, target, entries, emotion_hits, last_emit_ms
                )
            except Exception:  # 单条候选失败不影响后续候选与主服务
                logger.exception(
                    "慢路径候选处理失败 session=%s ts=%s", session_id, target.get("ts")
                )

    def _finalize_candidate(
        self,
        session_id: str,
        target: Dict[str, Any],
        entries: List[Dict[str, Any]],
        emotion_hits: List[Any],
        last_emit_ms: int,
    ) -> int:
        """处理一条候选句；返回更新后的“上次出线索时间”（冷却用）。"""
        moment = time.time()
        now_value = int(moment * 1000)
        window_ms = self._context_window_ms()
        ts = int(target.get("ts") or now_value)
        node_id = str(target.get("node_id") or "")
        text = str(target.get("text") or "")
        room = target.get("room")
        cfg = self._grading_cfg()
        prev_n = max(0, int(getattr(cfg, "context_prev", 2) or 2))
        next_n = max(0, int(getattr(cfg, "context_next", 2) or 2))

        # C. 取上下文：DB 窗口转写（新的在前）+ 内存缓冲补 ts；缺当前句时补位。
        rows: List[Any] = []
        try:
            rows = list(self.db.list_transcript_texts_since(node_id, ts - window_ms, 200) or [])
        except Exception as exc:
            logger.warning("上下文转写查询失败（用内存缓冲兜底）: %s", exc)
        if rows:
            ordered = grading_context.order_context_entries(
                grading_context.normalize_context_rows(rows)
            )
        else:
            ordered = sorted(
                [
                    {"ts": item.get("ts"), "text": str(item.get("text") or "")}
                    for item in entries
                    if item.get("text")
                ],
                key=lambda item: int(item.get("ts") or 0),
            )
        ts_by_text = {
            str(item.get("text") or ""): item.get("ts")
            for item in entries
            if item.get("ts") is not None
        }
        for item in ordered:
            if item.get("ts") is None:
                item["ts"] = ts_by_text.get(str(item.get("text") or ""))
        ordered = self._ensure_current_entry(ordered, ts, text)
        selected = grading_context.select_context_ordered(
            ordered, ts, text, prev_n, next_n
        )
        context_refs = grading_context.build_context_refs(selected)
        if not context_refs and text:
            context_refs = [{"role": "current", "ts": ts, "text": text[:300]}]

        payload = {
            "transcript": text,
            "ts": ts,
            "event_time": self._context_time_text(ts),
            "room": room or "",
            "context_prev": [
                {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
                for item in (selected.get("prev") or [])
            ],
            "context_next": [
                {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
                for item in (selected.get("next") or [])
            ],
            "hard_terms": list(target.get("hard_terms") or []),
            "keyword_hits": [
                str(item.get("word") or "")
                for item in (target.get("keyword_hits") or [])
                if isinstance(item, dict)
            ][:6],
            "acoustic_events": list(target.get("acoustic_events") or []),
            "baseline": target.get("baseline"),
            "slang": [
                str(item.get("term") or "")
                for item in (target.get("slang_matches") or [])
                if isinstance(item, dict)
            ][:5],
        }
        review = self._context_semantic_review(payload)
        semantic = review.get("semantic") or grading_context.SEMANTIC_UNCERTAIN
        sustained = grading_context.sustained_emotion_hit(emotion_hits, ts, window_ms)
        scene = target.get("scene") or {}
        factors = {
            "semantic": semantic,
            "hard_signal": bool(target.get("hard_terms")),
            "acoustic": bool(target.get("acoustic_hit")),
            "acoustic_strong": bool(target.get("acoustic_strong")),
            "sustained_emotion": sustained,
            "soft_word": bool(target.get("keyword_hits")),
            "slang": bool(target.get("slang_matches")),
            "llm_available": bool(review.get("available", True)),
            # 时间/季节只作语境，score_and_level 只把它记进 trace，不改分（§6）
            "time_context": self._context_time_text(ts),
            "night": bool(scene.get("night")),
            "room": room or "",
        }
        level, score, caps, trace = grading_context.score_and_level(factors)
        risk_dir = self._resolve_context_risk_dir(review, target)
        review_reason = str(review.get("reason") or "")

        # 硬信号快通道已出过 L1：慢路径只记录复核结论（可降级/关闭），不改历史线索。
        if target.get("hard_clue_id"):
            if level is None:
                suggestion = "上下文复核为「%s」，建议人工关闭该快通道线索" % grading_context.semantic_label(semantic)
            elif int(level) > 1:
                suggestion = "上下文复核为「%s」，建议人工将该 L1 降为 L%d" % (
                    grading_context.semantic_label(semantic), int(level)
                )
            else:
                suggestion = "上下文复核维持 L1（%s）" % grading_context.semantic_label(semantic)
            self._record_context_review(
                session_id, target, review=review, level=level, score=score, suggestion=suggestion
            )
            return last_emit_ms

        if level is None:
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=None,
                score=score,
                suggestion="未达出线索门槛（%d 分），仅保留实时消息" % int(score),
            )
            return last_emit_ms

        # 同会话去重/冷却：30~60s 内只出一条慢路径线索（简化实现：时间戳冷却，不查库）。
        cooldown_ms = max(0, int(getattr(cfg, "context_cooldown_s", 45) or 45)) * 1000
        if cooldown_ms and last_emit_ms and now_value - last_emit_ms < cooldown_ms:
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=level,
                score=score,
                suggestion="同会话 %d 秒冷却中，本轮不重复出线索" % int(cooldown_ms / 1000),
            )
            return last_emit_ms

        clue = self._persist_context_clue(
            ts=ts,
            node_id=node_id,
            room=room,
            level=level,
            score=score,
            trace=trace,
            semantic=semantic,
            risk_dir=risk_dir,
            reason=review_reason,
            text=text,
            context_refs=context_refs,
            session_id=session_id,
            event_id=str(target.get("event_id") or ""),
            audio_ref=str(target.get("audio_ref") or ""),
            hard_terms=list(target.get("hard_terms") or []),
            keyword_hits=list(target.get("keyword_hits") or []),
            acoustic_events=list(target.get("acoustic_events") or []),
            slang_matches=list(target.get("slang_matches") or []),
            sustained_emotion=sustained,
            caps=caps,
        )
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            session["last_emit_ms"] = now_value
        if clue is not None:
            logger.info(
                "慢路径出线索 clue=%s level=%s score=%s semantic=%s caps=%s",
                clue.get("clue_id"), level, score, semantic, caps,
            )
        return now_value

    # -- 线索落库（快慢路径共用；不写三员投票，写 context_refs/grade_status/session_id/demo） --

    def _persist_context_clue(
        self,
        *,
        ts: int,
        node_id: str,
        room: Optional[str],
        level: int,
        score: int,
        trace: Dict[str, Any],
        semantic: str,
        risk_dir: str,
        reason: str,
        text: str,
        context_refs: List[Dict[str, Any]],
        session_id: str,
        event_id: str = "",
        audio_ref: str = "",
        hard_terms: Optional[List[str]] = None,
        keyword_hits: Optional[List[Dict[str, Any]]] = None,
        acoustic_events: Optional[List[Dict[str, Any]]] = None,
        slang_matches: Optional[List[Dict[str, Any]]] = None,
        sustained_emotion: bool = False,
        caps: Optional[List[str]] = None,
        fast_channel: bool = False,
    ) -> Optional[Dict[str, Any]]:
        caps = list(caps or [])
        hard_terms = list(hard_terms or [])
        keyword_hits = list(keyword_hits or [])
        acoustic_events = list(acoustic_events or [])
        slang_matches = list(slang_matches or [])
        audio_seg = str(audio_ref or "")
        evidence: List[Dict[str, Any]] = []

        def add(modality: str, etype: str, proposition: str, reliability: float) -> None:
            evidence.append(
                {
                    "eid": "E-" + uuid.uuid4().hex[:12],
                    "modality": modality,
                    "etype": etype,
                    "proposition": proposition,
                    "reliability": max(0.0, min(1.0, round(float(reliability), 3))),
                    "raw_ref": {"audio_seg": audio_seg, "video_seg": None},
                }
            )

        if text:
            add("text", "transcript", "整句转写：「%s」" % text[:300], 0.9)
        if fast_channel:
            add(
                "text",
                "keyword",
                "命中硬信号「%s」：快通道即时 L1，待上下文复核（复核可降级或关闭）。"
                % ("、".join(hard_terms) or "硬信号"),
                0.95,
            )
            add(
                "context",
                "context_trace",
                "快通道证据分 %d/100（硬信号 25）；语境与语义等待慢路径复核。" % int(score),
                0.6,
            )
            chair_summary = "即时告警，待上下文复核。命中硬信号「%s」。" % (
                "、".join(hard_terms) or "硬信号"
            )
        else:
            if reason:
                add(
                    "context",
                    "semantic",
                    "上下文语义判定为「%s」：%s" % (
                        grading_context.semantic_label(semantic), reason
                    ),
                    0.8,
                )
            if context_refs:
                add(
                    "context",
                    "context",
                    "上下文共 %d 句（前 %d / 后 %d），已随线索留存，可定位复核。"
                    % (
                        len(context_refs),
                        sum(1 for item in context_refs if item.get("role") == "prev"),
                        sum(1 for item in context_refs if item.get("role") == "next"),
                    ),
                    0.6,
                )
            if hard_terms:
                add(
                    "text",
                    "keyword",
                    "命中硬信号「%s」，属于强证据（上下文复核仍可降级）。"
                    % "、".join(hard_terms),
                    0.95,
                )
            for hit in keyword_hits[:2]:
                if isinstance(hit, dict):
                    add(
                        "text",
                        "keyword",
                        "转写命中软风险词「%s」，作为弱证据旁证。" % str(hit.get("word") or ""),
                        0.55,
                    )
            for item in acoustic_events[:3]:
                if isinstance(item, dict) and _safe_float(item.get("conf")) >= 0.5:
                    add(
                        "acoustic",
                        str(item.get("event") or "acoustic"),
                        "声学事件识别为 %s，置信度 %.2f，作为客观行为证据。"
                        % (str(item.get("event") or ""), _safe_float(item.get("conf"))),
                        _safe_float(item.get("conf")),
                    )
            if sustained_emotion:
                add(
                    "acoustic",
                    "baseline_deviation",
                    "窗口内连续出现声学偏离（>=2 次），按持续情绪证据计入 10 分。",
                    0.5,
                )
            for match in slang_matches[:2]:
                if isinstance(match, dict):
                    add(
                        "text",
                        "slang",
                        "命中疑似黑话「%s」，含义「%s」，作为领域先验弱证据。"
                        % (str(match.get("term") or ""), str(match.get("note") or match.get("meaning") or "")[:60]),
                        0.6,
                    )
            applied = " + ".join(
                "%s%d" % (str(item.get("label") or ""), int(item.get("weight") or 0))
                for item in (trace.get("applied") or [])
            )
            add(
                "context",
                "context_trace",
                "证据分 %d/100（%s）；封顶：%s；等级：L%d。"
                % (int(score), applied or "无加权证据", "、".join(caps) or "无", int(level)),
                0.7,
            )
            chair_summary = grading_context.summarize(level, score, caps, trace)

        confidence = (
            grading.CONFIDENCE_HIGH if int(level) == grading.LEVEL_L1
            else grading.CONFIDENCE_MEDIUM if int(level) == grading.LEVEL_L2
            else grading.CONFIDENCE_LOW
        )
        risk_bearing = 1 if (int(level) <= grading.LEVEL_L2 or semantic == grading_context.SEMANTIC_REAL_RISK) else 0
        clue = {
            "clue_id": None,
            "ts": int(ts),
            "node_id": node_id,
            "room": room,
            "risk_dir": risk_dir,
            "confidence": confidence,
            "level": int(level),
            "status": "new",
            "suggested_action": grading.build_suggested_action(int(level), risk_dir),
            "is_conclusion": False,
            "model_tag": self.model_tag,
            "chair_summary": chair_summary,
            "round": 1,
            "event_ids": [event_id] if event_id else [],
            "risk_bearing": risk_bearing,
            "demo_score": 0,
            "demo_kw1": 0,
            "demo_kw2": 0,
            "demo_emo": 0,
            "context_refs": context_refs,
            "audio_ref": audio_ref or None,
            "grade_status": "待复核",
            "session_id": session_id,
            "demo": self._demo_flag(),
        }
        try:
            stored = self.db.create_clue(clue, evidence[:12], [])
        except Exception as exc:
            logger.warning("上下文线索落库失败: %s", exc)
            return None
        if stored is not None:
            stored["is_conclusion"] = False
            self._dispatch_push(stored)
        return stored

    # ---------- 对外入口 ----------

    def run(
        self,
        event: Dict[str, Any],
        transcript: Optional[str] = None,
        audio_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """执行一次完整研判并落库，返回 api-contract §5 线索结构。"""
        # 判级 v3 分流：context 模式走快慢路径（快路径立即返回，慢路径后台 finalize）；
        # 其它模式（默认 per_utterance）行为与本改造前完全一致。
        if self.grading_mode() == "context":
            return self._run_context(event, transcript, audio_path)
        with self._run_lock:
            started = time.time()
            initial = self._prepare(event, transcript, audio_path)
            final = self._graph.invoke(initial)
            clue = final.get("clue")
            if not clue:
                if final.get("suppressed"):
                    # 黑话命中但语义正常：按契约返回「未生成线索」，不写库、不推送
                    return {
                        "clue_id": None,
                        "ts": int((event or {}).get("ts") or now_ms()),
                        "node_id": str((event or {}).get("node_id") or ""),
                        "level": grading.LEVEL_L3,
                        "confidence": grading.CONFIDENCE_LOW,
                        "risk_dir": "none",
                        "status": "suppressed",
                        "suggested_action": "",
                        "is_conclusion": False,
                        "chair_summary": str(final.get("suppressed_reason") or ""),
                        "model_tag": self.model_tag,
                        "evidence": final.get("evidence") or [],
                        "suppressed": True,
                        "suppressed_reason": str(final.get("suppressed_reason") or ""),
                    }
                raise PipelineError("流水线未产出线索")
            clue["is_conclusion"] = False
            logger.info(
                "研判完成 clue=%s level=%s confidence=%s risk=%s cost=%.2fs",
                clue.get("clue_id"), clue.get("level"), clue.get("confidence"),
                clue.get("risk_dir"), time.time() - started,
            )
            return clue

    def preview(
        self,
        event: Dict[str, Any],
        transcript: Optional[str] = None,
        audio_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """只跑图、不落库，供自检/调试使用（返回最终状态中的判级字段）。"""
        with self._run_lock:
            initial = self._prepare(event, transcript, audio_path)
            # 不触发 vote_grade 落库：单独的轻量路径，仅用于观察规则命中
            return {
                "transcript": initial.get("transcript"),
                "hard_signal": initial.get("hard_signal"),
                "scene": initial.get("scene"),
            }


_PIPELINES: Dict[str, CenterPipeline] = {}
_PIPELINES_LOCK = threading.Lock()


def get_pipeline(config: Any, db: Database) -> CenterPipeline:
    """按配置返回进程内单例流水线。"""
    key = "%s|%s" % (config.llm.base_url, config.db.path)
    with _PIPELINES_LOCK:
        instance = _PIPELINES.get(key)
        if instance is None:
            instance = CenterPipeline(config, db)
            _PIPELINES[key] = instance
        return instance
