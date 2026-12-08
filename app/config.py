"""中心服务配置加载：合并 config.yaml 与环境变量，产出强类型配置对象。"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # 本地校验环境可能没有 PyYAML；缺失时退化为“仅环境变量”模式
    import yaml  # type: ignore
except Exception:  # pragma: no cover - 依赖缺失时的兜底
    yaml = None

ENV_PREFIX = "WSCF_"
DEFAULT_CONFIG_PATH = "config.yaml"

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
        "context_window_s": 60,
        "context_prev": 2,
        "context_next": 2,
        "hard_signals": ["救命", "我不行了", "别打了", "捅死", "流血", "自杀", "想死"],
        "slang_path": "config/slang_terms.json",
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
class GradingConfig:
    # ---- 判级 v3（上下文判级，2026-12-06）----
    # per_utterance=旧逻辑（每句判级，默认，兼容回滚）；context=快慢路径
    mode: str = "per_utterance"
    context_window_s: int = 60          # 会话上下文窗口（秒）
    context_prev: int = 2               # 取前 N 句
    context_next: int = 2               # 等后 N 句（finalize 时已到）
    # 硬信号（快通道：立即 L1 待复核，可被上下文复核降级）
    hard_signals: List[str] = field(
        default_factory=lambda: ["救命", "我不行了", "别打了", "捅死", "流血", "自杀", "想死"]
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
    }
    for env_name, target in aliases.items():
        if target and env_name in os.environ:
            section, key = target
            override.setdefault(section, {})[key] = _coerce(data[section][key], os.environ[env_name])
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
        source_path=str(config_path) if config_path.is_file() else None,
        base_dir=str(base_dir),
    )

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
    return cfg


def get_config(path: Optional[str] = None) -> AppConfig:
    """轻量入口：读取配置并确保运行目录存在。"""
    cfg = load_config(path)
    cfg.ensure_dirs()
    return cfg
