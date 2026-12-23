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
from typing import Annotated, Any, Callable, Dict, List, Optional, Sequence, Tuple, TypedDict

from langgraph.graph import END, START, StateGraph

from app import (
    acoustic_channel,
    config as config_mod,
    dialog_annotate,
    emotion_baseline,
    emotion_profile,
    emotion_store,
    grading,
    grading_context,
    grading_decision,
    grading_runtime,
    merge_window,
    threat_lexicon,
)
from app.adapters.emotion import EmotionNotReady, get_emotion
from app.adapters.llm import LLMClient, LLMError, LLMNotReady, get_llm
from app.adapters.vector import VectorNotReady, get_vector
from app.db import Database, now_ms
from app.ai_review import AIReviewer
from app.shadow_judge import (
    SCHEMA_HINT as SHADOW_SCHEMA_HINT,
    ShadowJudge,
    build_shadow_messages,
    validate_shadow_output,
)

# 判级 v3 黑话匹配（另一 agent 正在实现 app/slang_matcher.py）：
# 模块尚不存在时降级为空实现（只返回 []），不复制其匹配逻辑，不影响快慢路径的其他证据。
try:  # pragma: no cover - 取决于同批并行开发的模块是否已合入
    from app.slang_matcher import load_corpus as load_slang_corpus
    from app.slang_matcher import match_slang
except ImportError:  # 黑话模块未合入：黑话证据恒为空
    load_slang_corpus = None  # type: ignore[assignment]
    match_slang = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
_SHADOW_LOCK = __import__("threading").Lock()
_SHADOW_PATH = "logs/shadow.log"


# ---------- 判级运行时热重载（2026-12-17 合同 §1.2/§1.3/§1.4） ----------

#: 运行时状态异常时的兜底（行为等同未启用运行时规则包 = prod）。
_RUNTIME_FALLBACK_STATE: Dict[str, Any] = {
    "rule_pack": grading_runtime.DEFAULT_RULE_PACK,
    "merge_enabled": grading_runtime.DEFAULT_MERGE_ENABLED,
    "guards": dict(grading_runtime.DEFAULT_GUARDS),
    "reported_max_level": grading_runtime.DEFAULT_REPORTED_MAX_LEVEL,
    "context_window_s": None,
}


def _runtime_grading_state() -> Dict[str, Any]:
    """当前运行时判级状态（规则包/护栏开关/reported 封顶/合并开关）。

    读的是 grading_runtime 的内存快照（读路径无锁）；异常时回落 prod 默认，
    绝不因运行时状态文件损坏阻断判级。
    """
    try:
        state = grading_runtime.get_state()
        if isinstance(state, dict):
            return state
    except Exception as exc:  # pragma: no cover - 状态文件异常兜底
        logger.warning("读取判级运行时状态失败（回落 prod 默认）: %s", exc)
    return dict(_RUNTIME_FALLBACK_STATE)


def _runtime_guard_switches() -> Dict[str, bool]:
    """运行时护栏开关（media/quotation）；供硬信号门/判级门覆盖 guards。"""
    guards = _runtime_grading_state().get("guards")
    return dict(guards) if isinstance(guards, dict) else dict(grading_runtime.DEFAULT_GUARDS)


def _runtime_reported_max_level() -> int:
    """运行时转述封顶（合同 §1.3，默认 L2）。"""
    try:
        return int(_runtime_grading_state().get("reported_max_level"))
    except (TypeError, ValueError):
        return grading_runtime.DEFAULT_REPORTED_MAX_LEVEL


def _stamp_grading_runtime(
    explain: Optional[Dict[str, Any]],
    *,
    state: Optional[Dict[str, Any]] = None,
    reported_capped: Any = None,
    reported_cap_to: Any = None,
) -> Dict[str, Any]:
    """把运行时事实写进 explain（只渲染不推断）：active_rule_pack/guard_overrides/
    reported_max_level + 转述封顶事实。"""
    block: Dict[str, Any] = dict(explain or {})
    runtime = state if isinstance(state, dict) else _runtime_grading_state()
    block["active_rule_pack"] = str(
        runtime.get("rule_pack") or grading_runtime.DEFAULT_RULE_PACK
    )
    guards = runtime.get("guards")
    block["guard_overrides"] = dict(guards) if isinstance(guards, dict) else {}
    block["reported_max_level"] = _runtime_reported_max_level_from(runtime)
    if reported_capped:
        block["reported_capped"] = True
    if reported_cap_to is not None:
        block["reported_capped_to"] = int(reported_cap_to)
    return block


def _runtime_reported_max_level_from(runtime: Any) -> int:
    try:
        return int((runtime or {}).get("reported_max_level"))
    except (TypeError, ValueError):
        return grading_runtime.DEFAULT_REPORTED_MAX_LEVEL

#: KWS 单路命中（转写无证据）进程内 metrics；/v1/health 或测试可读取。
_KWS_ONLY_LOCK = threading.Lock()
KWS_ONLY_METRICS: Dict[str, int] = {
    "kws_only_total": 0,
    "kws_only_l2": 0,
    "kws_only_dropped": 0,
}


def get_kws_only_metrics() -> Dict[str, int]:
    with _KWS_ONLY_LOCK:
        return dict(KWS_ONLY_METRICS)


def _record_kws_only_decision(
    *,
    event_id: str,
    node_id: str,
    words: List[str],
    asr_source: str,
    semantic: Any = None,
    confidence: Any = None,
    quote_valid: Any = None,
    action: str = "",
    reason: str = "",
) -> None:
    """KWS-only 结构化决策日志 + 进程内 metrics（不静默丢弃）。"""
    if action == "l2_review":
        counter = "kws_only_l2"
    elif action == "dropped":
        counter = "kws_only_dropped"
    else:
        counter = ""
    with _KWS_ONLY_LOCK:
        if action in ("queued_slow",):
            KWS_ONLY_METRICS["kws_only_total"] += 1
        if counter:
            KWS_ONLY_METRICS[counter] += 1
        metrics = dict(KWS_ONLY_METRICS)
    record = {
        "event": "kws_only_decision",
        "event_id": str(event_id or ""),
        "node_id": str(node_id or ""),
        "words": [str(word) for word in (words or [])],
        "asr_source": str(asr_source or ""),
        "semantic": semantic,
        "confidence": confidence,
        "quote_valid": quote_valid,
        "action": action,
        "reason": str(reason or ""),
        "metrics": metrics,
    }
    logger.info("kws_only_decision %s", json.dumps(record, ensure_ascii=False))
    # 现场可统计的落盘结构化日志（独立小文件，避免淹没主日志）。
    try:
        log_dir = os.path.join(os.getcwd(), "logs")
        os.makedirs(log_dir, exist_ok=True)
        with open(
            os.path.join(log_dir, "kws_only_decisions.jsonl"), "a", encoding="utf-8"
        ) as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass

#: 声学事件英文枚举 -> 大屏中文标签（与前端/边缘一致）
_ACOUSTIC_LABELS = {
    "scream": "尖叫",
    "impact": "撞击",
    "glass_break": "玻璃破碎",
    "metal_scrape": "金属摩擦",
}

MODEL_RULE_TAG = "rules-v1"
# 判定「这段音频里确实有人声」的边缘 Speech 概率门槛（edge/aed.py 的 PANNs Speech 类）。
# 旧情绪计分必须过这道门，否则纯噪声会被判成高置信负性情绪，凑出假 L3 / 假 L1。
SPEECH_PROB_MIN = 0.30

# ===== 链路时延打点（speed-latency，2026-12-08）=====
# 开关只有环境变量（中心侧不改 app/config.py）：WSCF_LATENCY_TRACE=1/true/yes/on。
# 只输出阶段、计数与耗时；不打印音频内容、不打印转写文本（最多给字符数），
# 也不改变任何判级/快慢路径逻辑。格式固定为 "LATENCY stage=... k=v"，便于 grep/awk。
LATENCY_TRACE_ENV = "WSCF_LATENCY_TRACE"
_LATENCY_TRACE_TRUE = ("1", "true", "yes", "on")


def _latency_trace() -> bool:
    """中心链路时延打点开关（每次读取环境变量，便于测试/临时排查时切换）。"""
    raw = str(os.environ.get(LATENCY_TRACE_ENV) or "").strip().lower()
    return raw in _LATENCY_TRACE_TRUE


def _latency_log(stage: str, **fields: Any) -> None:
    """输出一条 INFO 时延打点；字段为标量，浮点统一保留 1 位小数。"""
    if not _latency_trace():
        return
    parts = ["LATENCY", "stage=%s" % stage]
    for key in sorted(fields):
        value = fields[key]
        if value is None:
            continue
        if isinstance(value, float):
            value = "%.1f" % value
        parts.append("%s=%s" % (key, value))
    logger.info(" ".join(parts))


def _event_audio_ms(event: Optional[Dict[str, Any]]) -> int:
    """事件里声明的音频时长（毫秒）；缺失/非法时返回 0，仅用于打点。"""
    audio = (event or {}).get("audio")
    if not isinstance(audio, dict):
        return 0
    try:
        return max(0, int(audio.get("duration_ms") or 0))
    except (TypeError, ValueError):
        return 0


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


class GradingUnavailable(PipelineError):
    """grading 服务关闭（接口合同 §8）：入口返回 503，消息仍由 ingest/portal 存储（只存不判）。

    main.py 等 HTTP 层可捕获本异常并映射为契约 §2 失败体；未映射时按 500 兜底，
    因此这里同时携带 code/status_code 与 to_response()，便于后续接线。
    """

    code = "E_GRADING_OFFLINE"
    status_code = 503
    default_message = "grading 服务未运行：只存不判（接口合同 §8）"

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.default_message)
        self.code = type(self).code
        self.status_code = type(self).status_code

    def to_response(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "data": None,
            "error": {"code": self.code, "message": str(self)},
        }


class PipelineState(TypedDict, total=False):
    """三节点共享状态；并行节点写入互不重叠的键。"""

    event: Dict[str, Any]
    transcript: str
    audio_path: Optional[str]
    # 转写来源：provided_text / center_asr / edge_text / trigger_fallback / none。
    # 边缘直写消息时，只有边缘已给出文本（provided_text/edge_text）中心才停写，
    # 中心 ASR 兜底场景仍由中心写库，避免大屏无消息。
    asr_source: str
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


def _safe_confidence(value: Any) -> Optional[float]:
    """模型 confidence -> 0~1；缺失/非法返回 None（不能写成 0）。"""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1.0 and number <= 100.0:
        number = number / 100.0
    return max(0.0, min(1.0, round(number, 4)))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ===== 黑话语料热加载（2026-12-07）=====
# 后台改 config/slang_terms.json 后不必重启 wscf-api：_load_slang_corpus 每次被调用时
# 只 stat 一次文件 mtime，变化才重新加载；文件缺失（None）同样参与比较，因此先缺后建
# 也会自动生效。相对路径解析顺序与 app/slang_matcher._resolve_path 一致：
# 先按进程 cwd，再按仓库根目录。
SLANG_CORPUS_DEFAULT_PATH = "config/slang_terms.json"


def _corpus_mtime(path: str) -> Optional[float]:
    """语料文件 mtime（秒，float）；文件不存在/不可读返回 None。"""
    raw = str(path or "").strip()
    candidates: List[str] = []
    if raw:
        candidates.append(raw)
        if not os.path.isabs(raw):
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            candidates.append(os.path.join(repo_root, raw))
    else:
        candidates.append(SLANG_CORPUS_DEFAULT_PATH)
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(repo_root, SLANG_CORPUS_DEFAULT_PATH))
    for candidate in candidates:
        try:
            return float(os.stat(candidate).st_mtime)
        except OSError:
            continue
    return None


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
    if not text or text == "none":
        return "none"
    if text in grading.RISK_DIRS:
        return text
    # P2：未知 risk_dir 降级 danger（旧/脏数据不丢风险）。
    return "danger"


def _normalize_context_type(value: Any) -> str:
    text = str(value or "unknown").strip().lower()
    aliases = {"broadcast": "broadcast", "广播": "broadcast", "lyric": "lyric",
               "歌词": "lyric", "song": "lyric", "news": "news", "新闻": "news",
               "live": "live", "现场": "live"}
    return aliases.get(text, "unknown") if text in VALID_CONTEXT_TYPES or text in aliases else "unknown"


def _reason_consistency(
    *,
    level: Optional[int],
    risk_dir: str,
    review: Dict[str, Any],
    target_text: str,
) -> Dict[str, Any]:
    """后端标准理由 + 模型理由冲突隐藏 + 四要素一致性门。"""
    standard = grading.reason_standard_for(risk_dir)
    model_reason = str((review or {}).get("reason") or "")
    hidden = grading.reason_conflicts_with_risk_dir(model_reason, risk_dir)
    check = grading_context.check_four_elements(
        level=level,
        risk_dir=risk_dir,
        reason_standard=standard,
        quote_valid=bool((review or {}).get("quote_valid")),
        evidence_quote=(review or {}).get("quote"),
        target_text=target_text,
    )
    return {
        "reason_standard": standard,
        "reason_model": model_reason,
        "reason_model_hidden": hidden,
        "level": check["level"],
        "consistency": check["consistency"],
        "violations": check["violations"],
    }


def _per_utterance_evidence_quote(text: Any, hard_signal: Any) -> str:
    """per_utterance 旧出口的原文证据引用（只写 explain.evidence_quote，不改判级）。

    优先级：硬信号命中词（逐字出现在转写里）→ 词库扫描命中词 → 转写前 30 字。
    口径统一 A（2026-12-18）：旧计分链路不改造，但所有线索出口都要有 evidence_quote。
    """
    source = str(text or "")
    if not source:
        return ""
    data = hard_signal if isinstance(hard_signal, dict) else {}
    for key in ("matched", "terms"):
        for item in data.get(key) or []:
            term = str(item or "").strip()
            if term and term in source:
                return term[:30]
    try:
        for hit in threat_lexicon.scan(source)[:5]:
            term = str(getattr(hit, "term", "") or "")
            if term and term in source:
                return term[:30]
    except Exception:
        return source[:30]
    return source[:30]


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
        # P1 语义模型影子：只读旁路（enabled 才启动队列/线程），不参与任何判级决策
        self.shadow_judge = ShadowJudge(config)
        # R3：快通道 L1 的异步 AI 复核（只写 explain.ai_review，不改判级）
        self.ai_reviewer = AIReviewer(config, self.db)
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
        # 黑话语料懒加载 + mtime 热加载（语料文件变更后自动 reload，无需重启 wscf-api）
        self._slang_corpus: List[Dict[str, Any]] = []
        self._slang_corpus_loaded = False
        self._slang_corpus_mtime: Optional[float] = None
        # 服务可用性快照（接口合同 §8）：split/expected 关闭的服务 → 对应模块降级。
        # config.py 尚未提供 resolve_service_flags（并行开发中）时退化为 None=全可用。
        self.services = self._resolve_services()
        # 判级运行时热重载（2026-12-17 合同 §1.2）：登记启动配置（合并开关等），
        # 运行时状态文件 / 热切换接口优先级更高；登记失败不阻断判级。
        self._register_grading_runtime()

    # ---------- 服务可用性 / 降级矩阵（接口合同 §8） ----------

    def _resolve_services(self) -> Any:
        """读取服务可用性快照；失败/未就绪时返回 None（按全部可用处理，不阻断判级）。"""
        resolver = getattr(config_mod, "resolve_service_flags", None)
        if resolver is None:
            return None
        try:
            return resolver(self.config)
        except Exception as exc:  # 配置缺失/并行开发未就绪都不能阻断判级
            logger.warning("服务可用性解析失败（按全部可用处理）: %s", exc)
            return None

    def _refresh_services(self) -> None:
        """每次判级前检查服务可用性（split 模式下 expected 文件变化即重读）。"""
        flags = getattr(self, "services", None)
        if flags is None:
            self.services = self._resolve_services()
            return
        try:
            flags.refresh()
        except Exception as exc:  # 刷新失败沿用上次快照
            logger.debug("服务可用性刷新失败（沿用上次快照）: %s", exc)

    def _module_enabled(self, name: str) -> bool:
        """判级模块是否可用（llm/asr/emotion/vector/acoustic/grading/ingest）。"""
        flags = getattr(self, "services", None)
        if flags is None:
            return True
        try:
            return bool(flags.module(name))
        except Exception:
            return True

    def _rules_only(self) -> bool:
        """LLM 服务关闭 → 规则-only 三级判级（合同 §9）。"""
        flags = getattr(self, "services", None)
        if flags is None:
            return False
        try:
            return bool(flags.rules_only())
        except Exception:
            return False

    def _apply_service_markers(self, explain: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """把能力/降级标记写进 explain（卡片唯一数据源，合同 §8/§9）。

        所有线索出口都经过 _persist_context_clue，因此这里统一注入：
        - capabilities：各模块可用性（llm/asr/emotion/vector/acoustic/...）；
        - degraded_reason：卡片标记中文文案（空列表=全部可用）；
        - standard_version=rules-only + rules_only=true：LLM 关闭时规则-only 判级。
        """
        flags = getattr(self, "services", None)
        if flags is None or not isinstance(explain, dict):
            return explain
        try:
            block = flags.card_block()
        except Exception as exc:
            logger.debug("服务能力块生成失败（跳过标记）: %s", exc)
            return explain
        explain["capabilities"] = dict(block.get("capabilities") or {})
        explain["degraded_reason"] = list(block.get("degraded_reason") or [])
        explain["degraded"] = bool(block.get("degraded"))
        explain["rules_only"] = bool(block.get("rules_only"))
        if block.get("rules_only"):
            explain["standard_version"] = grading_context.RULES_ONLY_VERSION
        return explain

    @staticmethod
    def _risk_dirs_for(
        primary: Any, text: Any, extras: Optional[Sequence[Any]] = None
    ) -> List[str]:
        """多风险方向（合同 §1.1）：主方向在前、去重、最多 3 个。

        规则侧纯函数在 grading_context.risk_dirs_for（并行开发中），缺失时退化为
        「主方向 + 显式次方向」，保证接口字段始终存在且不阻断判级。"""
        builder = getattr(grading_context, "risk_dirs_for", None)
        if callable(builder):
            try:
                return list(builder(primary, text=text, extras=extras or ()) or [])
            except Exception:
                logger.debug("多风险方向计算失败（退化为单方向）", exc_info=True)
        direction = str(primary or "none").strip().lower()
        if direction not in grading.RISK_DIRS:
            direction = "danger"
        dirs: List[str] = [direction]
        for item in extras or ():
            value = str(item or "").strip().lower()
            if value in grading.RISK_DIRS and value not in dirs:
                dirs.append(value)
        return dirs[:3]

    @staticmethod
    def _risk_labels_for(dirs: Sequence[Any]) -> List[str]:
        """risk_dir -> 中文标签（主方向在第一位，未知方向按 danger 兜底）。"""
        builder = getattr(grading_context, "risk_labels_for", None)
        if callable(builder):
            try:
                return list(builder(dirs) or [])
            except Exception:
                logger.debug("风险标签计算失败（用内置标签）", exc_info=True)
        labels = getattr(threat_lexicon, "RISK_DIR_LABELS", {})
        return [str(labels.get(str(item or "none"), "危险")) for item in dirs]

    def _mark_ai_unavailable(
        self, explain: Optional[Dict[str, Any]], error: str = ""
    ) -> Optional[Dict[str, Any]]:
        """AI（LLM）不可用标记（合同 §1.4）：隐藏模型理由 + 批注 failed，不伪造批注。

        - explain.reason_model_hidden=true：卡片不再展示模型理由；
        - explain.ai_unavailable=true：卡片/抽屉标「AI 不可用」；
        - explain.dialog_annotation.status=failed（已 ready 的旧批注保留，不覆盖）。
        """
        if not isinstance(explain, dict):
            return explain
        explain["ai_unavailable"] = True
        explain["reason_model_hidden"] = True
        annotation = explain.get("dialog_annotation")
        status = str(annotation.get("status") or "") if isinstance(annotation, dict) else ""
        if status == dialog_annotate.STATUS_READY:
            return explain
        window = annotation.get("window") if isinstance(annotation, dict) else {}
        try:
            failed = dialog_annotate.failed_annotation(
                window if isinstance(window, dict) else {},
                error=error or "AI 不可用",
                ai_unavailable=True,
            )
        except TypeError:  # 并行开发兼容：旧版 failed_annotation 无 ai_unavailable 参数
            failed = dialog_annotate.failed_annotation(
                window if isinstance(window, dict) else {},
                error=error or "AI 不可用",
            )
            failed["ai_unavailable"] = True
        explain["dialog_annotation"] = failed
        return explain

    def service_status(self) -> Dict[str, Any]:
        """当前服务可用性/降级快照（供 /api/services、/api/screen/state 等接线读取）。"""
        flags = getattr(self, "services", None)
        if flags is None:
            return {
                "mode": "legacy",
                "services": {},
                "capabilities": {},
                "degraded_reason": [],
                "degraded_text": "",
                "rules_only": False,
            }
        try:
            data = dict(flags.to_dict())
        except Exception:
            data = {}
        try:
            data["degraded_text"] = flags.degraded_text()
        except Exception:
            data["degraded_text"] = ""
        return data

    def _store_only(
        self,
        event: Optional[Dict[str, Any]],
        transcript: Optional[str] = None,
    ) -> Dict[str, Any]:
        """grading 关闭（只存不判）：只落转写/消息，不建线索、不推送。

        与接口合同 §8 一致：入口返回 503（GradingUnavailable），消息仍由
        ingest/portal 存储；这里保证中心侧转写不丢。
        """
        payload = event or {}
        text = str(transcript or "").strip()
        if not text:
            text = str(payload.get("text") or payload.get("trigger") or "").strip()
        stored = False
        if text:
            try:
                self.db.add_transcript(
                    node_id=str(payload.get("node_id") or ""),
                    ts=int(payload.get("ts") or now_ms()),
                    text=text,
                )
                stored = True
            except Exception as exc:
                logger.warning("只存不判：转写落库失败（忽略）: %s", exc)
        return {
            "clue_id": None,
            "status": "stored_only",
            "level": None,
            "stored": stored,
            "degraded_reason": ["只存不判"],
        }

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
        node_id = str(event.get("node_id") or "")
        audio_ms = _event_audio_ms(event)
        text = transcript.strip() if isinstance(transcript, str) else ""
        asr_source = "provided_text" if text else "none"
        asr_enabled = self._module_enabled("asr")
        if not text and audio_path and not asr_enabled:
            # ASR 服务关闭（合同 §8）：不调本地模型，走 KWS/AED 事件路径，最高 L2。
            errors.append("ASR 服务未启用（降级：无转写证据）")
        if not text and audio_path and asr_enabled:
            asr_source = "center_asr"
            asr_started = time.monotonic()
            _latency_log(
                "center_asr_start",
                node=node_id,
                event_id=str(event.get("event_id") or ""),
                audio_ms=audio_ms,
            )
            try:
                if self.asr is None:
                    from app.adapters.asr import get_asr

                    self.asr = get_asr(self.config)
                result = self.asr.transcribe(audio_path=audio_path)
                text = str(result.get("text") or "").strip()
                _latency_log(
                    "center_asr_end",
                    node=node_id,
                    audio_ms=audio_ms,
                    asr_ms=(time.monotonic() - asr_started) * 1000.0,
                    chars=len(text),
                    ok=bool(text),
                )
            except Exception as exc:
                errors.append("ASR 转写失败: %s" % exc)
                logger.warning("ASR 转写失败: %s", exc)
                _latency_log(
                    "center_asr_error",
                    node=node_id,
                    elapsed_ms=(time.monotonic() - asr_started) * 1000.0,
                    error=type(exc).__name__,
                )
        if not text:
            text = str(event.get("text") or "").strip()
            if text:
                asr_source = "edge_text"
        if not text:
            text = str(event.get("trigger") or "").strip()
            if text:
                asr_source = "trigger_fallback"
        if not text and audio_path and not asr_enabled:
            asr_source = "asr_unavailable"
        _latency_log(
            "center_transcript_ready",
            node=node_id,
            source=asr_source,
            chars=len(text),
            audio_ms=audio_ms,
        )
        hard_signal = grading.detect_hard_signal(
            event, text, enabled_rules=grading.enabled_hard_rules(self.config)
        ) or grading.detect_direct_threat(text)
        scene = grading.scene_support(event, self.config)
        return PipelineState(
            event=event,
            transcript=text,
            audio_path=audio_path,
            asr_source=asr_source,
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
        if text and self._module_enabled("vector"):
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
        # KWS 服务关闭（合同 §8）：对应声学/KWS 证据关闭，不采纳边缘命中。
        if self._module_enabled("kws"):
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
        if not self._module_enabled("emotion"):
            # 情绪服务关闭（合同 §8）：情绪块隐藏，不伪造情绪证据。
            return {"emotion": None, "baseline_assessment": None, "errors": errors}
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
        if not self._module_enabled("llm"):
            # LLM 服务关闭（合同 §8）：直接规则判级，不再发起注定超时的投票调用。
            return [
                self._fallback_vote(name, "LLM 服务未启用（规则-only 降级）")
                for name in reviewers
            ]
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
            legacy_insert_started = time.monotonic()
            legacy_inserted_ms = 0
            # 边缘直写消息（grading.edge_writes_messages=true）：边缘已给出文本时中心
            # 不再重复写 transcripts；中心 ASR 兜底（边缘 ASR 关闭）仍由中心写。
            # 本句仍照常参与下面的短语交替/计分/线索判定（“含本次”口径见下方补数）。
            skip_legacy_transcript_write = (
                self._skip_center_transcript_write()
                and self._edge_owns_transcript(state)
            )
            try:
                if not skip_legacy_transcript_write:
                    self.db.add_transcript(
                        node_id=node_id_demo,
                        ts=demo_ts,
                        text=str(state.get("transcript") or ""),
                        emotion_label=transcript_emotion_label,
                        emotion_score=transcript_emotion_score,
                        emotion_detail=transcript_emotion_detail,
                    )
                    legacy_inserted_ms = now_ms()
            except Exception as exc:
                logger.warning("转写落库失败: %s", exc)
            _latency_log(
                "legacy_transcript_insert",
                node=node_id_demo,
                skipped=skip_legacy_transcript_write,
                insert_ms=(time.monotonic() - legacy_insert_started) * 1000.0,
                event_lag_ms=(legacy_inserted_ms - demo_ts) if legacy_inserted_ms else None,
                chars=len(str(state.get("transcript") or "")),
            )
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
                    if skip_legacy_transcript_write:
                        # 中心停写时上面的 DB 计数不含本句；按「含本次」口径补 1。
                        # 若边缘已把本句写进同一中心库（最新一条 ts+text 命中）则不补，
                        # 保证短语交替的奇偶与旧行为一致（不改变线索级别）。
                        current_text = str(state.get("transcript") or "").strip()
                        already_written = False
                        try:
                            latest = self.db.list_recent_transcripts(
                                limit=1, node_id=node_id_demo
                            )
                            if latest:
                                row0 = latest[0]
                                already_written = (
                                    int(row0.get("ts") or 0) == demo_ts
                                    and str(row0.get("text") or "").strip()
                                    == current_text
                                )
                        except Exception:
                            already_written = False
                        if current_text and not already_written:
                            phrase_seen += 1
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
        # 降级矩阵（合同 §8）：per_utterance 路径也带卡片标记；全部可用时不写 explain
        # （保持旧行为，历史来源版本仍按旧线索处理）。
        flags = getattr(self, "services", None)
        if flags is not None:
            try:
                reasons = list(flags.degraded_reasons())
            except Exception:
                reasons = []
            if reasons:
                marker_explain: Dict[str, Any] = {
                    "capabilities": dict(flags.capabilities()),
                    "degraded_reason": reasons,
                    "degraded": True,
                    "rules_only": bool(flags.rules_only()),
                }
                if flags.rules_only():
                    marker_explain["standard_version"] = grading_context.RULES_ONLY_VERSION
                clue["explain"] = marker_explain
        # 判级口径统一 A（2026-12-18）：per_utterance 旧出口同样写 explain.policy_version/
        # evidence_quote（不改旧计分/判级字段，仅统一读取口径）。
        explain_block = clue.get("explain")
        explain_block = dict(explain_block) if isinstance(explain_block, dict) else {}
        explain_block.setdefault("schema", grading_context.EXPLAIN_SCHEMA)
        explain_block["policy_version"] = grading_decision.POLICY_VERSION
        explain_block["evidence_quote"] = _per_utterance_evidence_quote(
            state.get("transcript") or (event or {}).get("text"),
            result.hard_signal,
        )
        clue["explain"] = explain_block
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

    def _skip_center_transcript_write(self) -> bool:
        """边缘直写消息开关（grading.edge_writes_messages，默认 False=保持旧行为）。

        grading.edge_writes_messages=true：边缘已给出文本时由边缘直写
        core.transcripts + public.message，中心只做判级；中心 ASR 兜底场景
        （边缘 ASR 关闭/本次没有文本）仍由中心写库，避免大屏无消息。
        本开关只影响“是否落库”，不影响硬信号/候选/上下文/线索逻辑。
        """
        return bool(getattr(self._grading_cfg(), "edge_writes_messages", False))

    @staticmethod
    def _message_written_flag(event: Dict[str, Any]) -> Optional[bool]:
        """边缘在事件 meta 里上报的直写结果：True=已写/重复，False=没写成。

        edge/reporter 侧（可选）：meta.message_written。缺失时按“边缘已写”处理
        （兼容旧边缘，维持开关打开时的停写行为）。
        """
        meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
        if "message_written" not in meta:
            return None
        value = meta.get("message_written")
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _edge_owns_transcript(self, state: PipelineState) -> bool:
        """本句是否已由边缘写库（因此中心不能再写，避免重复消息）。

        规则（grading.edge_writes_messages=true 时）:
          * event.text 有文本 / 调用方给了转写（provided_text、edge_text）→ 边缘已写，
            中心停写；
          * text 为空（edge asr.enabled=false、本次没拿到文本）→ 中心 ASR 兜底写；
          * 边缘明确上报 meta.message_written=false（直写失败）→ 中心兜底写，避免大屏
            一条消息都没有。
        """
        event = state.get("event") or {}
        # 边缘明确说“没写成”：即使有 text 也由中心兜底写（消息优先不丢）。
        if self._message_written_flag(event) is False:
            return False
        if str(event.get("text") or "").strip():
            return True
        return str(state.get("asr_source") or "") in ("provided_text", "edge_text")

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
        """生效上下文窗：规则包显式 context_window_s > 启动配置 > 60s。"""
        raw: Any = None
        try:
            raw = _runtime_grading_state().get("context_window_s")
        except Exception:
            raw = None
        if raw is None:
            raw = getattr(self._grading_cfg(), "context_window_s", 60)
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            seconds = 60
        return max(1, seconds) * 1000

    def _effective_window_ms(self) -> int:
        """慢路径调度/上下文窗口：merge on 时按合并窗（60s）；off 时按上下文窗（演示包 8s）。"""
        if self._merge_enabled():
            return self._merge_window_ms()
        return self._context_window_ms()

    # ---- 判级收口（2026-12-16 合同 §1.2/§1.4）：合并开关 / 选源优先级 ----

    def _merge_cfg(self) -> Any:
        """grading.merge 配置块（旧配置无此键时返回 None，等价于合并关闭）。"""
        return getattr(self._grading_cfg(), "merge", None)

    def _register_grading_runtime(self) -> None:
        """把启动配置登记给 grading_runtime（运行时状态文件 > 启动配置 > 默认值）。"""
        try:
            grading_runtime.set_startup_config(
                merge_enabled=self._configured_merge_enabled(),
                # 启动层路径对齐当前环境（环境变量 > 仓库 var/），避免上一个流水线/测试
                # 登记的隔离状态路径残留；运行时状态文件仍高于启动配置。
                state_path=grading_runtime.default_state_path(),
            )
        except Exception as exc:  # pragma: no cover - 登记失败不影响判级
            logger.warning("登记判级运行时启动配置失败（按默认继续）: %s", exc)

    def _configured_merge_enabled(self) -> bool:
        """启动配置里的合并开关（grading.merge.enabled，默认 false）。"""
        cfg = self._merge_cfg()
        if cfg is None:
            return False
        if isinstance(cfg, dict):
            value = cfg.get("enabled", False)
        else:
            value = getattr(cfg, "enabled", False)
        return bool(value)

    def _merge_enabled(self) -> bool:
        """60 秒合并开关（合同 §1.2/§1.4）：运行时开关优先，关闭后不出合并卡、不写 merged_from。

        每次窗口结束都重新读运行时快照（热切换即时生效，只影响后续窗口）。
        """
        return bool(_runtime_grading_state().get("merge_enabled"))

    def _merge_window_ms(self) -> int:
        """合并窗口（毫秒）：grading.merge.window_sec，缺省/非法回落上下文窗口。"""
        cfg = self._merge_cfg()
        raw = cfg.get("window_sec") if isinstance(cfg, dict) else getattr(cfg, "window_sec", None)
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            seconds = 0
        return seconds * 1000 if seconds > 0 else self._context_window_ms()

    def _source_priority(self) -> Dict[str, str]:
        """规则/主判选源配置（合同 §1.4）：{risk_dir: "rule"|"model"}，缺省空=默认 model。"""
        raw = getattr(self._grading_cfg(), "source_priority", None)
        return dict(raw) if isinstance(raw, dict) else {}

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
                "last_emit_text": "",
                "annotated_windows": [],
                "merged_windows": [],
                "scene": None,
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

    def _ctx_recent_texts(
        self,
        session_id: str,
        limit: int = 5,
        current_ts: Optional[int] = None,
        window_ms: Optional[int] = None,
    ) -> List[str]:
        """会话内存里最近若干句；只取 |ts - current_ts| <= window_ms（B-002 严格窗口）。"""
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id) or {}
            entries = [dict(item) for item in (session.get("entries") or [])]
        rows = grading_context.filter_window_entries(entries, current_ts, window_ms)
        return [str(item.get("text") or "") for item in rows[-limit:] if item.get("text")]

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

    # -- 黑话（app/slang_matcher.py；缺失时为空实现） --

    def _slang_path(self) -> str:
        """判级配置里的语料路径（空串交给 slang_matcher 默认值）。"""
        return str(getattr(self._grading_cfg(), "slang_path", "") or "")

    def _load_slang_corpus(self) -> List[Dict[str, Any]]:
        """加载黑话语料；文件 mtime 变化时自动重新加载（热加载，无需重启 wscf-api）。

        只在首次或 mtime 变化时读文件；读取失败也记录当次 mtime，避免坏文件导致每次
        判级都重读磁盘 —— 修好文件（mtime 再次变化）后会自动恢复。
        """
        if load_slang_corpus is None:
            return self._slang_corpus
        path = self._slang_path()
        mtime = _corpus_mtime(path)
        if self._slang_corpus_loaded and mtime == self._slang_corpus_mtime:
            return self._slang_corpus
        self._slang_corpus_loaded = True
        self._slang_corpus_mtime = mtime
        self._slang_corpus = []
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
        logger.info(
            "黑话语料加载完成：%d 条（path=%s, mtime=%s）",
            len(self._slang_corpus),
            path or SLANG_CORPUS_DEFAULT_PATH,
            mtime,
        )
        return self._slang_corpus

    def _ctx_match_slang(
        self, text: str, ts: int, room: Optional[str], recent_texts: List[str]
    ) -> List[Dict[str, Any]]:
        if match_slang is None:
            return []
        if not self._module_enabled("vector"):
            return []  # 黑话服务关闭（合同 §8）：黑话注释消失，不伪造命中。
        corpus = self._load_slang_corpus()  # 内部按 mtime 热加载：语料变更无需重启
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
        self._refresh_services()  # 每次判级前检查服务可用性（合同 §8）
        started = time.time()
        trace_started = time.monotonic()  # 时延字段只用单调钟，避免墙钟跳变出现负耗时
        arrived_ms = now_ms()
        node_id = str(event.get("node_id") or "")
        # 中心 pipeline 起点（此时事件已由 app/main.py 写入 events 表）：
        # lag_ms = pipeline 起点 - 事件 ts，含"边缘/网络上报 + 中心事件入库"与跨机时钟偏差，
        # 只用于看趋势；跨机精确耗时看 events.created_at -> transcripts.created_at。
        _latency_log(
            "center_pipeline_start",
            node=node_id,
            event_id=str(event.get("event_id") or ""),
            audio_ms=_event_audio_ms(event),
            lag_ms=arrived_ms - int(event.get("ts") or arrived_ms),
        )
        state = self._prepare(event, transcript, audio_path)
        # P1-15：边缘声学通道 tag（旧边缘/关闭/脏数据为 None，按纯内容判断，不报错）
        channel_hint = acoustic_channel.from_event(event)
        _latency_log(
            "center_prepare_done",
            node=node_id,
            prepare_ms=(time.monotonic() - trace_started) * 1000.0,
            chars=len(str(state.get("transcript") or "")),
        )
        # 只跑规则/声学两节点（黑话检索、关键词、个人基线偏离），不进入 vote_grade。
        # 情绪服务关闭：跳过情绪节点（情绪块隐藏，不伪造偏离证据）。
        fast_nodes = [self._node_slang_check]
        if self._module_enabled("emotion"):
            fast_nodes.append(self._node_emotion_infer)
        for node in fast_nodes:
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
        # 慢路径窗口：merge on 按合并窗（60s）；merge off 按上下文窗（演示包 8s）。
        window_ms = self._effective_window_ms()

        # A. 快路径落库：转写/情绪/声学标签。transcripts 表本身没有 level 列，
        #    门户 ingest 会把它同步成实时消息（source=transcript），即“实时只负责看”。
        emotion_label, emotion_score, emotion_detail = self._ctx_transcript_emotion(state)
        insert_started = time.monotonic()
        inserted_ms = 0
        # 边缘直写消息（grading.edge_writes_messages=true）：边缘已给出文本时中心不再
        # 重复写 transcripts；中心 ASR 兜底（边缘 ASR 关闭）仍由中心写，避免大屏无消息。
        # 无论写不写库，下面的硬信号/候选/上下文都完全按本条 event 走，线索逻辑不变。
        skip_transcript_write = (
            self._skip_center_transcript_write()
            and self._edge_owns_transcript(state)
        )
        try:
            if not skip_transcript_write:
                self.db.add_transcript(
                    node_id=node_id,
                    ts=ts,
                    text=text,
                    emotion_label=emotion_label,
                    emotion_score=emotion_score,
                    emotion_detail=emotion_detail,
                )
                inserted_ms = now_ms()
            if self.bus_hook is not None:
                try:
                    self.bus_hook({"kind": "transcript", "ts": ts, "node_id": node_id})
                except Exception as exc:
                    logger.debug("转写变更通知失败: %s", exc)
        except Exception as exc:
            logger.warning("快路径转写落库失败: %s", exc)
        # 入库：insert_ms 是 DB 写耗时；event_lag_ms 是“事件 ts -> 转写落库”的端到端时延
        #（含边缘/网络/中心 ASR，跨机时钟未同步时会整体偏移，只用于看趋势）。
        # skipped=True 时 insert_ms 恒为 0、event_lag_ms 为 None（边缘已写，中心不写）。
        _latency_log(
            "center_transcript_insert",
            node=node_id,
            event_id=str(event.get("event_id") or ""),
            skipped=skip_transcript_write,
            insert_ms=(time.monotonic() - insert_started) * 1000.0,
            event_lag_ms=(inserted_ms - ts) if inserted_ms else None,
            fast_path_ms=(time.monotonic() - trace_started) * 1000.0,
            chars=len(text),
        )

        signals = list(getattr(cfg, "hard_signals", []) or [])
        asr_source = str(state.get("asr_source") or "")
        asr_enabled = self._module_enabled("asr")
        kws_enabled = self._module_enabled("kws")
        aed_enabled = self._module_enabled("aed")
        transcript_is_evidence = asr_source not in (
            "trigger_fallback",
            "asr_unavailable",
            "none",
        )
        hard_terms = (
            grading_context.match_hard_signals(
                text, signals, guard_overrides=_runtime_guard_switches()
            )
            if transcript_is_evidence
            else []
        )
        # 边缘 KWS 单路命中：strict 下不得把 trigger/keyword_hits 当转写硬信号；
        # legacy 保留旧行为（直接进快通道）。
        trigger = str(event.get("trigger") or "").strip()
        kws_words: List[str] = []
        if trigger:
            kws_words.append(trigger)
        for item in (event.get("keyword_hits") or []):
            word = (
                str((item or {}).get("word") or "").strip()
                if isinstance(item, dict)
                else str(item or "").strip()
            )
            if word:
                kws_words.append(word)
        for item in (event.get("kws") or []):
            word = (
                str((item or {}).get("word") or item.get("term") or "").strip()
                if isinstance(item, dict)
                else str(item or "").strip()
            )
            if word:
                kws_words.append(word)
        kws_words = [
            word for word in dict.fromkeys(kws_words) if word in signals
        ]
        if not kws_enabled:
            # KWS 服务关闭（合同 §8）：对应证据关闭（trigger/keyword_hits/kws 一律不采纳）。
            kws_words = []
        kws_cfg = getattr(cfg, "kws_only", None)
        kws_mode = str(getattr(kws_cfg, "mode", "strict") or "strict").strip().lower()
        kws_only_terms: List[str] = []
        if kws_mode == "legacy":
            if kws_enabled and trigger and trigger in signals and trigger not in hard_terms:
                hard_terms.append(trigger)
            for word in kws_words:
                if word not in hard_terms:
                    hard_terms.append(word)
        else:
            if not hard_terms:
                kws_only_terms = [
                    word
                    for word in kws_words
                    if not transcript_is_evidence or word not in text
                ]
        # P0-1：「想死」条件化直通——想死已移出 HARD_SIGNALS（单句走慢通道留档），
        # 只有「第一人称 + 手段/时间/告别」时才补回快通道，保留毫秒级 L1 防漏判。
        conditional_flags = threat_lexicon.conditional_self_harm_flags(text)
        conditional_fast = False
        if (
            transcript_is_evidence
            and conditional_flags
            and conditional_flags.get("first_person")
            and conditional_flags.get("strong")
        ):
            conditional_hit = next(
                (
                    hit
                    for hit in threat_lexicon.scan(text)
                    if hit.term in threat_lexicon.CONDITIONAL_HARD_SIGNALS
                ),
                None,
            )
            if conditional_hit is not None and not grading_context.guarded_with_overrides(
                text, conditional_hit, _runtime_guard_switches()
            ):
                if conditional_hit.term not in hard_terms:
                    hard_terms.append(conditional_hit.term)
                conditional_fast = True
        # 声学证据：优先中心/边缘的 AED 明细；只有边缘 acoustic 事件时用 trigger+score 兜底
        acoustic_events = [
            item for item in (event.get("aed") or []) if isinstance(item, dict)
        ]
        if not aed_enabled:
            # AED 服务关闭（合同 §8）：声学证据关闭（acoustic_hit/acoustic_strong 归零）。
            acoustic_events = []
        if (
            not acoustic_events
            and aed_enabled
            and str(event.get("type") or "") == "acoustic"
            and trigger
        ):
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
        recent_texts = self._ctx_recent_texts(
            session_id, limit=5, current_ts=ts, window_ms=window_ms
        )
        slang_matches = self._ctx_match_slang(text, ts, room, recent_texts)
        # 原始威胁命中（不经过快通道门）：hedge/引用/影视语境下也要进慢通道复核，
        # 否则「信不信我弄死你」「他说我要杀了他」会既不出 L1 也不出 L2。
        threat_terms = [hit.term for hit in threat_lexicon.scan(text)][:8]

        entry = {
            "ts": ts,
            "text": text,
            "node_id": node_id,
            "room": room,
            "event_id": str(event.get("event_id") or ""),
            "audio_ref": str((event.get("audio") or {}).get("clip_ref") or audio_path or ""),
            "keyword_hits": keyword_hits[:6],
            "hard_terms": hard_terms,
            "threat_terms": threat_terms,
            "acoustic_hit": acoustic_hit,
            "acoustic_strong": acoustic_strong,
            "acoustic_events": acoustic_events[:5],
            "slang_matches": slang_matches,
            "kws_only_terms": kws_only_terms,
            "kws_only": bool(kws_only_terms),
            "asr_source": asr_source,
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
            "acoustic_channel": channel_hint,
            "hard_clue_id": None,
        }
        if kws_only_terms:
            _record_kws_only_decision(
                event_id=str(event.get("event_id") or ""),
                node_id=node_id,
                words=kws_only_terms,
                asr_source=asr_source,
                action="queued_slow",
                reason="KWS 单路命中（转写无证据），转 AI 慢判",
            )
        sustained = self._ctx_record_sentence(session_id, entry, window_ms)

        immediate: Optional[Dict[str, Any]] = None
        # 快通道不等窗口：没有前后句，window_coverage 如实标 degraded_to_single。
        fast_window_coverage = grading_context.window_coverage(window_ms)
        # R2：直接威胁/伤人不再走快通道，改 AI 主判（超时/不可用才规则兜底）。
        direct_sig: Dict[str, Any] = {}
        direct_hit = (
            grading.detect_direct_threat(text)
            if transcript_is_evidence
            else None
        )
        if direct_hit is not None:
            direct_sig = direct_hit.to_dict()
            for term in direct_hit.matched:
                if term not in hard_terms:
                    hard_terms.append(term)
        # R1：只有 8 条生死硬信号（+条件化想死）允许毫秒级直通；其他词交 AI。
        fast_terms = [
            term for term in hard_terms if threat_lexicon.is_l1_fast_signal(term)
        ]
        if conditional_fast and "想死" in hard_terms and "想死" not in fast_terms:
            fast_terms.append("想死")
        if fast_terms and asr_enabled:
            # B. 8 条硬信号/条件化自伤快通道：立即 L1；R3 再异步 AI 复核。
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
                "window_coverage": dict(fast_window_coverage),
            }
            fast_risk_dir = grading_context.risk_dir_for_hard_terms(fast_terms)
            gate_info = self._threat_gate_for_text(text)
            # 判级口径统一 A（2026-12-18）：快通道四要素（level/risk/理由/引用）由
            # grading_decision.decide() 最终裁决；本入口只提供客观硬信号证据。
            fast_decision = grading_decision.decide(
                grading_decision.GradingInput(
                    text=text,
                    context=[],
                    hard_signal={"matched": list(fast_terms), "risk_dir": fast_risk_dir},
                    model_review=None,
                    scene="in_scope",
                    guards=gate_info.get("guards") or {},
                    services={
                        "llm": self._module_enabled("llm"),
                        "asr": asr_enabled,
                        "kws": kws_enabled,
                        "aed": aed_enabled,
                    },
                    evidence={
                        "quote": fast_terms[0] if fast_terms else "",
                        "quote_valid": bool(fast_terms),
                        "in_transcript": transcript_is_evidence,
                        "hard_signal": True,
                        # 快通道是客观触发（含 legacy KWS 单路，词可能不在转写里）。
                        "objective_trigger": True,
                    },
                    raw={
                        "precomputed": {
                            "level": grading.LEVEL_L1,
                            "caps": [],
                            "risk_dir": fast_risk_dir,
                            "confidence_strength": grading_context.CONFIDENCE_HIGH,
                            "rules_only": not self._module_enabled("llm"),
                        }
                    },
                )
            )
            fast_level = fast_decision.level or grading.LEVEL_L1
            fast_risk_dir = fast_decision.risk_dirs[0]
            fast_reason_standard = fast_decision.reason_standard
            fast_evidence_quote = fast_decision.evidence_quote
            if conditional_fast:
                fast_reason = "「想死」+手段/时间/告别：条件化直通 L1"
            else:
                fast_reason = "命中 8 条生死硬信号「%s」" % "、".join(fast_terms)
            fast_rule_id = "conditional_self_harm" if conditional_fast else "explicit_danger"
            fast_matched = fast_terms[0]
            explain = grading_context.build_explain_v1(
                trace_id=entry["event_id"],
                ts=ts,
                session_id=session_id,
                raw_text=text,
                grade=fast_level,
                score=grading_context.WEIGHTS["hard_signal"],
                profile=str(getattr(cfg, "profile", "hand") or "hand"),
                trace=hard_trace,
                context=grading_context.explain_context(
                    prev=[],
                    next_items=[],
                    window_ms=window_ms,
                    coverage=fast_window_coverage,
                ),
                semantic=None,
                committee=None,
                factors=grading_context.explain_factors(
                    hard_signal={
                        "rule_id": fast_rule_id,
                        "matched": list(fast_terms),
                        "risk_dir": fast_risk_dir,
                    },
                    acoustic=acoustic_events,
                    emotion={"sustained": bool(sustained), "count": 0, "labels": []},
                    soft_word=[
                        str(hit.get("word") or "")
                        for hit in keyword_hits
                        if isinstance(hit, dict) and str(hit.get("word") or "").strip()
                    ],
                    plan=grading_context.plan_evidence(text),
                    jargon=[
                        str(match.get("term") or "")
                        for match in slang_matches
                        if isinstance(match, dict)
                    ],
                ),
                guards=gate_info["guards"],
                quote_valid=True,
                corrections=grading_context.explain_corrections(
                    fast_path=True,
                    ai_called=False,
                    hard_signal_direct=True,
                ),
                measures=self._explain_measures_block(fast_level),
                fast_path=grading_context.explain_fast_path(
                    matched_phrase=fast_matched,
                    rule_id=fast_rule_id,
                    gate_result="not_applicable",
                    direct_threat_conditions=None,
                    ai_called=False,
                    evidence_source="conditional" if conditional_fast else "transcript",
                ),
                confidence=0.95,
                confidence_strength=grading_context.CONFIDENCE_HIGH,
                standard_version=grading_context.STANDARD_VERSION,
                evidence_quote=fast_evidence_quote,
                policy_version=grading_decision.POLICY_VERSION,
                level_capped_reason=(fast_decision.raw.get("level_capped_reason") or ""),
                reason_standard=fast_reason_standard,
                reason_model="",
                reason_model_hidden=False,
                consistency=str(
                    (fast_decision.raw.get("consistency") or {}).get("consistency") or "ok"
                ),
                consistency_violations=[
                    str(item)
                    for item in (
                        (fast_decision.raw.get("consistency") or {}).get("violations") or []
                    )
                ],
                review_status="pending",
            )
            channel_block = acoustic_channel.explain_block(channel_hint)
            if channel_block:
                explain["acoustic_channel"] = channel_block
            if self.ai_reviewer.enabled and self._module_enabled("llm"):
                explain["ai_review"] = self._ai_review_pending()
            else:
                explain["ai_review"] = self._ai_review_rule_fallback("AI 复核未启用")
            # 判级运行时事实（合同 §1.2）：快通道线索同样带 active_rule_pack/guard_overrides。
            explain = _stamp_grading_runtime(explain)
            immediate = self._persist_context_clue(
                ts=ts,
                node_id=node_id,
                room=room,
                level=fast_level,
                score=grading_context.WEIGHTS["hard_signal"],
                trace=hard_trace,
                semantic="fast_channel",
                risk_dir=fast_risk_dir,
                reason=fast_reason,
                text=text,
                context_refs=[{"role": "current", "ts": ts, "text": text[:300]}],
                session_id=session_id,
                event_id=entry["event_id"],
                audio_ref=entry["audio_ref"],
                hard_terms=fast_terms,
                keyword_hits=keyword_hits,
                acoustic_events=acoustic_events,
                slang_matches=slang_matches,
                sustained_emotion=sustained,
                window_coverage=fast_window_coverage,
                explain=explain,
                reason_standard=fast_reason_standard,
                evidence_quote=fast_evidence_quote,
                risk_dirs=fast_decision.risk_dirs,
                policy_version=grading_decision.POLICY_VERSION,
                fast_channel=True,
            )
            if immediate is not None:
                entry["hard_clue_id"] = immediate.get("clue_id")
                with self._ctx_lock:
                    session = self._ctx_session_locked(session_id)
                    # 快通道 L1 已出线索：同会话冷却从现在起算，避免慢路径 60s 内再出一条。
                    session["last_emit_ms"] = int(time.time() * 1000)
                    session["last_emit_text"] = text
                    for item in session.get("entries") or []:
                        if int(item.get("ts") or 0) == ts and str(item.get("text") or "") == text:
                            item["hard_clue_id"] = entry["hard_clue_id"]
                if self.ai_reviewer.enabled and self._module_enabled("llm"):
                    review_payload = self._review_payload(
                        session_id=session_id, ts=ts, text=text, entry=entry
                    )
                    self.ai_reviewer.submit(immediate.get("clue_id"), review_payload)
        elif direct_sig:
            # R2：直接威胁/伤人 → 7B 主判（同步 ≤2s）；超时/不可用才规则兜底 L1。
            direct_immediate = self._emit_direct_threat_ai(
                event=event,
                session_id=session_id,
                text=text,
                ts=ts,
                node_id=node_id,
                room=room,
                cfg=cfg,
                direct_sig=direct_sig,
                entry=entry,
                keyword_hits=keyword_hits,
                acoustic_events=acoustic_events,
                slang_matches=slang_matches,
                sustained=sustained,
            )
            if direct_immediate is not None:
                immediate = direct_immediate
                entry["hard_clue_id"] = direct_immediate.get("clue_id")
                with self._ctx_lock:
                    session = self._ctx_session_locked(session_id)
                    session["last_emit_ms"] = int(time.time() * 1000)
                    session["last_emit_text"] = text
                    for item in session.get("entries") or []:
                        if int(item.get("ts") or 0) == ts and str(item.get("text") or "") == text:
                            item["hard_clue_id"] = entry["hard_clue_id"]

        candidate = bool(
            hard_terms
            or threat_terms
            or keyword_hits
            or acoustic_hit
            or sustained
            or grading_context.has_risk_words(text)
            or grading_context.semantic_risk_candidate(text)
            or grading_context.risk_dir_for_text(text) != "none"
            or kws_only_terms
        )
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
        _latency_log(
            "fast_path_done",
            node=node_id,
            session=session_id,
            total_ms=(time.monotonic() - trace_started) * 1000.0,
            candidate=int(bool(candidate)),
            hard=len(hard_terms),
            immediate=int(immediate is not None),
            chars=len(text),
        )
        # P1 影子：消息处理末尾异步投递（有界队列/只写日志；失败静默，不影响判级）
        self._submit_shadow_judge(
            event=event,
            session_id=session_id,
            text=text,
            entry=entry,
            immediate=immediate,
            candidate=bool(candidate),
        )
        return immediate


    def _ai_review_pending(self) -> Dict[str, Any]:
        return {
            "status": "pending",
            "role": "review",
            "semantic": None,
            "risk_dir": None,
            "confidence": None,
            "reason": "",
            "evidence_quote": "",
            "latency_ms": None,
            "model": str(getattr(self.ai_reviewer, "model_name", "") or ""),
            "error": None,
        }

    def _ai_review_rule_fallback(self, error: str) -> Dict[str, Any]:
        return {
            "status": "failed",
            "role": "rule",
            "semantic": None,
            "risk_dir": None,
            "confidence": None,
            "reason": "",
            "evidence_quote": "",
            "latency_ms": None,
            "model": str(getattr(self.ai_reviewer, "model_name", "") or ""),
            "error": error,
        }

    def _ensure_l1_ai_marker(self, explain: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """保证所有 L1 clue 的 explain 至少有一个 ai_review 标记（不伪造 AI 结果）。"""
        if not isinstance(explain, dict):
            return explain
        if isinstance(explain.get("ai_review"), dict):
            return explain
        semantic_block = explain.get("semantic")
        if isinstance(semantic_block, dict) and semantic_block.get("label"):
            explain["ai_review"] = {
                "status": "ready",
                "role": "main",
                "semantic": semantic_block.get("label"),
                "risk_dir": None,
                "confidence": semantic_block.get("confidence"),
                "reason": str(semantic_block.get("reason") or ""),
                "evidence_quote": (
                    str((semantic_block.get("evidence_quotes") or [""])[0])
                    if semantic_block.get("evidence_quotes")
                    else ""
                ),
                "latency_ms": semantic_block.get("latency_ms"),
                "model": str(semantic_block.get("model") or ""),
                "error": None,
            }
        else:
            explain["ai_review"] = self._ai_review_rule_fallback(
                "规则兜底：该 L1 未调用 AI 复核"
            )
        return explain

    def _review_payload(
        self,
        *,
        session_id: str,
        ts: int,
        text: str,
        entry: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """构造 AI 复核/主判输入（目标句 + 60s 窗口前/后 2 句 + 特征）。"""
        rows: List[Dict[str, Any]] = []
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id) or {}
            rows = [
                dict(item)
                for item in (session.get("entries") or [])
                if item.get("text")
            ]
        window_ms = self._context_window_ms()
        rows = [
            item
            for item in rows
            if abs(int(item.get("ts") or 0) - int(ts)) <= window_ms
        ]
        rows.sort(key=lambda item: int(item.get("ts") or 0))
        prev_lines = [
            {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
            for item in rows
            if int(item.get("ts") or 0) < int(ts)
        ][-2:]
        next_lines = [
            {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
            for item in rows
            if int(item.get("ts") or 0) > int(ts)
        ][:2]
        source = entry or {}
        return {
            "transcript": text,
            "text": text,
            "ts": ts,
            "node_id": str(source.get("node_id") or ""),
            "room": source.get("room"),
            "context_prev": prev_lines,
            "context_next": next_lines,
            "hard_terms": list(source.get("hard_terms") or []),
            "keyword_hits": [
                str(hit.get("word") or "")
                for hit in (source.get("keyword_hits") or [])
                if isinstance(hit, dict) and str(hit.get("word") or "").strip()
            ],
            "acoustic_events": list(source.get("acoustic_events") or []),
            "baseline": source.get("baseline"),
            "acoustic_channel": source.get("acoustic_channel"),
        }



    # ---- P1 场景门控：窗口粘滞 / 场景外消息标记 ----
    def _scene_read_sticky(
        self, session_id: str, ts: int, window_ms: int
    ) -> Optional[Dict[str, Any]]:
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id) or {}
            scene = session.get("scene")
        if not isinstance(scene, dict):
            return None
        if str(scene.get("state") or "unknown") not in ("in_scope", "exception", "excluded"):
            return None
        try:
            scene_ts = int(scene.get("ts") or 0)
        except (TypeError, ValueError):
            return None
        if window_ms and abs(int(ts) - scene_ts) > int(window_ms):
            return None
        return dict(scene)

    def _scene_write_sticky(self, session_id: str, ts: int, scene: Dict[str, Any]) -> None:
        if not isinstance(scene, dict) or scene.get("state") not in (
            "in_scope",
            "exception",
            "excluded",
        ):
            return
        sticky = dict(scene)
        sticky["ts"] = int(ts)
        with self._ctx_lock:
            self._ctx_session_locked(session_id)["scene"] = sticky

    def _mark_scene_excluded(self, node_id: str, ts: int, text: str) -> None:
        try:
            self.db.mark_message_scene_excluded(node_id, ts, text)
        except Exception:  # 灰显失败不影响判级
            logger.debug("场景外消息标记失败（忽略）", exc_info=True)

    @staticmethod
    def _scene_apply_hint(
        scene: Dict[str, Any],
        text: str,
        node_id: str = "",
        room: Optional[str] = None,
    ) -> Dict[str, Any]:
        """模型缺场景/仅给 other 时，用元数据/内容线索辅助（不伪造 in_scope）。"""
        if not isinstance(scene, dict):
            scene = grading_context.build_scene()
        hint = grading_context.scene_hint_from_text(text)
        if hint.get("state") == "unknown":
            hint = grading_context.scene_hint_from_node(node_id, room)
        if hint.get("state") != "unknown":
            # 强内容线索（影视/新闻/家属/律师/工作人员）优先于模型的 in_scope 误判；
            # 但模型已明确 excluded 时不回退（避免把真影视内容判回监室）。
            if hint.get("state") in ("excluded", "exception") and scene.get("state") != "excluded":
                return hint
            if scene.get("state") == "unknown" or scene.get("kind") in ("unknown", "other"):
                return hint
        return scene

    @staticmethod
    def _scene_exception_clear(review: Dict[str, Any], semantic: str) -> bool:
        # 家属/律师/工作人员默认不判：必须有明确风险 + 可核验原文引用。
        return (
            semantic == grading_context.SEMANTIC_REAL_RISK
            and bool((review or {}).get("quote_valid"))
        )

    def _direct_threat_ai_review(
        self,
        payload: Dict[str, Any],
        *,
        timeout_s: float = 2.0,
        max_tokens: int = 512,
    ) -> Dict[str, Any]:
        """R2：直接威胁的 7B 主判（短 prompt，避免长上下文裁剪；输出含 confidence）。"""
        started = time.monotonic()
        model = str(getattr(self.llm, "model", "") or "")
        try:
            raw = self.llm.chat_json(
                build_shadow_messages(payload),
                schema_hint=SHADOW_SCHEMA_HINT,
                attempts=1,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                retries=0,
            )
        except Exception as exc:
            return {
                "available": False,
                "reason": "AI 超时/不可用：%s" % str(exc)[:160],
                "latency_ms": int(round((time.monotonic() - started) * 1000.0)),
                "primary_model": model,
                "semantic": None,
                "risk_dir": "none",
                "confidence": None,
                "quote": "",
                "quote_valid": False,
                "valid": False,
                "scene": grading_context.build_scene(),
            }
        latency_ms = int(round((time.monotonic() - started) * 1000.0))
        source_texts = [str(payload.get("transcript") or "")]
        for key in ("context_prev", "context_next"):
            for item in payload.get(key) or []:
                if isinstance(item, dict):
                    source_texts.append(str(item.get("text") or ""))
        result, valid, validation_error = validate_shadow_output(raw, source_texts)
        scene = grading_context.scene_from_review(raw if isinstance(raw, dict) else {})
        raw_confidence = (
            _safe_confidence((raw or {}).get("confidence"))
            if isinstance(raw, dict)
            else None
        )
        quote = str(result.get("evidence_quote") or "")
        return {
            "available": True,
            "valid": valid,
            "validation_error": validation_error,
            "semantic": result.get("shadow_semantic"),
            "risk_dir": result.get("shadow_risk_dir"),
            "confidence": raw_confidence,
            "plan": bool(result.get("plan")),
            "reason": str(result.get("shadow_reason") or ""),
            "quote": quote if valid else "",
            "quote_valid": bool(valid and quote),
            "primary_model": model,
            "primary_latency_ms": latency_ms,
            "scene": scene,
            "semantic_primary": result.get("shadow_semantic"),
            "semantic_secondary": None,
            "disagreement": False,
            "primary_reason": str(result.get("shadow_reason") or ""),
            "secondary_reason": "",
        }

    def _emit_direct_threat_ai(

        self,
        *,
        event: Dict[str, Any],
        session_id: str,
        text: str,
        ts: int,
        node_id: str,
        room: Optional[str],
        cfg: Any,
        direct_sig: Dict[str, Any],
        entry: Dict[str, Any],
        keyword_hits: List[Dict[str, Any]],
        acoustic_events: List[Dict[str, Any]],
        slang_matches: List[Dict[str, Any]],
        sustained: bool,
    ) -> Optional[Dict[str, Any]]:
        """R2：直接威胁/伤人由 7B 主判；规则门通过则 L1，AI 超时/不可用标规则兜底。"""
        payload = self._review_payload(
            session_id=session_id, ts=ts, text=text, entry=entry
        )
        ai_cfg = getattr(cfg, "ai_review", None)
        review_timeout = min(
            2.0, float(getattr(ai_cfg, "timeout_s", 2.5) or 2.5)
        )
        review_max_tokens = int(getattr(ai_cfg, "max_tokens", 512) or 512)
        llm_enabled = self._module_enabled("llm")
        if llm_enabled:
            review = self._direct_threat_ai_review(
                payload, timeout_s=review_timeout, max_tokens=review_max_tokens
            )
        else:
            # LLM 服务关闭（合同 §8）：跳过注定超时的 7B 主判，直接规则兜底。
            review = {"available": False, "reason": "LLM 服务未启用（规则-only 降级）"}
        if not isinstance(review, dict):
            review = {"available": False, "reason": "AI 主判返回异常"}
        available = bool(review.get("available", True))
        scene = review.get("scene")
        if not isinstance(scene, dict):
            scene = grading_context.scene_from_review(review)
        scene = self._scene_apply_hint(
            dict(scene), text, node_id=str(entry.get("node_id") or node_id), room=room
        )
        if llm_enabled and scene.get("state") == "excluded":
            override = grading_context.scene_override_from_text(
                text, node_id=str(entry.get("node_id") or node_id), room=room
            )
            if override:
                scene = override
            else:
                self._mark_scene_excluded(str(entry.get("node_id") or node_id), ts, text)
                return None
        if scene.get("state") != "unknown":
            self._scene_write_sticky(session_id, ts, scene)
        semantic = (
            grading_context.normalize_semantic(review.get("semantic"))
            if available
            else grading_context.SEMANTIC_UNAVAILABLE
        )
        latency_ms = review.get("primary_latency_ms")
        confidence = _safe_confidence(review.get("confidence"))
        model = str(review.get("primary_model") or getattr(self.llm, "model", "") or "")
        quote = str(review.get("quote") or "")
        # 直接威胁门通过时 risk_dir 以规则归因为准（assault）；7B 不得把它改成 suicide。
        risk_dir = str(direct_sig.get("risk_dir") or review.get("risk_dir") or "assault")
        if risk_dir == "none":
            risk_dir = "assault"
        reason = str(review.get("reason") or direct_sig.get("reason") or "")
        if not available:
            reason = "规则兜底：AI 超时/不可用，直接威胁按 v2 规则复核"
        if not reason:
            reason = "直接威胁：第一人称实时语境，AI 主判"
        gate_info = self._threat_gate_for_text(text)
        gate = gate_info.get("gate")
        conditions = gate.to_dict() if gate is not None else None
        coverage = grading_context.window_coverage(
            self._context_window_ms(),
            payload.get("context_prev") or [],
            payload.get("context_next") or [],
        )
        # S1 标准 v2：直接威胁也按可观察条件判级；L1 必须有转写证据+中以上置信。
        fallback_quote = str((direct_sig.get("matched") or [""])[0] or "")
        direct_quote_ok = (
            bool(quote and quote in text)
            if available
            else bool(fallback_quote and fallback_quote in text)
        )
        # 判级口径统一 A（Lead 集成补丁）：直接威胁入口同样做引用归一——规则命中词优先，
        # 其次模型引用，最后整句原文（均为原文子串）。避免同句在直威胁入口用模型整句
        # 引用、慢路径用规则命中词，导致 text/rules-only 的 evidence_quote 不一致。
        canonical_direct_quote = ""
        if fallback_quote and fallback_quote in text:
            canonical_direct_quote = fallback_quote
        elif quote and quote in text:
            canonical_direct_quote = quote
        else:
            canonical_direct_quote = text
        direct_confidence = confidence if available else 0.6
        # 合同 §1.3：直接威胁同样受运行时转述封顶约束（通常不触发，保持口径一致）。
        runtime_reported_max = _runtime_reported_max_level()
        # 判级口径统一 A（2026-12-18）：直接威胁入口的最终四要素由 decide() 裁决；
        # 规则-only / LLM v2 分支、最低 L2 兜底、ASR 降级封顶、四要素一致门全部集中在
        # 决策器内（本入口只提供直接威胁门的客观证据）。
        direct_context_texts = [
            str(item.get("text") or "")
            for item in (
                list(payload.get("context_prev") or [])
                + list(payload.get("context_next") or [])
            )
            if isinstance(item, dict)
        ]
        decision = grading_decision.decide(
            grading_decision.GradingInput(
                text=text,
                context=direct_context_texts,
                hard_signal={
                    "matched": [
                        str(item) for item in (direct_sig.get("matched") or []) if str(item)
                    ],
                    "risk_dir": risk_dir,
                },
                model_review={
                    "semantic": (
                        semantic if available else grading_context.SEMANTIC_REAL_RISK
                    ),
                    "raw_semantic": (
                        semantic if available else grading_context.SEMANTIC_REAL_RISK
                    ),
                    "confidence": direct_confidence,
                    "quote": quote if available else fallback_quote,
                    "quote_valid": bool(direct_quote_ok),
                    "risk_dir": risk_dir,
                    "plan": bool(review.get("plan")),
                    "available": available,
                    "reason": reason,
                },
                scene=str((scene or {}).get("state") or "in_scope"),
                guards=gate_info.get("guards") or {},
                services={
                    "llm": self._module_enabled("llm"),
                    "asr": self._module_enabled("asr"),
                    "kws": self._module_enabled("kws"),
                    "aed": self._module_enabled("aed"),
                },
                evidence={
                    "quote": canonical_direct_quote,
                    "quote_valid": bool(canonical_direct_quote and canonical_direct_quote in text),
                    "in_transcript": True,
                    "hard_signal": True,
                    "direct_threat": bool(gate is not None and gate.passed),
                    "plan": bool(review.get("plan")),
                    # 直接威胁门已通过：AI 与规则冲突时最低 L2，不降到 L3。
                    "floor_l2": True,
                    "reported_max_level": runtime_reported_max,
                    "rules_only": not self._module_enabled("llm"),
                },
            )
        )
        v2 = dict(decision.raw.get("standard_v2") or {})
        v2["caps"] = list(decision.caps)
        v2["reported_capped"] = bool(decision.raw.get("reported_capped"))
        v2["reported_cap_to"] = decision.raw.get("reported_cap_to")
        level = int(decision.level or grading.LEVEL_L2)
        risk_dir = decision.risk_dirs[0]
        evidence_quote = decision.evidence_quote
        score = 100 if level == grading.LEVEL_L1 else 70
        v2_strength = str(
            v2.get("confidence_strength")
            or grading_context.confidence_strength_label(direct_confidence)
        )
        reason_standard = decision.reason_standard
        reason_model = str(review.get("reason") or "")
        reason_model_hidden = grading.reason_conflicts_with_risk_dir(reason_model, risk_dir)
        consistency_block = dict(decision.raw.get("consistency") or {})
        consistency = str(consistency_block.get("consistency") or "ok")
        consistency_violations = [
            str(item) for item in (consistency_block.get("violations") or [])
        ]
        semantic_block = (
            {
                "label": semantic,
                "model": model,
                "evidence_quotes": [quote] if quote else [],
                "reason": "" if reason_model_hidden else str(review.get("reason") or ""),
                "confidence": confidence,
                "latency_ms": latency_ms,
                "available": True,
            }
            if available
            else None
        )
        secondary_semantic = (
            grading_context.normalize_semantic(review.get("semantic_secondary"))
            if review.get("semantic_secondary")
            else ""
        )
        committee_block = (
            {
                "model_4b": str(review.get("secondary_model") or ""),
                "label": secondary_semantic,
                "reason": str(review.get("secondary_reason") or ""),
                "confidence": None,
                "latency_ms": review.get("secondary_latency_ms"),
                "disagreement": bool(review.get("disagreement")),
                "conservative_choice": grading_context.level_label(level),
            }
            if available
            else None
        )
        ai_review = {
            "status": "ready" if available else "failed",
            "role": "main" if available else "fallback",
            "semantic": semantic if available else None,
            "risk_dir": risk_dir if available else None,
            "confidence": confidence if available else None,
            "reason": str(review.get("reason") or "") if available else "",
            "evidence_quote": quote if available else "",
            "latency_ms": latency_ms,
            "model": model,
            "error": None
            if available
            else "规则兜底：AI 超时/不可用（%s）"
            % str(review.get("reason") or "无响应"),
        }
        hard_terms_for_clue = [
            str(item) for item in (direct_sig.get("matched") or []) if str(item)
        ][:5]
        trace = {
            "semantic": semantic if available else "unavailable",
            "semantic_label": "直接威胁 · AI 主判" if available else "规则兜底",
            "score": score,
            "level": level,
            "caps": list(v2.get("caps") or []),
            "applied": [
                {
                    "factor": "semantic",
                    "label": "直接威胁 AI 主判" if available else "直接威胁规则兜底",
                    "weight": 100,
                }
            ],
            "factors": {"semantic": bool(available), "hard_signal": True},
            "window_coverage": dict(coverage),
            "standard_v2": {
                "level": level,
                "confidence": direct_confidence,
                "confidence_strength": v2_strength,
                "observable": v2.get("observable"),
                "standard_version": str(
                    v2.get("standard_version") or grading_context.STANDARD_VERSION
                ),
            },
        }
        explain = grading_context.build_explain_v1(
            trace_id=str(entry.get("event_id") or ""),
            ts=ts,
            session_id=session_id,
            raw_text=text,
            grade=level,
            score=score,
            profile=str(getattr(cfg, "profile", "hand") or "hand"),
            trace=trace,
            context=grading_context.explain_context(
                prev=payload.get("context_prev") or [],
                next_items=payload.get("context_next") or [],
                window_ms=self._context_window_ms(),
                coverage=coverage,
            ),
            semantic=semantic_block,
            committee=committee_block,
            factors=grading_context.explain_factors(
                hard_signal={
                    "rule_id": "direct_threat_ai" if available else "direct_threat_fallback",
                    "matched": hard_terms_for_clue,
                    "risk_dir": risk_dir,
                },
                acoustic=acoustic_events,
                emotion={"sustained": bool(sustained), "count": 0, "labels": []},
                soft_word=[
                    str(hit.get("word") or "")
                    for hit in keyword_hits
                    if isinstance(hit, dict) and str(hit.get("word") or "").strip()
                ],
                plan=grading_context.plan_evidence(text),
                jargon=[
                    str(match.get("term") or "")
                    for match in slang_matches
                    if isinstance(match, dict)
                ],
            ),
            guards=gate_info.get("guards") or {},
            quote_valid=bool(quote) if available else False,
            corrections=grading_context.explain_corrections(
                fast_path=False,
                ai_called=True,
                hard_signal_direct=False,
            ),
            measures=self._explain_measures_block(level),
            fast_path=grading_context.explain_fast_path(
                matched_phrase=(hard_terms_for_clue or [None])[0],
                rule_id="direct_threat_ai" if available else "direct_threat_fallback",
                gate_result="pass" if gate is not None and gate.passed else "pass",
                direct_threat_conditions=conditions,
                ai_called=True,
                evidence_source="transcript",
            ),
            scene=scene,
            plan=bool(review.get("plan")),
            confidence=direct_confidence,
            confidence_strength=v2_strength,
            standard_version=str(
                v2.get("standard_version") or grading_context.STANDARD_VERSION
            ),
            rules_only=bool(v2.get("rules_only")),
            reason_standard=reason_standard,
            reason_model=reason_model,
            reason_model_hidden=reason_model_hidden,
            consistency=consistency,
            consistency_violations=consistency_violations,
            evidence_quote=evidence_quote,
            policy_version=grading_decision.POLICY_VERSION,
            level_capped_reason=(decision.raw.get("level_capped_reason") or ""),
            review_status="pending",
        )
        explain["ai_review"] = ai_review
        channel_block = acoustic_channel.explain_block((entry or {}).get("acoustic_channel"))
        if channel_block:
            explain["acoustic_channel"] = channel_block
        explain["corrections"]["rule_fallback"] = not available
        # 判级运行时事实（合同 §1.2/§1.3）：规则包 / 护栏开关 / 转述封顶写入 explain。
        explain = _stamp_grading_runtime(
            explain,
            reported_capped=bool(v2.get("reported_capped")),
            reported_cap_to=v2.get("reported_cap_to"),
        )
        return self._persist_context_clue(
            ts=ts,
            node_id=node_id,
            room=room,
            level=level,
            score=score,
            trace=trace,
            semantic=semantic if available else "unavailable",
            risk_dir=risk_dir,
            reason=reason,
            text=text,
            context_refs=[{"role": "current", "ts": ts, "text": text[:300]}],
            session_id=session_id,
            event_id=str(entry.get("event_id") or ""),
            audio_ref=str(entry.get("audio_ref") or ""),
            hard_terms=hard_terms_for_clue,
            keyword_hits=keyword_hits,
            acoustic_events=acoustic_events,
            slang_matches=slang_matches,
            sustained_emotion=sustained,
            window_coverage=coverage,
            explain=explain,
            reason_standard=reason_standard,
            evidence_quote=evidence_quote,
            risk_dirs=decision.risk_dirs,
            policy_version=grading_decision.POLICY_VERSION,
            fast_channel=False,
        )

    def _submit_shadow_judge(
        self,
        *,
        event: Dict[str, Any],
        session_id: str,
        text: str,
        entry: Optional[Dict[str, Any]] = None,
        immediate: Optional[Dict[str, Any]] = None,
        candidate: Optional[bool] = None,
    ) -> None:
        """P1 影子判级：每条消息末尾异步投递 7B；任何异常都不影响判级。"""
        judge = getattr(self, "shadow_judge", None)
        if judge is None or not getattr(judge, "enabled", False):
            return
        if not self._module_enabled("llm"):
            return  # LLM 服务关闭：影子判级同样跳过，不发起注定失败的请求。
        try:
            ts = int((entry or {}).get("ts") or (event or {}).get("ts") or now_ms())
            node_id = str(
                (entry or {}).get("node_id") or (event or {}).get("node_id") or ""
            )
            if candidate is None:
                candidate = bool(
                    threat_lexicon.scan(text)
                    or grading_context.has_risk_words(text)
                    or grading_context.semantic_risk_candidate(text)
                    or (event or {}).get("trigger")
                    or (event or {}).get("aed")
                )
            rows: List[Dict[str, Any]] = []
            with self._ctx_lock:
                session = self._ctx_sessions.get(session_id) or {}
                rows = [
                    dict(item)
                    for item in (session.get("entries") or [])
                    if item.get("text")
                ]
            window_ms = self._context_window_ms()
            rows = [
                item
                for item in rows
                if abs(int(item.get("ts") or 0) - ts) <= window_ms
            ]
            rows.sort(key=lambda item: int(item.get("ts") or 0))
            prev_lines = [
                {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
                for item in rows
                if int(item.get("ts") or 0) < ts
            ][-2:]
            next_lines = [
                {"ts": item.get("ts"), "text": str(item.get("text") or "")[:200]}
                for item in rows
                if int(item.get("ts") or 0) > ts
            ][:2]
            explain = immediate.get("explain") if isinstance(immediate, dict) else None
            fast_path = explain.get("fast_path") if isinstance(explain, dict) else None
            current_rule = ""
            current_ai_called = False
            if isinstance(fast_path, dict):
                current_rule = str(fast_path.get("rule_id") or "")
                current_ai_called = bool(fast_path.get("ai_called"))
            if not current_rule and isinstance(explain, dict):
                semantic_block = explain.get("semantic")
                if isinstance(semantic_block, dict):
                    current_rule = str(semantic_block.get("semantic") or "")
            if not current_rule and isinstance(immediate, dict):
                current_rule = str(immediate.get("risk_dir") or "")
            current_reason = ""
            if isinstance(immediate, dict):
                current_reason = str(immediate.get("chair_summary") or "")
                if not current_reason and isinstance(explain, dict):
                    measures = explain.get("measures")
                    if isinstance(measures, dict):
                        current_reason = str(measures.get("text") or "")
            current_level = None
            if isinstance(immediate, dict) and immediate.get("level") is not None:
                try:
                    current_level = int(immediate.get("level"))
                except (TypeError, ValueError):
                    current_level = None
            payload = {
                "ts": ts,
                "message_id": (event or {}).get("message_id")
                or (entry or {}).get("event_id")
                or (event or {}).get("event_id"),
                "event_id": str(
                    (event or {}).get("event_id") or (entry or {}).get("event_id") or ""
                ),
                "clue_id": (immediate or {}).get("clue_id")
                if isinstance(immediate, dict)
                else None,
                "node_id": node_id,
                "text": text,
                "current_level": current_level,
                "current_rule": current_rule,
                "current_ai_called": current_ai_called,
                "current_reason": current_reason,
                "context_prev": prev_lines,
                "context_next": next_lines,
                "acoustic_events": list(
                    (entry or {}).get("acoustic_events")
                    or (event or {}).get("aed")
                    or []
                )[:5],
                "baseline": (entry or {}).get("baseline"),
                "priority": 0 if candidate else 1,
            }
            judge.submit(payload)
        except Exception:
            logger.debug("影子判级投递失败（忽略，不影响判级）", exc_info=True)

    def _schedule_context_finalize(self, session_id: str, delay_s: float) -> None:
        """安排慢路径 finalize；同一会话已有待执行定时器时不重复排队（窗口合并）。"""
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            if session.get("timer") is not None:
                _latency_log(
                    "slow_path_schedule_skip",
                    session=session_id,
                    reason="timer_pending",
                )
                return
            timer = threading.Timer(
                max(0.0, float(delay_s)), self._finalize_context, args=(session_id,)
            )
            timer.daemon = True  # 进程退出不等待慢路径，避免阻塞服务停止
            session["timer"] = timer
        # 慢路径调度：delay_s = 上下文窗口剩余时间（context_window_s - 句龄），
        # 窗口结束后才做一次上下文语义审查；这里只打点调度时刻/延迟，不阻塞主流程。
        _latency_log(
            "slow_path_schedule",
            session=session_id,
            delay_s=float(max(0.0, delay_s)),
            window_ms=self._context_window_ms(),
        )
        timer.start()

    # -- 慢路径：上下文窗口 + 语义审查 + 打分/封顶 + 落库 --

    @staticmethod
    def _merge_context_memory(
        ordered: List[Dict[str, Any]],
        entries: List[Dict[str, Any]],
        current_ts: Optional[int] = None,
        window_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """把会话内存缓冲里 DB 查不到（或 ts 缺失）的句子补进上下文（只补缺）。

        边缘直写消息且中心停写 transcripts 时，中心库可能没有本进程刚处理的句子
        （例如中心库仍是 SQLite，而边缘写的是 Portal PG）。慢路径上下文改用
        DB 结果 + 内存缓冲的并集，保证前后文不丢；判级/线索逻辑不变。
        内存句子同样只补 |ts - current_ts| <= window_ms 的部分（B-002 严格窗口）。
        """
        merged = list(ordered or [])
        known_keys = set()
        known_texts = set()
        for item in merged:
            text = str(item.get("text") or "")
            known_keys.add((item.get("ts"), text))
            if item.get("ts") is None:
                known_texts.add(text)
        memory_rows = grading_context.filter_window_entries(entries, current_ts, window_ms)
        for item in memory_rows:
            text = str(item.get("text") or "")
            if not text:
                continue
            ts = item.get("ts")
            if (ts, text) in known_keys:
                continue
            if ts is None and text in known_texts:
                continue
            merged.append({"ts": ts, "text": text})
            known_keys.add((ts, text))
        if merged and all(item.get("ts") is not None for item in merged):
            merged.sort(key=lambda item: int(item["ts"]))
        return merged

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

    def _context_semantic_review(
        self,
        payload: Dict[str, Any],
        timeout_s: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """调 7B+4B 做带上下文的双模型语义审查；单模型失败时降级。

        委员会规则见 grading_context.combine_semantic：7B 精度门 + 4B 召回 +
        目标句危险词优先，避免"后文我开玩笑的"把前文真威胁洗掉。
        返回值同时携带 ExplainV1 需要的模型名/耗时/分歧/引用可核验标记（F-002）。
        """
        if not self._module_enabled("llm"):
            # LLM 服务关闭（合同 §8）：慢路径直接按规则-only 判级，不再发起 LLM 请求。
            return self._llm_unavailable_review("LLM 服务未启用（规则-only 降级）")
        prompt = grading_context.build_context_review_prompt(
            payload,
            persona=REVIEWER_PERSONAS.get("reviewer_a", ""),
            include_schema=False,
        )

        def _elapsed_ms(started: float) -> float:
            return round((time.monotonic() - started) * 1000.0, 1)

        def _one(client: Optional[LLMClient]) -> Dict[str, Any]:
            model = str(getattr(client, "model", "") or "") if client is not None else ""
            if client is None:
                return {"available": False, "semantic": None, "risk_dir": "none",
                        "risk_dir_raw": "", "reason": "", "quote": "",
                        "model": model, "latency_ms": None}
            started = time.monotonic()
            try:
                data = client.chat_json(
                    [{"role": "user", "content": prompt}],
                    # 判级 P0 §1.4：system 只带紧凑场景 schema，四要素 schema 由 prompt 尾部携带，
                    # 避免 452 字 schema 挤占 _fit_messages 预算把目标句/上下文裁掉。
                    schema_hint=grading_context.CONTEXT_SCENE_SCHEMA_HINT,
                    timeout_s=timeout_s,
                    max_tokens=max_tokens if max_tokens is not None else 384,
                    retries=0 if timeout_s is not None else None,
                    attempts=1 if timeout_s is not None else 2,
                )
            except LLMNotReady as exc:
                return {"available": False, "semantic": None, "risk_dir": "none",
                        "risk_dir_raw": "",
                        "reason": "LLM不可用：%s" % _clip_text(exc, 60), "quote": "",
                        "model": model, "latency_ms": _elapsed_ms(started)}
            except LLMError as exc:
                return {"available": False, "semantic": None, "risk_dir": "none",
                        "risk_dir_raw": "",
                        "reason": "LLM失败：%s" % _clip_text(exc, 60), "quote": "",
                        "model": model, "latency_ms": _elapsed_ms(started)}
            except Exception as exc:
                return {"available": False, "semantic": None, "risk_dir": "none",
                        "risk_dir_raw": "",
                        "reason": "LLM异常：%s" % _clip_text(exc, 60), "quote": "",
                        "model": model, "latency_ms": _elapsed_ms(started)}
            if not isinstance(data, dict):
                data = {}
            return {
                "available": True,
                "semantic": grading_context.normalize_semantic(data.get("semantic")),
                "risk_dir": _normalize_risk_dir(data.get("risk_dir")),
                # 原始方向保留给 4B 证据门校验（非法值不得经 _normalize_risk_dir 变 danger）。
                "risk_dir_raw": str(data.get("risk_dir") or ""),
                "confidence": _safe_confidence(data.get("confidence")),
                "plan": grading_context.normalize_plan(data.get("plan")),
                "reason": _clip_text(data.get("reason"), 80),
                "quote": _clip_text(data.get("evidence_quote"), 40),
                "scene": grading_context.scene_from_review(data),
                "model": model,
                "latency_ms": _elapsed_ms(started),
            }

        secondary = self.llm_secondary
        if secondary is not None:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(_one, self.llm)
                fut_b = pool.submit(_one, secondary)
                primary = fut_a.result()
                second = fut_b.result()
        else:
            primary = _one(self.llm)
            second = {"available": False, "semantic": None, "risk_dir": "none",
                      "risk_dir_raw": "", "reason": "", "quote": "",
                      "model": "", "latency_ms": None}

        # 只要有一侧可用就继续；两侧都失败时返回 unavailable（封顶 L3）。
        if not primary.get("available") and not second.get("available"):
            return {
                "semantic": grading_context.SEMANTIC_UNAVAILABLE,
                "risk_dir": "none",
                "level_hint": None,
                "confidence": None,
                "plan": False,
                "scene": grading_context.build_scene(),
                "reason": primary.get("reason") or second.get("reason") or "LLM 不可用",
                "available": False,
                "semantic_primary": None,
                "semantic_secondary": None,
                "primary_model": primary.get("model") or None,
                "secondary_model": second.get("model") or None,
                "primary_latency_ms": primary.get("latency_ms"),
                "secondary_latency_ms": second.get("latency_ms"),
                "primary_reason": primary.get("reason") or "",
                "secondary_reason": second.get("reason") or "",
                "quote": "",
                "quote_valid": False,
                "quote_rejected": False,
                "disagreement": False,
            }

        context_texts = [
            str(item.get("text") or "")
            for item in (payload.get("context_prev") or [])
        ]
        context_next_texts = [
            str(item.get("text") or "")
            for item in (payload.get("context_next") or [])
        ]
        all_context_texts = context_texts + context_next_texts
        target_text = str(payload.get("transcript") or "")
        # evidence_quote 必须能在原文/上下文里找到；模型编造的引用直接丢弃，
        # 并用目标句里真实命中的危险词兜底（防止"原文引用"二次幻觉）。
        haystack = " ".join(
            [target_text] + all_context_texts
        )
        for item in (primary, second):
            quote_value = str(item.get("quote") or "").strip()
            if quote_value:
                # 保留模型原始引用供 4B 证据门诊断（区分「无引用」与「编造引用」）。
                item["quote_raw"] = quote_value
            if quote_value and quote_value not in haystack:
                item["quote"] = ""
                item["quote_rejected"] = True
        # 判级 P0 §1.1 c 方案：7B+4B 委员会 + 4B 证据门（产品链路统一入口）。
        # 7B real_risk 方向优先；7B uncertain + 4B 有引用/方向 → 采用 4B（最高 L2）；
        # 4B 未过门只作参考，不改变等级/方向；规则 vs 模型方向冲突仍由 source_priority 收口。
        committee = grading_context.combine_committee(
            primary,
            second if second.get("available") else None,
            target_text,
            all_context_texts,
        )
        combined = committee["semantic"]
        gate = committee["gate"]
        risk_dir = committee["risk_dir"] or "none"
        reasons = []
        if primary.get("available"):
            reasons.append("7B=%s" % grading_context.semantic_label(primary.get("semantic")))
        if second.get("available"):
            reasons.append("4B=%s" % grading_context.semantic_label(second.get("semantic")))
        if second.get("available") and gate.get("semantic") == grading_context.SEMANTIC_REAL_RISK:
            if gate.get("passed"):
                reasons.append("4B证据门=通过")
            else:
                reasons.append(
                    "4B证据门=未通过（%s）"
                    % ("、".join(gate.get("reason_text") or []) or "证据不足")
                )
        primary_semantic = (
            grading_context.normalize_semantic(primary.get("semantic"))
            if primary.get("available") else None
        )
        secondary_semantic = (
            grading_context.normalize_semantic(second.get("semantic"))
            if second.get("available") else None
        )
        disagreement = bool(
            primary_semantic and secondary_semantic and primary_semantic != secondary_semantic
        )
        # 只展示模型结论 + 原文引用，不把模型的自由叙述写进证据（防二次幻觉）
        primary_quote = str(primary.get("quote") or "")
        second_quote = str(second.get("quote") or "") if gate.get("passed") else ""
        quote_source = "7b"
        quote = primary_quote
        if not quote and second_quote:
            quote = second_quote
            quote_source = "4b"
        if not quote and combined == grading_context.SEMANTIC_REAL_RISK:
            quote = next((w for w in grading_context.RISK_LEXICON if w in target_text), "")
            quote_source = "lexicon" if quote else ""
        # 引用可核验 = 模型给出原文引用且未编造；空引用不算可核验（L1 前会降级复核）。
        quote_rejected = bool(primary.get("quote_rejected") or second.get("quote_rejected"))
        if quote_source == "lexicon":
            # 词库兜底引用不是模型提供的原文引用：沿用 F-002 口径（有模型编造引用则不算可核验）。
            quote_valid = bool(quote) and not quote_rejected
        else:
            # 选中引用来自 7B 或已过证据门的 4B，且已逐字校验在目标句/上下文中。
            quote_valid = bool(quote) and quote in haystack
        combined_reason = "；".join(reasons)
        if quote:
            combined_reason += "；原文引用：「%s」" % quote
        else:
            combined_reason += "；无可用原文引用"
        return {
            "semantic": combined,
            "risk_dir": risk_dir,
            "risk_dir_source": committee.get("risk_dir_source") or "none",
            "secondary_risk_dir": gate.get("risk_dir") or "none",
            "four_b_gate": gate,
            "four_b_escalated": bool(committee.get("escalated_by_4b")),
            "direction_conflict": bool(committee.get("direction_conflict")),
            "committee_caps": list(committee.get("caps") or []),
            "quote_source": quote_source,
            "level_hint": None,
            "scene": (
                primary.get("scene")
                if isinstance(primary.get("scene"), dict)
                and str((primary.get("scene") or {}).get("state") or "unknown") != "unknown"
                else second.get("scene")
                if isinstance(second.get("scene"), dict)
                and str((second.get("scene") or {}).get("state") or "unknown") != "unknown"
                else primary.get("scene")
                if isinstance(primary.get("scene"), dict)
                else grading_context.build_scene()
            ),
            "confidence": (
                primary.get("confidence")
                if primary.get("available") and primary.get("confidence") is not None
                else second.get("confidence")
                if second.get("available")
                else None
            ),
            "plan": bool(primary.get("plan"))
            or bool(second.get("plan") if second.get("available") else False),
            "reason": _clip_text(combined_reason, 160),
            "available": True,
            "semantic_primary": primary.get("semantic"),
            "semantic_secondary": second.get("semantic"),
            "primary_model": primary.get("model") or None,
            "secondary_model": second.get("model") or None,
            "primary_latency_ms": primary.get("latency_ms"),
            "secondary_latency_ms": second.get("latency_ms"),
            "primary_reason": primary.get("reason") or "",
            "secondary_reason": second.get("reason") or "",
            "quote": quote,
            "quote_valid": quote_valid,
            "quote_rejected": quote_rejected,
            "disagreement": disagreement,
        }

    def _llm_unavailable_review(self, reason: str) -> Dict[str, Any]:
        """LLM 服务关闭时的统一审查结果：语义 unavailable、场景 unknown（降级为护栏）。"""
        return {
            "semantic": grading_context.SEMANTIC_UNAVAILABLE,
            "risk_dir": "none",
            "level_hint": None,
            "confidence": None,
            "plan": False,
            "scene": grading_context.build_scene(),
            "reason": str(reason or "LLM 服务未启用"),
            "available": False,
            "semantic_primary": None,
            "semantic_secondary": None,
            "primary_model": None,
            "secondary_model": None,
            "primary_latency_ms": None,
            "secondary_latency_ms": None,
            "primary_reason": "",
            "secondary_reason": "",
            "quote": "",
            "quote_valid": False,
            "quote_rejected": False,
            "disagreement": False,
        }

    def _resolve_context_risk_dir(
        self, review: Dict[str, Any], entry: Dict[str, Any]
    ) -> str:
        # 规则优先：威胁词明确指向 assault/suicide/self_harm 时，不信模型误判的 risk_dir
        # （真机 7B 把「信不信我弄死你」「我要杀了他」统一输出 suicide，导致大屏方向错）。
        rule_dir = grading_context.risk_dir_for_text(entry.get("text"))
        if rule_dir != "none":
            return rule_dir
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

    def _auto_review_hard_clue(
        self, clue_id: str, semantic: str, reason: str
    ) -> None:
        """把误报的硬信号 L1 标为「已复核」（不删除、不降级），保留证据可追溯。"""
        if not clue_id:
            return
        note = "上下文自动复核：%s；%s" % (
            grading_context.semantic_label(semantic),
            _clip_text(reason or "无明确实时风险", 80),
        )
        try:
            self.db.execute(
                "UPDATE clues SET grade_status = %s, review_result = %s, "
                "reviewed_by = %s, reviewed_at = %s WHERE clue_id = %s",
                ("已复核", note, "auto-context", now_ms(), clue_id),
            )
            logger.info("硬信号线索自动复核 clue=%s semantic=%s", clue_id, semantic)
        except Exception as exc:  # 审计/旧库字段缺失时不阻断判级
            logger.warning("硬信号线索自动复核失败 clue=%s: %s", clue_id, exc)

    def _record_context_review(
        self,
        session_id: str,
        entry: Dict[str, Any],
        review: Optional[Dict[str, Any]] = None,
        level: Optional[int] = None,
        score: Optional[int] = None,
        suggestion: str = "",
    ) -> None:
        """记录慢路径复核结论（含对硬信号 L1 的自动复核结果）。"""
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
        finalize_started = time.monotonic()
        with self._ctx_lock:
            session = self._ctx_sessions.get(session_id)
            if session is None:
                _latency_log("slow_path_skip", session=session_id, reason="session_missing")
                return
            session["timer"] = None
            session["last_seen"] = moment
            candidates = list(session.get("candidates") or [])
            session["candidates"] = []
            entries = [dict(item) for item in (session.get("entries") or [])]
            emotion_hits = list(session.get("emotion_hits") or [])
            last_emit_ms = int(session.get("last_emit_ms") or 0)
            last_emit_text = str(session.get("last_emit_text") or "")
        if not candidates:
            _latency_log("slow_path_skip", session=session_id, reason="no_candidates")
            return
        _latency_log(
            "slow_path_start",
            session=session_id,
            candidates=len(candidates),
            entries=len(entries),
        )
        processed = 0
        for target in candidates[-5:]:  # 单窗口最多处理 5 条候选，防异常暴涨拖垮 LLM
            try:
                last_emit_ms, last_emit_text = self._finalize_candidate(
                    session_id, target, entries, emotion_hits, last_emit_ms, last_emit_text
                )
                processed += 1
            except Exception:  # 单条候选失败不影响后续候选与主服务
                logger.exception(
                    "慢路径候选处理失败 session=%s ts=%s", session_id, target.get("ts")
                )
        # P0-2：窗口结束时独立做合并分析（不受快通道冷却影响），产出并列合并卡。
        # 判级收口（合同 §1.2）：grading.merge.enabled=false（默认）时直接跳过，
        # 不生成合并卡、不写 merged_from；上下文仍照常传给模型（上面候选处理不变）。
        if self._merge_enabled():
            try:
                self._emit_window_merge(
                    session_id, candidates[-5:], entries, self._merge_window_ms()
                )
            except Exception:
                logger.exception("窗口合并分析失败 session=%s（不影响判级）", session_id)
        # R1–R9：窗口结束且有线索 → 异步对话级批注（只写 explain，不改变判级/推送/签收）
        try:
            self._schedule_dialog_annotation(
                session_id, candidates[-5:], entries, self._context_window_ms()
            )
        except Exception:
            logger.exception("对话批注调度失败 session=%s（不影响判级）", session_id)

        _latency_log(
            "slow_path_done",
            session=session_id,
            processed=processed,
            elapsed_ms=(time.monotonic() - finalize_started) * 1000.0,
        )

    def _emit_window_merge(
        self,
        session_id: str,
        candidates: List[Dict[str, Any]],
        entries: List[Dict[str, Any]],
        window_ms: int,
    ) -> None:
        """P0-2/B1：窗口结束时独立做合并分析（不受快通道冷却影响），只输出一条合并卡。

        - 同会话 60s 窗口内 >=2 句、窗口内至少 1 条线索、至少一句含风险表达才合并；
        - 合并等级按窗口内最高等级：含 L1（单条 L1 或窗口内直接威胁规则门通过）→ L1；
          否则维持既有口径（最高单条 +1 档封顶 L2）；
        - explain.context.merged_from / merged_level_before 落库；
        - B1（2026-12-18）：合并卡落库成功后，窗口内单条卡保留 DB 行但标记
          suppressed（explain.suppressed/context.merged_into + status=suppressed +
          grade_status 置空），不再单独上屏；不做逐级刷新；
        - merge.enabled=false 时不调用本方法，单条卡行为完全不变。
        """
        from app import dialog_annotate  # 局部导入：复用窗口/对话切分纯函数

        window = dialog_annotate.window_from_candidates(candidates, window_ms)
        if window is None:
            return
        start_ts = int(window["start_ts"])
        end_ts = int(window["end_ts"])
        with self._ctx_lock:
            prev_window_end = int(
                (self._ctx_sessions.get(session_id) or {}).get("merge_window_end") or 0
            )
        # B1：把窗口起点向前扩展，纳入同会话 60s 内更早的句子（例如「我先去把桶拎回来」
        # 这类非候选句）：要求 ≥2 句 + ≥1 条风险时也能合并，而不是只认候选句起点。
        # 仅当候选句跨度不超过窗口、且候选句位于上一个已处理窗口之后时扩展；
        # 窗口 [start, start+window] 仍包含全部候选句，且不回卷进上个窗口（避免重复合并）。
        try:
            cand_ts = [
                int(item.get("ts"))
                for item in (candidates or [])
                if item.get("ts") is not None
            ]
        except (TypeError, ValueError):
            cand_ts = []
        if cand_ts:
            risk_start, risk_end = min(cand_ts), max(cand_ts)
            if (
                risk_end - risk_start <= int(window_ms)
                and risk_start > prev_window_end
            ):
                try:
                    entry_ts = [
                        int(item.get("ts"))
                        for item in (entries or [])
                        if item.get("ts") is not None
                    ]
                except (TypeError, ValueError):
                    entry_ts = []
                if entry_ts:
                    earliest_allowed = max(min(entry_ts), prev_window_end + 1)
                    start_ts = max(earliest_allowed, risk_end - int(window_ms))
                    end_ts = start_ts + int(window_ms)
                    window = {"start_ts": start_ts, "end_ts": end_ts}
        key = dialog_annotate.window_key(session_id, start_ts)
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            keys = list(session.get("merged_windows") or [])
            if key in keys:
                return
            keys.append(key)
            session["merged_windows"] = keys[-20:]
            session["merge_window_end"] = max(
                int(session.get("merge_window_end") or 0), int(end_ts)
            )
        try:
            window_clues = self.db.list_clues_for_session_window(
                session_id, start_ts, end_ts
            )
        except Exception as exc:
            logger.warning("窗口合并线索查询失败（跳过）: %s", exc)
            return
        # 跨重启幂等：窗口内已有合并卡则不再生成。
        for clue in window_clues:
            explain = clue.get("explain") if isinstance(clue, dict) else None
            corrections = (
                explain.get("corrections") if isinstance(explain, dict) else None
            )
            if isinstance(corrections, dict) and corrections.get("merged"):
                return
        if not window_clues:
            return
        # 窗口内全部发言（含被场景门控排除的句子，用于「≥2 句」计数/timeline）；
        # 风险证据/合并文本只取未被排除的 lines。
        all_lines = dialog_annotate.dialogue_lines(entries, window)
        lines = list(all_lines)
        excluded_keys = set()
        for candidate in candidates or []:
            candidate_scene = candidate.get("_scene")
            if (
                isinstance(candidate_scene, dict)
                and candidate_scene.get("state") == "excluded"
            ):
                excluded_keys.add(
                    (int(candidate.get("ts") or 0), str(candidate.get("text") or ""))
                )
        if excluded_keys:
            lines = [
                line
                for line in lines
                if (int(line.get("ts") or 0), str(line.get("text") or ""))
                not in excluded_keys
            ]
        if len(all_lines) < 2 or not lines:
            return
        rows_for_merge = [
            {
                "ts": line.get("ts"),
                "text": str(line.get("text") or ""),
                "session_id": session_id,
            }
            for line in all_lines
        ]
        if not merge_window.should_merge(rows_for_merge):
            return
        risk_terms: List[str] = []
        for line in lines:
            line_text = str(line.get("text") or "")
            for hit in threat_lexicon.scan(line_text):
                if hit.term not in risk_terms:
                    risk_terms.append(hit.term)
        if not risk_terms:
            # B1 兜底：转述/引用等句可能无 scan 词命中（如「我要杀了他」），但窗口内
            # 已有风险线索；用风险词库取原文证据词，避免整窗不合并。
            for line in lines:
                line_text = str(line.get("text") or "")
                for term in grading_context.RISK_LEXICON:
                    if term and term in line_text and term not in risk_terms:
                        risk_terms.append(term)
                if risk_terms:
                    break
        if not risk_terms:
            return
        levels = [int(clue.get("level") or grading.LEVEL_L3) for clue in window_clues]
        # 等级数字越小越严重：合并前等级取「最高单条」= 数字最小值（含 L1 即 L1）。
        before = min(levels)
        single_has_l1 = grading_context.LEVEL_L1 in levels
        # B1：除单条已判 L1 外，窗口内任一句通过直接威胁规则门（第一人称明确威胁，
        # 规则侧客观 L1 触发）也按窗口内 L1 证据处理；避免 7B 置信度缺失/偏低把直接
        # 威胁单条压到 L2 后，合并卡跟着降成 L2（验收要求最终 L1）。
        direct_l1 = False if single_has_l1 else self._window_has_direct_threat_l1(lines)
        has_l1 = single_has_l1 or direct_l1
        merged = (
            grading_context.LEVEL_L1
            if has_l1
            else grading_context.merged_level(levels)
        )
        if merged is None:
            return
        joined = "；".join(str(line.get("text") or "") for line in lines)
        flags = threat_lexicon.conditional_self_harm_flags(joined)
        if single_has_l1:
            reason = "窗口内已有 L1，合并后维持 L1（只输出合并卡，单条卡不单独上屏）"
            caps = ["窗口合并：含 L1，合并后维持 L1（只输出合并卡）"]
        elif direct_l1:
            reason = "窗口内含直接威胁（规则门通过），按窗口内最高等级 L1 合并（只输出合并卡）"
            caps = ["窗口合并：含直接威胁，按最高等级 L1（只输出合并卡）"]
        elif flags and flags.get("conceal"):
            reason = "隐瞒意图的自我伤害表达（跨句合并，按 L2 留档）"
            caps = [
                "窗口合并：最高单条 L%d → L2（隐瞒意图，留档）" % before
            ]
        else:
            reason = "同窗口多句风险表达合并（按 L2 留档）"
            caps = ["窗口合并：最高单条 L%d → L2（留档）" % before]
        merged_from = self._window_message_refs(
            [{"ts": line.get("ts"), "text": line.get("text")} for line in all_lines],
            entries,
        )
        ts = end_ts
        first = candidates[0] if candidates else {}
        node_id = str(first.get("node_id") or "")
        room = first.get("room")
        coverage = grading_context.window_coverage(window_ms, all_lines, [])
        trace: Dict[str, Any] = {
            "semantic": "merged",
            "semantic_label": "窗口合并",
            "score": 0,
            "level": merged,
            "caps": list(caps),
            "applied": [],
            "factors": {"merged": True},
            "window_coverage": dict(coverage),
        }
        measures = self._explain_measures_block(merged)
        measures = dict(measures)
        # 合并卡卡片一句话摘要用合并原因（前端 summaryOf 优先取 measures.text）。
        measures["text"] = reason
        if merged == grading_context.LEVEL_L1:
            measures["push"] = False
        risk_dir = grading_context.risk_dir_for_text(joined)
        # 判级口径统一 A（2026-12-18）：合并卡同样经 decide() 统一四要素/口径盖章；
        # 合并等级（窗口规则）作为 precomputed 基础等级传入，不在入口另写 reason/evidence。
        merge_decision = grading_decision.decide(
            grading_decision.GradingInput(
                text=joined,
                context=[str(line.get("text") or "") for line in lines],
                hard_signal={
                    "matched": [str(item) for item in risk_terms],
                    "risk_dir": risk_dir,
                },
                model_review=None,
                scene="in_scope",
                guards={},
                services={
                    "llm": self._module_enabled("llm"),
                    "asr": self._module_enabled("asr"),
                    "kws": self._module_enabled("kws"),
                    "aed": self._module_enabled("aed"),
                },
                evidence={
                    "quote": str(risk_terms[0]) if risk_terms else "",
                    "quote_valid": bool(risk_terms),
                    "in_transcript": True,
                    "hard_signal": bool(risk_terms),
                    "rules_only": True,
                },
                raw={
                    "precomputed": {
                        "level": merged,
                        "caps": list(caps),
                        "risk_dir": risk_dir,
                        "confidence_strength": grading_context.CONFIDENCE_HIGH,
                        "rules_only": True,
                    }
                },
            )
        )
        merged = int(merge_decision.level or merged)
        risk_dir = merge_decision.risk_dirs[0]
        caps = list(merge_decision.caps)
        merge_reason_standard = merge_decision.reason_standard
        merge_evidence_quote = merge_decision.evidence_quote
        trace["level"] = merged
        trace["caps"] = list(caps)
        trace["policy_version"] = merge_decision.policy_version
        merge_consistency_block = dict(merge_decision.raw.get("consistency") or {})
        explain = grading_context.build_explain_v1(
            trace_id=str((window_clues[0] or {}).get("clue_id") or ""),
            ts=ts,
            session_id=session_id,
            raw_text=joined[:1000],
            grade=merged,
            score=0,
            profile=str(getattr(self._grading_cfg(), "profile", "hand") or "hand"),
            trace=trace,
            context=grading_context.explain_context(
                prev=[
                    {"ts": line.get("ts"), "text": str(line.get("text") or "")}
                    for line in lines
                ],
                next_items=[],
                window_ms=window_ms,
                coverage=coverage,
                merged_from=merged_from,
                merged_into=None,
                merged_level_before=before,
            ),
            semantic=None,
            committee=None,
            factors=grading_context.explain_factors(
                hard_signal={
                    "rule_id": "window_merge",
                    "matched": list(risk_terms),
                    "risk_dir": risk_dir,
                },
            ),
            guards={},
            quote_valid=True,
            corrections=grading_context.explain_corrections(
                merged=True,
                floor_l2=(merged == grading_context.LEVEL_L2),
                fast_path=False,
                ai_called=False,
                hard_signal_direct=has_l1,
            ),
            measures=measures,
            fast_path=grading_context.explain_fast_path(),
            confidence=0.9,
            confidence_strength=grading_context.CONFIDENCE_HIGH,
            standard_version=grading_context.STANDARD_VERSION,
            reason_standard=merge_reason_standard,
            reason_model="",
            reason_model_hidden=False,
            consistency=str(merge_consistency_block.get("consistency") or "ok"),
            consistency_violations=[
                str(item) for item in (merge_consistency_block.get("violations") or [])
            ],
            evidence_quote=merge_evidence_quote,
            policy_version=grading_decision.POLICY_VERSION,
            level_capped_reason=(merge_decision.raw.get("level_capped_reason") or ""),
            review_status="pending",
        )
        # P1 遗留：合并 L1 也走 R3 异步复核；若复核未启用，明确标「合并卡 · 按规则」。
        merge_review_payload: Optional[Dict[str, Any]] = None
        if merged == grading_context.LEVEL_L1:
            if getattr(self.ai_reviewer, "enabled", False):
                explain["ai_review"] = {
                    "status": "pending",
                    "role": "review_merged",
                    "semantic": None,
                    "risk_dir": None,
                    "confidence": None,
                    "reason": "",
                    "evidence_quote": "",
                    "latency_ms": None,
                    "model": str(getattr(self.ai_reviewer, "model_name", "") or ""),
                    "error": None,
                }
                explain["corrections"]["ai_called"] = True
                merge_review_payload = {
                    "text": joined,
                    "transcript": joined,
                    "ts": ts,
                    "node_id": node_id,
                    "room": room,
                    "context_prev": [
                        {"ts": line.get("ts"), "text": str(line.get("text") or "")[:200]}
                        for line in lines
                    ],
                    "context_next": [],
                    "hard_terms": list(risk_terms),
                    "keyword_hits": [],
                    "acoustic_events": [],
                    "baseline": None,
                    "review_role": "review_merged",
                }
            else:
                explain["ai_review"] = {
                    "status": "failed",
                    "role": "merged_rule",
                    "semantic": None,
                    "risk_dir": None,
                    "confidence": None,
                    "reason": "合并卡 · 按规则",
                    "evidence_quote": "",
                    "latency_ms": None,
                    "model": "",
                    "error": "合并卡 · 按规则（AI 复核未启用）",
                }
                explain["corrections"]["merged_rule"] = True
        # 判级运行时事实（合同 §1.2）：合并卡同样带 active_rule_pack/guard_overrides。
        explain = _stamp_grading_runtime(explain)
        stored = self._persist_context_clue(
            ts=ts,
            node_id=node_id,
            room=room,
            level=merged,
            score=0,
            trace=trace,
            semantic="merged",
            risk_dir=risk_dir,
            reason=reason,
            text=joined[:300],
            context_refs=[
                {
                    "role": "current",
                    "ts": line.get("ts"),
                    "text": str(line.get("text") or "")[:300],
                }
                for line in lines
            ],
            session_id=session_id,
            event_id="",
            hard_terms=list(risk_terms),
            window_coverage=coverage,
            explain=explain,
            reason_standard=merge_reason_standard,
            evidence_quote=merge_evidence_quote,
            risk_dirs=merge_decision.risk_dirs,
            policy_version=grading_decision.POLICY_VERSION,
            caps=caps,
            dispatch_push=False,
            risk_bearing_override=False,
        )
        if stored is not None:
            if merge_review_payload is not None:
                try:
                    self.ai_reviewer.submit(stored.get("clue_id"), merge_review_payload)
                except Exception:
                    logger.debug("合并 L1 复核投递失败（忽略）", exc_info=True)
            suppressed = self._suppress_window_merge_singles(
                window_clues, str(stored.get("clue_id") or "")
            )
            _latency_log(
                "window_merge_created",
                session=session_id,
                clue=stored.get("clue_id"),
                level=merged,
                merged_from=len(merged_from),
                suppressed=suppressed,
            )

    def _window_has_direct_threat_l1(self, lines: List[Dict[str, Any]]) -> bool:
        """B1：窗口内是否存在规则门通过的直接威胁（第一人称明确威胁）。"""
        for line in lines or []:
            if not isinstance(line, dict):
                continue
            text = str(line.get("text") or "").strip()
            if not text:
                continue
            try:
                gate = (self._threat_gate_for_text(text) or {}).get("gate")
            except Exception:
                continue
            if gate is not None and bool(getattr(gate, "passed", False)):
                return True
        return False

    def _suppress_window_merge_singles(
        self,
        window_clues: List[Dict[str, Any]],
        merged_clue_id: str,
    ) -> int:
        """B1：合并卡落库后，窗口内单条卡标记 suppressed（保留 DB，不单独上屏）。

        写入口径（只动 explain/状态，不改等级、不删行、不写台账）：
        - explain.suppressed=true / suppressed_reason / suppressed_by=window_merge；
        - explain.context.merged_into=合并卡 clue_id（复用 explain 契约字段）；
        - clues.status='suppressed'（审计标记）；clues.grade_status=NULL
          （8502 默认 only_new=1 查询据此不再展示单条卡）。
        """
        merged_id = str(merged_clue_id or "").strip()
        if not merged_id:
            return 0
        suppressed = 0
        for clue in window_clues or []:
            if not isinstance(clue, dict):
                continue
            clue_id = str(clue.get("clue_id") or "").strip()
            if not clue_id or clue_id == merged_id:
                continue
            explain = clue.get("explain")
            if not isinstance(explain, dict):
                try:
                    explain = self.db.get_clue_explain(clue_id) or {}
                except Exception as exc:
                    logger.warning(
                        "窗口合并抑制读取 explain 失败 clue=%s: %s", clue_id, exc
                    )
                    explain = {}
            explain = dict(explain) if isinstance(explain, dict) else {}
            context = explain.get("context")
            context = dict(context) if isinstance(context, dict) else {}
            context["merged_into"] = merged_id
            explain["context"] = context
            explain["suppressed"] = True
            explain["suppressed_reason"] = (
                "同窗口已生成合并卡 %s：单条卡不单独上屏（仅留档）" % merged_id
            )
            explain["suppressed_by"] = "window_merge"
            # 先落「上屏开关」（grade_status=NULL + status=suppressed），再写 explain 标记；
            # 即使 explain 写回失败，单条卡也已不满足 8502 默认 only_new=1 的展示条件。
            hidden = self._mark_clue_suppressed_row(clue_id)
            try:
                self.db.update_clue_explain(clue_id, explain)
            except Exception as exc:
                logger.warning(
                    "窗口合并抑制写入 explain 失败 clue=%s: %s", clue_id, exc
                )
            if hidden:
                suppressed += 1
        return suppressed

    def _mark_clue_suppressed_row(self, clue_id: str) -> bool:
        """B1：单条卡上屏开关——grade_status 置空 + status=suppressed。

        8502 默认线索查询带 only_new=1（要求 grade_status 非空），置空后单条卡不再
        单独上屏；status=suppressed 仅作审计标记（portal 不消费）。双写模式同时写
        主库与副库；返回主库是否写成功。
        """
        targets: List[Any] = [self.db]
        primary = getattr(self.db, "primary", None)
        secondary = getattr(self.db, "secondary", None)
        if primary is not None and secondary is not None:
            targets = [primary, secondary]
        cleared = False
        for target in targets:
            try:
                with target._tx() as conn:
                    conn.execute(
                        "UPDATE clues SET grade_status=?, status=? WHERE clue_id=?",
                        (None, "suppressed", clue_id),
                    )
                if target is targets[0]:
                    cleared = True
            except Exception as exc:
                logger.warning(
                    "窗口合并抑制写入状态失败 clue=%s target=%s: %s",
                    clue_id,
                    getattr(target, "backend", type(target).__name__),
                    exc,
                )
        return cleared

    def _schedule_dialog_annotation(
        self,
        session_id: str,
        candidates: List[Dict[str, Any]],
        entries: List[Dict[str, Any]],
        window_ms: int,
    ) -> None:
        """R1–R9：窗口结束且有线索 → 异步对话级批注；普通窗口不调模型、同窗口幂等。"""
        if not self._module_enabled("llm"):
            return  # LLM 服务关闭：对话批注关闭（只写判级，不产生空批注）。
        window = dialog_annotate.window_from_candidates(candidates, window_ms)
        if window is None:
            return
        try:
            clues = self.db.list_clues_for_session_window(
                session_id, window["start_ts"], window["end_ts"]
            )
        except Exception as exc:
            logger.warning("对话批注窗口线索查询失败（跳过）: %s", exc)
            return
        trigger = dialog_annotate.pick_trigger_clue(clues)
        if trigger is None:
            # 普通窗口（窗口内无线索）或窗口内线索都已有批注：不调模型、不产生费用。
            return
        key = dialog_annotate.window_key(session_id, window["start_ts"])
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            keys = list(session.get("annotated_windows") or [])
            if key in keys:
                return
            keys.append(key)
            session["annotated_windows"] = keys[-20:]
        clue_id = str(trigger.get("clue_id"))
        window = dict(window)
        window["clue_id"] = clue_id
        # 合同 §1.3：批注只解释——把主判方向/等级带给批注（risk 字段后端强制覆盖）。
        window["risk_dir"] = str(trigger.get("risk_dir") or "none")
        window["level"] = trigger.get("level")
        lines = dialog_annotate.dialogue_lines(entries, window)
        if not lines:
            lines = [
                {"idx": index + 1, "text": str(item.get("text") or "")}
                for index, item in enumerate(candidates)
                if str(item.get("text") or "").strip()
            ]
        # 先落 pending（卡片显示「AI 批注中…」），再后台调 7B，不阻塞 finalize。
        self._write_clue_annotation(clue_id, dialog_annotate.pending_annotation(window))
        thread = threading.Thread(
            target=self._run_dialog_annotation,
            args=(clue_id, lines, window),
            name="dialog-annotation-%s" % clue_id,
            daemon=True,
        )
        thread.start()
        _latency_log(
            "dialog_annotation_schedule",
            session=session_id,
            clue=clue_id,
            lines=len(lines),
        )

    def _write_clue_annotation(self, clue_id: str, annotation: Dict[str, Any]) -> None:
        """把批注合并写回 explain（只动 explain 字段，不动判级/推送/签收）。"""
        try:
            explain = self.db.get_clue_explain(clue_id)
        except Exception as exc:
            logger.warning("对话批注读取 explain 失败 clue=%s: %s", clue_id, exc)
            return
        if explain is None:
            return
        merged = dialog_annotate.merge_annotation(explain, annotation)
        # 合同 §1.4：AI 不可用时补 explain 标记（只动 explain，不改判级字段）。
        # 判级 P0 §1.3：4B 兜底成功（valid=True）时不算 AI 不可用，不得隐藏 03 AI 判级。
        if (
            isinstance(annotation, dict)
            and annotation.get("ai_unavailable")
            and not annotation.get("valid")
        ):
            merged = self._mark_ai_unavailable(
                merged, error=str(annotation.get("error") or "AI 不可用")
            )
        try:
            self.db.update_clue_explain(clue_id, merged)
        except Exception as exc:
            logger.warning("对话批注写回 explain 失败 clue=%s: %s", clue_id, exc)

    def _run_dialog_annotation(
        self, clue_id: str, lines: List[Dict[str, Any]], window: Dict[str, Any]
    ) -> None:
        """后台 7B 批注 + 4B 兜底（判级 P0 §1.3）：失败/超时静默降级，不影响判级。"""
        fallback_client = getattr(self, "llm_secondary", None)
        fallback_model_name = (
            str(getattr(fallback_client, "model", "") or "").strip()
            or "qwen3-4b-awq"
        )
        try:
            annotation = dialog_annotate.annotate_dialog(
                self.llm,
                lines,
                window,
                timeout_s=dialog_annotate.DEFAULT_TIMEOUT_S,
                model_name=str(getattr(self.llm, "model", "") or ""),
                risk_dir=str((window or {}).get("risk_dir") or ""),
                fallback_client=fallback_client,
                fallback_model_name=fallback_model_name,
            )
        except Exception as exc:  # annotate_dialog 内部已兜底，这里防御未知异常
            logger.warning("对话批注异常 clue=%s: %s", clue_id, exc)
            annotation = dialog_annotate.failed_annotation(
                window, error="%s" % exc, ai_unavailable=True
            )
        # 只解释（合同 §1.3）：批注永远带 role，且不产生独立方向。
        if isinstance(annotation, dict) and not annotation.get("role"):
            annotation["role"] = getattr(
                dialog_annotate, "ROLE_EXPLAIN_ONLY", "explain_only"
            )
        self._write_clue_annotation(clue_id, annotation)
        if annotation.get("valid"):
            logger.info(
                "对话批注完成 clue=%s lines=%d latency_ms=%s",
                clue_id,
                len(annotation.get("lines") or []),
                (annotation.get("model") or {}).get("latency_ms"),
            )
        else:
            logger.warning(
                "对话批注失败/无效 clue=%s error=%s",
                clue_id,
                annotation.get("error") or "",
            )

    def _finalize_candidate(
        self,
        session_id: str,
        target: Dict[str, Any],
        entries: List[Dict[str, Any]],
        emotion_hits: List[Any],
        last_emit_ms: int,
        last_emit_text: str = "",
    ) -> Tuple[int, str]:
        """处理一条候选句；返回 (更新后的“上次出线索时间”, “上次出线索原文”)。

        冷却只压「同一句/近同句」的重复线索：同会话不同的下一条句子仍可出线索，
        避免 L1 快通道把随后 60s 内其它句子的 L2/L3 线索一起压掉。
        """
        moment = time.time()
        now_value = int(moment * 1000)
        window_ms = self._effective_window_ms()
        ts = int(target.get("ts") or now_value)
        node_id = str(target.get("node_id") or "")
        text = str(target.get("text") or "")
        room = target.get("room")
        cfg = self._grading_cfg()
        prev_n = max(0, int(getattr(cfg, "context_prev", 2) or 2))
        next_n = max(0, int(getattr(cfg, "context_next", 2) or 2))
        # 服务可用性（合同 §8）：LLM 关闭走规则-only；ASR 关闭无转写证据封顶 L2。
        llm_enabled = self._module_enabled("llm")
        rules_only = (not llm_enabled) or self._rules_only()
        asr_available = self._module_enabled("asr")
        asr_source_value = str(target.get("asr_source") or "")
        transcript_evidence = asr_source_value not in (
            "trigger_fallback",
            "asr_unavailable",
            "none",
            "",
        )

        # 场景不再机械粘滞短路：所有句子进模型；窗口场景只作 prompt 先验。
        sticky_scene = self._scene_read_sticky(session_id, ts, window_ms)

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
        if self._skip_center_transcript_write():
            # 中心停写 transcripts 时，DB 可能落后于本进程已处理的句子：
            # 用内存缓冲补齐上下文（只补缺，不改线索逻辑/等级）。
            ordered = self._merge_context_memory(ordered, entries, ts, window_ms)
        ordered = self._ensure_current_entry(ordered, ts, text)
        selected = grading_context.select_context_ordered(
            ordered, ts, text, prev_n, next_n, window_ms
        )
        window_coverage = dict(selected.get("window_coverage") or {})
        context_refs = grading_context.build_context_refs(selected)
        if not context_refs and text:
            context_refs = [{"role": "current", "ts": ts, "text": text[:300]}]

        payload = {
            "transcript": text,
            "ts": ts,
            "prior_scene": sticky_scene,
            # 时间/季节不进 prompt（产品要求：脱离判级）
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
            "acoustic_channel": target.get("acoustic_channel"),
            # 黑话只做展示注释，不进入语义 prompt
        }
        review_started = time.monotonic()
        if llm_enabled:
            review = self._context_semantic_review(payload)
        else:
            # LLM 关闭（合同 §8）：不进入慢路径 LLM 调用，直接用规则-only 审查结果。
            review = self._llm_unavailable_review("LLM 服务未启用（规则-only 降级）")
        _latency_log(
            "slow_path_review",
            session=session_id,
            node=node_id,
            review_ms=(time.monotonic() - review_started) * 1000.0,
            available=bool(review.get("available", True)),
            semantic=str(review.get("semantic") or ""),
        )
        # 判级口径统一 A（2026-12-18，Lead 集成补丁）：LLM「不可达」与「关闭」同属
        # 无模型证据。场景判定来自 7B，两种情况都不应启用场景门控，否则同一条话会
        # 在 text/audio（不可达）与规则-only（关闭）之间出现「出/不出线索」差异。
        review_available = bool(review.get("available", True))
        scene_llm_enabled = bool(llm_enabled and review_available)
        raw_semantic = review.get("semantic") or grading_context.SEMANTIC_UNCERTAIN
        context_texts = [
            str(item.get("text") or "")
            for item in ((selected.get("prev") or []) + (selected.get("next") or []))
        ]
        # 2026-12-22 语义换说法通道：7B+4B 一致（或 4B 证据门升级）且引用可核验时，
        # 允许不依赖原文危险词；仅这类线索后续封顶 L2，交人工复核；关键词兜底仍优先。
        paraphrase_evidence = grading_context.semantic_paraphrase_evidence_ok(
            review, text, context_texts
        )
        # 代码侧兜底：原文没有危险词时，禁止 real_risk（防 LLM 幻觉）
        semantic = grading_context.guard_semantic(
            raw_semantic,
            text,
            context_texts,
            allow_semantic_evidence=paraphrase_evidence,
        )
        paraphrase_haystack = " ".join([text] + context_texts)
        semantic_paraphrase_used = bool(
            paraphrase_evidence
            and semantic == grading_context.SEMANTIC_REAL_RISK
            and not grading_context.has_risk_words(paraphrase_haystack)
        )
        # 判级 P0 §1.1：4B 证据门升级只证明「引用+方向」齐备，仍需过原文危险词/否定/假设兜底；
        # 4B 单独升级且被 guard_semantic 降级时，后续 v2/冲突选源也必须按降级后的语义走，
        # 否则 raw_semantic 会把无危险词句重新判成 L2/L3（A03/A04/N45 误报根源）。
        if review.get("four_b_escalated") and semantic != raw_semantic:
            raw_semantic = semantic
        # P1-2/3/5：同一 7B 调用返回场景；excluded 不建线索，exception 需明确风险+证据。
        scene_block = review.get("scene") if isinstance(review, dict) else None
        if not isinstance(scene_block, dict):
            scene_block = grading_context.scene_from_review(review)
        scene_block = self._scene_apply_hint(
            dict(scene_block), text, node_id=node_id, room=room
        )
        # 场景门控依赖 LLM（场景判定来自 7B）：LLM 关闭时粘滞场景不生效，
        # excluded/exception 不再丢弃线索，改由 decide_rules_only 降级为护栏（合同 §8）。
        sticky_scene = (
            self._scene_read_sticky(session_id, ts, window_ms) if scene_llm_enabled else {}
        )
        if scene_llm_enabled and scene_block.get("state") == "unknown" and sticky_scene:
            # 粘滞只保留给 unknown（无把握/模型失败）兜底。
            scene_block = dict(sticky_scene)
        # 后置强制覆盖：模型/粘滞判 excluded，但目标句有现场危险/第一人称威胁/硬信号 → 强制改判。
        if scene_block.get("state") == "excluded":
            override = grading_context.scene_override_from_text(
                text, node_id=node_id, room=room
            )
            if override:
                scene_block = override
        if scene_llm_enabled and scene_block.get("state") != "unknown":
            self._scene_write_sticky(session_id, ts, scene_block)
        scene_block = grading_context.build_scene(
            scene_block.get("state"),
            scene_block.get("kind"),
            scene_block.get("reason"),
            scene_block.get("confidence"),
        )
        target["_scene"] = dict(scene_block)
        # 判级运行时（2026-12-17 合同 §1.2）：演示规则包（非 prod）下影视场景不再直接
        # 丢弃线索，改由护栏判级——media=true → L3 灰卡留档（explain.scene 仍标 excluded）、
        # media=false → 误报 L1（演示「坏规则」）；prod 保持「场景外不出线索」不变。
        runtime_state = _runtime_grading_state()
        runtime_pack = str(
            runtime_state.get("rule_pack") or grading_runtime.DEFAULT_RULE_PACK
        )
        scene_excluded_media = bool(
            scene_llm_enabled
            and not target.get("hard_clue_id")
            and scene_block.get("state") == "excluded"
            and str(scene_block.get("kind") or "") == "media"
            and runtime_pack != grading_runtime.DEFAULT_RULE_PACK
        )
        # 合同 §1.3：转述/引用封顶（demo_bug=3 / demo_fixed=2，默认 2）。
        runtime_reported_max = _runtime_reported_max_level_from(runtime_state)
        # 真实配置故障标志（仅 demo_bug 的坏规则包会命中）：
        # - 媒体护栏未加载 + 影视场景 → 硬信号按 L1（真实配置故障，非按句强制）；
        # - quotation 护栏关闭 → 让显式转述标记继续触发错误的 reported_max_level。
        runtime_guards = runtime_state.get("guards") if isinstance(runtime_state, dict) else {}
        runtime_guards = runtime_guards if isinstance(runtime_guards, dict) else {}
        media_guard_off = runtime_guards.get("media") is False
        quotation_guard_off = runtime_guards.get("quotation") is False
        media_guard_fault = bool(scene_excluded_media and media_guard_off)
        if (
            scene_llm_enabled
            and
            scene_block.get("state") == "excluded"
            and not target.get("hard_clue_id")
            and not scene_excluded_media
        ):
            self._mark_scene_excluded(node_id, ts, text)
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=None,
                score=0,
                suggestion="场景外（%s）：不判级、不出线索、不推送"
                % str(scene_block.get("kind") or "other"),
            )
            return last_emit_ms, last_emit_text
        if scene_llm_enabled and scene_block.get("state") == "exception" and not self._scene_exception_clear(
            review, semantic
        ):
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=None,
                score=0,
                suggestion="可判场景（%s）无明确风险+证据：不出线索"
                % str(scene_block.get("kind") or "exception"),
            )
            return last_emit_ms, last_emit_text
        sustained = grading_context.sustained_emotion_hit(emotion_hits, ts, window_ms)
        scene = target.get("scene") or {}
        # 目标句威胁命中 + 直接威胁门（B-001 兜底与 ExplainV1 共用同一份判定）
        gate_info = self._threat_gate_for_text(text)
        gate = gate_info.get("gate")
        factors = {
            "semantic": semantic,
            # 硬信号 = 快通道当前句门命中（直接威胁也走 hard_terms，慢路径不再回头取 state）
            "hard_signal": bool(target.get("hard_terms")),
            "acoustic": bool(target.get("acoustic_hit")),
            "acoustic_strong": bool(target.get("acoustic_strong")),
            "sustained_emotion": sustained,
            "soft_word": bool(target.get("keyword_hits")),
            # 方式/计划证据：只有 calibrated 档位计分（hand 档权重 0，行为不变）
            "plan": grading_context.plan_evidence(text),
            "llm_available": bool(review.get("available", True)),
            # 语境兜底使用目标句原文（影视/转述）
            "target_text": text,
            # 黑话/时间/季节不参与判级
        }
        profile = str(getattr(cfg, "profile", "hand") or "hand")
        level, score, caps, trace = grading_context.score_and_level(factors, profile)
        # 换说法（无关键词）命中只到 L2：给人工复核留口，不直接抬 L1。
        if semantic_paraphrase_used and level == grading_context.LEVEL_L1:
            level = grading_context.LEVEL_L2
            caps = list(caps or []) + [
                "语义换说法命中（无关键词）：最高 L2，待人工复核"
            ]
            trace.setdefault("semantic_paraphrase", []).append(
                {"capped_from": "L1", "level": level}
            )
        trace["window_coverage"] = dict(window_coverage)
        # P0-1 条件化「想死」：单句无手段/时间/告别 → L3 留档；+隐瞒 → L2；
        # 强条件（手段/时间/告别）由快通道毫秒级 L1 或原规则处理，这里不抬级。
        conditional_flags = threat_lexicon.conditional_self_harm_flags(text)
        conditional_no_strong = False
        if conditional_flags and conditional_flags.get("first_person"):
            gate_guarded = bool(gate is not None and any(gate.guards.values()))
            if not gate_guarded and not conditional_flags.get("strong"):
                level, conditional_caps = grading_context.conditional_self_harm_level(
                    level, conditional_flags, semantic
                )
                if conditional_caps:
                    caps = list(caps or []) + conditional_caps
                    trace.setdefault("conditional_self_harm", []).append(
                        {
                            "level": level,
                            "conceal": bool(conditional_flags.get("conceal")),
                        }
                    )
                conditional_no_strong = True
        # P0-2：窗口合并改为 finalize 独立分析并产出「合并卡」（不在此处抬单条等级）。
        merged_from: List[Any] = []
        merged_level_before: Optional[int] = None
        # 影子档位：只算不推，写日志用于线上对比（默认关闭）
        shadow_profile = str(getattr(cfg, "shadow_profile", "") or "").strip()
        if shadow_profile and shadow_profile != profile:
            try:
                s_level, s_score, _s_caps, s_trace = grading_context.score_and_level(
                    factors, shadow_profile
                )
                s_score = int(s_score or 0)
                s_level_out = s_level
                try:
                    with _SHADOW_LOCK:
                        with open(_SHADOW_PATH, "a", encoding="utf-8") as handle:
                            handle.write(
                                json.dumps(
                                    {
                                        "ts": int(ts),
                                        "node_id": node_id,
                                        "text": text[:120],
                                        "hand": {"level": level, "score": int(score or 0)},
                                        "shadow": {
                                            "level": s_level_out,
                                            "score": int(s_score or 0),
                                            "profile": shadow_profile,
                                        },
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            )
                except OSError:
                    pass
            except Exception as exc:  # 影子失败绝不影响主流程
                logger.debug("shadow 判级失败: %s", exc)
        # 方案 B：目标句明确威胁/自伤，但总分只有 45（L3）或不到 20 时，兜底到 L2。
        floor = grading_context.target_risk_floor(semantic, text, context_texts)
        # P0-1：条件化「想死」单独/隐瞒场景不走目标句 L2 兜底（按 L3/L2 口径执行）。
        if (
            not conditional_no_strong
            and floor is not None
            and (level is None or int(level) > int(floor))
        ):
            level = int(floor)
            score = max(int(score or 0), 55)
            caps = list(caps or []) + ["目标句明确风险，L2 兜底"]
            trace.setdefault("target_floor", []).append(
                {"level": floor, "reason": "目标句明确威胁/自伤，排除正常场景后 L2 兜底"}
            )
        # 同词三境规则兜底（B-001，review 23:15 修正）：封顶只看命中短语所在句/±15 字窗口；
        # 真实威胁不因影视/转述降级（保底 L2），影视/梦境 → L3，引用/转述 → L2。
        level, context_guard_caps, context_cap_mode = grading_context.apply_context_guard_cap(
            level, text, semantic
        )
        if context_guard_caps:
            caps = list(caps or []) + context_guard_caps
            trace.setdefault("context_guard_cap", []).append(
                {"mode": context_cap_mode, "level": level}
            )
        # B-001 验收 6.2：挑衅/犹豫语气 + 明确第一/第二人称威胁不直通 L1；
        # 保底 L2 放在封顶之后计算，保证 hedge 的 floor_l2 不会被 L3 封顶覆盖。
        if (
            gate is not None
            and gate.hedge
            and gate.first_person
            and gate.target
            and not any(gate.guards.values())
            and (level is None or int(level) > grading_context.LEVEL_L2)
        ):
            level = grading_context.LEVEL_L2
            score = max(int(score or 0), 55)
            caps = list(caps or []) + [
                "挑衅/犹豫语气（hedge）+ 明确威胁：慢通道保底 L2（留档）"
            ]
            trace.setdefault("hedge_floor", []).append({"level": level})
        risk_dir = self._resolve_context_risk_dir(review, target)
        review_reason = str(review.get("reason") or "")
        # KWS 单路命中：不判 L1；AI real_risk + 有效引用 + confidence>=min 才出 L2。
        kws_evidence = bool(target.get("kws_only_terms"))
        # ASR 关闭且只有 KWS/AED 事件（无转写证据）时，模型无法给出原文引用，
        # 不走「AI 复核门槛」，改由规则判级封顶 L2（合同 §8/§9）。
        # 判级口径统一 A（2026-12-18，Lead 集成补丁）：LLM 服务「不可达」与「关闭」
        # 属于同一降级（无模型证据），必须走同一规则-only 裁决分支，否则同一条话
        # 在 text/audio（LLM 不可达）与规则-only（LLM 关）下四要素会不一致。
        use_rules_decision = bool(
            rules_only or not review_available or (kws_evidence and not asr_available)
        )
        kws_valid = False
        kws_confidence = _safe_confidence(review.get("confidence"))
        if kws_evidence and not use_rules_decision:
            kws_cfg = getattr(cfg, "kws_only", None)
            min_confidence = float(getattr(kws_cfg, "min_confidence", 0.6) or 0.6)
            kws_quote = str(review.get("quote") or "").strip()
            kws_quote_valid = (
                bool(review.get("quote_valid"))
                and bool(kws_quote)
                # 无 ASR（text=trigger）时引用只能来自 trigger 本身，不能当作转写证据。
                and str(target.get("asr_source") or "") != "trigger_fallback"
            )
            kws_valid = bool(
                raw_semantic == grading_context.SEMANTIC_REAL_RISK
                and kws_quote_valid
                and kws_confidence is not None
                and kws_confidence >= min_confidence
            )
            _record_kws_only_decision(
                event_id=str(target.get("event_id") or ""),
                node_id=node_id,
                words=list(target.get("kws_only_terms") or []),
                asr_source=str(target.get("asr_source") or ""),
                semantic=raw_semantic,
                confidence=kws_confidence,
                quote_valid=kws_quote_valid,
                action="l2_review" if kws_valid else "dropped",
                reason=(
                    "KWS 单路复核通过，降级 L2 待复核"
                    if kws_valid
                    else "KWS 单路复核未通过（非 real_risk/无有效引用/低置信）"
                ),
            )
            if not kws_valid:
                self._record_context_review(
                    session_id,
                    target,
                    review=review,
                    level=None,
                    score=0,
                    suggestion="KWS 单路命中，AI 未给出 real_risk+有效引用+置信≥%.1f：不出线索"
                    % min_confidence,
                )
                return last_emit_ms, last_emit_text
            level = grading_context.LEVEL_L2
            score = max(int(score or 0), 55)
            caps = list(caps or []) + [
                "KWS 单路命中，无转写证据，已降级复核（L2）"
            ]
            trace.setdefault("kws_only", []).append(
                {
                    "level": level,
                    "confidence": kws_confidence,
                    "words": list(target.get("kws_only_terms") or []),
                }
            )
            # KWS-only 的 AI real_risk 不受“原文危险词”守卫改写，但只允许 L2。
            semantic = raw_semantic
            review_reason = "KWS 单路命中，无转写证据，已降级复核"
        elif kws_evidence:
            # 规则判级（LLM 关闭 / ASR 关闭无转写证据）：KWS/AED 单路不再要求 AI 复核，交
            # decide_rules_only 按「无转写证据 → 最高 L2」判级（合同 §8/§9）。
            kws_valid = True
            _record_kws_only_decision(
                event_id=str(target.get("event_id") or ""),
                node_id=node_id,
                words=list(target.get("kws_only_terms") or []),
                asr_source=asr_source_value,
                confidence=None,
                action="l2_review",
                reason="规则-only：KWS/AED 单路命中（无转写证据），最高 L2",
            )
        # P2：模型对越狱/违禁品/串供常判 uncertain；明确第一人称/计划语境时按 L3 留档，
        # 避免新风险方向全部漏出（不抬 L1/L2，不伪造预谋）。
        strong_dir = grading_context.risk_dir_strong_rule(text)
        if (
            not target.get("hard_clue_id")
            and level is None
            and strong_dir in ("escape", "contraband", "collusion")
            and scene_block.get("state") != "excluded"
        ):
            level = grading.LEVEL_L3
            score = max(int(score or 0), 20)
            risk_dir = strong_dir
            caps = list(caps or []) + [
                "新风险方向规则留档：%s（模型未明确判风险）" % strong_dir
            ]
            trace.setdefault("risk_rule_floor", []).append(
                {"level": level, "risk_dir": strong_dir}
            )

        # S1 标准 v2：慢通道新线索按可观察条件判级；score 仅作证据权重。
        v2_confidence = _safe_confidence(review.get("confidence"))
        v2_review = dict(review or {})
        onsite_phrase = grading_context.onsite_danger_phrase(text)
        if onsite_phrase and str((scene_block or {}).get("state") or "") == "in_scope":
            # 现场危险由目标句自身作证；不采用模型误引用的上一句影视台词。
            v2_review["quote"] = onsite_phrase
            v2_review["quote_valid"] = True
            v2_confidence = max(v2_confidence or 0.0, 0.8)
        v2_strength = grading_context.confidence_strength(v2_confidence)
        # P1 冲突/规则兜底多方向（合同 §1.4/§1.5）的运行期结果。
        v2: Optional[Dict[str, Any]] = None
        rule_risk_dirs: List[str] = []
        risk_ambiguous = False
        source_conflict_block: Optional[Dict[str, Any]] = None
        # 规则侧裁决（修复 A/B）：规则-only 决策结果，供冲突选源取「规则侧等级」与护栏封顶。
        rule_side_decision: Optional[Dict[str, Any]] = None
        # explain.guards 追加项（修复 C：否定扩窗命中写 guards.negation=true）。
        explain_guards: Dict[str, Any] = dict(gate_info.get("guards") or {})
        if not target.get("hard_clue_id") and (not kws_evidence or use_rules_decision):
            review_quote = str(v2_review.get("quote") or "")
            # 演示规则包下影视场景改由护栏判级：判级入参按 in_scope，explain.scene 仍标 excluded。
            scene_state = (
                "in_scope"
                if scene_excluded_media
                else str((scene_block or {}).get("state") or "in_scope")
            )
            if use_rules_decision:
                # 规则-only（合同 §9）：先补规则侧的「原文引用」，四要素一致门才有据可查。
                rule_quote = ""
                if gate_info.get("hit") is not None:
                    rule_quote = str(gate_info["hit"].term or "")
                elif onsite_phrase:
                    rule_quote = str(onsite_phrase)
                elif target.get("hard_terms"):
                    rule_quote = str((target.get("hard_terms") or [""])[0] or "")
                elif target.get("threat_terms"):
                    rule_quote = str((target.get("threat_terms") or [""])[0] or "")
                v2_review["quote"] = rule_quote
                v2_review["quote_valid"] = bool(rule_quote and rule_quote in text)
                # hard_signal 只认「L1 级硬信号」（8 条生死硬信号/条件化想死/直接威胁）；
                # 弱硬信号词（弄死你被 hedge 门拦下、活着没意思）由 threat_word/vague 覆盖。
                fast_hard_terms = [
                    str(term)
                    for term in (target.get("hard_terms") or [])
                    if threat_lexicon.is_l1_fast_signal(term)
                ]
                kws_fast_terms = [
                    str(term)
                    for term in (target.get("kws_only_terms") or [])
                    if threat_lexicon.is_l1_fast_signal(term)
                ]
                rule_direct = bool(gate is not None and gate.passed)
                if not rule_direct:
                    rule_direct = grading.detect_direct_threat(text) is not None
                onsite_flag = grading_context.onsite_danger_from_text(text)
                # 第三人称「他」是现场目击（与 decide_level_v2 同口径）：现场危险/直接威胁
                # 语境下不按引用/转述护栏封 L1；引述（quote/past）仍保留为转述护栏。
                rules_guards = dict(gate_info.get("guards") or {})
                if onsite_flag or rule_direct:
                    rules_guards.pop("third_person", None)
                # 修复 C：否定扩窗命中 → guards.negation=true（explain 可见，且参与护栏封顶）。
                negation_info = grading_context.negation_guard_for(text)
                if negation_info.get("hit"):
                    rules_guards["negation"] = True
                    explain_guards["negation"] = True
                    trace.setdefault("negation_guard", []).append(dict(negation_info))
                v2 = grading_context.decide_rules_only(
                    target_text=text,
                    evidence_in_transcript=transcript_evidence,
                    quote_valid=bool(v2_review.get("quote_valid")),
                    hard_signal=bool(fast_hard_terms or kws_fast_terms),
                    direct_threat=rule_direct,
                    onsite_danger=onsite_flag,
                    guards=rules_guards,
                    scene_state=scene_state,
                    acoustic_hit=bool(target.get("acoustic_hit")),
                    acoustic_strong=bool(target.get("acoustic_strong")),
                    sustained_emotion=bool(sustained),
                    soft_word=bool(target.get("keyword_hits")),
                    kws_only=bool(kws_evidence),
                    asr_available=asr_available,
                    reported_max_level=runtime_reported_max,
                    quotation_guard_disabled=quotation_guard_off,
                )
                rule_side_decision = v2
                # P1 规则兜底多方向（合同 §1.5）：规则方向作主方向；歧义只标待复核。
                rule_risk_dirs = [
                    str(item)
                    for item in (v2.get("risk_dirs") or [])
                    if str(item) in grading.RISK_DIRS and str(item) != "none"
                ]
                v2_risk_dir = str(v2.get("risk_dir") or "none")
                if v2_risk_dir in grading.RISK_DIRS and v2_risk_dir != "none":
                    risk_dir = v2_risk_dir
                risk_ambiguous = bool(v2.get("risk_ambiguous"))
                if risk_ambiguous:
                    trace["risk_ambiguous"] = True
            else:
                v2 = grading_context.decide_level_v2(
                    semantic=semantic,
                    raw_semantic=raw_semantic,
                    confidence=v2_confidence,
                    quote_valid=bool(v2_review.get("quote_valid")),
                    evidence_in_transcript=bool(review_quote and review_quote in text),
                    target_text=text,
                    context_texts=context_texts,
                    guards=gate_info.get("guards"),
                    plan=bool(review.get("plan")) or bool(factors.get("plan")),
                    hard_signal=bool(target.get("hard_terms")),
                    acoustic_strong=bool(target.get("acoustic_strong")),
                    scene_state=scene_state,
                    kws_only=False,
                    ai_available=bool(review.get("available", True)),
                    reported_max_level=runtime_reported_max,
                    media_guard_fault=media_guard_fault,
                    quotation_guard_disabled=quotation_guard_off,
                )
            level = v2["level"]
            caps = list(v2["caps"])
            v2_strength = v2["confidence_strength"]
            trace["level"] = level
            trace["caps"] = list(caps)
            trace["standard_v2"] = {
                "level": level,
                "confidence": v2.get("confidence"),
                "confidence_strength": v2["confidence_strength"],
                "observable": v2.get("observable"),
                "standard_version": (
                    str(v2.get("standard_version") or grading_context.STANDARD_VERSION)
                    if rules_only
                    else grading_context.STANDARD_VERSION
                ),
            }
        # 合同 §8：ASR 关闭 → 无转写证据，KWS/AED 最高 L2（规则-only/LLM 同口径）。
        level, degrade_caps = grading_context.cap_level_by_degradation(
            level,
            asr_available=asr_available,
            kws_available=self._module_enabled("kws"),
            aed_available=self._module_enabled("aed"),
        )
        if degrade_caps:
            caps = list(caps or []) + list(degrade_caps)
            trace.setdefault("degradation", []).append(
                {"level": level, "caps": list(degrade_caps)}
            )
        # P0-1：单句「想死」无手段/时间/告别 → L3；带隐瞒 → L2；不被 v2 的 L2 覆盖。
        if conditional_no_strong and not target.get("hard_clue_id"):
            conditional_level = (
                grading_context.LEVEL_L2
                if conditional_flags.get("conceal")
                else grading_context.LEVEL_L3
            )
            if level != conditional_level:
                caps = list(caps or []) + [
                    "条件化「想死」：%s"
                    % ("隐瞒意图按 L2 留档" if conditional_flags.get("conceal") else "单句无手段/时间/告别，L3 留档")
                ]
            level = conditional_level
        review = v2_review

        # P1 冲突策略（合同 §1.4）：规则方向 vs 主判方向不一致时，按 grading.source_priority
        # 选源（默认 model；评测后按风险类型覆盖），冲突取更高等级方向，并记录两个来源。
        label_of = getattr(
            grading_context,
            "risk_label",
            lambda value: str(value or "none"),
        )
        rule_source_dir = grading_context.risk_dir_for_text(text)
        if rule_source_dir == "none":
            rule_source_dir = grading_context.risk_dir_strong_rule(text)
        model_source_dir = _normalize_risk_dir((review or {}).get("risk_dir"))
        if (
            not target.get("hard_clue_id")
            and level is not None
            and rule_source_dir not in ("", "none")
            and model_source_dir not in ("", "none")
            and rule_source_dir != model_source_dir
        ):
            # 修复 A（2026-12-17）：方向与等级分开取——
            # 方向按 grading.source_priority.<risk_dir>（缺省 model）；
            # 等级取两来源中更高风险者（数字更小），并受规则侧护栏/场景封顶约束。
            if rule_side_decision is None:
                # LLM 模式下 v2 是主判路等级，不能当 rule_level（否则等级选源覆盖 source_priority）；
                # 这里补一份规则-only 裁决取「规则侧等级」。
                rule_side_decision = grading_context.decide_rules_only(
                    target_text=text,
                    evidence_in_transcript=transcript_evidence,
                    quote_valid=bool((review or {}).get("quote_valid", True)),
                    hard_signal=bool(
                        [
                            str(term)
                            for term in (target.get("hard_terms") or [])
                            if threat_lexicon.is_l1_fast_signal(term)
                        ]
                    ),
                    direct_threat=bool(gate is not None and gate.passed)
                    or (grading.detect_direct_threat(text) is not None),
                    onsite_danger=grading_context.onsite_danger_from_text(text),
                    guards=dict(gate_info.get("guards") or {}),
                    scene_state=str((scene_block or {}).get("state") or "in_scope"),
                    soft_word=bool(target.get("keyword_hits")),
                    asr_available=asr_available,
                    reported_max_level=runtime_reported_max,
                    quotation_guard_disabled=quotation_guard_off,
                )
            rule_level: Optional[int] = rule_side_decision.get("level")
            rule_level_cap = rule_side_decision.get("rule_guard_cap")
            trace["rule_side_level"] = rule_level
            trace["rule_side_guard_cap"] = rule_level_cap
            resolver = getattr(grading_context, "resolve_source_conflict", None)
            if callable(resolver):
                try:
                    resolution = resolver(
                        rule_dir=rule_source_dir,
                        rule_level=rule_level,
                        model_dir=model_source_dir,
                        model_level=level,
                        priority=self._source_priority(),
                        level_cap=rule_level_cap,
                    )
                except TypeError:  # 兼容旧签名（无 level_cap 关键字）
                    resolution = resolver(
                        rule_dir=rule_source_dir,
                        rule_level=rule_level,
                        model_dir=model_source_dir,
                        model_level=level,
                        priority=self._source_priority(),
                    )
                if isinstance(resolution, dict) and resolution.get("conflict"):
                    chosen_dir = str(resolution.get("risk_dir") or risk_dir)
                    if chosen_dir in grading.RISK_DIRS and chosen_dir != "none":
                        risk_dir = chosen_dir
                    chosen_level = resolution.get("level")
                    if chosen_level is not None:
                        # 冲突时等级取两来源更高风险者，不跟随方向来源（修复 A）。
                        level = int(chosen_level)
                    chosen_source = (
                        "规则" if resolution.get("source") == "rule" else "主判"
                    )
                    level_source = str(resolution.get("level_source") or "")
                    level_text = (
                        "规则侧" if level_source == "rule"
                        else ("主判侧" if level_source == "model" else "护栏封顶")
                    )
                    caps = list(caps or []) + [
                        "规则/主判方向冲突：规则「%s」vs 主判「%s」，方向按%s取「%s」，等级取更高风险（%s）L%s"
                        % (
                            label_of(rule_source_dir),
                            label_of(model_source_dir),
                            chosen_source,
                            label_of(risk_dir),
                            level_text,
                            grading_context.level_label(level) or "-",
                        )
                    ]
                    trace["level"] = level
                    trace.setdefault("source_conflict", []).append(dict(resolution))
                    source_conflict_block = dict(resolution)

        # 判级口径统一 A（2026-12-18）：慢路径最终四要素由 decide() 裁决。
        # 说明：KWS 单路 / 条件化「想死」/ 目标句兜底 / 上下文护栏 / 方向冲突等入口特有
        # 输入仍在此处计算（保持既有回归口径），作为 precomputed 基础等级交给决策器；
        # 服务降级封顶、L1 quote cap、四要素一致门、多风险方向、标准理由/引用、口径盖章
        # 全部在 grading_decision 内完成。
        # 判级口径统一 A（Lead 集成补丁）：evidence_quote 归一为「与入口/模型来源无关」的
        # 原文子串——规则命中词 > 现场危险短语 > 硬信号词 > 威胁词 > 模型引用 > 整句原文。
        # 否则同一句在 text/audio（模型引用常为整句）与规则-only（规则命中词）之间引用不一致。
        canonical_quote = ""
        _quote_hit = gate_info.get("hit")
        if _quote_hit is not None:
            canonical_quote = str(getattr(_quote_hit, "term", "") or "")
        if not canonical_quote and onsite_phrase:
            canonical_quote = str(onsite_phrase)
        if not canonical_quote and target.get("hard_terms"):
            canonical_quote = str((target.get("hard_terms") or [""])[0] or "")
        if not canonical_quote and target.get("threat_terms"):
            canonical_quote = str((target.get("threat_terms") or [""])[0] or "")
        if not canonical_quote:
            canonical_quote = str(v2_review.get("quote") or "")
        if not canonical_quote or canonical_quote not in text:
            canonical_quote = text
        decision = grading_decision.decide(
            grading_decision.GradingInput(
                text=text,
                context=context_texts,
                hard_signal={
                    "matched": [str(item) for item in (target.get("hard_terms") or [])],
                    "bool": bool(target.get("hard_terms")),
                    "risk_dir": risk_dir,
                },
                model_review={
                    "semantic": semantic,
                    "raw_semantic": raw_semantic,
                    "confidence": v2_confidence,
                    "quote": str(v2_review.get("quote") or ""),
                    "quote_valid": bool(v2_review.get("quote_valid")),
                    "risk_dir": model_source_dir,
                    "plan": bool(factors.get("plan")),
                    "available": bool(review.get("available", True)),
                    "reason": review_reason,
                },
                scene=str((scene_block or {}).get("state") or "in_scope"),
                guards=dict(explain_guards),
                services={
                    "llm": llm_enabled,
                    "asr": asr_available,
                    "kws": self._module_enabled("kws"),
                    "aed": self._module_enabled("aed"),
                },
                evidence={
                    "quote": canonical_quote,
                    "quote_valid": bool(canonical_quote and canonical_quote in text),
                    "in_transcript": bool(transcript_evidence),
                    "hard_terms": [str(item) for item in (target.get("hard_terms") or [])],
                    "threat_terms": [
                        str(item) for item in (target.get("threat_terms") or [])
                    ],
                    "hard_signal": bool(target.get("hard_terms")),
                    "direct_threat": bool(gate is not None and gate.passed),
                    # 现场危险（正在发生+武器/暴力）属客观触发：无方向时归因 danger 而非 L3。
                    "onsite_danger": bool(onsite_phrase),
                    "acoustic": bool(target.get("acoustic_hit")),
                    "acoustic_strong": bool(target.get("acoustic_strong")),
                    "sustained": bool(sustained),
                    "soft_word": bool(target.get("keyword_hits")),
                    "plan": bool(factors.get("plan")),
                    # 语境规则兜底命中模式（fiction/quotation/threat/hypothetical）：
                    # decide() 用它在收口时对齐假设句护栏，并豁免真实威胁（threat）。
                    "context_cap_mode": context_cap_mode,
                    "kws_only": bool(kws_evidence),
                    "reported_max_level": runtime_reported_max,
                    "source_priority": self._source_priority(),
                    "rules_only": bool(rules_only),
                    "four_b_escalated": bool(review.get("four_b_escalated")),
                },
                merge_flag=bool(merged_from),
                raw={
                    "precomputed": {
                        "level": level,
                        "caps": list(caps or []),
                        "risk_dir": risk_dir,
                        "score": score,
                        "confidence": v2_confidence,
                        "confidence_strength": v2_strength,
                        "standard_v2": dict(trace.get("standard_v2") or {}),
                        "rules_only": bool(rules_only),
                        "risk_ambiguous": bool(risk_ambiguous),
                    },
                    "risk_dirs_extra": [
                        rule_source_dir,
                        model_source_dir,
                        *rule_risk_dirs,
                    ],
                },
            )
        )
        level_before_decision = level
        level = decision.level
        caps = list(decision.raw.get("caps") or [])
        risk_dir = decision.risk_dirs[0]
        evidence_quote = decision.evidence_quote
        reason_standard = decision.reason_standard
        consistency_block = dict(decision.raw.get("consistency") or {})
        consistency = str(consistency_block.get("consistency") or "ok")
        consistency_violations = [
            str(item) for item in (consistency_block.get("violations") or [])
        ]
        if level_before_decision != level:
            trace.setdefault("consistency_gate", []).append(
                {
                    "from": level_before_decision,
                    "to": level,
                    "violations": list(consistency_violations),
                }
            )
        trace["level"] = level
        trace["caps"] = list(caps)
        trace["policy_version"] = decision.policy_version
        trace["four_b_gate"] = review.get("four_b_gate")
        trace["four_b_escalated"] = bool(review.get("four_b_escalated"))
        trace["level_capped_reason"] = decision.level_capped_reason or None
        trace["decision"] = {
            "level": level,
            "risk_dirs": list(decision.risk_dirs),
            "confidence": decision.confidence,
            "rules_only": decision.rules_only,
            "precomputed": bool(decision.raw.get("precomputed")),
        }
        v2_strength = decision.confidence
        reason_model = str(review.get("reason") or "")
        reason_model_hidden = grading.reason_conflicts_with_risk_dir(reason_model, risk_dir)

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
            # 自动复核（best-effort）：上下文判定为转述/影视/玩笑/测试且无强声学时，
            # 把快通道 L1 标为「已复核」，避免误报一直挂在待复核队列。
            if (
                semantic in (
                    grading_context.SEMANTIC_REPORTED,
                    grading_context.SEMANTIC_FICTION,
                    grading_context.SEMANTIC_JOKE,
                    grading_context.SEMANTIC_TEST,
                )
                and not bool(target.get("acoustic_strong"))
            ):
                self._auto_review_hard_clue(
                    str(target.get("hard_clue_id") or ""),
                    semantic,
                    review_reason,
                )
            self._record_context_review(
                session_id, target, review=review, level=level, score=score, suggestion=suggestion
            )
            return last_emit_ms, last_emit_text

        if level is None:
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=None,
                score=score,
                suggestion="未达出线索门槛（%d 分），仅保留实时消息" % int(score),
            )
            return last_emit_ms, last_emit_text

        # F-002 硬约束：guards.quote_valid=false 不得 L1（模型编造/缺失引用 → L2 复核）。
        level, quote_capped = grading_context.cap_l1_by_quote(
            level, bool(review.get("quote_valid", True))
        )
        if quote_capped:
            caps = list(caps or []) + [
                "模型引用不可核验（quote_valid=false）：不得 L1，按 L2 复核"
            ]
            trace.setdefault("quote_cap", []).append({"level": level})

        # 同会话去重/冷却：30~60s 内同一句（或近同句）只出一条慢路径线索；
        # 不同句子互不压制（2026-12-14 真机验收：L1 快通道曾把后续 L2/L3 全部冷却掉）。
        cooldown_ms = max(0, int(getattr(cfg, "context_cooldown_s", 45) or 45)) * 1000
        if (
            cooldown_ms
            and last_emit_ms
            and now_value - last_emit_ms < cooldown_ms
            and grading_context.same_utterance(last_emit_text, text)
        ):
            self._record_context_review(
                session_id,
                target,
                review=review,
                level=level,
                score=score,
                suggestion="同一句 %d 秒冷却中，本轮不重复出线索" % int(cooldown_ms / 1000),
            )
            return last_emit_ms, last_emit_text

        # ---- ExplainV1（F-002）：慢通道运行时事实（guards/corrections/window/committee）落库 ----
        if gate is not None and not gate.passed:
            if gate.hedge:
                caps = list(caps or []) + [
                    "命中挑衅/犹豫语气（hedge）：不按直接威胁直通 L1，交慢通道复核"
                ]
            guard_names = [key for key, hit in (gate.guards or {}).items() if hit]
            if guard_names:
                caps = list(caps or []) + [
                    "命中语境守卫（%s）：不按直接威胁直通 L1" % "、".join(guard_names)
                ]
        quote_valid = bool(review.get("quote_valid", True))
        emotion_count = sum(
            1 for hit in emotion_hits if int(hit or 0) >= ts - window_ms
        )
        emotion_labels = sorted(
            {
                str((item.get("baseline") or {}).get("label") or "")
                for item in entries
                if item.get("baseline_hit") and int(item.get("ts") or 0) >= ts - window_ms
            }
            - {""}
        )
        soft_words = [
            str(hit.get("word") or "")
            for hit in (target.get("keyword_hits") or [])
            if isinstance(hit, dict) and str(hit.get("word") or "").strip()
        ]
        jargon = [
            str(match.get("term") or "")
            for match in (target.get("slang_matches") or [])
            if isinstance(match, dict)
        ]
        semantic_block = {
            "label": semantic,
            "model": str(review.get("primary_model") or ""),
            "evidence_quotes": [str(review.get("quote"))] if review.get("quote") else [],
            "reason": "" if reason_model_hidden else str(review.get("reason") or ""),
            "confidence": _safe_confidence(review.get("confidence")),
            "latency_ms": review.get("primary_latency_ms"),
            "available": bool(review.get("available", True)),
        }
        secondary_semantic = (
            grading_context.normalize_semantic(review.get("semantic_secondary"))
            if review.get("semantic_secondary")
            else ""
        )
        committee_block = {
            "model_4b": str(review.get("secondary_model") or ""),
            "label": secondary_semantic,
            "risk_dir": str(review.get("secondary_risk_dir") or "") or None,
            "evidence_gate": review.get("four_b_gate"),
            "escalated_by_4b": bool(review.get("four_b_escalated")),
            "risk_dir_source": review.get("risk_dir_source"),
            "reason": str(review.get("secondary_reason") or ""),
            "confidence": None,
            "latency_ms": review.get("secondary_latency_ms"),
            "disagreement": bool(review.get("disagreement")),
            "conservative_choice": (
                grading_context.level_label(level)
                if review.get("disagreement") and level is not None
                else None
            ),
        }
        fast_path_block = dict(gate_info["block"])
        fast_path_block["ai_called"] = True
        if kws_evidence and kws_valid:
            fast_path_block["evidence_source"] = "kws_only"
            fast_path_block["rule_id"] = "kws_review"
            fast_path_block["matched_phrase"] = (
                (target.get("kws_only_terms") or [None])[0]
            )
        corrections_block = grading_context.explain_corrections(
            capped_to=(
                level
                if level is not None
                and any(
                    ("封顶" in cap) or ("不得 L1" in cap) or ("最高 L3" in cap)
                    for cap in (caps or [])
                )
                else None
            ),
            floor_l2=any(
                ("保底 L2" in cap) or ("L2 兜底" in cap) for cap in (caps or [])
            ),
            cooldown=False,
            fast_path=False,
            ai_called=bool(review.get("available", True)),
            hard_signal_direct=bool(target.get("hard_terms")),
            merged=bool(merged_from),
        )
        explain = grading_context.build_explain_v1(
            trace_id=str(target.get("event_id") or ""),
            ts=ts,
            session_id=session_id,
            raw_text=text,
            grade=level,
            score=score,
            profile=profile,
            trace=trace,
            context=grading_context.explain_context(
                prev=selected.get("prev") or [],
                next_items=selected.get("next") or [],
                window_ms=window_ms,
                coverage=window_coverage,
                merged_from=merged_from,
                merged_into=None,
                merged_level_before=merged_level_before,
            ),
            semantic=semantic_block,
            committee=committee_block,
            factors=grading_context.explain_factors(
                hard_signal={
                    "rule_id": str(gate_info["block"].get("rule_id") or ""),
                    "matched": list(target.get("hard_terms") or []),
                    "risk_dir": risk_dir,
                },
                acoustic=list(target.get("acoustic_events") or []),
                emotion={
                    "sustained": bool(sustained),
                    "count": emotion_count,
                    "labels": emotion_labels,
                },
                soft_word=soft_words,
                plan=bool(factors.get("plan")),
                jargon=jargon,
            ),
            guards=explain_guards,
            quote_valid=quote_valid,
            corrections=corrections_block,
            measures=self._explain_measures_block(level),
            fast_path=fast_path_block,
            scene=scene_block,
            plan=bool(review.get("plan")),
            confidence=kws_confidence if kws_evidence else v2_confidence,
            confidence_strength=v2_strength,
            standard_version=(
                grading_context.RULES_ONLY_VERSION
                if rules_only
                else grading_context.STANDARD_VERSION
            ),
            rules_only=bool(rules_only),
            reason_standard=reason_standard,
            reason_model=reason_model,
            reason_model_hidden=reason_model_hidden,
            consistency=consistency,
            consistency_violations=consistency_violations,
            evidence_quote=evidence_quote,
            policy_version=grading_decision.POLICY_VERSION,
            level_capped_reason=decision.level_capped_reason,
            review_status="pending",
        )
        if kws_evidence:
            explain["kws_review"] = {
                "applied": bool(kws_valid),
                "reason": (
                    "KWS 单路命中，无转写证据，已降级复核"
                    if kws_valid
                    else "KWS 单路复核未通过，不出线索"
                ),
                "words": list(target.get("kws_only_terms") or []),
                "confidence": kws_confidence,
            }
            explain["corrections"]["kws_review"] = bool(kws_valid)
            if kws_valid:
                explain["measures"]["text"] = "KWS 单路命中，无转写证据，已降级复核"
        channel_block = acoustic_channel.explain_block(target.get("acoustic_channel"))
        if channel_block:
            explain["acoustic_channel"] = channel_block
        # 判级收口（合同 §1.4/§1.5）：冲突与规则歧义写进 explain，接口/大屏只渲染不推断。
        explain["risk_ambiguous"] = bool(risk_ambiguous)
        if source_conflict_block:
            explain["multi_source_conflict"] = True
            conflict_rule = dict(source_conflict_block.get("rule") or {})
            conflict_model = dict(source_conflict_block.get("model") or {})
            explain["source_conflict"] = {
                # 修复 A 契约（2026-12-17）：方向/等级分开取，扁平字段供接口/大屏直接渲染。
                "rule_dir": str(conflict_rule.get("risk_dir") or "none"),
                "model_dir": str(conflict_model.get("risk_dir") or "none"),
                "chosen_dir": str(source_conflict_block.get("risk_dir") or "none"),
                "rule_level": conflict_rule.get("level"),
                "model_level": conflict_model.get("level"),
                "chosen_level": source_conflict_block.get("level"),
                "priority": str(source_conflict_block.get("priority") or ""),
                "level_source": str(source_conflict_block.get("level_source") or ""),
                "guard_capped": bool(source_conflict_block.get("guard_capped")),
                # 兼容旧字段（旧线索/旧前端按嵌套结构渲染）。
                "rule": conflict_rule,
                "model": conflict_model,
                "chosen": str(source_conflict_block.get("source") or ""),
                "reason": str(source_conflict_block.get("reason") or ""),
            }
        # 修复 B（2026-12-17）：规则-only 非现场护栏封顶写入 explain，接口/大屏只渲染不推断。
        if bool(rules_only) and v2 is not None and v2.get("rule_guard_capped"):
            explain["rule_guard_capped"] = True
            explain["rule_guard_names"] = list(v2.get("rule_guard_names") or [])
            explain["rule_guard_cap"] = v2.get("rule_guard_cap")
        # 次方向候选：冲突双方 / 规则多方向都收进 explain.risk_dirs（主方向仍在前）。
        risk_dir_extra: List[str] = []
        for extra_dir in (rule_source_dir, model_source_dir, *rule_risk_dirs):
            value = str(extra_dir or "")
            if value in grading.RISK_DIRS and value != "none" and value not in risk_dir_extra:
                risk_dir_extra.append(value)

        # 判级运行时（合同 §1.2/§1.3）：规则包 / 护栏开关 / 转述封顶事实写 explain，
        # 接口与大屏只渲染不推断。active_rule_pack 取本轮判级时的运行时快照。
        explain = _stamp_grading_runtime(
            explain,
            state=runtime_state,
            reported_capped=bool(v2 and v2.get("reported_capped")),
            reported_cap_to=(v2 or {}).get("reported_cap_to"),
        )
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
            emotion_count=emotion_count,
            emotion_labels=emotion_labels,
            soft_words=soft_words,
            caps=caps,
            window_coverage=window_coverage,
            explain=explain,
            reason_standard=reason_standard,
            evidence_quote=evidence_quote,
            risk_dirs=decision.risk_dirs,
            policy_version=grading_decision.POLICY_VERSION,
            risk_bearing_override=(
                False if context_cap_mode == grading_context.CONTEXT_CAP_FICTION else None
            ),
            risk_dir_extra=risk_dir_extra,
        )
        with self._ctx_lock:
            session = self._ctx_session_locked(session_id)
            session["last_emit_ms"] = now_value
            session["last_emit_text"] = text
        if clue is not None:
            logger.info(
                "慢路径出线索 clue=%s level=%s score=%s semantic=%s caps=%s",
                clue.get("clue_id"), level, score, semantic, caps,
            )
        return now_value, text

    # -- 线索落库（快慢路径共用；不写三员投票，写 context_refs/grade_status/session_id/demo） --

    def _explain_measures_block(self, level: Optional[int]) -> Dict[str, Any]:
        """处置建议（颜色/推送/签收/复核/优先级）由等级 + 配置推导，前端不写死。"""
        push = getattr(self.config, "push", None)
        alarm = getattr(self.config, "alarm", None)
        return grading_context.explain_measures(
            level=level or grading.LEVEL_L3,
            push_enabled=bool(getattr(push, "enabled", True)),
            min_push_level=int(getattr(alarm, "min_level", grading.LEVEL_L1) or grading.LEVEL_L1),
            sign_timeout_sec=int(getattr(push, "l1_ack_timeout_s", 60) or 60),
            demo=self._demo_flag(),
        )

    @staticmethod
    def _threat_gate_for_text(text: str) -> Dict[str, Any]:
        """目标句的威胁命中 + 直接威胁门（explain.fast_path 与 guards 的数据源）。

        运行时护栏开关（grading_runtime.guards.media/quotation）在这一层统一覆盖
        guards：硬信号门 / 规则判级 / LLM 判级 / explain 用的是同一份生效守卫。
        """
        source = str(text or "")
        overrides = _runtime_guard_switches()
        first = threat_lexicon.first_threat_hit(source)
        if first is None:
            guards, applied = grading_context.apply_guard_overrides(
                threat_lexicon.text_guard_hits(source), overrides
            )
            return {
                "block": grading_context.explain_fast_path(),
                "guards": guards,
                "gate": None,
                "hit": None,
                "guard_overrides": applied,
            }
        gate = threat_lexicon.direct_threat_gate(source, first)
        guards, applied = grading_context.apply_guard_overrides(gate.guards, overrides)
        # GateResult 可变：同步生效守卫，避免 explain.fast_path 显示被关掉的守卫。
        gate.guards = dict(guards)
        conditions: Optional[Dict[str, Any]] = None
        if first.category == "assault":
            rule_id = "direct_threat"
            gate_result = "pass" if gate.passed else "fail"
            conditions = gate.to_dict()
        else:
            rule_id = "explicit_danger"
            gate_result = "not_applicable"
        return {
            "block": grading_context.explain_fast_path(
                matched_phrase=first.term,
                rule_id=rule_id,
                gate_result=gate_result,
                direct_threat_conditions=conditions,
                ai_called=False,
            ),
            "guards": guards,
            "gate": gate,
            "hit": first,
            "guard_overrides": applied,
        }

    @staticmethod
    def _window_message_refs(
        rows: List[Dict[str, Any]], entries: List[Dict[str, Any]]
    ) -> List[str]:
        """窗口行的消息引用（优先 event_id，缺省用 ts:<ms>），供 explain.context.merged_from。"""
        event_by_key: Dict[Any, str] = {}
        for item in entries or []:
            ref = str(item.get("event_id") or "")
            if ref:
                event_by_key[(item.get("ts"), str(item.get("text") or ""))] = ref
        refs: List[str] = []
        for row in rows or []:
            text = str(row.get("text") or "").strip()
            if not text:
                continue
            ts_value = row.get("ts")
            ref = event_by_key.get((ts_value, text)) or (
                "ts:%s" % ts_value if ts_value is not None else ""
            )
            if ref and ref not in refs:
                refs.append(ref)
        return refs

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
        emotion_count: int = 0,
        emotion_labels: Optional[List[str]] = None,
        soft_words: Optional[List[str]] = None,
        caps: Optional[List[str]] = None,
        window_coverage: Optional[Dict[str, Any]] = None,
        explain: Optional[Dict[str, Any]] = None,
        reason_standard: str = "",
        evidence_quote: str = "",
        risk_dirs: Optional[Sequence[Any]] = None,
        policy_version: str = "",
        risk_bearing_override: Optional[bool] = None,
        dispatch_push: bool = True,
        fast_channel: bool = False,
        risk_dir_extra: Optional[Sequence[Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        caps = list(caps or [])
        hard_terms = list(hard_terms or [])
        keyword_hits = list(keyword_hits or [])
        acoustic_events = list(acoustic_events or [])
        slang_matches = list(slang_matches or [])
        emotion_labels = [str(item) for item in (emotion_labels or []) if str(item or "").strip()]
        soft_words = [str(item) for item in (soft_words or []) if str(item or "").strip()]
        window_coverage = dict(window_coverage or {})
        explain = dict(explain) if isinstance(explain, dict) else None
        # 卡片降级标记（合同 §8/§9）：所有上下文线索出口统一注入能力/降级字段。
        explain = self._apply_service_markers(explain)
        if int(level) == grading.LEVEL_L1:
            explain = self._ensure_l1_ai_marker(explain)
        # 判级口径统一 A（2026-12-18）：所有 context 线索出口统一注入四要素/口径版本。
        # explain 是唯一读取源：接口/大屏只渲染，不自行推断。
        if isinstance(explain, dict):
            explain["policy_version"] = str(
                policy_version or grading_decision.POLICY_VERSION
            )
            explain["evidence_quote"] = str(
                evidence_quote or explain.get("evidence_quote") or ""
            )[:300]
            if reason_standard:
                explain["reason_standard"] = str(reason_standard)
        # P0 多风险（合同 §1.1）：explain.risk_dirs 主方向在前、去重、最多 3 个；
        # core.clues.risk_dir 保持不变；旧线索读取方按 [risk_dir] 回退（接口侧处理）。
        # 判级口径统一 A：Decision.risk_dirs 优先（决策器已按 source_priority/多方向算好）。
        if isinstance(explain, dict):
            dirs: List[str] = []
            for item in risk_dirs or ():
                value = str(item or "").strip().lower()
                if value in grading.RISK_DIRS and value not in dirs:
                    dirs.append(value)
            if not dirs:
                dirs = self._risk_dirs_for(risk_dir, text, risk_dir_extra)
            if dirs:
                explain["risk_dirs"] = list(dirs)
                explain["risk_labels"] = self._risk_labels_for(dirs)
        # 合同 §1.4：AI 不可用 → 隐藏模型理由 + 批注 failed（不伪造批注）。
        if isinstance(explain, dict) and not self._module_enabled("llm"):
            explain = self._mark_ai_unavailable(explain)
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
        if window_coverage:
            add(
                "context",
                "window_coverage",
                "上下文窗口 %s 秒：前 %d 句 / 后 %d 句，丢弃超窗 %d 句，退化单句=%s。"
                % (
                    window_coverage.get("window_s"),
                    int(window_coverage.get("prev_n") or 0),
                    int(window_coverage.get("next_n") or 0),
                    int(window_coverage.get("dropped_prev") or 0)
                    + int(window_coverage.get("dropped_next") or 0),
                    "是" if window_coverage.get("degraded_to_single") else "否",
                ),
                0.6,
            )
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
            if soft_words:
                add(
                    "text",
                    "keyword",
                    "转写命中软风险词「%s」，作为弱证据旁证（软词+%d 分，同一线索只计一次）。"
                    % ("、".join(soft_words[:6]), int(grading_context.WEIGHTS["soft_word"])),
                    0.55,
                )
            else:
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
                        "声学事件识别为「%s」（%s），置信度 %.2f，作为客观行为证据。"
                        % (
                            _ACOUSTIC_LABELS.get(
                                str(item.get("event") or ""), str(item.get("event") or "未知")
                            ),
                            str(item.get("event") or ""),
                            _safe_float(item.get("conf")),
                        ),
                        _safe_float(item.get("conf")),
                    )
            if sustained_emotion:
                add(
                    "acoustic",
                    "baseline_deviation",
                    "窗口内连续出现 %d 次情绪偏离（%s），达到持续情绪门槛，按证据计入 %d 分。"
                    % (
                        max(int(emotion_count), 0),
                        "、".join(emotion_labels) or "亢奋/低落",
                        int(grading_context.WEIGHTS["sustained_emotion"]),
                    ),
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
            def _factor_text(item: Dict[str, Any]) -> str:
                """因子文案：权重 + 具体命中内容（软词/情绪次数/硬信号/声学）。"""
                label = str(item.get("label") or "")
                weight = int(item.get("weight") or 0)
                extra = ""
                if label == "软风险词" and soft_words:
                    extra = "：" + "、".join(soft_words[:4])
                elif label == "持续情绪" and sustained_emotion:
                    extra = "：%d 次%s" % (
                        max(int(emotion_count), 0),
                        "、".join(emotion_labels) or "亢奋/低落",
                    )
                elif label == "硬信号" and hard_terms:
                    extra = "：" + "、".join(hard_terms[:4])
                elif label == "声学事件" and acoustic_events:
                    names = [
                        _ACOUSTIC_LABELS.get(str(x.get("event") or ""), str(x.get("event") or ""))
                        for x in acoustic_events[:3]
                        if isinstance(x, dict)
                    ]
                    extra = "：" + "、".join(item for item in names if item)
                return "%s%d%s" % (label, weight, extra)

            applied = " + ".join(
                _factor_text(item) for item in (trace.get("applied") or [])
            )
            add(
                "context",
                "context_trace",
                "证据分 %d/100（%s）；封顶：%s；等级：L%d。"
                % (int(score), applied or "无加权证据", "、".join(caps) or "无", int(level)),
                0.7,
            )
            chair_summary = grading_context.summarize(level, score, caps, trace)

        # 修复 B：卡片主理由用后端标准理由；模型理由只做 explain.reason_model 补充。
        if reason_standard:
            chair_summary = reason_standard

        confidence = (
            grading.CONFIDENCE_HIGH if int(level) == grading.LEVEL_L1
            else grading.CONFIDENCE_MEDIUM if int(level) == grading.LEVEL_L2
            else grading.CONFIDENCE_LOW
        )
        risk_bearing = 1 if (int(level) <= grading.LEVEL_L2 or semantic == grading_context.SEMANTIC_REAL_RISK) else 0
        if risk_bearing_override is not None:
            risk_bearing = 1 if risk_bearing_override else 0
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
            # F-002：统一解释对象（运行时事实落 core.clues.explain，读取时原样透传）
            "explain": explain,
        }
        try:
            stored = self.db.create_clue(clue, evidence[:12], [])
        except Exception as exc:
            logger.warning("上下文线索落库失败: %s", exc)
            return None
        if stored is not None:
            stored["is_conclusion"] = False
            # 合并卡（P0-2）等「并列留档」线索不重复推送，只落库给大屏并列展示。
            if dispatch_push:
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
        self._refresh_services()  # 每次判级前检查服务可用性（合同 §8）
        if not self._module_enabled("grading"):
            # grading 服务关闭（合同 §8）：只存不判；入口由 HTTP 层映射为 503。
            self._store_only(event, transcript)
            raise GradingUnavailable()
        # 判级 v3 分流：context 模式走快慢路径（快路径立即返回，慢路径后台 finalize）；
        # 其它模式（默认 per_utterance）行为与本改造前完全一致。
        if self.grading_mode() == "context":
            return self._run_context(event, transcript, audio_path)
        with self._run_lock:
            started = time.time()
            initial = self._prepare(event, transcript, audio_path)
            shadow_text = str(initial.get("transcript") or transcript or "")
            final = self._graph.invoke(initial)
            clue = final.get("clue")
            if not clue:
                if final.get("suppressed"):
                    # 黑话命中但语义正常：按契约返回「未生成线索」，不写库、不推送
                    self._submit_shadow_judge(
                        event=event,
                        session_id=self._context_session_id(event),
                        text=shadow_text,
                        immediate=None,
                    )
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
            self._submit_shadow_judge(
                event=event,
                session_id=self._context_session_id(event),
                text=shadow_text,
                immediate=clue,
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
