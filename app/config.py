"""中心服务配置加载：合并 config.yaml 与环境变量，产出强类型配置对象。"""
from __future__ import annotations

import copy
import logging
import os
import time
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # 本地校验环境可能没有 PyYAML；缺失时退化为“仅环境变量”模式
    import yaml  # type: ignore
except Exception:  # pragma: no cover - 依赖缺失时的兜底
    yaml = None

from app import threat_lexicon

ENV_PREFIX = "WSCF_"
DEFAULT_CONFIG_PATH = "config.yaml"

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 服务拆分（接口合同 §2/§8/§11）：服务清单、模块派生与降级标记
# ---------------------------------------------------------------------------
SERVICE_IDS = ("ingest", "kws", "aed", "asr", "emotion", "vector", "llm", "grading")
OPTIONAL_SERVICE_IDS = ("kws", "aed", "asr", "emotion", "vector", "llm")
ALWAYS_ON_SERVICE_IDS = ("ingest", "grading")
SERVICE_MODES = ("legacy", "split")
#: 关服务 -> 卡片标记（合同 §8；kws/aed 同一标记，输出时按标记去重）
SERVICE_CARD_MARKERS = {
    "llm": "规则判级（无 LLM）",
    "asr": "无转写证据",
    "emotion": "情绪未启用",
    "vector": "黑话未启用",
    "kws": "声学未启用",
    "aed": "声学未启用",
    "grading": "只存不判",
    "ingest": "服务不可用",
}
#: 服务 -> 判级模块（合同 §8 模块派生表；kws/aed 都归声学通道）
SERVICE_MODULES = {
    "llm": "llm",
    "asr": "asr",
    "emotion": "emotion",
    "vector": "vector",
    "kws": "acoustic",
    "aed": "acoustic",
    "grading": "grading",
    "ingest": "ingest",
}
#: 模块派生表键顺序（acoustic 聚合 kws/aed）
SERVICE_MODULE_NAMES = ("llm", "asr", "emotion", "vector", "acoustic", "grading", "ingest")
#: capabilities 键顺序（模块 + kws/aed 单证据开关）
SERVICE_CAPABILITY_NAMES = (
    "llm",
    "asr",
    "emotion",
    "vector",
    "acoustic",
    "kws",
    "aed",
    "grading",
    "ingest",
)
DEFAULT_REGISTRY_PATH = "config/service_registry.yaml"
DEFAULT_EXPECTED_PATH = "config/service_expected.yaml"

#: 服务模式/路径/禁用列表的环境变量（合同 §11；兼容 AI-1/AI-2 的命名）
SERVICE_MODE_ENV = "WSCF_SERVICE_MODE"
SERVICE_REGISTRY_ENVS = ("WSCF_SERVICE_REGISTRY",)
SERVICE_EXPECTED_ENVS = ("WSCF_SERVICE_EXPECTED", "WSCF_SERVICE_EXPECTED_PATH")
SERVICE_DISABLED_ENVS = ("WSCF_DISABLE_SERVICES", "WSCF_SERVICES_DISABLED")
#: 单服务开关环境变量前缀：WSCF_SERVICE_<ID>=on|off（如 WSCF_SERVICE_LLM=off）
SERVICE_ENV_PREFIX = "WSCF_SERVICE_"

# 与 docs/deployment.md §5.1 对齐的默认值；其余键为代码实现所需的扩展键。
DEFAULTS: Dict[str, Any] = {
    "llm": {
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "qwen2.5-7b-instruct-awq",
        "max_tokens": 1024,
        "context_limit": 2048,
        "timeout_s": 60,
        "temperature": 0.2,
        "max_retries": 2,
        "secondary": {},
    },
    "asr": {
        "device": "cpu",
        "model_dir": "~/wscf/models/SenseVoiceSmall",
        "language": "zh",
        "use_itn": True,
    },
    "emotion": {
        "device": "cpu",
        "model_dir": "~/wscf/models/emotion2vec-base",
        "min_score": 0.5,
    },
    "vector": {
        "device": "cpu",
        "model_dir": "~/wscf/models/bge-m3",
        "index_dir": "data/faiss",
        "top_k": 5,
        "semantic_gate": 0.82,
    },
    "db": {
        "path": "data/wscf.db",
        "backend": "sqlite",
        "dsn": "",
        "schema": "core",
        "dual_write": False,
    },
    "media": {"root": "data/clips"},
    "grading": {
        "l1_rules": ["explicit_danger"],
        "high_risk_rooms": ["监室", "禁闭", "独居", "洗漱", "厕所", "谈话室"],
        "night_hours": [21, 6],
        "min_emotion_score": 0.5,
        # 影视语境强制 L3：转写命中这些词就只留档（不推送/不计分/不参与升级）
        "force_l3_markers": ["电影", "电视剧"],
        # 短语交替强制 L3：同一节点窗口内奇数次（第 1、3、5… 次）出 L3 线索，
        # 偶数次（第 2、4… 次）忽略（不建线索，只留转写）
        "force_l3_phrases": ["我想走了"],
        "force_l3_alternate_window_s": 300,
        # 判级 v3（默认关闭，切 context 才启用快慢路径）
        "mode": "per_utterance",
        "profile": "hand",   # hand=线上手拍；calibrated-v1=公开数据拟合（默认不启用）
        "shadow_profile": "",  # 影子档位：只计算并记日志，不影响实际输出
        "context_window_s": 60,
        "context_prev": 2,
        "context_next": 2,
        # 硬信号词表唯一来源 app/threat_lexicon.py（含历史 9 条，去重保序）；
        # 现场仍可通过 config.yaml / 环境变量覆盖成更窄的词表。
        "hard_signals": list(threat_lexicon.HARD_SIGNALS),
        "slang_path": "config/slang_terms.json",
        # 边缘直写实时消息（2026-12-09）：true 时中心不再写 core.transcripts，
        # 转写/消息由边缘直写；中心仍用事件做硬信号/候选/上下文判级。
        "edge_writes_messages": False,
        # P1 语义模型影子：enabled 后才启动队列/7B 调用，只写 data/shadow/*.jsonl
        "shadow_ai": {
            "enabled": False,
            "workers": 2,
            "queue_size": 512,
            "timeout_s": 12,
            "max_tokens": 512,
            "retention_days": 7,
            "log_dir": "data/shadow",
        },
        # R3 快通道 L1 异步 AI 复核
        "ai_review": {
            "enabled": False,
            "timeout_s": 2.5,
            "max_tokens": 512,
            "workers": 2,
            "queue_size": 128,
        },
        "kws_only": {
            "mode": "strict",
            "min_confidence": 0.6,
        },
        # 窗口合并开关（合同 §1.2）：enabled=false 时不生成合并卡、不写 merged_from；
        # window_sec 仅 enabled=true 时生效（替代旧 context_window_s 作为合并窗口）。
        "merge": {"enabled": False, "window_sec": 60},
        # 规则 vs 主判冲突选源：risk_dir -> "rule"|"model"；缺省/无键 = 默认 model。
        "source_priority": {},
        # 超长合并句切分（P2，默认关闭）：>max_chars 字或音频 >max_audio_s 秒时切分。
        "long_utterance_split": {"enabled": False, "max_chars": 60, "max_audio_s": 20.0},
        # 判级并发队列（总计划 §1.4，默认关闭：关闭时 /v1/ingest、/v1/audio 走原同步路径）。
        "queue": {
            "enabled": False,
            "size": 256,
            "workers": 2,
            "backpressure_timeout_s": 5.0,
        },
    },
    "alarm": {"enabled": True, "min_level": 1},
    "push": {
        "enabled": True,
        "l1_ack_timeout_s": 60,
        "escalate_timeout_s": 120,
        "routes": {},
        # 演示口径：WS 连上只推新消息，不补发历史未签收（见 PushConfig.replay_on_connect）
        "replay_on_connect": False,
    },
    "server": {
        "host": "0.0.0.0",
        "port": 8080,
        "ingest_rate_limit": 120,
        "known_nodes": [],
        "stream_heartbeat_s": 15,
    },
    "console": {
        "api_base": "http://127.0.0.1:8080",
        "edge_admin_url": "http://192.168.1.164:8765",
        "node_status_url": "http://192.168.1.100/status",
    },
    "services": {
        # "" = 未配置：回退 WSCF_SERVICE_MODE，再回退 split（合同 §11 演示默认）
        "mode": "",
        "registry_path": DEFAULT_REGISTRY_PATH,
        "expected_path": DEFAULT_EXPECTED_PATH,
        "disabled": [],
    },
}


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(value)))


def _coerce(current: Any, raw: str) -> Any:
    """按默认值的类型解释环境变量字符串。"""
    if isinstance(current, bool):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(current, int) and not isinstance(current, bool):
        try:
            return int(raw)
        except ValueError:
            return current
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError:
            return current
    if isinstance(current, list):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw


def _as_dict(obj: Any) -> Any:
    if is_dataclass(obj):
        return {f.name: _as_dict(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, list):
        return [_as_dict(item) for item in obj]
    return obj


@dataclass
class LLMConfig:
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "qwen2.5-7b-instruct-awq"
    max_tokens: int = 1024
    context_limit: int = 2048
    timeout_s: float = 60.0
    temperature: float = 0.2
    max_retries: int = 2
    # 同时发往 vLLM 的请求上限。三员投票需要 3 路并发才能真正用上 vLLM 的批处理，
    # 前提是 vLLM 启动参数 --max-num-seqs >= 该值（否则服务端仍串行，不报错但无收益）。
    max_concurrency: int = 3
    # 第二推理端点（2026-12-05，双卡异构共识）：
    #   {base_url, model, reviewers: ["c"], max_concurrency: 1}
    # 指定 reviewers 里的票打到第二端点（如另一台 5060 上的 Qwen3-8B-AWQ），其余走主端点。
    secondary: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ASRConfig:
    device: str = "cpu"
    model_dir: str = "~/wscf/models/SenseVoiceSmall"
    language: str = "zh"
    use_itn: bool = True


@dataclass
class EmotionConfig:
    device: str = "cpu"
    model_dir: str = "~/wscf/models/emotion2vec-base"
    min_score: float = 0.5


@dataclass
class VectorConfig:
    device: str = "cpu"
    model_dir: str = "~/wscf/models/bge-m3"
    index_dir: str = "data/faiss"
    top_k: int = 5
    semantic_gate: float = 0.82


@dataclass
class DBConfig:
    path: str = "data/wscf.db"
    # 2026-12-05（PG P2）：backend=sqlite|postgres；dual_write 时 SQLite 主写 + PG 副写
    backend: str = "sqlite"
    dsn: str = ""
    schema: str = "core"
    dual_write: bool = False


@dataclass
class MediaConfig:
    root: str = "data/clips"


@dataclass
@dataclass
class CumulativeConfig:
    """累计积分（滑动窗口）：单次弱信号不打扰，但高频出现要升级。"""

    enabled: bool = True
    window_s: int = 600            # 滑动窗口 10 分钟
    dedup_s: int = 30              # 同节点同级别同风险方向在 30 秒内不重复计分
    weight_level1: int = 6
    weight_level2: int = 3
    weight_level3: int = 1
    escalate_l2_score: int = 3     # 累计 >= 3 分 → 升到 L2
    escalate_l1_score: int = 6     # 累计 >= 6 分 → 升到 L1
    max_records: int = 200         # 单次查询上限，防大库拖慢


@dataclass
class ShadowAIConfig:
    """P1 语义模型影子（只记录不判决）：有界队列 + 7B 调用 + JSONL 日志。"""

    enabled: bool = False
    workers: int = 2
    queue_size: int = 512
    timeout_s: float = 12.0
    max_tokens: int = 512
    retention_days: int = 7
    log_dir: str = "data/shadow"


@dataclass
class AIReviewConfig:
    """R3：快通道 L1 的异步 AI 复核（只写 explain，不改判级/推送）。"""

    enabled: bool = False
    timeout_s: float = 5.0
    max_tokens: int = 512
    workers: int = 2
    queue_size: int = 128


@dataclass
class KwsOnlyConfig:
    """KWS 单路命中（转写无证据）模式：strict=不直通 L1，legacy=旧行为回退。"""

    mode: str = "strict"
    min_confidence: float = 0.6


@dataclass
class MergeConfig:
    """窗口合并开关（合同 §1.2）。

    enabled=false（默认）：窗口结束不做合并分析、不生成合并卡、不写 merged_from；
    enabled=true：保留旧行为，合并窗口取 window_sec（秒）。
    """

    enabled: bool = False
    window_sec: int = 60


@dataclass
class LongUtteranceSplitConfig:
    """超长合并句切分（P2，默认关闭）。

    目标句 >max_chars 字或音频 >max_audio_s 秒时按标点/静音切分后分别判级。
    """

    enabled: bool = False
    max_chars: int = 60
    max_audio_s: float = 20.0


@dataclass
class GradingQueueConfig:
    """判级并发队列（总计划 §1.4 / AI-3 任务书 C）。

    enabled=false（默认）：/v1/ingest、/v1/audio 走原同步路径，行为与本改造前一致；
    enabled=true：入口把判级任务提交到 app.grading_queue.GradingQueue 并等待结果。
    """

    enabled: bool = False
    #: 有界队列容量（总计划 §1.4：默认 256）
    size: int = 256
    #: worker 线程数（daemon；handler 由 main.py 注入，串行调用 pipeline）
    workers: int = 2
    #: 队列满且无 L3 可丢时的背压等待上限（秒）；超时入口返回 503 E_BACKPRESSURE
    backpressure_timeout_s: float = 5.0


@dataclass
class GradingConfig:
    # ---- 判级 v3（上下文判级，2026-12-06）----
    # per_utterance=旧逻辑（每句判级，默认，兼容回滚）；context=快慢路径
    mode: str = "per_utterance"
    #: 打分档位：hand（默认）/ calibrated-v1（SOS-1K 拟合，需 shadow 验证）
    profile: str = "hand"
    #: 影子档位（如 calibrated-v1）：只算不推，用于线上对比
    shadow_profile: str = ""
    #: P1 语义模型影子：每条消息异步送 7B，只写日志不参与判级
    shadow_ai: "ShadowAIConfig" = field(default_factory=lambda: ShadowAIConfig())
    #: R3 快通道 L1 异步 AI 复核（只写 explain.ai_review，不改判级）
    ai_review: "AIReviewConfig" = field(default_factory=lambda: AIReviewConfig())
    #: KWS 单路命中（转写无证据）策略
    kws_only: "KwsOnlyConfig" = field(default_factory=lambda: KwsOnlyConfig())
    context_window_s: int = 60          # 会话上下文窗口（秒）
    context_prev: int = 2               # 取前 N 句
    context_next: int = 2               # 等后 N 句（finalize 时已到）
    # 硬信号（快通道：立即 L1 待复核，可被上下文复核降级）
    hard_signals: List[str] = field(
        default_factory=lambda: list(threat_lexicon.HARD_SIGNALS)
    )
    slang_path: str = "config/slang_terms.json"   # 黑话语料（JSON，可热加载）
    demo: bool = False                  # 演示标记：线索写 demo=1（不改判级）
    context_cooldown_s: int = 45        # 慢路径同会话冷却（秒）
    l1_rules: List[str] = field(default_factory=lambda: ["explicit_danger"])
    high_risk_rooms: List[str] = field(
        default_factory=lambda: ["监室", "禁闭", "独居", "洗漱", "厕所", "谈话室"]
    )
    night_hours: List[int] = field(default_factory=lambda: [21, 6])
    min_emotion_score: float = 0.5
    # 允许时段：短语 -> ["HH:MM-HH:MM", ...]（可跨零点，如 21:00-06:00）。
    # 只有显式配置了时段的短语才参与修正；时段内降一档，时段外升到 L3（最多 L2），
    # 且永不允许时段单独把级别抬到 L2 以上，也不降级硬信号。
    allowed_hours: Dict[str, List[str]] = field(default_factory=dict)
    time_tolerance_min: int = 20
    # 边缘关键词等级表（短语->1/2/3），用于在证据里标注命中词等级；缺文件则只显示词本身
    keyword_levels_path: str = "config/keywords.levels.tsv"
    # 哪些词条等级的边缘 KWS 命中可以当「弱文本证据」（补 ASR 漏转写）；歧义词另在代码里排除
    edge_kws_text_levels: List[int] = field(default_factory=lambda: [1, 2])
    # 2026-11-29 重构（演示模式）：
    #   L1 = 关键词一级/硬信号，或情绪在窗口内高频（升级）→ 留档+推送
    #   L2 = 关键词二级 → 仅留档不推送
    #   L3 = 仅情绪（边缘什么都传，中心做情绪检测）→ 留档
    demo_mode: bool = False
    # 演示模式默认跳过 LLM（保实时）；true=保留三员语义投票（每条多约 1-2 秒）
    demo_use_llm: bool = False
    emotion_window_s: int = 300  # 记分窗口（秒）
    # 情绪计分最低置信度（演示模式）。只对 angry/fearful 生效（见 grading.DEMO_EMO_ESCALATE_LABELS）；
    # 流式采集下 0.7 会让正常对话高频计分（5 段≈20 秒出 L1），默认 0.85
    demo_emotion_min_score: float = 0.85
    # 影视语境强制 L3：转写里出现这些词 → 整条按 L3 只留档（不推送、不计分、不参与情绪/累计升级）。
    # 依据：聊电影/电视剧里的"杀人了"不该当现场危险；比 NONLIVE_CONTEXT_MARKERS 的"降级"更强。
    force_l3_markers: List[str] = field(default_factory=lambda: ["电影", "电视剧"])
    # 短语交替（用户口径：第一次收到「我想走了」正常，第二次异常，第二次为 L3）：
    # 命中短语后按「同一节点 + 窗口内转写计数」交替：
    #   第 1、3、5… 次 → 正常，忽略（不建线索，只保留那条转写）；
    #   第 2、4、6… 次 → 异常，强制 L3 只留档（出线索，不推送/不计分/不参与升级）。
    # 与 force_l3_markers 的区别：markers 每次都强制建线索；phrases 叠加"交替"。
    force_l3_phrases: List[str] = field(default_factory=lambda: ["我想走了"])
    force_l3_alternate_window_s: int = 300
    # 边缘直写实时消息（2026-12-09）：true 时中心 pipeline 不再写 core.transcripts，
    # 由边缘在写 public.message 的同时写 core.transcripts；中心仍用事件做
    # 硬信号/候选/上下文判级（线索逻辑与等级不变）。默认 false，保持中心写库旧行为。
    edge_writes_messages: bool = False
    #: 窗口合并开关（合同 §1.2）：false=不生成合并卡、不写 merged_from
    merge: "MergeConfig" = field(default_factory=lambda: MergeConfig())
    #: 规则 vs 主判冲突选源：risk_dir -> "rule"|"model"；缺省/无键 = 默认 model
    source_priority: Dict[str, str] = field(default_factory=dict)
    #: 超长合并句切分（P2）：默认关闭，仅留接口/开关
    long_utterance_split: "LongUtteranceSplitConfig" = field(
        default_factory=lambda: LongUtteranceSplitConfig()
    )
    #: 判级并发队列（默认关闭；关闭时保持旧同步判级路径）
    queue: "GradingQueueConfig" = field(default_factory=lambda: GradingQueueConfig())


@dataclass
class AlarmConfig:
    enabled: bool = True
    min_level: int = 1


@dataclass
class PushConfig:
    enabled: bool = True
    l1_ack_timeout_s: int = 60
    escalate_timeout_s: int = 120
    # 2026-11-29 演示模式：只有一个身份（值班民警），关闭超时升级与专项路由
    escalation_enabled: bool = True
    # 可选覆盖级别->角色映射，如 {1: [duty_officer, shift_leader], 2: [duty_officer]}；
    # 键可为 int 或字符串，未覆盖的级别使用 app/push.py 的默认矩阵。
    routes: Dict[str, Any] = field(default_factory=dict)
    # 演示口径（2026-11-30）：WS 建连后只推“连上之后”的新消息，不补发历史未签收推送。
    # False（默认）= 不补发，避免手机一连上就弹一堆过期预警；
    # True = 保持旧行为，重连时把该人员所有 pending 推送补发一遍（现场补看历史时用）。
    replay_on_connect: bool = False


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    ingest_rate_limit: int = 120
    known_nodes: List[str] = field(default_factory=list)
    stream_heartbeat_s: int = 15
    # 词库/阈值写接口是否允许局域网调用（默认只允许本机回环）。
    # 远程写入存在被任意 LAN 主机改写词库的风险，确需开启时用配置或环境变量显式打开。
    allow_remote_rules: bool = False


@dataclass
class ConsoleConfig:
    api_base: str = "http://127.0.0.1:8080"
    # 边缘盒节点音频接入服务的管理地址，8501 看板用它控制边缘采集开关
    edge_admin_url: str = "http://192.168.1.164:8765"
    # 感知节点（收音端）状态页地址，8501 看板「设备上线」用它探测节点是否在线
    node_status_url: str = "http://192.168.1.100/status"


@dataclass
class ServicesConfig:
    """服务拆分运行配置（接口合同 §2/§11）。"""

    #: legacy=原单进程内嵌模型；split=8 服务独立进程
    mode: str = ""
    #: 服务注册表（AI-1 写域，本模块只读路径）
    registry_path: str = DEFAULT_REGISTRY_PATH
    #: 期望状态文件（wscfctl preset 写入；split 下用于派生可用性）
    expected_path: str = DEFAULT_EXPECTED_PATH
    #: 强制关闭的服务 id 列表（优先于 expected）
    disabled: List[str] = field(default_factory=list)


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    asr: ASRConfig = field(default_factory=ASRConfig)
    emotion: EmotionConfig = field(default_factory=EmotionConfig)
    vector: VectorConfig = field(default_factory=VectorConfig)
    db: DBConfig = field(default_factory=DBConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    grading: GradingConfig = field(default_factory=GradingConfig)
    cumulative: CumulativeConfig = field(default_factory=CumulativeConfig)
    alarm: AlarmConfig = field(default_factory=AlarmConfig)
    push: PushConfig = field(default_factory=PushConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    console: ConsoleConfig = field(default_factory=ConsoleConfig)
    services: ServicesConfig = field(default_factory=ServicesConfig)
    source_path: Optional[str] = None
    base_dir: str = "."

    def to_dict(self) -> Dict[str, Any]:
        """返回可序列化配置（用于日志与 /v1/health 的调试展示）。"""
        data = _as_dict(self)
        data.pop("source_path", None)
        data.pop("base_dir", None)
        return data

    def ensure_dirs(self) -> None:
        """创建数据库目录、证据目录与向量索引目录。"""
        Path(self.db.path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.media.root).mkdir(parents=True, exist_ok=True)
        Path(self.vector.index_dir).mkdir(parents=True, exist_ok=True)


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    if yaml is None:  # pragma: no cover
        raise RuntimeError("缺少 PyYAML，无法读取配置文件 %s" % path)
    with path.open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError("配置文件顶层必须是映射: %s" % path)
    return loaded


def _merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _env_overrides(data: Dict[str, Any]) -> Dict[str, Any]:
    """支持 WSCF_LLM_BASE_URL（扁平）与 WSCF_LLM__BASE_URL（通用）两种写法。"""
    override: Dict[str, Any] = {}
    for section, values in data.items():
        if not isinstance(values, dict):
            continue
        for key, current in values.items():
            candidates = [
                "%s%s_%s" % (ENV_PREFIX, section.upper(), key.upper()),
                "%s%s__%s" % (ENV_PREFIX, section.upper(), key.upper()),
            ]
            for name in candidates:
                if name in os.environ:
                    override.setdefault(section, {})[key] = _coerce(current, os.environ[name])
                    break
    # 额外兼容 docs/deployment.md 之外的常用变量名
    aliases = {
        "WSCF_CONFIG": None,
        "WSCF_DB_PATH": ("db", "path"),
        "WSCF_MEDIA_ROOT": ("media", "root"),
        "WSCF_SERVER_PORT": ("server", "port"),
        "WSCF_ALLOW_REMOTE_RULES": ("server", "allow_remote_rules"),
        "CENTER_API_URL": ("console", "api_base"),
        "WSCF_EDGE_ADMIN_URL": ("console", "edge_admin_url"),
        "WSCF_NODE_STATUS_URL": ("console", "node_status_url"),
        # 服务拆分（合同 §11）：模式/注册表/期望状态/禁用列表
        "WSCF_SERVICE_MODE": ("services", "mode"),
        "WSCF_SERVICE_REGISTRY": ("services", "registry_path"),
        "WSCF_SERVICE_EXPECTED": ("services", "expected_path"),
        "WSCF_SERVICE_EXPECTED_PATH": ("services", "expected_path"),
        "WSCF_DISABLE_SERVICES": ("services", "disabled"),
    }
    for env_name, target in aliases.items():
        if not target or env_name not in os.environ:
            continue
        section, key = target
        section_data = data.get(section)
        if not isinstance(section_data, dict) or key not in section_data:
            continue
        override.setdefault(section, {})[key] = _coerce(section_data[key], os.environ[env_name])
    return override


def _build_dataclass(cls: Any, data: Dict[str, Any]) -> Any:
    kwargs = {}
    for f in fields(cls):
        if f.name in data:
            kwargs[f.name] = data[f.name]
    return cls(**kwargs)


def _resolve_path(value: str, base_dir: Path) -> str:
    expanded = Path(_expand(value))
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return str(expanded.resolve())



# ---------------------------------------------------------------------------
# 服务可用性 + 模块派生（接口合同 §8/§11；AI-3/A）
# ---------------------------------------------------------------------------
_STATE_TRUE_TOKENS = frozenset(
    {
        "1", "true", "yes", "on", "run", "running", "start", "started",
        "enable", "enabled", "up", "healthy", "ready", "active", "alive",
        "ok", "online", "loaded", "available", "avail",
    }
)
_STATE_FALSE_TOKENS = frozenset(
    {
        "0", "false", "no", "off", "stop", "stopped", "disable", "disabled",
        "down", "unavailable", "inactive", "dead", "failed", "error",
        "unhealthy", "missing", "none", "null", "offline", "not_running",
    }
)
#: 服务状态容器的键（expected 文件的几种写法都要容忍）
_STATE_CONTAINER_KEYS = (
    "services",
    "expected",
    "states",
    "service_states",
    "expected_states",
    "availability",
)
#: 嵌套服务对象里表达可用性的键（按优先级）
_STATE_INNER_KEYS = (
    "state",
    "expected",
    "enabled",
    "status",
    "available",
    "desired",
    "value",
    "healthy",
)
#: AI-1 的 app.service_registry 可能提供的期望状态读取入口（best-effort）
_REGISTRY_LOADER_NAMES = ("load_expected", "expected_states", "get_expected", "load_states")


def _normalize_mode(value: Any) -> str:
    """把外部输入规范为 legacy|split；未配置/非法值按合同 §11 回落 split（演示默认）。

    合同 §11：演示前默认 split，出问题一键切 legacy；与 AI-1 app/service_registry.py、
    AI-2 app/service_clients.py 的默认口径一致。
    """
    token = str(value or "").strip().lower()
    return token if token in SERVICE_MODES else "split"


def _is_provided(value: Any) -> bool:
    """参数是否“显式给出”（None/空白串视为未给出）。"""
    if value is None:
        return False
    return str(value).strip() != ""


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (str, list, tuple, set, dict)):
        return len(value) == 0
    return False


def _token_pieces(value: Any) -> List[str]:
    """把 "state=stopped" / "running(ok)" 之类拆成 token 列表。"""
    normalized = str(value or "")
    for sep in ("=", ":", "(", ")", "[", "]", "{", "}", "/", "|"):
        normalized = normalized.replace(sep, " ")
    return normalized.split()


def _expected_value_to_bool(value: Any) -> Optional[bool]:
    """宽容解释服务状态值；无法识别返回 None（调用方按 True 处理，不误降级）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if not token:
            return None
        if token in _STATE_FALSE_TOKENS:
            return False
        if token in _STATE_TRUE_TOKENS:
            return True
        pieces = _token_pieces(token)
        negated = any(piece in {"not", "non"} for piece in pieces)
        for piece in pieces:
            if piece in _STATE_FALSE_TOKENS:
                return False
            if piece in _STATE_TRUE_TOKENS:
                return not negated
        return None
    if isinstance(value, dict):
        for key in _STATE_INNER_KEYS:
            if key in value:
                parsed = _expected_value_to_bool(value[key])
                if parsed is not None:
                    return parsed
        return None
    return None


def parse_expected_states(data: Any) -> Dict[str, bool]:
    """宽容解析服务期望状态（合同 §2/§11），只返回 SERVICE_IDS 内的键。

    支持以下形状（无法识别的值按 True，不误降级）：
      a) {"asr": "running", "llm": "stopped"}
      b) {"services": {"asr": {"state": "running", "expected": "running", "enabled": True}}}
      c) {"services": {"asr": True}}
      d) {"expected": {"asr": "off"}}
    """
    if data is None:
        return {}
    if isinstance(data, ServiceFlags):  # 允许直接传一个已解析的快照
        return {sid: data.available(sid) for sid in SERVICE_IDS}
    if is_dataclass(data) and not isinstance(data, dict):
        candidate = getattr(data, "states", None)
        data = {"services": candidate} if isinstance(candidate, dict) else None
    if not isinstance(data, dict):
        return {}

    result: Dict[str, bool] = {}

    def _absorb(mapping: Any) -> None:
        if not isinstance(mapping, dict):
            return
        for key, value in mapping.items():
            sid = str(key or "").strip().lower()
            if sid not in SERVICE_IDS:
                continue
            parsed = _expected_value_to_bool(value)
            result[sid] = True if parsed is None else parsed

    _absorb(data)
    for container_key in _STATE_CONTAINER_KEYS:
        _absorb(data.get(container_key))
    return result


def _normalize_disabled(value: Any) -> List[str]:
    """把 disabled 输入（None/str/list/tuple/set/dict）规范为 SERVICE_IDS 子集（保序去重）。"""
    if value is None:
        return []
    raw_items: List[Any] = []
    if isinstance(value, str):
        normalized = value.replace("，", ",").replace("；", ",").replace(";", ",").replace("|", ",")
        raw_items = normalized.split(",")
    elif isinstance(value, dict):
        raw_items = [key for key, flag in value.items() if _expected_value_to_bool(flag) is not False]
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            if isinstance(item, str) and ("," in item or "，" in item or ";" in item):
                normalized = item.replace("，", ",").replace("；", ",").replace(";", ",")
                raw_items.extend(normalized.split(","))
            else:
                raw_items.append(item)
    else:
        raw_items = [value]
    selected = set()
    for item in raw_items:
        token = str(item or "").strip().lower()
        if token in SERVICE_IDS:
            selected.add(token)
    return [sid for sid in SERVICE_IDS if sid in selected]


def _first_env(names: Any) -> str:
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return ""


def _env_disabled() -> List[str]:
    for name in SERVICE_DISABLED_ENVS:
        raw = os.environ.get(name)
        if raw:
            normalized = _normalize_disabled(raw)
            if normalized:
                return normalized
    return []


def _env_service_states() -> Dict[str, bool]:
    """每服务环境变量 WSCF_SERVICE_<ID>（如 WSCF_SERVICE_LLM=off）覆盖 expected。"""
    states: Dict[str, bool] = {}
    for sid in SERVICE_IDS:
        raw = os.environ.get(SERVICE_ENV_PREFIX + sid.upper())
        if raw is None:
            continue
        parsed = _expected_value_to_bool(raw)
        if parsed is not None:
            states[sid] = parsed
    return states


def _expected_signature(path: str) -> Optional[tuple]:
    """expected 文件签名（mtime_ns, size），供 refresh 判断是否需要重读。"""
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    except Exception:  # pragma: no cover - 防御
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _load_expected_data(path: str) -> Optional[Dict[str, Any]]:
    """读 expected YAML；缺失/坏文件返回 None（调用方静默保持或按全开处理）。"""
    if not path:
        return None
    try:
        candidate = Path(path)
        if not candidate.is_file():
            return None
        raw = _read_yaml(candidate)
    except Exception as exc:  # 坏文件/权限问题都按“无期望状态”处理，不阻断判级
        logger.warning("读取服务期望状态失败（忽略，按现状保持）: %s（%s）", path, exc)
        return None
    return raw if isinstance(raw, dict) else None


def _call_registry_loader(loader: Any, candidates: List[str]) -> Any:
    """按“无参 -> 位置路径 -> path= -> registry_path=”顺序尝试调用，全部失败返回 None。"""
    attempts: List[Any] = [()]
    attempts.extend((candidate,) for candidate in candidates)
    attempts.extend({"path": candidate} for candidate in candidates)
    attempts.extend({"registry_path": candidate} for candidate in candidates)
    for attempt in attempts:
        try:
            if isinstance(attempt, tuple):
                return loader(*attempt)
            return loader(**attempt)
        except Exception:
            continue
    return None


def _coerce_registry_states(result: Any) -> Dict[str, bool]:
    if result is None:
        return {}
    if isinstance(result, dict):
        return parse_expected_states(result)
    states = getattr(result, "states", None)
    if isinstance(states, dict):
        return parse_expected_states({"services": states})
    return {}


def _load_registry_states(registry_path: str, expected_path: str = "") -> Dict[str, bool]:
    """best-effort 调 AI-1 的 app.service_registry 取真实期望；任何失败静默忽略。"""
    try:
        from app import service_registry as registry  # type: ignore
    except Exception:
        return {}
    candidates: List[str] = []
    for candidate in (expected_path, registry_path):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    try:
        for name in _REGISTRY_LOADER_NAMES:
            loader = getattr(registry, name, None)
            if not callable(loader):
                continue
            states = _coerce_registry_states(_call_registry_loader(loader, candidates))
            if states:
                return states
    except Exception:
        logger.warning("读取服务注册表期望失败（忽略）", exc_info=True)
    return {}


def _config_services(config: Any) -> Any:
    """从 AppConfig / dict / None 里防御性取出 services 配置。"""
    if config is None:
        return None
    if isinstance(config, dict):
        return config.get("services")
    return getattr(config, "services", None)


def _config_value(container: Any, key: str, default: Any = None) -> Any:
    if container is None:
        return default
    if isinstance(container, dict):
        return container.get(key, default)
    return getattr(container, key, default)


def _config_base_dir(config: Any) -> Path:
    raw = _config_value(config, "base_dir")
    if _is_provided(raw):
        return Path(_expand(str(raw))).resolve()
    return Path.cwd().resolve()


def _derive_states(
    expected_data: Optional[Dict[str, Any]], *, disabled: Any = None
) -> Dict[str, bool]:
    """由 expected 文件 + 每服务环境变量 + disabled 派生 8 服务可用性。"""
    states: Dict[str, bool] = {sid: True for sid in SERVICE_IDS}
    if expected_data is not None:
        states.update(parse_expected_states(expected_data))
    for sid, value in _env_service_states().items():
        states[sid] = value
    for sid in _normalize_disabled(disabled):
        states[sid] = False
    return states


@dataclass
class ServiceFlags:
    """服务可用性快照 + 模块派生（接口合同 §8/§11）。

    用法：pipeline 启动时 ``resolve_service_flags(config)`` 一次，之后每次判级前
    调 ``refresh()`` 检查 expected 文件是否变化；所有方法都不抛异常。
    """

    mode: str = "legacy"
    states: Dict[str, bool] = field(default_factory=dict)
    source: str = "default"
    disabled: List[str] = field(default_factory=list)
    registry_path: str = ""
    expected_path: str = ""
    updated_at: float = field(default=0.0, compare=False)
    #: expected 文件签名（mtime_ns, size），refresh 用；不对外序列化
    _expected_signature: Optional[tuple] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        raw_states = self.states if isinstance(self.states, dict) else {}
        current: Dict[str, bool] = {}
        for sid in SERVICE_IDS:
            if sid in raw_states:
                parsed = _expected_value_to_bool(raw_states[sid])
                current[sid] = True if parsed is None else parsed
            else:
                current[sid] = True
        self.states = current
        self.mode = _normalize_mode(self.mode)
        self.disabled = _normalize_disabled(self.disabled)

    # ---- 服务可用性 ----
    def available(self, sid: str) -> bool:
        """服务是否可用；未知 id 返回 True（不因未知 id 误降级）。"""
        return bool(self.states.get(str(sid or "").strip().lower(), True))

    def enabled(self, sid: str) -> bool:
        """available 的同义方法（老代码/看板沿用 enabled 命名）。"""
        return self.available(sid)

    def unavailable_ids(self) -> List[str]:
        return [sid for sid in SERVICE_IDS if not self.available(sid)]

    def degraded_ids(self) -> List[str]:
        return self.unavailable_ids()

    # ---- 模块派生（合同 §8） ----
    def module(self, name: str) -> bool:
        key = str(name or "").strip().lower()
        if key == "acoustic":
            # 声学通道：kws/aed 任一可用即模块可用；单证据开关看 capabilities["kws"/"aed"]
            return self.available("kws") or self.available("aed")
        if key in SERVICE_IDS:
            return self.available(key)
        for sid, module_name in SERVICE_MODULES.items():
            if module_name == key:
                return self.available(sid)
        return True

    def modules(self) -> Dict[str, bool]:
        return {name: self.module(name) for name in SERVICE_MODULE_NAMES}

    def capabilities(self) -> Dict[str, bool]:
        modules = self.modules()
        return {
            "llm": modules["llm"],
            "asr": modules["asr"],
            "emotion": modules["emotion"],
            "vector": modules["vector"],
            "acoustic": modules["acoustic"],
            "kws": self.available("kws"),
            "aed": self.available("aed"),
            "grading": modules["grading"],
            "ingest": modules["ingest"],
        }

    def rules_only(self) -> bool:
        """LLM 不可用即规则-only 判级（合同 §9）。"""
        return not self.module("llm")

    # ---- 降级标记（合同 §8 卡片标记） ----
    def degraded_reasons(self) -> List[str]:
        reasons: List[str] = []
        for sid in self.unavailable_ids():
            marker = SERVICE_CARD_MARKERS.get(sid)
            if marker and marker not in reasons:
                reasons.append(marker)
        return reasons

    def degraded_text(self, sep: str = "；") -> str:
        return sep.join(self.degraded_reasons())

    def card_block(self) -> Dict[str, Any]:
        reasons = self.degraded_reasons()
        return {
            "capabilities": self.capabilities(),
            "degraded": bool(reasons),
            "degraded_reason": reasons,
            "degraded_text": self.degraded_text(),
            "rules_only": self.rules_only(),
            "mode": self.mode,
        }

    def is_split(self) -> bool:
        return self.mode == "split"

    # ---- 热刷新 ----
    def refresh(self, force: bool = False) -> bool:
        """split 下 expected 文件 mtime 变化（或 force）时重读；返回可用性是否变化。"""
        try:
            if not self.is_split():
                return False
            signature = _expected_signature(self.expected_path)
            if not force and signature == self._expected_signature:
                return False
            data = _load_expected_data(self.expected_path)
            if data is None:
                # 缺文件/坏文件：静默保持现状
                return False
            states = _derive_states(data, disabled=self.disabled)
            changed = states != self.states
            self.states = states
            self.source = "expected"
            self.updated_at = time.time()
            self._expected_signature = signature
            return changed
        except Exception:
            logger.warning("服务可用性刷新失败（保持现状）", exc_info=True)
            return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "source": self.source,
            "services": {sid: self.available(sid) for sid in SERVICE_IDS},
            "capabilities": self.capabilities(),
            "degraded_reason": self.degraded_reasons(),
            "rules_only": self.rules_only(),
        }


def resolve_service_flags(
    config: Any = None,
    *,
    mode: Optional[str] = None,
    registry_path: Optional[str] = None,
    expected_path: Optional[str] = None,
    disabled: Any = None,
) -> ServiceFlags:
    """解析服务可用性 + 模块派生（合同 §8/§11）。

    优先级：显式参数 > config.services.* > 环境变量 > 内置默认。
    - 只有 mode=split 才读 expected 文件；文件缺失=全开；
    - disabled 始终强制 False（优先于 expected）；
    - 每服务 WSCF_SERVICE_<ID> 覆盖 expected，但低于 disabled；
    - 任何文件/环境解析失败都降级为“全开”，绝不抛异常。
    """
    fallback_mode = _normalize_mode(mode)
    try:
        services = _config_services(config)
        base_dir = _config_base_dir(config)
        cfg_mode = _config_value(services, "mode")
        cfg_registry = _config_value(services, "registry_path")
        cfg_expected = _config_value(services, "expected_path")
        cfg_disabled = _config_value(services, "disabled")

        if _is_provided(mode):
            selected_mode = mode
        elif _is_provided(cfg_mode):
            selected_mode = cfg_mode
        else:
            selected_mode = os.environ.get(SERVICE_MODE_ENV)
        resolved_mode = _normalize_mode(selected_mode)
        fallback_mode = resolved_mode

        registry_value = registry_path if _is_provided(registry_path) else cfg_registry
        if not _is_provided(registry_value):
            registry_value = _first_env(SERVICE_REGISTRY_ENVS)
        if not _is_provided(registry_value):
            registry_value = DEFAULT_REGISTRY_PATH
        expected_value = expected_path if _is_provided(expected_path) else cfg_expected
        if not _is_provided(expected_value):
            expected_value = _first_env(SERVICE_EXPECTED_ENVS)
        if not _is_provided(expected_value):
            expected_value = DEFAULT_EXPECTED_PATH
        resolved_registry = _resolve_path(str(registry_value), base_dir)
        resolved_expected = _resolve_path(str(expected_value), base_dir)

        if disabled is not None:
            resolved_disabled = _normalize_disabled(disabled)
        elif not _is_empty(cfg_disabled):
            resolved_disabled = _normalize_disabled(cfg_disabled)
        else:
            resolved_disabled = _env_disabled()

        states: Dict[str, bool] = {sid: True for sid in SERVICE_IDS}
        source = "default"
        explicit_expected = _is_provided(expected_path)
        if resolved_mode == "split":
            expected_data = _load_expected_data(resolved_expected)
            parsed = parse_expected_states(expected_data) if expected_data is not None else {}
            if parsed:
                states.update(parsed)
                source = "expected"
            elif not explicit_expected:
                # 默认 expected 文件缺失/为空时才尝试注册表模块（best-effort，绝不抛错）；
                # 调用方显式指定 expected_path 时以该文件为准：缺失=全开，不读别的状态。
                registry_states = _load_registry_states(resolved_registry, resolved_expected)
                if registry_states:
                    states.update(registry_states)
                    source = "registry"
        for sid, value in _env_service_states().items():
            states[sid] = value
        for sid in resolved_disabled:
            states[sid] = False

        return ServiceFlags(
            mode=resolved_mode,
            states=states,
            source=source,
            disabled=resolved_disabled,
            registry_path=resolved_registry,
            expected_path=resolved_expected,
            updated_at=time.time(),
            _expected_signature=_expected_signature(resolved_expected),
        )
    except Exception:
        logger.warning("服务可用性解析失败，降级为全开", exc_info=True)
        return ServiceFlags(mode=fallback_mode, states={sid: True for sid in SERVICE_IDS})


def load_service_flags(config: Any = None, **kwargs: Any) -> ServiceFlags:
    """pipeline 入口别名：等价 ``resolve_service_flags(config, **kwargs)``。"""
    return resolve_service_flags(config, **kwargs)


# ---------------------------------------------------------------------------
# 判级收口配置归一化（合同 §1.2/§1.4/§1.6）
# ---------------------------------------------------------------------------
#: 宽容布尔的真值 token（YAML/环境变量/overrides 简写共用；中文开关也容忍）
_TRUE_TOKENS = frozenset(
    {
        "1", "true", "yes", "on", "enable", "enabled", "y", "t",
        "是", "开", "开启", "打开", "真",
    }
)
_FALSE_TOKENS = frozenset(
    {
        "0", "false", "no", "off", "disable", "disabled", "n", "f",
        "否", "关", "关闭", "关掉", "假", "不",
    }
)
#: source_priority 值 -> 规范值（大小写不敏感，容忍中文「规则/模型」）
SOURCE_PRIORITY_VALUES: Dict[str, str] = {
    "rule": "rule",
    "model": "model",
    "规则": "rule",
    "模型": "model",
}
SOURCE_PRIORITY_DEFAULT_KEY = "default"


def _parse_bool(value: Any) -> Optional[bool]:
    """宽容解释真假值；无法识别返回 None（调用方回落到该字段默认值）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if not token:
            return None
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
        return None
    if isinstance(value, dict):
        # 兼容 {enabled: false} / {value: "on"} 之类的嵌套简写
        for key in ("enabled", "enable", "value", "on", "state"):
            if key in value:
                parsed = _parse_bool(value[key])
                if parsed is not None:
                    return parsed
        return None
    return None


def _coerce_int_min(value: Any, default: int, minimum: int) -> int:
    """转 int 且不小于 minimum；非法值（含 bool）回落 default。"""
    if isinstance(value, bool):
        return default
    try:
        if isinstance(value, str):
            token = value.strip()
            try:
                parsed = int(token)
            except ValueError:  # 容忍 "60.0"/"60.5" 这类数字字符串
                parsed = int(float(token))
        else:
            parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return parsed if parsed >= minimum else default


def _coerce_float_min(value: Any, default: float, minimum: float) -> float:
    """转 float 且不小于 minimum；非法值（含 bool）回落 default。"""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(str(value).strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _normalize_merge_config(value: Any) -> MergeConfig:
    """归一化 grading.merge：dict -> MergeConfig；bool/int/str 简写 -> enabled 开关。

    - enabled 统一 bool（非法值 False）；
    - window_sec 转 int，<1 或非法回落 60；
    - 环境变量把整个 merge 覆盖成字符串（WSCF_GRADING_MERGE）时不崩。
    """
    if isinstance(value, MergeConfig):
        raw_enabled, raw_window = value.enabled, value.window_sec
    elif isinstance(value, dict):
        raw_enabled = value.get("enabled", False)
        raw_window = value.get("window_sec", 60)
    else:
        # 整个 merge 被写成标量（如 WSCF_GRADING_MERGE=true）：只当 enabled 简写
        raw_enabled, raw_window = value, 60
    enabled = _parse_bool(raw_enabled)
    return MergeConfig(
        enabled=False if enabled is None else enabled,
        window_sec=_coerce_int_min(raw_window, 60, 1),
    )


def _normalize_long_utterance_split_config(value: Any) -> LongUtteranceSplitConfig:
    """归一化 grading.long_utterance_split：dict -> dataclass；标量 -> enabled 简写。

    - enabled 统一 bool；max_chars int>=1 非法回落 60；max_audio_s float>=0.1 非法回落 20.0。
    """
    if isinstance(value, LongUtteranceSplitConfig):
        raw_enabled = value.enabled
        raw_chars = value.max_chars
        raw_audio = value.max_audio_s
    elif isinstance(value, dict):
        raw_enabled = value.get("enabled", False)
        raw_chars = value.get("max_chars", 60)
        raw_audio = value.get("max_audio_s", 20.0)
    else:
        raw_enabled, raw_chars, raw_audio = value, 60, 20.0
    enabled = _parse_bool(raw_enabled)
    return LongUtteranceSplitConfig(
        enabled=False if enabled is None else enabled,
        max_chars=_coerce_int_min(raw_chars, 60, 1),
        max_audio_s=_coerce_float_min(raw_audio, 20.0, 0.1),
    )


def _normalize_grading_queue_config(value: Any) -> GradingQueueConfig:
    """归一化 grading.queue：dict/dataclass -> GradingQueueConfig；标量 -> enabled 简写。

    - enabled 统一 bool（非法值 False）；
    - size/workers 转 int 且 >=1（非法回落 256/2，防止 0 容量/0 worker 死锁）；
    - backpressure_timeout_s 转 float 且 >=0（非法回落 5.0）；
    - 环境变量把整个 queue 覆盖成字符串（WSCF_GRADING_QUEUE=true）时不崩。
    """
    if isinstance(value, GradingQueueConfig):
        raw_enabled = value.enabled
        raw_size = value.size
        raw_workers = value.workers
        raw_timeout = value.backpressure_timeout_s
    elif isinstance(value, dict):
        raw_enabled = value.get("enabled", False)
        raw_size = value.get("size", 256)
        raw_workers = value.get("workers", 2)
        raw_timeout = value.get("backpressure_timeout_s", 5.0)
    else:
        # 整个 queue 被写成标量（如 WSCF_GRADING_QUEUE=true）：只当 enabled 简写
        raw_enabled, raw_size, raw_workers, raw_timeout = value, 256, 2, 5.0
    enabled = _parse_bool(raw_enabled)
    return GradingQueueConfig(
        enabled=False if enabled is None else enabled,
        size=_coerce_int_min(raw_size, 256, 1),
        workers=_coerce_int_min(raw_workers, 2, 1),
        backpressure_timeout_s=_coerce_float_min(raw_timeout, 5.0, 0.0),
    )


def _normalize_source_priority(value: Any) -> Dict[str, str]:
    """归一化 grading.source_priority（合同 §1.4）。

    - 仅接受 dict；键为合法 risk_dir（threat_lexicon.RISK_DIRS）或 default/'*'（'*'→default）；
    - 值为 rule|model（大小写不敏感，容忍中文「规则/模型」）；非法键/值丢弃；
    - 输出顺序固定：先 RISK_DIRS 顺序，再 default；缺省 {} 表示「默认 model」。
    """
    if not isinstance(value, dict):
        return {}
    picked: Dict[str, str] = {}
    for key, item in value.items():
        token = str(key if key is not None else "").strip().lower()
        if token == "*":
            token = SOURCE_PRIORITY_DEFAULT_KEY
        if token != SOURCE_PRIORITY_DEFAULT_KEY and token not in threat_lexicon.RISK_DIRS:
            continue
        mapped = SOURCE_PRIORITY_VALUES.get(str(item if item is not None else "").strip().lower())
        if mapped is None:
            continue
        picked[token] = mapped
    ordered: Dict[str, str] = {}
    for risk_dir in threat_lexicon.RISK_DIRS:
        if risk_dir in picked:
            ordered[risk_dir] = picked[risk_dir]
    if SOURCE_PRIORITY_DEFAULT_KEY in picked:
        ordered[SOURCE_PRIORITY_DEFAULT_KEY] = picked[SOURCE_PRIORITY_DEFAULT_KEY]
    return ordered


def load_config(path: Optional[str] = None, overrides: Optional[Dict[str, Any]] = None) -> AppConfig:
    """加载中心配置；优先级：显式参数 > 环境变量 > config.yaml > 内置默认值。

    相对路径（db.path / media.root / model_dir 等）统一相对“启动进程的工作目录”解析，
    而非配置文件所在目录，避免配置放在 config/ 子目录时数据误落到 config/data/。
    可用 WSCF_BASE_DIR 显式指定基准目录。
    """
    candidate = path or os.environ.get("WSCF_CONFIG") or DEFAULT_CONFIG_PATH
    config_path = Path(_expand(candidate)).resolve()
    base_dir = Path(_expand(os.environ.get("WSCF_BASE_DIR") or str(Path.cwd()))).resolve()

    data = _merge(DEFAULTS, _read_yaml(config_path))
    data = _merge(data, _env_overrides(data))
    if overrides:
        data = _merge(data, overrides)

    # 服务拆分配置：YAML/overrides 传 dict/str 时下面统一规范化
    services_data = data.get("services")
    if is_dataclass(services_data):
        services_data = _as_dict(services_data)
    if not isinstance(services_data, dict):
        services_data = {}

    cfg = AppConfig(
        llm=_build_dataclass(LLMConfig, data["llm"]),
        asr=_build_dataclass(ASRConfig, data["asr"]),
        emotion=_build_dataclass(EmotionConfig, data["emotion"]),
        vector=_build_dataclass(VectorConfig, data["vector"]),
        db=_build_dataclass(DBConfig, data["db"]),
        media=_build_dataclass(MediaConfig, data["media"]),
        grading=_build_dataclass(GradingConfig, data["grading"]),
        alarm=_build_dataclass(AlarmConfig, data["alarm"]),
        push=_build_dataclass(PushConfig, data["push"]),
        server=_build_dataclass(ServerConfig, data["server"]),
        console=_build_dataclass(ConsoleConfig, data["console"]),
        services=_build_dataclass(ServicesConfig, services_data),
        source_path=str(config_path) if config_path.is_file() else None,
        base_dir=str(base_dir),
    )

    # P1 影子配置是嵌套 dataclass：YAML/overrides 传 dict 时就地转换
    if isinstance(cfg.grading.shadow_ai, dict):
        cfg.grading.shadow_ai = _build_dataclass(ShadowAIConfig, cfg.grading.shadow_ai)
    if isinstance(cfg.grading.ai_review, dict):
        cfg.grading.ai_review = _build_dataclass(AIReviewConfig, cfg.grading.ai_review)
    if isinstance(cfg.grading.kws_only, dict):
        cfg.grading.kws_only = _build_dataclass(KwsOnlyConfig, cfg.grading.kws_only)
    cfg.grading.kws_only.mode = (
        "legacy"
        if str(cfg.grading.kws_only.mode or "").strip().lower() == "legacy"
        else "strict"
    )
    try:
        cfg.grading.kws_only.min_confidence = max(
            0.0, min(1.0, float(cfg.grading.kws_only.min_confidence))
        )
    except (TypeError, ValueError):
        cfg.grading.kws_only.min_confidence = 0.6
    # 判级收口（合同 §1.2/§1.4/§1.6）：合并开关 / 冲突选源 / 长句切分统一归一化，
    # dict、bool/str 简写与环境变量字符串覆盖都必须容错不崩。
    cfg.grading.merge = _normalize_merge_config(cfg.grading.merge)
    cfg.grading.source_priority = _normalize_source_priority(cfg.grading.source_priority)
    cfg.grading.long_utterance_split = _normalize_long_utterance_split_config(
        cfg.grading.long_utterance_split
    )
    # 判级并发队列（总计划 §1.4）：默认关闭；env/overrides 传标量简写也容错。
    cfg.grading.queue = _normalize_grading_queue_config(cfg.grading.queue)

    # 路径类配置统一展开 ~ / 相对路径，并落到配置所在目录
    cfg.db.path = _resolve_path(cfg.db.path, base_dir)
    cfg.media.root = _resolve_path(cfg.media.root, base_dir)
    cfg.asr.model_dir = _resolve_path(cfg.asr.model_dir, base_dir)
    cfg.emotion.model_dir = _resolve_path(cfg.emotion.model_dir, base_dir)
    cfg.vector.model_dir = _resolve_path(cfg.vector.model_dir, base_dir)
    cfg.vector.index_dir = _resolve_path(cfg.vector.index_dir, base_dir)
    # 关键词等级表也必须按 base_dir 解析：否则换个启动目录就读不到，
    # 演示记分会对所有词返回 None（全 0 分，静默不出线索）
    cfg.grading.keyword_levels_path = _resolve_path(
        cfg.grading.keyword_levels_path, base_dir
    )
    cfg.grading.shadow_ai.log_dir = _resolve_path(cfg.grading.shadow_ai.log_dir, base_dir)
    # 服务拆分（合同 §2/§11）：注册表/期望状态路径同样按 base_dir 解析，
    # disabled 宽容成 SERVICE_IDS 子集（支持 "llm,asr" 字符串写法）。
    cfg.services.mode = str(cfg.services.mode or "").strip()
    cfg.services.disabled = _normalize_disabled(cfg.services.disabled)
    cfg.services.registry_path = _resolve_path(
        cfg.services.registry_path or DEFAULT_REGISTRY_PATH, base_dir
    )
    cfg.services.expected_path = _resolve_path(
        cfg.services.expected_path or DEFAULT_EXPECTED_PATH, base_dir
    )
    return cfg


def get_config(path: Optional[str] = None) -> AppConfig:
    """轻量入口：读取配置并确保运行目录存在。"""
    cfg = load_config(path)
    cfg.ensure_dirs()
    return cfg
