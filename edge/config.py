"""边缘服务配置加载：读取 edge.yaml，产出强类型配置并做启动期校验。

键名对齐 docs/deployment.md §5.2（center_url / box_id / audio.* / kws.* / aed.* /
cache.* / crypto.key_env / inference.*）。其中 §5.2 写的 cache.key_env 作为旧键名兼容读取；
默认值按边缘实际环境与 docs/models.md 的实测模型路径填写。

路径规则：相对路径按“启动进程的工作目录”解析（systemd 单元固定
WorkingDirectory=/home/uw/wscf），与中心 app/config.py 的行为保持一致；不做
“相对配置文件所在目录”解析，避免配置放子目录时数据误落到 config/data 下。
"""
from __future__ import annotations

import copy
import ipaddress
import logging
import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .asr import AsrConfig, latency_trace_env
from .emotion import EmotionConfig
from .segmentation import SegmentationConfig, validate_config as validate_segmentation_config
from urllib.parse import urlsplit

try:  # PyYAML 在边缘机为 5.4.1（系统包）；缺失时给出明确错误而不是静默用默认值
    import yaml  # type: ignore
except Exception:  # pragma: no cover - 依赖缺失时的兜底
    yaml = None

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000  # 两类模型均按 16 kHz 训练，边缘链路固定 16 kHz 单声道

DEFAULT_CONFIG_PATH = "edge.yaml"
ENV_CONFIG_PATH = "WSCF_EDGE_CONFIG"
ENV_BASE_DIR = "WSCF_EDGE_BASE_DIR"


@dataclass
class AudioConfig:
    source: str = "file"  # file | mic | none（none=只收节点 HTTP 上传，不本地回放/采集）
    input: str = "demo-inputs/audio/*.wav"
    device: str = "hw:1,0"  # USB 采集设备（arecord -l 中的 card 1 / device 0）
    mic_backend: str = "arecord"  # arecord | sounddevice
    sample_rate: int = SAMPLE_RATE
    loop: bool = True  # 文件模式循环播放（mic 模式无效）
    realtime: bool = False  # 文件模式按真实时间节奏送帧（演示用）


@dataclass
class KwsConfig:
    enabled: bool = True
    model_dir: str = "~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
    keywords: str = "config/keywords.zh.txt"
    model_prefix: str = "epoch-12-avg-2-chunk-16-left-64"
    int8: bool = False  # 用 *.int8.onnx（体积/速度优先）
    provider: str = "cpu"
    num_threads: int = 2
    keywords_score: float = 1.0
    keywords_threshold: float = 0.25
    max_active_paths: int = 4
    num_trailing_blanks: int = 1
    default_conf: float = 0.8  # 2.0.3 的 get_result() 只返回词，不返回后验分
    detection_latency_ms: int = 640  # chunk-16/left-64 模型的大致检测滞后，用于估算偏移


@dataclass
class AedConfig:
    enabled: bool = True
    model: str = "~/wscf/models/panns-cnn14-audioset/model.onnx"  # PANNs CNN14（32 kHz 输入，图内 log-mel）
    labels: str = ""  # 留空则取 model 同目录 class_labels_indices.csv
    hop_ms: int = 300  # 滑窗步长（0.96 s 窗固定，见 edge/aed.py）
    top_k: int = 10
    min_conf: float = 0.5  # 与中心 acoustic_hit 阈值（>=0.5）对齐；低于该值只记日志不进 aed[]
    # 按类别独立阈值（可选，建议用 aed_margin_test.py 扫描标定）：如 {impact: 0.45, scream: 0.5}
    # 有值时优先于此类的 min_conf；未配置的类别回退 min_conf（叮当类再取 min(min_conf, 0.30)）
    min_conf_by_category: Dict[str, float] = field(default_factory=dict)
    provider: str = "cpu"
    num_threads: int = 2
    max_audio_s: float = 4.0  # 只分析快通道前 4 s，避免 60 s 片段把 CPU 打满


@dataclass
class AcousticChannelConfig:
    """P1-13 声学通道特征：窄带/手机音质/对讲回声 -> phone_call tag。

    只做「场景提示」：随事件 meta.acoustic_channel 上报，判级侧在字段缺失/非法时
    必须降级为纯内容判断（P1-16）。纯 numpy 统计声学，不加载模型、不新增依赖。
    """

    enabled: bool = True
    #: 综合置信度门槛（0~1）；调高更保守（漏标多），调低更激进（误标多）
    min_confidence: float = 0.55


@dataclass
class CacheConfig:
    dir: str = "data/cache"
    retain_days: int = 7
    key_env: str = ""  # 兼容 docs/deployment.md §5.2 旧键名；crypto.key_env 优先


@dataclass
class CryptoConfig:
    key_env: str = "WSCF_CACHE_KEY"


@dataclass
class TriggerConfig:
    frame_ms: int = 30
    pre_roll_s: float = 2.0
    post_roll_s: float = 2.0
    max_clip_s: float = 15.0  # 单片段/单句最长 15 s（2026-12-03 由 60 s 收紧；显式配置仍以配置为准）
    noise_floor_percentile: float = 20.0  # 噪声地板取 RMS dB 的 P20
    floor_window_s: float = 5.0
    initial_floor_db: float = -55.0  # 启动初期/静音素材不足时的初始噪声地板
    # 触发门限 = 噪声地板 + open_db（6~12 dB）。2026-12-03 按"远处/低能量音源不触发"
    # 的要求从 10 dB 提到 12 dB；现场仍应按真实设备误报/漏报标定。
    open_db: float = 12.0
    close_db: float = 6.0  # 释放门限 = 噪声地板 + close_db（双门限迟滞）
    trigger_frames: int = 4  # 连续超触发门限的帧数（3~5）
    release_frames: int = 15  # 连续低于释放门限的帧数后收尾
    # 绝对静音门限（dBFS）：片段进行中，一帧 RMS 低于它时无论噪声地板如何都计入连续
    # 安静帧，避免房间持续低位噪声让片段永不自然收尾；只影响“是否算安静”，不影响触发。
    silence_abs_db: float = -40.0


@dataclass
class ReporterConfig:
    timeout_s: float = 5.0
    retries: int = 3
    backoff_s: float = 1.0
    allow_public_ip: bool = False  # 只允许中心内网/回环地址，防止越界外呼
    outbox_enabled: bool = True
    outbox_max: int = 500
    flush_interval_s: int = 300
    # 事件是否附带音频（中心做 ASR/情绪需要）；演示模式打开
    upload_audio: bool = False


@dataclass
class IngestConfig:
    """节点音频接入服务（edge/ingest_server.py）配置。"""

    enabled: bool = True  # 是否允许启动节点音频接入服务
    host: str = "0.0.0.0"  # 监听地址；默认对边缘内网开放
    port: int = 8765  # 监听端口；模拟节点默认连这个端口
    max_bytes: int = 4 * 1024 * 1024  # 单个请求体上限，超过返回 413
    # 两级回传：首传 4 秒，命中后向节点请求续传（省带宽的关键）
    continuation_enabled: bool = True
    continuation_max_s: float = 60.0     # 首段 + 续传合并后的上限
    continuation_ttl_s: float = 65.0     # 等节点续传的超时（节点可录到 60 秒）；超时用首段补报
    continuation_max_pending: int = 32   # 同时在等的会话数上限
    # 2026-11-29 演示模式：边缘“什么都放”——无 KWS/AED 命中也上报，供中心做情绪/转写
    # 连续分片模式下由边缘三分类门控：关键词/声学命中 → 上报；只有人声 → 也上报
    #（中心要拿它做情绪/黑话/转写，否则 L3「仅负面情绪」永远没有输入）；静音在边缘丢弃。
    report_all: bool = True
    allow_cidrs: List[str] = field(
        default_factory=lambda: ["127.0.0.1/32", "192.168.1.0/24"]
    )  # 来源 IP 白名单，默认本机回环与边缘/节点所在网段
    serialize: bool = True  # true=整个请求串行；false=仅识别链路串行、解码可并行
    # ---- 连续语音合并（节点 4 s 分片 -> 整句；2026-12-03）----
    # true：每节点缓存节点音频，连续有声就继续，安静够久才把整句送 KWS/AED/缓存/上报；
    # false：回退旧的逐片识别/上报逻辑（故障回退与对照用）。
    utterance_merge: bool = True
    # 断句静音（秒）：连续安静多久算一句结束。线上默认 5.0 s，保持不变；
    # 低延迟实验建议 3.0（保守）/ 2.0（推荐目标，需配合固件 2 s 分片）/ 1.5（激进，易切句），
    # 代价与实测方法见 docs/latency-report.md。
    utterance_silence_s: float = 1.5   # 连续安静多久算一句结束（2026-12-08 由 5 s 收紧，缩短等待）
    # 低延迟断句预设：false（默认）=完全按 utterance_silence_s，线上行为不变；
    # true=用 utterance_silence_low_latency_s 一键覆盖，便于 A/B 实测与快速回滚。
    low_latency_utterance: bool = False
    utterance_silence_low_latency_s: float = 2.0  # 预设目标值（建议 2.0；勿低于 1.0）
    utterance_pre_roll_s: float = 0.8  # 句首回听 0.5~1 s，避免吞掉第一个字
    utterance_tail_s: float = 0.5      # 上报音频保留的句尾静音（只影响音频长度，不影响断句）
    utterance_min_s: float = 1.0       # 短于该时长的碎片丢弃
    utterance_max_s: float = 30.0      # 单句安全上限（用户允许 >15 s，30 s 为上限，可配置）
    utterance_idle_flush_s: float = 10.0  # 节点断流多久后 flush 进行中的半句（4 s 片 + 重试余量）
    utterance_max_nodes: int = 64      # 同时缓存音频的节点上限，超出回收最久未活动的缓冲区
    utterance_frame_ms: int = 30       # 触发帧长（与 trigger.frame_ms 独立配置）
    # 静音/人声门控（原模块常量改为可配置，2026-12-03 收紧）
    silence_abs_db: float = -35.0      # 逐片静音预筛绝对下限（原 -45 dB）
    speech_prob_min: float = 0.45      # AED Speech 概率门限（原 0.30；与中心对齐需同步）
    # 轻量高通降噪（只压 80 Hz 以下低频，不做重降噪）；false 可回退到原始 PCM
    highpass_enabled: bool = True
    highpass_hz: float = 80.0


@dataclass
class InferenceConfig:
    """识别线程模型：采集线程只入队，独立推理线程消费，避免长片段阻塞采集丢音频。

    ingest（edge/ingest_server.py）不走队列：它依赖线程局部 _CTX 在同一线程捕获
    KWS/AED 命中与上报结果，仍直接同步调用 EdgeService.handle_segment。
    """

    enabled: bool = True  # false=回退到采集线程同步识别（仅用于故障回退/对照）
    workers: int = 1  # 推理线程数；handle_segment 内部有串行锁保护非线程安全引擎
    queue_max: int = 32  # 有界队列长度；满时按 drop_policy 丢弃并计数
    drop_policy: str = "oldest"  # oldest=丢最旧（默认，避免错过刚发生的片段）；newest=丢新片段


@dataclass
class LogConfig:
    level: str = "INFO"
    # 链路时延打点（INFO，默认关）：音频片到达 / VAD 结束 / ASR 起止 / 入库 / 上报耗时。
    # 也可用环境变量 WSCF_LATENCY_TRACE=1 跨进程强制打开（优先级高于本项）。
    # 只输出阶段、计数与耗时字段，不打印音频内容或转写文本。
    latency_trace: bool = False


@dataclass
class MessageWriteConfig:
    """边缘直写实时消息（core.transcripts + public.message）配置。

    默认关闭：不建数据库连接、不导入 psycopg，边缘行为与旧版完全一致。开启后
    "整句识别完成、NodeEvent 已构造"即写库，中心只判级。目标库 DSN 可用环境变量
    WSCF_EDGE_DSN（优先）或本节的 dsn；密码等秘密建议只放环境变量/EnvironmentFile。
    """

    enabled: bool = False  # 默认关闭：生产行为不变
    dsn: str = ""  # 目标库 DSN；留空则只读环境变量 WSCF_EDGE_DSN
    slang_path: str = "config/slang_terms.json"  # public.slang_terms 不可用时的回退语料
    slang_refresh_s: float = 60.0  # 黑话语料缓存 TTL（秒）
    connect_timeout_s: float = 3.0  # 建连超时（秒）；库不可用时不长时间阻塞识别链路


@dataclass
class EdgeConfig:
    center_url: str = "http://192.168.1.142:8080"
    node_id: str = "cell-07-bed-01"
    box_id: str = "BOX01"
    audio: AudioConfig = field(default_factory=AudioConfig)
    kws: KwsConfig = field(default_factory=KwsConfig)
    aed: AedConfig = field(default_factory=AedConfig)
    # 声学通道特征（phone_call tag）：现场无通道元数据时的物理线索
    acoustic_channel: AcousticChannelConfig = field(default_factory=AcousticChannelConfig)
    # 边缘端推理（2026-12-05）：实时转写 + 情绪基线偏离，随事件上报中心
    asr: AsrConfig = field(default_factory=AsrConfig)
    emotion: EmotionConfig = field(default_factory=EmotionConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    crypto: CryptoConfig = field(default_factory=CryptoConfig)
    trigger: TriggerConfig = field(default_factory=TriggerConfig)
    reporter: ReporterConfig = field(default_factory=ReporterConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    # 整句断句（B 阶段合同 §1.3）：能量静音/最长时长/字数再切，一条音频可出多条线索
    segmentation: SegmentationConfig = field(default_factory=SegmentationConfig)
    inference: InferenceConfig = field(default_factory=InferenceConfig)
    log: LogConfig = field(default_factory=LogConfig)
    # 边缘直写实时消息（默认关闭；开启后写 core.transcripts + public.message，中心只判级）
    message_write: MessageWriteConfig = field(default_factory=MessageWriteConfig)
    # 运行时信息，不来自 YAML
    source_path: Optional[str] = None
    base_dir: str = "."

    def to_dict(self) -> Dict[str, Any]:
        """返回可序列化配置（日志与 --selftest 展示用）。

        message_write.dsn 可能含口令，统一脱敏成 ***（只表示"已配置"），
        避免 DEBUG 日志/自检输出把生产库口令写进 journald。
        """
        data = _as_dict(self)
        data.pop("source_path", None)
        data.pop("base_dir", None)
        section = data.get("message_write")
        if isinstance(section, dict) and section.get("dsn"):
            section["dsn"] = "***"
        return data


def _as_dict(obj: Any) -> Any:
    if is_dataclass(obj):
        return {f.name: _as_dict(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, list):
        return [_as_dict(item) for item in obj]
    return obj


def _defaults() -> Dict[str, Any]:
    """由 dataclass 默认值生成默认配置，避免两处维护；运行时字段不参与合并。"""
    data = _as_dict(EdgeConfig())
    data.pop("source_path", None)
    data.pop("base_dir", None)
    return data


DEFAULTS: Dict[str, Any] = _defaults()


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(value)))


def _resolve_path(value: str, base_dir: Path) -> str:
    expanded = Path(_expand(value))
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return str(expanded.resolve())


def _read_yaml(path: Path) -> Dict[str, Any]:
    if yaml is None:  # pragma: no cover
        raise RuntimeError("缺少 PyYAML，无法读取配置文件 %s（pip install --user PyYAML）" % path)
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


def _warn_unknown(data: Dict[str, Any]) -> None:
    known = {f.name for f in fields(EdgeConfig)} - {"source_path", "base_dir"}
    for key in data:
        if key not in known:
            logger.warning("edge.yaml 存在未识别顶层键: %s（已忽略）", key)
    for section in (
        "audio",
        "kws",
        "aed",
        "acoustic_channel",
        "cache",
        "crypto",
        "trigger",
        "reporter",
        "ingest",
        "segmentation",
        "inference",
        "log",
        "message_write",
    ):
        value = data.get(section)
        if not isinstance(value, dict):
            continue
        cls = {
            "audio": AudioConfig,
            "kws": KwsConfig,
            "aed": AedConfig,
            "acoustic_channel": AcousticChannelConfig,
            "cache": CacheConfig,
            "crypto": CryptoConfig,
            "trigger": TriggerConfig,
            "reporter": ReporterConfig,
            "ingest": IngestConfig,
            "segmentation": SegmentationConfig,
            "inference": InferenceConfig,
            "log": LogConfig,
            "message_write": MessageWriteConfig,
        }[section]
        allowed = {f.name for f in fields(cls)}
        for key in value:
            if key not in allowed:
                logger.warning("edge.yaml 存在未识别键: %s.%s（已忽略）", section, key)


def _build_dataclass(cls: Any, data: Dict[str, Any], section: str) -> Any:
    if data is None:
        return cls()
    if not isinstance(data, dict):
        raise ValueError("配置节 %s 必须是映射" % section)
    allowed = {f.name for f in fields(cls)}
    kwargs = {key: value for key, value in data.items() if key in allowed}
    return cls(**kwargs)


def check_center_url(url: str, allow_public_ip: bool) -> None:
    parts = urlsplit(str(url))
    if parts.scheme not in ("http", "https"):
        raise ValueError("center_url 必须以 http:// 或 https:// 开头: %s" % url)
    if not parts.hostname:
        raise ValueError("center_url 缺少主机名: %s" % url)
    if parts.username or parts.password:
        raise ValueError("center_url 不允许携带用户名/口令: %s" % url)
    if parts.query or parts.fragment:
        raise ValueError("center_url 不允许 query/fragment: %s" % url)
    if parts.path not in ("", "/"):
        raise ValueError("center_url 只写到端口，路径由 reporter 追加 /v1/events: %s" % url)
    host = parts.hostname
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # 主机名（如 center.local）放行：解析到公网的风险由部署网络与白名单控制
        return
    if ip.is_global and not allow_public_ip:
        raise ValueError(
            "center_url 指向公网地址 %s；边缘只允许上报到内网中心。"
            "确属需要请在 reporter.allow_public_ip 显式放行" % host
        )


def _validate(cfg: EdgeConfig) -> None:
    if not str(cfg.box_id).strip():
        raise ValueError("box_id 不能为空")
    if not str(cfg.node_id).strip():
        raise ValueError("node_id 不能为空")
    check_center_url(cfg.center_url, cfg.reporter.allow_public_ip)

    if cfg.audio.source not in ("file", "mic", "none"):
        raise ValueError("audio.source 只能是 file / mic / none: %s" % cfg.audio.source)
    if cfg.audio.mic_backend not in ("arecord", "sounddevice"):
        raise ValueError("audio.mic_backend 只能是 arecord 或 sounddevice: %s" % cfg.audio.mic_backend)
    if int(cfg.audio.sample_rate) != SAMPLE_RATE:
        raise ValueError(
            "audio.sample_rate 必须为 %d（KWS/AED 模型固定 16 kHz），当前 %s"
            % (SAMPLE_RATE, cfg.audio.sample_rate)
        )
    if not str(cfg.audio.input).strip():
        raise ValueError("audio.input 不能为空（文件模式为 wav 路径或通配符）")

    tr = cfg.trigger
    if int(tr.frame_ms) < 10 or int(tr.frame_ms) > 100:
        raise ValueError("trigger.frame_ms 需在 10~100 之间: %s" % tr.frame_ms)
    if float(tr.pre_roll_s) < 0 or float(tr.post_roll_s) < 0:
        raise ValueError("trigger.pre_roll_s / post_roll_s 不能为负")
    if float(tr.max_clip_s) < float(tr.pre_roll_s) + float(tr.post_roll_s):
        raise ValueError("trigger.max_clip_s 不能小于 pre_roll_s + post_roll_s")
    if not (1 <= float(tr.noise_floor_percentile) <= 99):
        raise ValueError("trigger.noise_floor_percentile 需在 1~99 之间")
    if float(tr.floor_window_s) <= 0:
        raise ValueError("trigger.floor_window_s 必须大于 0")
    if not (-120.0 <= float(tr.initial_floor_db) <= -6.0):
        raise ValueError("trigger.initial_floor_db 需在 -120 ~ -6 dBFS 之间")
    if not (float(tr.close_db) < float(tr.open_db)):
        raise ValueError("双门限要求 trigger.close_db < trigger.open_db（迟滞）")
    if not (3 <= int(tr.trigger_frames) <= 5):
        raise ValueError("trigger.trigger_frames 需在 3~5 之间（连续超限帧数）")
    if int(tr.release_frames) < 1:
        raise ValueError("trigger.release_frames 必须 >= 1")
    if not (-120.0 <= float(tr.silence_abs_db) <= -6.0):
        raise ValueError("trigger.silence_abs_db 需在 -120 ~ -6 dBFS 之间: %s" % tr.silence_abs_db)

    if str(cfg.cache.dir).strip() == "":
        raise ValueError("cache.dir 不能为空")
    if int(cfg.cache.retain_days) < 1:
        raise ValueError("cache.retain_days 必须 >= 1")
    if not str(cfg.crypto.key_env).strip():
        raise ValueError("crypto.key_env 不能为空（AES-256-GCM 密钥所在环境变量名）")

    if cfg.kws.enabled:
        if not str(cfg.kws.model_dir).strip():
            raise ValueError("kws.model_dir 不能为空")
        if not str(cfg.kws.keywords).strip():
            raise ValueError("kws.keywords 不能为空")
        if not (0.0 <= float(cfg.kws.keywords_threshold) <= 1.0):
            raise ValueError("kws.keywords_threshold 需在 0~1 之间")
        if float(cfg.kws.keywords_score) <= 0:
            raise ValueError("kws.keywords_score 必须大于 0")
        if int(cfg.kws.num_trailing_blanks) < 0:
            raise ValueError("kws.num_trailing_blanks 不能为负")
        if not (0.0 <= float(cfg.kws.default_conf) <= 1.0):
            raise ValueError("kws.default_conf 需在 0~1 之间")

    if cfg.aed.enabled:
        if not str(cfg.aed.model).strip():
            raise ValueError("aed.model 不能为空（PANNs CNN14 model.onnx 路径或模型目录）")
        if int(cfg.aed.hop_ms) < 50:
            raise ValueError("aed.hop_ms 不能小于 50")
        if not (0.0 <= float(cfg.aed.min_conf) <= 1.0):
            raise ValueError("aed.min_conf 需在 0~1 之间")
        bad = [c for c, v in (cfg.aed.min_conf_by_category or {}).items()
               if str(c) not in ("scream", "impact", "glass_break", "metal_scrape")
               or not (0.0 <= float(v) <= 1.0)]
        if bad:
            raise ValueError("aed.min_conf_by_category 键必须是四类（scream/impact/glass_break/metal_scrape）且取值 0~1: %s" % bad)
        if float(cfg.aed.max_audio_s) <= 0:
            raise ValueError("aed.max_audio_s 必须大于 0")

    if not isinstance(cfg.acoustic_channel.enabled, bool):
        raise ValueError("acoustic_channel.enabled 必须为布尔值")
    if not (0.0 <= float(cfg.acoustic_channel.min_confidence) <= 1.0):
        raise ValueError("acoustic_channel.min_confidence 需在 0~1 之间")

    if float(cfg.reporter.timeout_s) <= 0:
        raise ValueError("reporter.timeout_s 必须大于 0")
    if not (1 <= int(cfg.reporter.retries) <= 10):
        raise ValueError("reporter.retries 需在 1~10 之间（含首次发送）")
    if float(cfg.reporter.backoff_s) < 0:
        raise ValueError("reporter.backoff_s 不能为负")
    if int(cfg.reporter.flush_interval_s) < 0:
        raise ValueError("reporter.flush_interval_s 不能为负")

    ic = cfg.ingest
    if not isinstance(ic.enabled, bool):
        raise ValueError("ingest.enabled 必须为布尔值")
    if not isinstance(ic.serialize, bool):
        raise ValueError("ingest.serialize 必须为布尔值")
    if not str(ic.host).strip():
        raise ValueError("ingest.host 不能为空")
    if not isinstance(ic.port, int) or isinstance(ic.port, bool) or not (1 <= int(ic.port) <= 65535):
        raise ValueError("ingest.port 需为 1~65535 的整数: %s" % (ic.port,))
    if (
        not isinstance(ic.max_bytes, int)
        or isinstance(ic.max_bytes, bool)
        or int(ic.max_bytes) < 1024
    ):
        raise ValueError("ingest.max_bytes 需为不小于 1024 的整数: %s" % (ic.max_bytes,))
    if not isinstance(ic.allow_cidrs, list) or not ic.allow_cidrs:
        raise ValueError("ingest.allow_cidrs 必须为非空列表（如 [\"127.0.0.1/32\"]）")
    for cidr in ic.allow_cidrs:
        try:
            ipaddress.ip_network(str(cidr), strict=False)
        except ValueError as exc:
            raise ValueError("ingest.allow_cidrs 含非法网段 %r: %s" % (cidr, exc)) from exc

    # ---- 连续语音合并（节点 4 s 分片 -> 整句）----
    if not isinstance(ic.utterance_merge, bool):
        raise ValueError("ingest.utterance_merge 必须为布尔值")
    if (
        not isinstance(ic.utterance_frame_ms, int)
        or isinstance(ic.utterance_frame_ms, bool)
        or not (10 <= int(ic.utterance_frame_ms) <= 100)
    ):
        raise ValueError("ingest.utterance_frame_ms 需为 10~100 的整数: %s" % (ic.utterance_frame_ms,))
    if not (0.5 <= float(ic.utterance_silence_s) <= 30.0):
        raise ValueError("ingest.utterance_silence_s 需在 0.5~30 秒之间: %s" % ic.utterance_silence_s)
    if not isinstance(ic.low_latency_utterance, bool):
        raise ValueError("ingest.low_latency_utterance 必须为布尔值")
    if not (0.5 <= float(ic.utterance_silence_low_latency_s) <= 10.0):
        raise ValueError(
            "ingest.utterance_silence_low_latency_s 需在 0.5~10 秒之间: %s"
            % ic.utterance_silence_low_latency_s
        )
    # 低延迟断句的现场风险提示（只告警不拒绝）：4 s 分片下句尾仍受分片边界影响，
    # 且 < 2 s 的静音门限会把自然停顿切成多句，需配合固件 2 s 分片与 min_s 调参。
    effective_silence_s = (
        float(ic.utterance_silence_low_latency_s)
        if ic.low_latency_utterance
        else float(ic.utterance_silence_s)
    )
    if effective_silence_s < 2.0:
        logger.warning(
            "ingest 断句静音 %.1fs < 2.0s：自然停顿可能被切成多句，且句尾延迟仍受"
            "节点 4 s 分片边界限制；建议先配合固件 2 s 分片并抬高 utterance_min_s，"
            "实测与代价见 docs/latency-report.md",
            effective_silence_s,
        )
    if not (0.0 <= float(ic.utterance_pre_roll_s) <= 2.0):
        raise ValueError("ingest.utterance_pre_roll_s 需在 0~2 秒之间: %s" % ic.utterance_pre_roll_s)
    if not (0.0 <= float(ic.utterance_tail_s) <= 5.0):
        raise ValueError("ingest.utterance_tail_s 需在 0~5 秒之间: %s" % ic.utterance_tail_s)
    if not (1.0 <= float(ic.utterance_max_s) <= 60.0):
        raise ValueError("ingest.utterance_max_s 需在 1~60 秒之间: %s" % ic.utterance_max_s)
    if float(ic.utterance_max_s) < float(ic.utterance_pre_roll_s) + float(ic.utterance_frame_ms) / 1000.0:
        raise ValueError("ingest.utterance_max_s 不能小于 utterance_pre_roll_s + 一帧")
    if not (0.0 <= float(ic.utterance_min_s) <= float(ic.utterance_max_s)):
        raise ValueError(
            "ingest.utterance_min_s 需在 0~utterance_max_s 之间: %s" % ic.utterance_min_s
        )
    if not (1.0 <= float(ic.utterance_idle_flush_s) <= 120.0):
        raise ValueError("ingest.utterance_idle_flush_s 需在 1~120 秒之间: %s" % ic.utterance_idle_flush_s)
    if (
        not isinstance(ic.utterance_max_nodes, int)
        or isinstance(ic.utterance_max_nodes, bool)
        or not (1 <= int(ic.utterance_max_nodes) <= 2048)
    ):
        raise ValueError("ingest.utterance_max_nodes 需为 1~2048 的整数: %s" % (ic.utterance_max_nodes,))
    if not (-120.0 <= float(ic.silence_abs_db) <= -6.0):
        raise ValueError("ingest.silence_abs_db 需在 -120 ~ -6 dBFS 之间: %s" % ic.silence_abs_db)
    if not (0.0 <= float(ic.speech_prob_min) <= 1.0):
        raise ValueError("ingest.speech_prob_min 需在 0~1 之间: %s" % ic.speech_prob_min)
    if not isinstance(ic.highpass_enabled, bool):
        raise ValueError("ingest.highpass_enabled 必须为布尔值")
    if not (0.0 < float(ic.highpass_hz) < SAMPLE_RATE / 2.0):
        raise ValueError("ingest.highpass_hz 需在 (0, %d) 内: %s" % (SAMPLE_RATE // 2, ic.highpass_hz))

    # ---- 整句断句（合同 §1.3；校验逻辑集中在 edge.segmentation，避免两处口径）----
    seg = cfg.segmentation
    validate_segmentation_config(seg)
    if bool(seg.enabled) and float(seg.max_segment_s) > float(ic.utterance_max_s):
        logger.warning(
            "segmentation.max_segment_s(%.1fs) 大于 ingest.utterance_max_s(%.1fs)："
            "整句会先被 utterance_max_s 截断，超过 %.1fs 的强切不会生效",
            float(seg.max_segment_s), float(ic.utterance_max_s), float(ic.utterance_max_s),
        )

    inf = cfg.inference
    if not isinstance(inf.enabled, bool):
        raise ValueError("inference.enabled 必须为布尔值")
    if (
        not isinstance(inf.workers, int)
        or isinstance(inf.workers, bool)
        or not (1 <= int(inf.workers) <= 8)
    ):
        raise ValueError("inference.workers 需为 1~8 的整数: %s" % (inf.workers,))
    if (
        not isinstance(inf.queue_max, int)
        or isinstance(inf.queue_max, bool)
        or not (1 <= int(inf.queue_max) <= 4096)
    ):
        raise ValueError("inference.queue_max 需为 1~4096 的整数: %s" % (inf.queue_max,))
    if str(inf.drop_policy) not in ("oldest", "newest"):
        raise ValueError("inference.drop_policy 只能是 oldest 或 newest: %s" % (inf.drop_policy,))

    mw = cfg.message_write
    if not isinstance(mw.enabled, bool):
        raise ValueError("message_write.enabled 必须为布尔值")
    if not isinstance(mw.dsn, str):
        raise ValueError("message_write.dsn 必须为字符串（DSN 也可只放环境变量 WSCF_EDGE_DSN）")
    if not str(mw.slang_path).strip():
        raise ValueError("message_write.slang_path 不能为空（黑话 JSON 回退路径）")
    if not (
        isinstance(mw.connect_timeout_s, (int, float))
        and not isinstance(mw.connect_timeout_s, bool)
        and 0.5 <= float(mw.connect_timeout_s) <= 60.0
    ):
        raise ValueError(
            "message_write.connect_timeout_s 需在 0.5~60 秒之间: %s" % (mw.connect_timeout_s,)
        )
    if not (
        isinstance(mw.slang_refresh_s, (int, float))
        and not isinstance(mw.slang_refresh_s, bool)
        and 0.0 <= float(mw.slang_refresh_s) <= 86400.0
    ):
        raise ValueError(
            "message_write.slang_refresh_s 需在 0~86400 秒之间: %s" % (mw.slang_refresh_s,)
        )
    if mw.enabled and not (str(mw.dsn).strip() or os.environ.get("WSCF_EDGE_DSN", "").strip()):
        # 只警告不拒绝：DSN 属部署期秘密，可能由 systemd EnvironmentFile 在启动后才可见；
        # 运行期由 edge.message_writer 再判一次并自动停用（不影响识别/上报）。
        logger.warning(
            "message_write.enabled=true 但未配置 DSN（环境变量 WSCF_EDGE_DSN 或 "
            "message_write.dsn）：边缘直写消息将不写库，识别/上报不受影响"
        )

    if cfg.log.level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError("log.level 非法: %s" % cfg.log.level)


def load_config(path: Optional[str] = None, overrides: Optional[Dict[str, Any]] = None) -> EdgeConfig:
    """加载边缘配置。

    优先级：显式 overrides > edge.yaml > 内置默认值。相对路径相对启动进程工作目录。
    """
    candidate = path or os.environ.get(ENV_CONFIG_PATH) or DEFAULT_CONFIG_PATH
    config_path = Path(_expand(candidate)).resolve()
    explicit = bool(path or os.environ.get(ENV_CONFIG_PATH))
    base_dir = Path(_expand(os.environ.get(ENV_BASE_DIR) or str(Path.cwd()))).resolve()

    if not config_path.is_file():
        if explicit:
            raise FileNotFoundError("边缘配置文件不存在: %s" % config_path)
        logger.warning("未找到 %s，使用内置默认配置", config_path)
        file_data: Dict[str, Any] = {}
    else:
        file_data = _read_yaml(config_path)

    data = _merge(DEFAULTS, file_data)
    if overrides:
        data = _merge(data, overrides)
    _warn_unknown(data)

    cfg = EdgeConfig(
        center_url=str(data["center_url"]),
        node_id=str(data["node_id"]),
        box_id=str(data["box_id"]),
        audio=_build_dataclass(AudioConfig, data.get("audio"), "audio"),
        kws=_build_dataclass(KwsConfig, data.get("kws"), "kws"),
        aed=_build_dataclass(AedConfig, data.get("aed"), "aed"),
        acoustic_channel=_build_dataclass(
            AcousticChannelConfig, data.get("acoustic_channel"), "acoustic_channel"
        ),
        asr=_build_dataclass(AsrConfig, data.get("asr"), "asr"),
        emotion=_build_dataclass(EmotionConfig, data.get("emotion"), "emotion"),
        cache=_build_dataclass(CacheConfig, data.get("cache"), "cache"),
        crypto=_build_dataclass(CryptoConfig, data.get("crypto"), "crypto"),
        trigger=_build_dataclass(TriggerConfig, data.get("trigger"), "trigger"),
        reporter=_build_dataclass(ReporterConfig, data.get("reporter"), "reporter"),
        ingest=_build_dataclass(IngestConfig, data.get("ingest"), "ingest"),
        segmentation=_build_dataclass(
            SegmentationConfig, data.get("segmentation"), "segmentation"
        ),
        inference=_build_dataclass(InferenceConfig, data.get("inference"), "inference"),
        log=_build_dataclass(LogConfig, data.get("log"), "log"),
        message_write=_build_dataclass(
            MessageWriteConfig, data.get("message_write"), "message_write"
        ),
        source_path=str(config_path) if config_path.is_file() else None,
        base_dir=str(base_dir),
    )

    # 旧键名兼容：docs/deployment.md §5.2 早期写作 cache.key_env
    crypto_explicit = isinstance(file_data.get("crypto"), dict) and bool(file_data["crypto"].get("key_env"))
    if cfg.cache.key_env and not crypto_explicit:
        cfg.crypto.key_env = str(cfg.cache.key_env)

    # 低延迟断句预设：仅显式开关才覆盖；默认 false → 线上 utterance_silence_s 行为完全不变。
    if cfg.ingest.low_latency_utterance:
        cfg.ingest.utterance_silence_s = float(cfg.ingest.utterance_silence_low_latency_s)

    # 时延打点开关：WSCF_LATENCY_TRACE（True/False）优先于 log.latency_trace；
    # ASR 引擎只拿到 AsrConfig，这里把开关传播过去，避免两处各配一次。
    env_trace = latency_trace_env()
    if env_trace is not None:
        cfg.log.latency_trace = env_trace
    if cfg.log.latency_trace:
        cfg.asr.latency_trace = True

    # 路径类配置统一展开 ~ / 环境变量 / 相对路径
    cfg.audio.input = _resolve_path(cfg.audio.input, base_dir)
    cfg.kws.model_dir = _resolve_path(cfg.kws.model_dir, base_dir)
    cfg.kws.keywords = _resolve_path(cfg.kws.keywords, base_dir)
    cfg.aed.model = _resolve_path(cfg.aed.model, base_dir)
    if cfg.aed.labels:
        cfg.aed.labels = _resolve_path(cfg.aed.labels, base_dir)
    cfg.cache.dir = _resolve_path(cfg.cache.dir, base_dir)

    # 边缘直写消息：DSN 允许写在 YAML，也允许只给环境变量；空值统一成空串。
    cfg.message_write.dsn = (
        "" if cfg.message_write.dsn is None else str(cfg.message_write.dsn).strip()
    )
    cfg.message_write.slang_path = (
        "" if cfg.message_write.slang_path is None else str(cfg.message_write.slang_path).strip()
    )
    if cfg.message_write.slang_path:
        cfg.message_write.slang_path = _resolve_path(cfg.message_write.slang_path, base_dir)

    _validate(cfg)
    return cfg


def get_config(path: Optional[str] = None) -> EdgeConfig:
    """便捷入口：加载并校验配置（目录由 cache/main 创建）。"""
    return load_config(path)
