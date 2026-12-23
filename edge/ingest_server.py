"""节点 -> 边缘音频接入 HTTP 服务（标准库 http.server，无第三方 Web 框架）。

职责边界：
- 提供节点上传 POST /v1/node/audio、健康检查 GET /health，以及采集开关管理端点
  GET /admin/state、POST /admin/pause、POST /admin/resume（暂停 = 丢弃新上传，不识别不上报）；
- 提供 GET /v1/clips/<clip_ref>：把加密缓存片段解密后以 audio/wav 返回（节点/看板回听），
  可选环境变量 WSCF_EDGE_CLIP_TOKEN + 请求头 X-Edge-Token 鉴权，未配置时依赖 allow_cidrs；
- 收到节点上传的 WAV / PCM16LE 后，默认进入“连续语音合并”（ingest.utterance_merge=true）：
  每节点 UtteranceBuffer 按 30 ms 帧喂 EnergyTrigger，有声继续、连续安静 1.5 s 收尾，
  把整句交给 edge.main.EdgeService.handle_segment（KWS/AED 识别 -> AES-GCM 缓存 ->
  事件上报中心），不再逐片上报；ingest.utterance_merge=false 时回退旧的逐片逻辑；
- 通过实例级包装 KWS/AED/Reporter 捕获识别命中与上报结果（回退路径同步可见；
  合并路径在独立收尾线程处理，响应里只给 action=buffering/finished）；
- 除 /v1/clips 的可选 token 外不做鉴权（内网 MVP），但校验来源 IP 白名单 ingest.allow_cidrs；
- 不访问 center_url 以外的地址，不调用 LLM。

线程模型：ThreadingHTTPServer 每个连接一个线程；handle_segment 及其识别/缓存/上报
链路始终由进程内一把锁串行化（sherpa-onnx 引擎与 EdgeService 的计数器/序号不是
线程安全的）。ingest.serialize=true（默认）时整个请求（含解码）串行；false 时仅
识别链路串行、base64/WAV 解码可并行。两种模式都不会并发进入 handle_segment。
连续语音合并的整句识别在独立 ingest-utterance-finisher 线程串行执行，HTTP 请求线程
只做缓冲与入队，节点每片都能快速拿到 200（不会等待 KWS/AED/上报而超时）。
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import posixpath
import queue
import re
import signal
import sys
import threading
import time
import wave
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import numpy as np

from . import __version__
from .aed import AudioTaggingEngine, AedModelError
from .asr import latency_trace_enabled
from .cache import Cache, CacheError, CacheKeyError
from .config import SAMPLE_RATE, EdgeConfig, IngestConfig, load_config
from .kws import KeywordSpotterEngine, KwsModelError
from .main import EdgeService, _build_aed, _build_kws, _setup_logging

# ingest 上传的是完整文件，允许分析的音频窗口比快通道更长（快通道默认 4 s）。
INGEST_AED_MAX_AUDIO_S = 30.0
# 边缘三分类门控（节点持续分片上传后，由边缘决定"上不上中心"）：
# 2026-12-03 收紧：Speech 概率 0.30 -> 0.45、静音绝对下限 -45 -> -35 dBFS，
# 远处/低能量音源不触发、不产生中心转写；现场按真实设备标定（可配置）：
#   ingest.speech_prob_min / ingest.silence_abs_db
SPEECH_PROB_MIN = 0.45      # 与中心 app/pipeline.py 的 SPEECH_PROB_MIN 对齐（需同步改中心）
SILENCE_MARGIN_DB = 3.0     # 片段 RMS 低于「片段内底噪 + 3 dB」→ 纯静音，直接丢
SILENCE_ABS_DB = -35.0      # 静音预筛的绝对下限：比这更响的片段一律交给模型判（
                            # 节点若仍开 AGC，电平会被归一化到 ~-20 dBFS，此时预筛自动失效，
                            # 只靠下文的 Speech 概率门控，避免误杀真人说话）
KWS_DEDUPE_MS = 3000        # 重叠窗里同一关键词重复命中的去重间隔（实测 2 s 后仍会重复报一次）
KWS_OVERLAP_S = 2.0         # 给 KWS 的重叠窗：本片 + 前片尾部 2 s（防跨片切词）
from .reporter import Reporter
from .trigger import Segment, rms_db
from .utterance import HighPassFilter, UtteranceBuffer, UtteranceParams

logger = logging.getLogger(__name__)


def _trace(enabled: bool, stage: str, **fields: Any) -> None:
    """链路时延打点：仅开关打开时输出 INFO，格式固定为 LATENCY stage=... k=v。

    只接受标量字段（计数/毫秒/节点名），调用方不得传入音频样本或转写文本；
    这里也把浮点统一保留 1 位小数，方便 grep/awk 后处理。
    """
    if not enabled:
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


DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
NOISE_FLOOR_FRAME_MS = 30
_CTX = threading.local()  # 当前线程正在处理的请求上下文（实例级包装器读取）

# 片段回听（GET /v1/clips/<clip_ref>）：把 AES-GCM 缓存里的片段解密后原样回给节点/看板。
# 鉴权用环境变量而不是配置文件：token 属于部署期秘密，不进 edge.yaml / 仓库。
CLIP_PATH_PREFIX = "/v1/clips/"
CLIP_TOKEN_ENV = "WSCF_EDGE_CLIP_TOKEN"
CLIP_TOKEN_HEADER = "X-Edge-Token"
CLIP_MAX_FILENAME_CHARS = 120
# 未知路径提示只维护一份，避免 GET/POST 两处各自维护时漏掉新路由。
AVAILABLE_PATHS = (
    "/health /admin/state /admin/pause /admin/resume /admin/recording /v1/node/audio /v1/clips/<clip_ref>"
)
_CLIP_FILENAME_RE = re.compile(r"[^0-9A-Za-z._-]")


class IngestError(Exception):
    """带 HTTP 状态码与契约错误码的接入层异常。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        """记录 HTTP 状态码、契约错误码与可读错误信息。"""
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)


def _error_response(exc: IngestError) -> Dict[str, Any]:
    """按 api-contract §2 的通用结构生成错误响应体。"""
    return {"ok": False, "data": None, "error": {"code": exc.code, "message": exc.message}}


def _now_ms() -> int:
    """返回服务器当前 Unix 毫秒时间戳。"""
    return int(time.time() * 1000)


def _is_int(value: Any) -> bool:
    """判断是否为真正的整数（排除 bool）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    """判断是否为有限数值（排除 bool/NaN/Inf）。"""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


@dataclass
class _NodeRequest:
    """一次已通过字段校验的节点上传请求。

    phase="primary" 是首次回传（4 秒片段）；phase="extended" 是边缘命中后请求的续传，
    必须携带 request_id，服务端据此把续传拼到首段后一起识别与上报。
    """

    node_id: str
    ts_ms: int
    energy_db: float
    samples: np.ndarray
    meta: Dict[str, Any]
    phase: str = "primary"
    request_id: str = ""
    supports_continuation: bool = False


@dataclass
class _RequestContext:
    """单次 handle_segment 调用期间被抓取的识别/上报信息。"""

    node_id: str
    meta: Dict[str, Any]
    kws_hits: List[Any] = field(default_factory=list)
    aed_hits: List[Any] = field(default_factory=list)
    event: Optional[Dict[str, Any]] = None
    reported: bool = False
    reporter_error: Optional[str] = None
    # 三分类门控：keyword / acoustic / segment / drop
    action: str = ""
    speech_prob: float = 0.0
    # 交给 KWS 的重叠窗（本片 + 前片尾部）；kws_offset_shift 是窗相对本片起点的前移毫秒
    kws_window: Optional[np.ndarray] = None
    kws_offset_shift: int = 0
    kws_dedupe: Optional[Any] = None
    report_all: bool = False


def _decode_audio(
    audio_b64: str, audio_format: str, sample_rate: int, channels: int
) -> np.ndarray:
    """把 base64 的 WAV/PCM16LE 解码为 float32 单声道 16 kHz 数组。"""
    try:
        blob = base64.b64decode(audio_b64.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise IngestError(400, "E_BAD_AUDIO", "audio_b64 不是合法 base64: %s" % exc) from exc
    if not blob:
        raise IngestError(400, "E_BAD_AUDIO", "audio_b64 解码后为空")

    if audio_format == "wav":
        try:
            with wave.open(io.BytesIO(blob), "rb") as handle:
                wav_channels = int(handle.getnchannels())
                wav_rate = int(handle.getframerate())
                wav_width = int(handle.getsampwidth())
                frames = handle.readframes(handle.getnframes())
        except (wave.Error, EOFError) as exc:
            raise IngestError(
                400, "E_BAD_AUDIO", "WAV 解码失败（仅支持未压缩 PCM WAV）: %s" % exc
            ) from exc
        if wav_channels != 1:
            raise IngestError(
                400, "E_BAD_AUDIO", "WAV 声道数=%d，必须是单声道" % wav_channels
            )
        if wav_rate != SAMPLE_RATE or wav_rate != sample_rate:
            raise IngestError(
                400,
                "E_BAD_AUDIO",
                "WAV 采样率=%d，必须是 %d" % (wav_rate, SAMPLE_RATE),
            )
        if wav_width != 2:
            raise IngestError(
                400,
                "E_BAD_AUDIO",
                "WAV 采样位宽=%d 字节，必须是 16-bit PCM（2 字节）" % wav_width,
            )
    else:
        frames = blob

    if len(frames) % 2 != 0:
        raise IngestError(400, "E_BAD_AUDIO", "PCM16LE 字节数必须为偶数")
    if not frames:
        raise IngestError(400, "E_BAD_AUDIO", "音频数据为空")
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size == 0:
        raise IngestError(400, "E_BAD_AUDIO", "音频数据为空")
    return np.ascontiguousarray(samples, dtype=np.float32)


def _estimate_noise_floor(samples: np.ndarray) -> float:
    """用 30 ms 帧 RMS 的 P20 估计片段噪声地板（仅用于事件 meta/日志）。"""
    frame = max(1, int(round(SAMPLE_RATE * NOISE_FLOOR_FRAME_MS / 1000.0)))
    usable = int(samples.size) - int(samples.size) % frame
    if usable <= 0:
        return round(float(rms_db(samples)), 2)
    matrix = samples[:usable].reshape(-1, frame).astype(np.float64)
    frame_db = 20.0 * np.log10(
        np.maximum(np.sqrt(np.mean(np.square(matrix), axis=1)), 1e-8)
    )
    floor = float(np.percentile(frame_db, 20.0))
    return round(max(-120.0, min(0.0, floor)), 2)


def _parse_node_request(raw: bytes, now_ms: int) -> _NodeRequest:
    """解析并校验 /v1/node/audio 请求体；字段错误抛 IngestError。"""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise IngestError(400, "E_INVALID_PAYLOAD", "请求体不是合法 JSON: %s" % exc) from exc
    if not isinstance(payload, dict):
        raise IngestError(400, "E_INVALID_PAYLOAD", "请求体必须是 JSON 对象")

    node_id = payload.get("node_id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise IngestError(400, "E_INVALID_PAYLOAD", "缺少必填字段: node_id（非空字符串）")
    node_id = node_id.strip()
    if len(node_id) > 128:
        raise IngestError(400, "E_INVALID_PAYLOAD", "node_id 过长（>128 字符）")

    ts_raw = payload.get("ts")
    if ts_raw is None:
        ts_ms = int(now_ms)
    else:
        if not _is_int(ts_raw) or int(ts_raw) < 0:
            raise IngestError(400, "E_INVALID_PAYLOAD", "ts 必须为非负整数（Unix 毫秒）")
        ts_ms = int(ts_raw)

    sample_rate = payload.get("sample_rate")
    if not _is_int(sample_rate):
        raise IngestError(400, "E_INVALID_PAYLOAD", "缺少必填字段: sample_rate（整数）")
    if int(sample_rate) != SAMPLE_RATE:
        raise IngestError(
            400, "E_BAD_AUDIO", "sample_rate=%s，必须是 %d" % (sample_rate, SAMPLE_RATE)
        )

    channels = payload.get("channels")
    if not _is_int(channels):
        raise IngestError(400, "E_INVALID_PAYLOAD", "缺少必填字段: channels（整数）")
    if int(channels) != 1:
        raise IngestError(400, "E_BAD_AUDIO", "channels=%s，必须是单声道（1）" % channels)

    audio_b64 = payload.get("audio_b64")
    if not isinstance(audio_b64, str) or not audio_b64.strip():
        raise IngestError(400, "E_INVALID_PAYLOAD", "缺少必填字段: audio_b64（base64 字符串）")

    audio_format = payload.get("audio_format", "wav")
    if not isinstance(audio_format, str) or audio_format.lower() not in ("wav", "pcm_s16le"):
        raise IngestError(
            400, "E_INVALID_PAYLOAD", "audio_format 必须是 wav 或 pcm_s16le"
        )
    audio_format = audio_format.lower()

    meta = payload.get("meta")
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise IngestError(400, "E_INVALID_PAYLOAD", "meta 必须是 JSON 对象")

    phase = payload.get("phase", "primary")
    if not isinstance(phase, str) or phase not in ("primary", "extended"):
        raise IngestError(400, "E_INVALID_PAYLOAD", "phase 必须是 primary 或 extended")

    request_id = payload.get("request_id") or ""
    if request_id and (not isinstance(request_id, str) or len(request_id) > 64):
        raise IngestError(400, "E_INVALID_PAYLOAD", "request_id 必须是不超过 64 字符的字符串")
    if phase == "extended" and not request_id:
        raise IngestError(400, "E_INVALID_PAYLOAD", "续传请求必须携带 request_id")

    supports_continuation = payload.get("supports_continuation", False)
    if not isinstance(supports_continuation, bool):
        raise IngestError(400, "E_INVALID_PAYLOAD", "supports_continuation 必须是布尔值")

    samples = _decode_audio(audio_b64.strip(), audio_format, int(sample_rate), int(channels))

    energy_raw = payload.get("energy_db")
    if energy_raw is None:
        energy_db = round(float(rms_db(samples)), 2)
    else:
        if not _is_number(energy_raw):
            raise IngestError(400, "E_INVALID_PAYLOAD", "energy_db 必须为有限数值（dBFS）")
        energy_db = round(float(energy_raw), 2)

    return _NodeRequest(
        node_id=node_id,
        ts_ms=ts_ms,
        energy_db=energy_db,
        samples=samples,
        meta=dict(meta),
        phase=phase,
        request_id=request_id,
        supports_continuation=supports_continuation,
    )


def classify_action(
    kws_hits: List[Any],
    aed_hits: List[Any],
    speech_prob: float,
    report_all: bool,
    aed_enabled: bool = True,
    speech_prob_min: float = SPEECH_PROB_MIN,
) -> str:
    """边缘三分类门控：keyword / acoustic / segment / drop。

    - keyword/acoustic：边缘命中，必须上报（这就是"盒子判断有没有关键词/声学事件"）；
    - segment：没命中但有真人声，也要上报——中心要用它做转写/情绪/黑话，
      否则 L3（仅负面情绪）永远没有输入；
    - drop：纯静音/无人声，丢在边缘，不落盘不上报（保护磁盘和中心算力）。

    speech_prob_min 由 ingest.speech_prob_min 配置（默认 0.45，2026-12-03 从 0.30 收紧）。
    """
    if kws_hits:
        return "keyword"
    if aed_hits:
        return "acoustic"
    if speech_prob >= float(speech_prob_min) and report_all:
        return "segment"
    if not aed_enabled:
        # AED 关闭时没有 Speech 概率可用，不能拿 0 当"无人声"把真人说话全丢掉
        return "segment" if report_all else "drop"
    return "drop"


def _apply_context(event: Dict[str, Any], ctx: _RequestContext) -> Dict[str, Any]:
    """把本次请求的 node_id 与 meta 合并进待上报事件（不覆盖边缘自身 meta）。"""
    patched = dict(event)
    patched["node_id"] = ctx.node_id
    merged = dict(patched.get("meta") or {})
    for key, value in ctx.meta.items():
        merged.setdefault(str(key), value)
    if merged:
        patched["meta"] = merged
    return patched


def _instrument_service(service: EdgeService) -> None:
    """在实例级包装 KWS/AED/Reporter，捕获单次请求的命中与上报结果。

    只替换实例属性，不修改 edge/main.py 与引擎类；一次进程只包装一次。
    """
    if getattr(service, "_ingest_instrumented", False):
        return
    original_kws_process = service.kws.process
    original_aed_process = service.aed.process
    original_send = service.reporter.send

    def kws_process(samples: np.ndarray, start_ms: Optional[int] = None) -> List[Any]:
        """调用原 KWS 引擎并记录本次请求的命中。

        连续分片上传时，单个 4 s 片段会把跨片的关键词切成两半；这里改用"本片 + 前片尾部
        2 s"的重叠窗喂 KWS（只影响 KWS，缓存/上报/转写仍用本片），并把命中偏移换算回本片。
        """
        ctx = getattr(_CTX, "current", None)
        feed = samples
        shift = 0
        if ctx is not None and ctx.kws_window is not None and getattr(ctx.kws_window, "size", 0) > 0:
            feed = ctx.kws_window
            shift = int(ctx.kws_offset_shift)
        hits = original_kws_process(feed, start_ms)
        if shift and hits:
            for hit in hits:
                try:
                    hit.offset_ms = max(0, int(hit.offset_ms) - shift)
                except Exception:  # 引擎返回类型异常时不阻断识别
                    pass
        if ctx is not None:
            if ctx.kws_dedupe is not None:
                try:
                    hits = ctx.kws_dedupe(hits)
                except Exception as exc:
                    logger.debug("KWS 重叠窗去重失败: %s", exc)
            ctx.kws_hits = list(hits)
        return hits

    def aed_process(samples: np.ndarray, start_ms: Optional[int] = None) -> List[Any]:
        """调用原 AED 引擎并记录本次请求的命中。

        ingest 上传的是完整音频文件（可能十几秒），而生产快通道的片段通常 ≤4 s。
        引擎实例的 max_audio_s 按快通道设成 4 s（避免长片段阻塞采集线程、丢音频），
        这里在 ingest 调用期间临时放宽到 INGEST_AED_MAX_AUDIO_S，调用后还原。
        """
        engine = service.aed
        previous = getattr(engine, "max_audio_s", None)
        try:
            if previous is not None and float(previous) < INGEST_AED_MAX_AUDIO_S:
                engine.max_audio_s = INGEST_AED_MAX_AUDIO_S
            hits = original_aed_process(samples, start_ms)
        finally:
            if previous is not None:
                engine.max_audio_s = previous
        ctx = getattr(_CTX, "current", None)
        if ctx is not None:
            ctx.aed_hits = list(hits)
        return hits

    def reporter_send(event: Dict[str, Any]) -> bool:
        """上报前按请求上下文修正 node_id/meta，做三分类门控，并记录是否送达。"""
        ctx = getattr(_CTX, "current", None)
        if ctx is None:
            return original_send(event)
        patched = _apply_context(event, ctx)
        ctx.event = patched
        # ---- 边缘门控：关键词/声学命中 → 上；只有人声 → 上（喂中心情绪/黑话/转写）；
        #      纯静音 → 丢。没有这一步，节点的持续流会把中心和磁盘都压垮，
        #      而"只有人声"不上的话，中心的 L3（仅负面情绪）永远没有输入。
        speech_prob = round(float(getattr(service.aed, "last_speech_prob", 0.0) or 0.0), 3)
        ctx.speech_prob = speech_prob
        patched.setdefault("meta", {})
        patched["meta"]["speech_prob"] = speech_prob
        ctx.action = classify_action(
            ctx.kws_hits,
            ctx.aed_hits,
            speech_prob,
            bool(ctx.report_all),
            bool(getattr(getattr(service.cfg, "aed", None), "enabled", True)),
            float(
                getattr(
                    getattr(service.cfg, "ingest", None), "speech_prob_min", SPEECH_PROB_MIN
                )
                or SPEECH_PROB_MIN
            ),
        )
        if ctx.action == "drop":
            # 判决丢弃就顺手删掉刚写的加密片段，否则"节点持续流"会把 7 天缓存撑满
            ref = str((patched.get("audio") or {}).get("clip_ref") or "")
            if ref:
                try:
                    service.cache.delete_clip(ref)
                except Exception as exc:
                    logger.debug("丢弃片段时删除缓存失败: %s", exc)
            ctx.reported = False
            ctx.reporter_error = None
            logger.info(
                "边缘门控丢弃：node=%s speech=%.2f kws=%d aed=%d（纯静音/无人声，不上报）",
                ctx.node_id, speech_prob, len(ctx.kws_hits), len(ctx.aed_hits),
            )
            return False
        before_failed = int(getattr(service.reporter, "failed", 0))
        before_permanent = int(getattr(service.reporter, "permanent_failures", 0))
        ok = original_send(patched)
        ctx.reported = bool(ok)
        if ok:
            ctx.reporter_error = None
        elif int(getattr(service.reporter, "permanent_failures", 0)) > before_permanent:
            ctx.reporter_error = "中心拒绝事件（HTTP 4xx/载荷错误），详见边缘日志"
        elif int(getattr(service.reporter, "failed", 0)) > before_failed:
            if bool(getattr(service.reporter, "outbox_enabled", False)):
                ctx.reporter_error = (
                    "中心不可达或超时；事件已写入加密 outbox，网络恢复后自动补发"
                )
            else:
                ctx.reporter_error = "中心不可达或超时；事件未送达（outbox 已关闭）"
        else:
            ctx.reporter_error = "事件未送达，详见边缘日志"
        return ok

    service.kws.process = kws_process  # type: ignore[method-assign]
    service.aed.process = aed_process  # type: ignore[method-assign]
    service.reporter.send = reporter_send  # type: ignore[method-assign]
    setattr(service, "_ingest_instrumented", True)


def _parse_cidrs(values: List[str]) -> Tuple[Any, ...]:
    """把 allow_cidrs 字符串列表解析为 ip_network 元组；非法值抛 ValueError。"""
    networks = []
    for item in values:
        try:
            networks.append(ipaddress.ip_network(str(item), strict=False))
        except ValueError as exc:
            raise ValueError("ingest.allow_cidrs 含非法网段 %r: %s" % (item, exc)) from exc
    if not networks:
        raise ValueError("ingest.allow_cidrs 不能为空")
    return tuple(networks)


def _clip_error_body(code: str) -> bytes:
    """生成 clips 接口的错误体：{"error":{"code":"..."}}（片段回听扩展的固定结构）。"""
    return json.dumps({"error": {"code": str(code)}}, separators=(",", ":")).encode("utf-8")


# clips 接口的错误响应头：错误体一律 JSON，且不缓存（token/存在性不应被中间层缓存）
_CLIP_ERROR_HEADERS: Dict[str, str] = {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
}

# 错误码 -> HTTP 状态码（与 api-contract 片段回听扩展一致）
_CLIP_ERROR_STATUS: Dict[str, int] = {
    "E_FORBIDDEN": 403,
    "E_CLIP_NOT_FOUND": 404,
    "E_CLIP_EXPIRED": 410,
    "E_CLIP_ERROR": 500,
}


def _clip_error(code: str) -> Tuple[int, bytes, Dict[str, str]]:
    """构造 clips 错误响应三元组 (状态码, 响应体, 响应头)。"""
    status = int(_CLIP_ERROR_STATUS.get(str(code), 500))
    return status, _clip_error_body(code), dict(_CLIP_ERROR_HEADERS)


def _clip_disk_path(cache: Any, clip_ref: str) -> Optional[Path]:
    """用 Cache 自己的 clip_ref 校验规则解析 .enc 磁盘路径；非法/越界时抛 CacheError。

    这里只调用 cache.py 既有的 Cache._clip_path（不修改该文件）：它负责拒绝空 ref、
    绝对路径、含 ".." 的 ref、非 .wav 后缀以及越出 clips 目录的 ref。
    拿不到该方法（测试替身/旧版缓存）时返回 None，后续交给 load_clip 做权威校验。
    """
    resolver = getattr(cache, "_clip_path", None)
    if not callable(resolver):
        return None
    return resolver(clip_ref)


def _clip_filename(clip_ref: str) -> str:
    """由 clip_ref 推导 Content-Disposition 里的安全文件名（basename + 字符白名单）。

    正常 clip_ref 由 Cache._allocate_clip_path 生成，只含 [0-9A-Za-z._-] 与 "/"；
    这里再做一次白名单过滤，防止引号/换行等字符进入响应头（头注入）。
    """
    base = posixpath.basename(str(clip_ref or "").replace("\\", "/"))
    base = _CLIP_FILENAME_RE.sub("_", base)[-CLIP_MAX_FILENAME_CHARS:]
    if not base.strip("._"):
        base = "clip.wav"
    if not base.lower().endswith(".wav"):
        base += ".wav"
    return base


def serve_clip(
    cache: Any,
    clip_ref: str,
    client_ip: str,
    token: Optional[str],
    now: Optional[float] = None,
) -> Tuple[int, bytes, Dict[str, str]]:
    """处理一次 GET /v1/clips/<clip_ref>，返回 (HTTP 状态码, 响应体, 响应头)。

    契约（片段回听扩展）：
    - 鉴权：环境变量 WSCF_EDGE_CLIP_TOKEN 非空时，请求头 X-Edge-Token 必须完全一致，
      否则 403 E_FORBIDDEN；未配置 token 时依赖 _dispatch 里已有的 ingest.allow_cidrs 白名单。
    - 200：Content-Type=audio/wav、Content-Disposition=inline; filename="<basename>"，
      正文为 Cache._encode_wav(samples, sample_rate)（PCM16 单声道 WAV）。
    - 404 E_CLIP_NOT_FOUND：片段不存在，或 clip_ref 非法/越界（两者不区分，避免泄露磁盘布局）。
    - 410 E_CLIP_EXPIRED：文件仍在磁盘上但已超过 cache.retain_days（滚动清理删除前的窗口）。
    - 500 E_CLIP_ERROR：密文损坏、密钥不匹配等 CacheError；细节只写边缘日志，不回给调用方。

    这里刻意不拿 IngestApp._lock：load_clip 只是本地解密 + WAV 解析（毫秒级），
    加锁会让回听请求排在节点上传/识别链路的串行锁后面，反而把主链路拖慢；
    Cache 读取本身不修改共享状态，ThreadingHTTPServer 的每连接线程可并发调用。
    """
    started = time.monotonic()
    now_ts = float(now if now is not None else time.time())

    # ---- ① 可选 token 鉴权：先鉴权再查片段，避免未授权者探测片段是否存在 ----
    expected = str(os.environ.get(CLIP_TOKEN_ENV) or "").strip()
    if expected:
        provided = str(token if token is not None else "")
        try:
            matched = hmac.compare_digest(provided, expected)  # 常数时间比较，防时序侧信道
        except TypeError:  # 非 ASCII token 不能进 compare_digest，退回普通比较
            matched = provided == expected
        if not matched:
            logger.warning(
                "CLIP 拒绝：ip=%s clip_ref=%r 原因=X-Edge-Token 缺失或不匹配",
                client_ip,
                clip_ref,
            )
            return _clip_error("E_FORBIDDEN")

    ref = str(clip_ref or "").strip()
    if not ref:
        logger.info("CLIP 未命中：ip=%s clip_ref=<空> 原因=clip_ref 为空", client_ip)
        return _clip_error("E_CLIP_NOT_FOUND")

    # ---- ② 用缓存自己的规则解析并校验磁盘路径（非法/越界统一 404）----
    try:
        path = _clip_disk_path(cache, ref)
    except (CacheError, ValueError) as exc:
        # ValueError 覆盖 %00 等含 NUL 的 ref（pathlib 会直接拒绝）；
        # 这类 ref 一律按"不存在"处理，调用方只看到 404。
        logger.info(
            "CLIP 未命中：ip=%s clip_ref=%r 原因=非法 ref（%s）", client_ip, ref, exc
        )
        return _clip_error("E_CLIP_NOT_FOUND")
    except Exception:  # 路径解析的意外错误按内部错误处理，不把栈信息回给调用方
        logger.exception("CLIP 解析路径异常：ip=%s clip_ref=%r", client_ip, ref)
        return _clip_error("E_CLIP_ERROR")

    if path is not None:
        try:
            stat = path.stat()
        except OSError:
            logger.info(
                "CLIP 未命中：ip=%s clip_ref=%r 原因=文件不存在", client_ip, ref
            )
            return _clip_error("E_CLIP_NOT_FOUND")
        if not path.is_file():
            logger.info("CLIP 未命中：ip=%s clip_ref=%r 原因=不是普通文件", client_ip, ref)
            return _clip_error("E_CLIP_NOT_FOUND")
        retain_days = int(getattr(cache, "retain_days", 7) or 0)
        if retain_days > 0 and stat.st_mtime < now_ts - retain_days * 86400.0:
            logger.info(
                "CLIP 已过期：ip=%s clip_ref=%r age_h=%.1f retain_days=%d",
                client_ip,
                ref,
                max(0.0, (now_ts - stat.st_mtime) / 3600.0),
                retain_days,
            )
            return _clip_error("E_CLIP_EXPIRED")

    # ---- ③ 解密 + 编码：本地毫秒级操作，无需额外线程/超时控制 ----
    try:
        samples, sample_rate = cache.load_clip(ref)
    except CacheError as exc:
        if path is None:
            # 拿不到磁盘路径（测试替身）时 CacheError 只可能来自“不存在/非法”，按 404 处理
            logger.info("CLIP 未命中：ip=%s clip_ref=%r 原因=%s", client_ip, ref, exc)
            return _clip_error("E_CLIP_NOT_FOUND")
        logger.error("CLIP 读取失败：ip=%s clip_ref=%r error=%s", client_ip, ref, exc)
        return _clip_error("E_CLIP_ERROR")
    except Exception:
        logger.exception("CLIP 读取异常：ip=%s clip_ref=%r", client_ip, ref)
        return _clip_error("E_CLIP_ERROR")

    try:
        rate = int(sample_rate)
        body = Cache._encode_wav(samples, rate)
    except Exception:
        logger.exception("CLIP WAV 编码失败：ip=%s clip_ref=%r", client_ip, ref)
        return _clip_error("E_CLIP_ERROR")

    # ---- ④ 成功：audio/wav + inline 文件名（浏览器/播放器可直接回听）----
    headers: Dict[str, str] = {
        "Content-Type": "audio/wav",
        "Content-Disposition": 'inline; filename="%s"' % _clip_filename(ref),
        # 片段属于敏感数据，禁止任何中间层/浏览器落盘缓存
        "Cache-Control": "private, no-store",
    }
    try:
        duration_ms = int(round(len(samples) * 1000.0 / rate)) if rate > 0 else 0
    except Exception:  # 只影响日志字段，不影响响应
        duration_ms = 0
    logger.info(
        "CLIP ip=%s clip_ref=%s bytes=%d rate=%d duration_ms=%d elapsed_ms=%.1f",
        client_ip,
        ref,
        len(body),
        rate,
        duration_ms,
        (time.monotonic() - started) * 1000.0,
    )
    return 200, body, headers


class IngestApp:
    """接入服务业务层：白名单校验、请求处理、串行化与健康统计。"""

    def __init__(self, cfg: EdgeConfig, service: EdgeService) -> None:
        """保存配置与 EdgeService，解析白名单并安装识别/上报捕获包装。"""
        self.cfg = cfg
        self.ingest: IngestConfig = cfg.ingest
        self.service = service
        self.allow_networks = _parse_cidrs(self.ingest.allow_cidrs)
        self.started_at = time.monotonic()
        self._lock = threading.Lock()
        # 采集开关：set() = 暂停接收节点上传（节点持续上传，边缘丢弃 = 音频不进系统）
        self._paused = threading.Event()
        self._pause_lock = threading.Lock()
        # 续传会话：request_id -> {samples, ts, energy, node_id, meta, expires_at}
        # 首传命中后挂起，等节点续传；超时则用首段补报，保证不丢事件。
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        # 连续分片：每节点保留上一片尾部样本，供 KWS 做重叠窗（防跨片切词）
        self._tails: Dict[str, np.ndarray] = {}
        # 重叠窗导致的重复关键词：node -> {word: 最近命中的 monotonic 秒}
        self._recent_kws: Dict[str, Dict[str, float]] = {}
        self._stream_lock = threading.Lock()
        # 连续语音合并（4 s 分片 -> 整句）：每节点一个带锁缓冲区，
        # 断流清扫线程与 HTTP 请求线程可并发访问；整句识别放在独立线程做，
        # 避免节点 HTTP 请求等待 KWS/AED/上报而超时。
        self._buffers: Dict[str, UtteranceBuffer] = {}
        self._buffers_lock = threading.Lock()
        # 回退路径（utterance_merge=false）的逐片高通状态：node -> filter
        self._legacy_hp: Dict[str, HighPassFilter] = {}
        self._finish_queue: "queue.Queue[Optional[Tuple[str, Segment, Dict[str, Any]]]]" = (
            queue.Queue(maxsize=64)
        )
        self._finish_thread: Optional[threading.Thread] = None
        self._utterance_stats_lock = threading.Lock()
        self._utterance_stats: Dict[str, int] = {
            "chunks": 0,
            "finished": 0,
            "short": 0,
            "truncated": 0,
            "idle_flushed": 0,
            "queue_full": 0,
            "buffers_created": 0,
            "buffers_evicted": 0,
        }
        self._stopped = False
        self._stop_sweeper = threading.Event()
        self._sweeper: Optional[threading.Thread] = None
        _instrument_service(service)

    # ---------- 续传会话管理 ----------

    def start(self) -> None:
        """启动续传会话清扫线程与连续语音收尾线程。"""
        if self._sweeper is not None:
            return
        self._sweeper = threading.Thread(
            target=self._sweep_loop, name="ingest-sweeper", daemon=True
        )
        self._sweeper.start()
        if self._utterance_enabled() and self._finish_thread is None:
            self._finish_thread = threading.Thread(
                target=self._finish_loop, name="ingest-utterance-finisher", daemon=True
            )
            self._finish_thread.start()

    def stop(self) -> None:
        """停止清扫线程，flush 所有进行中的句子并把已合并整句处理完（进程退出/重启）。"""
        if self._stopped:
            return
        self._stopped = True
        self._stop_sweeper.set()
        if self._sweeper is not None:
            self._sweeper.join(timeout=3.0)
        # 节点断流/服务退出：把每个节点进行中的半句也交出去，避免最后一句丢失
        flushed = self._flush_all_utterances()
        if self._finish_thread is not None:
            try:
                self._finish_queue.put(None, timeout=2.0)
            except queue.Full:  # pragma: no cover - 极端满载
                logger.warning("连续语音收尾队列已满，退出时仍有整句未处理")
            self._finish_thread.join(timeout=60.0)
            if self._finish_thread.is_alive():
                logger.warning("连续语音收尾线程 60 s 内未退出，仍有整句未处理")
        if flushed:
            logger.info("退出前 flush 连续语音：%d 个整句已交给识别/上报", flushed)

    def _continuation_enabled(self) -> bool:
        """是否启用两级回传（首传 4 秒、命中后续传）。"""
        return bool(getattr(self.ingest, "continuation_enabled", False))

    # ---------- 连续语音合并（4 s 分片 -> 整句） ----------

    def _utterance_enabled(self) -> bool:
        """是否启用连续语音合并；false 时回退旧的逐片识别/上报逻辑。"""
        return bool(getattr(self.ingest, "utterance_merge", False))

    def _utterance_params(self) -> UtteranceParams:
        """由 ingest / trigger 配置组装单节点缓冲区参数。"""
        ic = self.ingest
        tr = self.cfg.trigger
        highpass_hz = float(getattr(ic, "highpass_hz", 80.0) or 0.0)
        return UtteranceParams(
            sample_rate=SAMPLE_RATE,
            frame_ms=int(getattr(ic, "utterance_frame_ms", 30)),
            silence_s=float(getattr(ic, "utterance_silence_s", 5.0)),
            pre_roll_s=float(getattr(ic, "utterance_pre_roll_s", 0.8)),
            tail_s=float(getattr(ic, "utterance_tail_s", 0.5)),
            min_s=float(getattr(ic, "utterance_min_s", 1.0)),
            max_s=float(getattr(ic, "utterance_max_s", 30.0)),
            open_db=float(getattr(tr, "open_db", 12.0)),
            close_db=float(getattr(tr, "close_db", 6.0)),
            initial_floor_db=float(getattr(tr, "initial_floor_db", -55.0)),
            noise_floor_percentile=float(getattr(tr, "noise_floor_percentile", 20.0)),
            floor_window_s=float(getattr(tr, "floor_window_s", 5.0)),
            trigger_frames=int(getattr(tr, "trigger_frames", 4)),
            highpass_hz=highpass_hz if bool(getattr(ic, "highpass_enabled", True)) else 0.0,
            # 绝对起始门限用 ingest.silence_abs_db（默认 -35 dBFS）：
            # 远处/低能量音源不开启新句子，已经开始的句子仍按释放门限延续
            start_min_db=float(getattr(ic, "silence_abs_db", -35.0)),
            # 绝对静音门限用 trigger.silence_abs_db（默认 -40 dBFS）：句子进行中一帧
            # RMS 低于它即计入连续安静帧，房间持续低位噪声下也能按时收尾，不会被
            # utterance_max_s 封顶截断（只影响“是否算安静”，不影响开始/上报行为）
            silence_abs_db=float(getattr(tr, "silence_abs_db", -40.0)),
        )

    def _buffer_for(self, node_id: str) -> UtteranceBuffer:
        """取（或创建）节点缓冲区；超过 utterance_max_nodes 时回收最久未活动的空闲缓冲。"""
        with self._buffers_lock:
            buffer = self._buffers.get(node_id)
            if buffer is not None:
                return buffer
            limit = max(1, int(getattr(self.ingest, "utterance_max_nodes", 64)))
            while len(self._buffers) >= limit:
                idle = [
                    (name, item.idle_s(), item)
                    for name, item in self._buffers.items()
                    if not item.active
                ]
                if not idle:
                    logger.warning(
                        "连续语音缓冲区已达上限 %d 且全部在说话，临时超限缓存 node=%s",
                        limit, node_id,
                    )
                    break
                victim = max(idle, key=lambda row: row[1])[0]
                self._buffers.pop(victim, None)
                with self._utterance_stats_lock:
                    self._utterance_stats["buffers_evicted"] += 1
                logger.info("回收空闲连续语音缓冲区 node=%s（上限 %d）", victim, limit)
            buffer = UtteranceBuffer(node_id, self._utterance_params())
            self._buffers[node_id] = buffer
            with self._utterance_stats_lock:
                self._utterance_stats["buffers_created"] += 1
            return buffer

    def _legacy_filter(self, node_id: str, samples: np.ndarray) -> np.ndarray:
        """逐片回退路径的轻量高通：每节点保留滤波状态，分片拼接处不产生阶跃。"""
        if not bool(getattr(self.ingest, "highpass_enabled", True)):
            return samples
        hz = float(getattr(self.ingest, "highpass_hz", 80.0) or 0.0)
        if hz <= 0:
            return samples
        with self._stream_lock:
            engine = self._legacy_hp.get(node_id)
            if engine is None:
                engine = HighPassFilter(SAMPLE_RATE, hz)
                self._legacy_hp[node_id] = engine
        return engine.process(samples)

    def _bump_utterance_stat(self, key: str, delta: int = 1) -> None:
        """累加连续语音统计（看板/日志用，不参与控制逻辑）。"""
        if delta == 0:
            return
        with self._utterance_stats_lock:
            self._utterance_stats[key] = int(self._utterance_stats.get(key, 0)) + int(delta)

    def _utterance_snapshot(self) -> Dict[str, Any]:
        """返回连续语音合并状态快照（/health 与 /admin/state 用）。"""
        with self._buffers_lock:
            buffers = list(self._buffers.values())
        with self._utterance_stats_lock:
            stats = dict(self._utterance_stats)
        active = 0
        for buffer in buffers:
            try:
                if buffer.active:
                    active += 1
            except Exception:  # pragma: no cover - 只读状态不应失败
                continue
        snapshot: Dict[str, Any] = {
            "mode": "utterance_merge" if self._utterance_enabled() else "per_chunk",
            "buffers": len(buffers),
            "active": active,
        }
        snapshot.update(stats)
        return snapshot

    def _enqueue_utterance(
        self, node_id: str, segment: Segment, meta: Dict[str, Any]
    ) -> None:
        """把合并好的整句放进收尾队列；HTTP 请求线程不等待识别，避免节点超时。"""
        try:
            self._finish_queue.put_nowait((node_id, segment, dict(meta)))
        except queue.Full:
            self._bump_utterance_stat("queue_full")
            logger.warning(
                "连续语音收尾队列已满，丢弃整句 node=%s duration=%.2fs（检查是否多节点同时超长）",
                node_id, segment.duration_ms / 1000.0,
            )

    def _finish_loop(self) -> None:
        """单线程消费已合并整句，串行调用既有 KWS/AED/缓存/上报链路。"""
        while True:
            try:
                item = self._finish_queue.get()
            except Exception:  # pragma: no cover - 队列本身不会抛
                break
            try:
                if item is None:
                    break
                node_id, segment, meta = item
                self._process_utterance(node_id, segment, meta)
            except Exception:
                logger.exception("合并整句处理异常（不影响后续整句）")
            finally:
                try:
                    self._finish_queue.task_done()
                except Exception:  # pragma: no cover
                    pass

    def _process_utterance(
        self, node_id: str, segment: Segment, meta: Dict[str, Any]
    ) -> None:
        """对一整句调用既有处理链路（KWS/AED/加密缓存/门控/上报）。"""
        merged_meta = dict(meta)
        merged_meta["utterance_merged"] = True
        merged_meta["utterance_ms"] = int(segment.duration_ms)
        merged_meta["utterance_silence_ms"] = int(
            round(float(getattr(self.ingest, "utterance_silence_s", 5.0)) * 1000.0)
        )
        self._handle_inner(
            node_id=node_id,
            samples=segment.samples,
            ts_ms=int(segment.trigger_ms),
            energy_db=float(segment.energy_db),
            meta=merged_meta,
            extended=bool(segment.extended),
            source_label="node:%s:utterance" % node_id,
            report=True,
            start_ms=int(segment.start_ms),
            noise_floor_db=float(segment.noise_floor_db),
            truncated=bool(segment.truncated),
        )

    def _flush_all_utterances(self) -> int:
        """flush 所有节点的进行中句子并放入收尾队列，返回整句数。"""
        with self._buffers_lock:
            buffers = list(self._buffers.items())
        total = 0
        for node_id, buffer in buffers:
            try:
                segments = buffer.flush()
            except Exception:
                logger.exception("flush 连续语音缓冲区失败 node=%s", node_id)
                continue
            for segment in segments:
                total += 1
                self._bump_utterance_stat("finished")
                self._bump_utterance_stat("truncated", 1 if segment.truncated else 0)
                _trace(
                    latency_trace_enabled(self.cfg.log),
                    "edge_vad_end",
                    node=node_id,
                    utterance_ms=int(segment.duration_ms),
                    silence_ms=int(
                        round(
                            float(
                                getattr(self.ingest, "utterance_silence_s", 5.0)
                            )
                            * 1000.0
                        )
                    ),
                    stop_flush=1,
                    start_ts=int(segment.start_ms),
                    trigger_ts=int(segment.trigger_ms),
                    truncated=int(bool(segment.truncated)),
                )
                self._enqueue_utterance(node_id, segment, {})
        return total

    def _sweep_utterances(self) -> None:
        """节点断流清扫：距上次分片超过 utterance_idle_flush_s 时收尾半句。"""
        idle_s = float(getattr(self.ingest, "utterance_idle_flush_s", 10.0))
        with self._buffers_lock:
            buffers = list(self._buffers.items())
        for node_id, buffer in buffers:
            try:
                segments = buffer.flush_if_idle(idle_s)
            except Exception:
                logger.exception("断流 flush 失败 node=%s", node_id)
                continue
            for segment in segments:
                self._bump_utterance_stat("idle_flushed")
                self._bump_utterance_stat("finished")
                self._bump_utterance_stat("truncated", 1 if segment.truncated else 0)
                logger.info(
                    "节点断流 flush：node=%s 时长=%.2fs（%.0f s 无新分片）",
                    node_id, segment.duration_ms / 1000.0, idle_s,
                )
                _trace(
                    latency_trace_enabled(self.cfg.log),
                    "edge_vad_end",
                    node=node_id,
                    utterance_ms=int(segment.duration_ms),
                    idle_flush_s=float(idle_s),
                    start_ts=int(segment.start_ms),
                    trigger_ts=int(segment.trigger_ms),
                    truncated=int(bool(segment.truncated)),
                )
                self._enqueue_utterance(node_id, segment, {})

    def _sweep_loop(self) -> None:
        """定期清理超时会话 + 节点断流时 flush 进行中的整句。"""
        while not self._stop_sweeper.wait(0.5):
            try:
                self._sweep_once()
            except Exception as exc:  # 清扫失败不能影响接入
                logger.warning("续传会话清扫异常: %s", exc)
            if not self._utterance_enabled():
                continue
            try:
                self._sweep_utterances()
            except Exception as exc:  # 断流清扫失败同样不能影响接入
                logger.warning("连续语音断流清扫异常: %s", exc)

    def _sweep_once(self) -> None:
        """处理所有已超时的挂起会话。"""
        now = time.monotonic()
        expired: List[Dict[str, Any]] = []
        with self._pending_lock:
            for key, item in list(self._pending.items()):
                if now >= float(item.get("expires_at") or 0):
                    expired.append(self._pending.pop(key))
        for item in expired:
            logger.info(
                "续传超时，用首段补报 node=%s request=%s",
                item.get("node_id"), item.get("request_id"),
            )
            try:
                self._handle_inner(
                    node_id=str(item.get("node_id") or ""),
                    samples=item["samples"],
                    ts_ms=int(item.get("ts") or 0),
                    energy_db=float(item.get("energy_db") or 0.0),
                    meta=dict(item.get("meta") or {}),
                    extended=False,
                    source_label="node:%s:sweep" % item.get("node_id"),
                )
            except Exception as exc:
                logger.warning("首段补报失败: %s", exc)

    def _remember_pending(
        self, request_id: str, request: _NodeRequest
    ) -> bool:
        """登记一个待续传会话；超出上限时丢最旧的。"""
        limit = max(1, int(getattr(self.ingest, "continuation_max_pending", 32)))
        ttl = max(1.0, float(getattr(self.ingest, "continuation_ttl_s", 8.0)))
        item = {
            "request_id": request_id,
            "node_id": request.node_id,
            "samples": request.samples,
            "ts": int(request.ts_ms),
            "energy_db": float(request.energy_db),
            "meta": dict(request.meta),
            "expires_at": time.monotonic() + ttl,
        }
        with self._pending_lock:
            if len(self._pending) >= limit:
                oldest = min(self._pending, key=lambda k: self._pending[k]["expires_at"])
                self._pending.pop(oldest, None)
            self._pending[request_id] = item
        return True

    def _kws_window(self, node_id: str, samples: np.ndarray) -> Tuple[np.ndarray, int]:
        """返回 (给 KWS 的重叠窗, 窗相对本片起点的前移毫秒)。

        只有 4 s 一片时，关键词刚好被切在片边界上就会两边都识别不出；
        把前一片尾部 2 s 拼到本片前面，能让 KWS 至少在一个窗里看到完整词。
        """
        overlap = int(round(KWS_OVERLAP_S * SAMPLE_RATE))
        tail = None
        if overlap > 0 and samples.size:
            with self._stream_lock:
                tail = self._tails.get(node_id)
                self._tails[node_id] = np.array(samples[-overlap:], dtype=np.float32)
        if tail is None or tail.size == 0:
            return samples, 0
        window = np.concatenate([tail, samples]).astype(np.float32, copy=False)
        shift = int(round(tail.size * 1000.0 / SAMPLE_RATE))
        return window, shift

    def _dedupe_hits(self, node_id: str, hits: List[Any]) -> List[Any]:
        """过滤重叠窗里已经命中过的同一个词（同节点内 KWS_DEDUPE_MS 内只算一次）。"""
        now = time.monotonic()
        keep: List[Any] = []
        with self._stream_lock:
            recent = self._recent_kws.setdefault(node_id, {})
            cutoff = now - KWS_DEDUPE_MS / 1000.0
            for word in [w for w, ts in recent.items() if ts < cutoff]:
                recent.pop(word, None)
            for hit in hits:
                word = str(getattr(hit, "word", "") or "")
                if not word:
                    continue
                if word in recent:
                    continue
                recent[word] = now
                keep.append(hit)
        return keep

    def is_allowed(self, client_ip: str) -> bool:
        """判断来源 IP 是否在 ingest.allow_cidrs 白名单内。"""
        try:
            address = ipaddress.ip_address(str(client_ip))
        except ValueError:
            return False
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return any(
            address.version == network.version and address in network
            for network in self.allow_networks
        )

    def is_paused(self) -> bool:
        """返回采集开关状态：True = 暂停接收节点上传。"""
        return self._paused.is_set()

    def set_paused(self, paused: bool) -> bool:
        """设置采集开关：True 暂停接收，False 恢复接收；返回设置后的状态。"""
        with self._pause_lock:
            if paused:
                self._paused.set()
            else:
                self._paused.clear()
            state = self._paused.is_set()
        logger.info("边缘采集开关：%s", "暂停接收" if state else "恢复接收")
        return state

    def health(self) -> Dict[str, Any]:
        """返回健康检查数据：状态、运行时长、已处理片段数与事件数。"""
        with self._lock:
            segments = int(self.service.counters.get("segments", 0))
            events = int(self.service.counters.get("events", 0))
        data = {
            "status": "ok",
            "uptime_s": int(time.monotonic() - self.started_at),
            "segments": segments,
            "events": events,
            "paused": self.is_paused(),
            "utterance": self._utterance_snapshot(),
        }
        # 边缘直写消息（默认关闭）：只暴露开关/计数/黑话来源，绝不含 DSN 或口令。
        writer = getattr(self.service, "message_writer", None)
        if writer is not None:
            data["message_write"] = writer.health()
        return {"ok": True, "data": data, "error": None}

    def admin_state(self) -> Dict[str, Any]:
        """返回采集开关状态与计数快照（供中心看板 8501 轮询）。"""
        with self._lock:
            segments = int(self.service.counters.get("segments", 0))
            events = int(self.service.counters.get("events", 0))
            reported = int(self.service.counters.get("reported", 0))
        data = {
            "paused": self.is_paused(),
            "uptime_s": int(time.monotonic() - self.started_at),
            "segments": segments,
            "events": events,
            "reported": reported,
            "utterance": self._utterance_snapshot(),
        }
        writer = getattr(self.service, "message_writer", None)
        if writer is not None:
            data["message_write"] = writer.health()
        return {"ok": True, "data": data, "error": None}

    def admin_pause(self) -> Dict[str, Any]:
        """远程暂停采集：边缘丢弃新上传的节点音频。"""
        self.set_paused(True)
        return {"ok": True, "data": {"paused": self.is_paused()}, "error": None}

    def admin_resume(self) -> Dict[str, Any]:
        """远程恢复采集。"""
        self.set_paused(False)
        return {"ok": True, "data": {"paused": self.is_paused()}, "error": None}

    def admin_recording(self, enabled: Optional[bool] = None) -> Dict[str, Any]:
        """统一「录音开关」入口：enabled=true 恢复采集，false 暂停；不传只查状态。

        等价于 /admin/resume 与 /admin/pause，但对上层只暴露一个语义参数，
        便于门户/运维脚本用同一路径控制"边缘节点收集"。
        """
        if enabled is not None:
            self.set_paused(not bool(enabled))
        return {
            "ok": True,
            "data": {"recording": not self.is_paused(), "paused": self.is_paused()},
            "error": None,
        }

    def handle_clip(
        self, clip_ref: str, client_ip: str, token: Optional[str]
    ) -> Tuple[int, bytes, Dict[str, str]]:
        """GET /v1/clips/<clip_ref>：解密缓存片段并以 audio/wav 返回（见 serve_clip）。

        返回 (状态码, 响应体字节, 响应头)，由 _IngestHandler._send_bytes 原样写出；
        鉴权/404/410/500 的判定与日志都在 serve_clip 内完成。
        """
        return serve_clip(self.service.cache, clip_ref, client_ip, token)

    def handle_audio(self, raw: bytes, client_ip: str) -> Tuple[int, Dict[str, Any]]:
        """处理一次节点音频请求，返回 (HTTP 状态码, JSON 响应体)。"""
        started = time.monotonic()
        node_id = "-"
        kws_n = aed_n = events = reported = 0
        status = 500
        try:
            if self.is_paused():
                logger.info(
                    "边缘已暂停，丢弃节点音频 node=%s bytes=%d", node_id, len(raw)
                )
                status = 200
                return 200, {
                    "ok": True,
                    "data": {"accepted": False, "reason": "paused", "paused": True},
                    "error": None,
                }
            if self.ingest.serialize:
                with self._lock:
                    request = _parse_node_request(raw, _now_ms())
                    node_id = request.node_id
                    status, response, kws_n, aed_n, events, reported = self._run_locked(request)
            else:
                request = _parse_node_request(raw, _now_ms())
                node_id = request.node_id
                with self._lock:
                    status, response, kws_n, aed_n, events, reported = self._run_locked(request)
            return status, response
        except IngestError as exc:
            status = exc.status
            return status, _error_response(exc)
        except Exception as exc:  # 单请求异常不能拖垮服务
            logger.exception("处理节点音频失败")
            status = 500
            return status, _error_response(
                IngestError(500, "E_INTERNAL", "边缘内部错误: %s" % exc)
            )
        finally:
            logger.info(
                "INGEST node=%s ip=%s bytes=%d elapsed_ms=%.1f kws=%d aed=%d events=%d "
                "reported=%d status=%d",
                node_id,
                client_ip,
                len(raw),
                (time.monotonic() - started) * 1000.0,
                kws_n,
                aed_n,
                events,
                reported,
                status,
            )

    def _run_locked(
        self, request: _NodeRequest
    ) -> Tuple[int, Dict[str, Any], int, int, int, int]:
        """按 phase / 合并开关分派：整句缓存、首传（可能请求续传）或续传。"""
        # 音频片到达：只打点节点/相位/片长/时间戳与到达滞后，不含音频内容。
        # lag_ms = 边缘收片墙钟 - 节点声明的片尾 ts（含板端与边缘的时钟偏差，跨机看趋势即可）。
        _trace(
            latency_trace_enabled(self.cfg.log),
            "edge_chunk_arrive",
            node=request.node_id,
            phase=request.phase,
            chunk_ms=int(round(request.samples.size * 1000.0 / SAMPLE_RATE)),
            ts=request.ts_ms,
            lag_ms=_now_ms() - int(request.ts_ms),
            merge=self._utterance_enabled(),
        )
        if request.phase == "extended":
            # 续传路径只在回退模式使用；合并模式下不应出现，出现时仍按旧逻辑合并
            if not self._utterance_enabled():
                request.samples = self._legacy_filter(request.node_id, request.samples)
            return self._handle_extended(request)
        if self._utterance_enabled():
            # 连续语音合并：4 s 分片只入缓冲区，收尾时才走一次 KWS/AED/上报
            return self._handle_utterance(request)
        # 回退开关 ingest.utterance_merge=false：保持旧的逐片逻辑，
        # 仅按配置加一层轻量高通（分片状态连续，拼接处无阶跃）
        request.samples = self._legacy_filter(request.node_id, request.samples)
        return self._handle_primary(request)

    def _handle_utterance(
        self, request: _NodeRequest
    ) -> Tuple[int, Dict[str, Any], int, int, int, int]:
        """连续语音合并路径：分片入每节点缓冲区，收尾时异步走一次识别/上报。

        返回 action=buffering（句子进行中）/ finished（本片收尾，已交给识别线程）。
        HTTP 响应不等 KWS/AED/上报结果，避免节点等待超过其 20 s HTTP 超时。
        """
        buffer = self._buffer_for(request.node_id)
        short_before = int(buffer.stats.get("short", 0))
        truncated_before = int(buffer.stats.get("truncated", 0))
        finished = buffer.feed(request.samples, request.ts_ms)
        self._bump_utterance_stat("chunks")
        self._bump_utterance_stat(
            "short", int(buffer.stats.get("short", 0)) - short_before
        )
        self._bump_utterance_stat(
            "truncated", int(buffer.stats.get("truncated", 0)) - truncated_before
        )
        for segment in finished:
            self._bump_utterance_stat("finished")
            self._enqueue_utterance(request.node_id, segment, request.meta)
        # VAD 结束：silence_ms 是配置的断句门限；end_lag_ms = 边缘判定时墙钟 - 整句理论结束时刻，
        # 其中包含“等下一个 4 s 分片到达”的分片边界残差（4 s 分片下均值约 2 s）。
        if finished:
            silence_ms = int(
                round(
                    float(getattr(self.ingest, "utterance_silence_s", 5.0)) * 1000.0
                )
            )
            trace = latency_trace_enabled(self.cfg.log)
            for segment in finished:
                _trace(
                    trace,
                    "edge_vad_end",
                    node=request.node_id,
                    utterance_ms=int(segment.duration_ms),
                    silence_ms=silence_ms,
                    start_ts=int(segment.start_ms),
                    trigger_ts=int(segment.trigger_ms),
                    end_lag_ms=max(
                        0,
                        _now_ms()
                        - (int(segment.start_ms) + int(segment.duration_ms)),
                    ),
                    truncated=int(bool(segment.truncated)),
                )
        action = "finished" if finished else "buffering"
        data: Dict[str, Any] = {
            "accepted": True,
            "node_id": request.node_id,
            "phase": "primary",
            "mode": "utterance_merge",
            "action": action,
            "utterance": True,
            "active": bool(buffer.active),
            "buffered_s": round(buffer.buffered_ms / 1000.0, 2),
            "chunk_s": round(request.samples.size / float(SAMPLE_RATE), 2),
            "segments": len(finished),
            "events": 0,
            "kws": [],
            "aed": [],
            "reported": 0,
            # 整句识别/上报在独立线程完成，响应里没有同步命中结果
            "reported_async": True,
        }
        logger.info(
            "连续语音：node=%s chunk=%.1fs action=%s active=%s buffered=%.1fs "
            "finished=%d（不逐片上报）",
            request.node_id,
            data["chunk_s"],
            action,
            data["active"],
            data["buffered_s"],
            len(finished),
        )
        return 200, {"ok": True, "data": data, "error": None}, 0, 0, 0, 0

    def _handle_primary(
        self, request: _NodeRequest
    ) -> Tuple[int, Dict[str, Any], int, int, int, int]:
        """首传（设计里的 4 秒片段）：静音预筛 → 识别 → 三分类门控 → 上报。"""
        # ① 纯静音预筛：不识别、不落盘、不上报。节点持续分片后，绝大多数片段走这里，
        #    这是让"节点一直发"不至于压垮边缘磁盘和中心算力的第一道闸。
        floor_db = _estimate_noise_floor(request.samples)
        floor_db = floor_db if isinstance(floor_db, float) else float(floor_db)
        rms = round(float(rms_db(request.samples)), 2)
        # 静音绝对下限可配置（默认已从 -45 收紧到 -35 dBFS）
        silence_abs_db = float(getattr(self.ingest, "silence_abs_db", SILENCE_ABS_DB))
        if rms < silence_abs_db and rms < floor_db + SILENCE_MARGIN_DB:
            logger.info(
                "边缘静音预筛丢弃 node=%s rms=%.1f floor=%.1f dur=%.2fs",
                request.node_id, rms, floor_db, request.samples.size / float(SAMPLE_RATE),
            )
            return 200, {
                "ok": True,
                "data": {
                    "accepted": True,
                    "node_id": request.node_id,
                    "phase": "primary",
                    "action": "drop",
                    "reason": "silence",
                    "speech_prob": 0.0,
                    "segments": 0,
                    "events": 0,
                    "kws": [],
                    "aed": [],
                    "reported": 0,
                    "primary_s": round(request.samples.size / float(SAMPLE_RATE), 2),
                },
                "error": None,
            }, 0, 0, 0, 0

        # ② 续传挂起：只有节点仍走"两级回传"且没有开全量上报时才挂起。
        #    演示的 report_all 模式必须收到即报，不能被 defer 吞掉（旧实现会把未命中片段
        #    既不回复续传、也不上报，等于整段消失）。
        report_all = bool(getattr(self.ingest, "report_all", False))
        defer = (
            self._continuation_enabled()
            and bool(request.supports_continuation)
            and not report_all
        )
        window, shift = self._kws_window(request.node_id, request.samples)
        kws, aed, events, reported, ctx = self._handle_inner(
            node_id=request.node_id,
            samples=request.samples,
            ts_ms=request.ts_ms,
            energy_db=request.energy_db,
            meta=request.meta,
            extended=False,
            source_label="node:%s" % request.node_id,
            report=not defer,  # 启用续传时先不上报，等续传合并后再报
            kws_window=window,
            kws_offset_shift=shift,
        )
        data: Dict[str, Any] = {
            "accepted": True,
            "node_id": request.node_id,
            "phase": "primary",
            "segments": 1,
            "events": events,
            "kws": kws,
            "aed": aed,
            "reported": reported,
            "reporter_error": ctx.reporter_error,
            "action": ctx.action or "deferred",
            "speech_prob": ctx.speech_prob,
            "primary_s": round(request.samples.size / float(SAMPLE_RATE), 2),
        }
        if defer and (kws or aed):
            import uuid as _uuid

            request_id = "req-%s" % _uuid.uuid4().hex[:12]
            self._remember_pending(request_id, request)
            data["need_extended"] = True
            data["request_id"] = request_id
            data["max_extended_s"] = float(
                getattr(self.ingest, "continuation_max_s", 60.0)
            )
            logger.info(
                "首传命中，请求续传 node=%s request=%s primary_s=%.1f",
                request.node_id, request_id, request.samples.size / float(SAMPLE_RATE),
            )
        return 200, {"ok": True, "data": data, "error": None}, len(kws), len(aed), events, reported

    def _handle_extended(
        self, request: _NodeRequest
    ) -> Tuple[int, Dict[str, Any], int, int, int, int]:
        """续传：把首段与续传拼起来（最多 continuation_max_s），一次识别与上报。"""
        with self._pending_lock:
            item = self._pending.pop(request.request_id, None)
        if item is None:
            raise IngestError(410, "E_UNKNOWN_REQUEST", "续传请求不存在或已过期")
        max_s = float(getattr(self.ingest, "continuation_max_s", 60.0))
        limit = int(max_s * SAMPLE_RATE)
        combined = np.concatenate([item["samples"], request.samples])
        truncated = bool(combined.size > limit)
        if truncated:
            combined = combined[:limit]
        meta = dict(item.get("meta") or {})
        meta.update(request.meta or {})
        kws, aed, events, reported, ctx = self._handle_inner(
            node_id=request.node_id or str(item.get("node_id") or ""),
            samples=combined,
            ts_ms=int(item.get("ts") or request.ts_ms),
            energy_db=float(item.get("energy_db") or request.energy_db),
            meta=meta,
            extended=True,
            source_label="node:%s:extended" % (request.node_id or item.get("node_id")),
            report=True,
        )
        total_s = round(combined.size / float(SAMPLE_RATE), 2)
        data: Dict[str, Any] = {
            "accepted": True,
            "node_id": request.node_id or str(item.get("node_id") or ""),
            "phase": "extended",
            "request_id": request.request_id,
            "extended": True,
            "total_s": total_s,
            "truncated": truncated,
            "segments": 2,
            "events": events,
            "kws": kws,
            "aed": aed,
            "reported": reported,
            "reporter_error": ctx.reporter_error,
            "action": ctx.action or "none",
            "speech_prob": ctx.speech_prob,
        }
        logger.info(
            "续传合并完成 node=%s request=%s total_s=%.1f truncated=%s kws=%d aed=%d",
            data["node_id"], request.request_id, total_s, truncated, len(kws), len(aed),
        )
        return 200, {"ok": True, "data": data, "error": None}, len(kws), len(aed), events, reported

    def _handle_inner(
        self,
        *,
        node_id: str,
        samples: np.ndarray,
        ts_ms: int,
        energy_db: float,
        meta: Dict[str, Any],
        extended: bool,
        source_label: str,
        report: bool = True,
        kws_window: Optional[np.ndarray] = None,
        kws_offset_shift: int = 0,
        start_ms: Optional[int] = None,
        noise_floor_db: Optional[float] = None,
        truncated: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int, _RequestContext]:
        """构造 Segment 并调用 handle_segment，返回识别结果与计数增量。

        连续语音合并路径会传入原 Segment 的 start_ms / noise_floor_db / truncated，
        避免按“本片时长回推起点”把合并整句的时间戳和底噪算错。
        """
        duration_ms = int(round(samples.size * 1000.0 / SAMPLE_RATE))
        segment = Segment(
            samples=samples,
            start_ms=(
                max(0, int(start_ms))
                if start_ms is not None
                else max(0, int(ts_ms) - duration_ms)
            ),
            trigger_ms=int(ts_ms),
            duration_ms=duration_ms,
            energy_db=float(energy_db),
            noise_floor_db=(
                float(noise_floor_db)
                if noise_floor_db is not None
                else _estimate_noise_floor(samples)
            ),
            extended=bool(extended),
            truncated=bool(truncated),
            frame_db=float(energy_db),
        )
        ctx = _RequestContext(
            node_id=node_id,
            meta=meta,
            report_all=bool(getattr(self.ingest, "report_all", False)),
        )
        # 重叠窗只喂 KWS；KWS 命中偏移会按 kws_offset_shift 换算回本片
        ctx.kws_window = kws_window
        ctx.kws_offset_shift = int(kws_offset_shift)
        ctx.kws_dedupe = lambda hits: self._dedupe_hits(node_id, hits)
        before_events = int(self.service.counters.get("events", 0))
        before_reported = int(self.service.counters.get("reported", 0))
        handle_started = time.monotonic()
        _CTX.current = ctx
        try:
            self.service.handle_segment(segment, source_label=source_label, report=report)
        finally:
            _CTX.current = None
        if not report and not ctx.action:
            ctx.action = "deferred"
        handle_ms = (time.monotonic() - handle_started) * 1000.0
        events = int(self.service.counters.get("events", 0)) - before_events
        reported = int(self.service.counters.get("reported", 0)) - before_reported
        kws = [
            {"word": str(hit.word), "conf": float(hit.conf), "offset_ms": int(hit.offset_ms)}
            for hit in ctx.kws_hits
        ]
        aed = [{"event": str(hit.event), "conf": float(hit.conf)} for hit in ctx.aed_hits]
        # 识别+落盘+上报在这一段内完成（KWS/AED/边缘ASR/加密缓存/Reporter）。
        # 打点不含任何音频或转写内容，只给阶段耗时与命中计数。
        _trace(
            latency_trace_enabled(self.cfg.log),
            "edge_recognize_done",
            node=node_id,
            audio_ms=int(duration_ms),
            recognize_ms=handle_ms,
            kws=len(kws),
            aed=len(aed),
            events=events,
            reported=reported,
            action=str(ctx.action or ""),
            extended=int(bool(extended)),
        )
        return kws, aed, events, reported, ctx



class _IngestHandler(BaseHTTPRequestHandler):
    """HTTP 处理：路由、来源白名单、请求体大小限制与统一 JSON 响应。"""

    protocol_version = "HTTP/1.1"
    server_version = "wscf-edge-ingest/%s" % __version__

    def log_message(self, fmt: str, *args: Any) -> None:
        """把 http.server 默认的访问日志降为 DEBUG，避免污染结构化日志。"""
        logger.debug("http %s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """处理 GET：/health、/admin/state 与 /v1/clips/<clip_ref>（片段回听）。"""
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """处理 POST：/v1/node/audio、/admin/pause、/admin/resume。"""
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        """统一入口：白名单 -> 路由 -> 读体 -> 业务处理 -> JSON 响应。"""
        client_ip = str(self.client_address[0]) if self.client_address else "-"
        try:
            app: IngestApp = self.server.app  # type: ignore[attr-defined]
            if not app.is_allowed(client_ip):
                self._send_json(
                    403,
                    _error_response(
                        IngestError(
                            403,
                            "E_FORBIDDEN",
                            "来源 IP %s 不在 ingest.allow_cidrs 白名单内" % client_ip,
                        )
                    ),
                    close=True,
                )
                return
            path = urlsplit(self.path).path
            if method == "GET":
                if path == "/health":
                    self._send_json(200, app.health())
                elif path == "/admin/state":
                    self._send_json(200, app.admin_state())
                elif path == "/admin/recording":
                    query = parse_qs(urlsplit(self.path).query)
                    raw = (query.get("enabled") or [None])[0]
                    enabled = None if raw is None else str(raw).lower() in ("1", "true", "yes", "on")
                    self._send_json(200, app.admin_recording(enabled))
                elif path == "/v1/clips" or path.startswith(CLIP_PATH_PREFIX):
                    # clip_ref 形如 BOX01/20261206/134512_001.wav，允许包含 "/"；
                    # 客户端可能把 "/" 编码成 %2F，统一 URL 解码后再交给缓存校验。
                    # 403/404/410 由 serve_clip 决定，响应体是二进制或 JSON，故用 _send_bytes。
                    clip_ref = (
                        unquote(path[len(CLIP_PATH_PREFIX):])
                        if path.startswith(CLIP_PATH_PREFIX)
                        else ""
                    )
                    status, body, headers = app.handle_clip(
                        clip_ref, client_ip, self.headers.get(CLIP_TOKEN_HEADER)
                    )
                    self._send_bytes(status, body, headers)
                else:
                    self._send_json(
                        404,
                        _error_response(
                            IngestError(
                                404,
                                "E_NOT_FOUND",
                                "未知路径: %s（可用路径 %s）" % (path, AVAILABLE_PATHS),
                            )
                        ),
                    )
                return
            if path == "/admin/pause":
                self._send_json(200, app.admin_pause())
                return
            if path == "/admin/resume":
                self._send_json(200, app.admin_resume())
                return
            if path == "/admin/recording":
                query = parse_qs(urlsplit(self.path).query)
                raw = (query.get("enabled") or [None])[0]
                enabled = None if raw is None else str(raw).lower() in ("1", "true", "yes", "on")
                self._send_json(200, app.admin_recording(enabled))
                return
            if path != "/v1/node/audio":
                self._send_json(
                    404,
                    _error_response(
                        IngestError(
                            404,
                            "E_NOT_FOUND",
                            "未知路径: %s（可用路径 %s）" % (path, AVAILABLE_PATHS),
                        )
                    ),
                    close=True,
                )
                return
            raw = self._read_body(app.ingest.max_bytes)
            if raw is None:
                return
            status, payload = app.handle_audio(raw, client_ip)
            self._send_json(status, payload, close=(status == 413))
        except (BrokenPipeError, ConnectionResetError):
            logger.warning("客户端提前断开: %s", client_ip)
        except Exception:
            logger.exception("HTTP 处理异常")
            try:
                self._send_json(500, _error_response(IngestError(500, "E_INTERNAL", "内部错误")))
            except Exception:
                pass

    def _read_body(self, max_bytes: int) -> Optional[bytes]:
        """按 Content-Length 读取请求体；超限 413，缺失/非法 400/411。"""
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._send_json(
                411,
                _error_response(
                    IngestError(
                        411, "E_INVALID_PAYLOAD", "缺少 Content-Length（不支持 chunked 编码）"
                    )
                ),
                close=True,
            )
            return None
        try:
            length = int(str(length_header).strip())
        except (TypeError, ValueError):
            self._send_json(
                400,
                _error_response(IngestError(400, "E_INVALID_PAYLOAD", "Content-Length 非法")),
                close=True,
            )
            return None
        if length <= 0:
            self._send_json(
                400,
                _error_response(IngestError(400, "E_INVALID_PAYLOAD", "请求体为空")),
                close=True,
            )
            return None
        if length > int(max_bytes):
            self._send_json(
                413,
                _error_response(
                    IngestError(
                        413,
                        "E_PAYLOAD_TOO_LARGE",
                        "请求体 %d 字节超过上限 %d；可调整 edge.yaml 的 ingest.max_bytes"
                        % (length, int(max_bytes)),
                    )
                ),
                close=True,
            )
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._send_json(
                400,
                _error_response(IngestError(400, "E_INVALID_PAYLOAD", "请求体读取不完整")),
                close=True,
            )
            return None
        return raw

    def _send_json(self, status: int, payload: Dict[str, Any], close: bool = False) -> None:
        """发送 JSON 响应；close=True 时在响应后关闭连接。"""
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_bytes(
        self, status: int, body: bytes, headers: Dict[str, str], close: bool = False
    ) -> None:
        """发送二进制响应（片段回听）：调用方给 Content-Type/Disposition，这里补长度。"""
        self.send_response(int(status))
        for name, value in headers.items():
            self.send_header(str(name), str(value))
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()


class _IngestHTTPServer(ThreadingHTTPServer):
    """携带业务层 app 的多线程 HTTP 服务器（端口可复用、线程随主进程退出）。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: Tuple[str, int], app: IngestApp) -> None:
        """绑定监听地址并挂载业务层 app。"""
        self.app = app
        super().__init__(address, _IngestHandler)


def build_service(cfg: EdgeConfig) -> EdgeService:
    """按与 edge.main 相同的方式构建缓存、上报器、KWS/AED 与 EdgeService。"""
    cache = Cache(
        cfg.cache.dir,
        retain_days=cfg.cache.retain_days,
        key_env=cfg.crypto.key_env,
        max_outbox=cfg.reporter.outbox_max,
    )
    reporter = Reporter(
        cfg.center_url,
        cache=cache,
        timeout_s=cfg.reporter.timeout_s,
        retries=cfg.reporter.retries,
        backoff_s=cfg.reporter.backoff_s,
        outbox_enabled=cfg.reporter.outbox_enabled,
        flush_interval_s=cfg.reporter.flush_interval_s,
        allow_public_ip=cfg.reporter.allow_public_ip,
    )
    kws = _build_kws(cfg)
    aed = _build_aed(cfg)
    kws.load()
    aed.load()
    reporter.flush_outbox()
    return EdgeService(cfg, cache, reporter, kws, aed)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数：配置路径、监听地址/端口与日志级别。"""
    parser = argparse.ArgumentParser(
        prog="python -m edge.ingest_server", description="WSCF 节点音频接入服务（边缘）"
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("WSCF_EDGE_CONFIG", "edge.yaml"),
        help="edge.yaml 路径（默认 edge.yaml / WSCF_EDGE_CONFIG）",
    )
    parser.add_argument("--host", default=None, help="覆盖 ingest.host 监听地址")
    parser.add_argument("--port", type=int, default=None, help="覆盖 ingest.port 监听端口")
    parser.add_argument("--log-level", default=None, help="覆盖 log.level（DEBUG/INFO/...）")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """服务入口：加载配置与模型，绑定端口并常驻处理节点音频请求。"""
    args = _parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print("配置加载失败: %s" % exc, file=sys.stderr)
        return 2
    _setup_logging(args.log_level or cfg.log.level)
    logger.info("wscf-edge-ingest %s 启动，配置 %s", __version__, cfg.source_path or "<内置默认>")
    logger.info(
        "链路时延打点：%s（edge.yaml log.latency_trace: true 或环境变量 "
        "WSCF_LATENCY_TRACE=1；只打阶段/耗时字段，不打印音频内容）",
        "开" if latency_trace_enabled(cfg.log) else "关",
    )
    if not cfg.ingest.enabled:
        logger.error("ingest.enabled=false，节点音频接入服务不启动")
        print("ingest.enabled=false，节点音频接入服务不启动", file=sys.stderr)
        return 2

    try:
        service = build_service(cfg)
    except (CacheKeyError, CacheError, KwsModelError, AedModelError) as exc:
        logger.error("启动失败: %s", exc)
        print("启动失败: %s" % exc, file=sys.stderr)
        return 2

    app = IngestApp(cfg, service)
    app.start()
    host = str(args.host if args.host is not None else cfg.ingest.host)
    port = int(args.port if args.port is not None else cfg.ingest.port)
    try:
        server = _IngestHTTPServer((host, port), app)
    except OSError as exc:
        logger.error("绑定 %s:%d 失败: %s", host, port, exc)
        print(
            "绑定 %s:%d 失败: %s（检查端口占用：ss -lntp | grep %d）" % (host, port, exc, port),
            file=sys.stderr,
        )
        return 2

    def _stop(signum: int, _frame: Any) -> None:
        """收到 SIGINT/SIGTERM 时在独立线程中优雅关闭 serve_forever。"""
        logger.info("收到信号 %s，准备退出", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # 非主线程/受限环境
            pass

    logger.info(
        "节点音频接入服务就绪：http://%s:%d/v1/node/audio（健康检查 /health，"
        "片段回听 %s<clip_ref>，白名单 %s，serialize=%s，max_bytes=%d）",
        host,
        port,
        CLIP_PATH_PREFIX,
        ",".join(str(item) for item in cfg.ingest.allow_cidrs),
        cfg.ingest.serialize,
        cfg.ingest.max_bytes,
    )
    # token 只报告“开/关”，绝不打印值（日志会被收集/转发）
    if str(os.environ.get(CLIP_TOKEN_ENV) or "").strip():
        logger.info(
            "片段回听鉴权：开（请求头 %s 必须与环境变量 %s 完全一致，否则 403）",
            CLIP_TOKEN_HEADER,
            CLIP_TOKEN_ENV,
        )
    else:
        logger.warning(
            "片段回听鉴权：关（仅依赖 ingest.allow_cidrs=%s）。"
            "生产环境建议配置 %s：python3 -c 'import secrets; print(secrets.token_urlsafe(32))'",
            ",".join(str(item) for item in cfg.ingest.allow_cidrs),
            CLIP_TOKEN_ENV,
        )
    if cfg.ingest.low_latency_utterance:
        logger.info(
            "低延迟断句预设：开（按 ingest.utterance_silence_low_latency_s=%.1fs 断句；"
            "默认 false 时沿用 utterance_silence_s，不改线上行为）",
            cfg.ingest.utterance_silence_low_latency_s,
        )
    if cfg.ingest.utterance_merge:
        logger.info(
            "连续语音合并：开（安静 %.1fs 断句，回听 %.1fs，最短 %.1fs，最长 %.1fs，"
            "断流 %.0fs flush，高通 %s%.0fHz，Speech门限 %.2f，静音下限 %.0fdBFS，open_db %.0fdB）",
            cfg.ingest.utterance_silence_s,
            cfg.ingest.utterance_pre_roll_s,
            cfg.ingest.utterance_min_s,
            cfg.ingest.utterance_max_s,
            cfg.ingest.utterance_idle_flush_s,
            "" if cfg.ingest.highpass_enabled else "关/",
            cfg.ingest.highpass_hz,
            cfg.ingest.speech_prob_min,
            cfg.ingest.silence_abs_db,
            cfg.trigger.open_db,
        )
    else:
        logger.info(
            "连续语音合并：关（回退逐片识别/上报；Speech门限 %.2f，静音下限 %.0fdBFS）",
            cfg.ingest.speech_prob_min,
            cfg.ingest.silence_abs_db,
        )
    writer = getattr(service, "message_writer", None)
    if writer is not None and writer.enabled:
        logger.info(
            "边缘直写消息：开（source=edge，写 core.transcripts + public.message；"
            "黑话语料优先 public.slang_terms，回退 %s）",
            getattr(writer, "slang_path", "config/slang_terms.json"),
        )
    else:
        logger.info(
            "边缘直写消息：关（message_write.enabled=false 或 DSN/psycopg 不可用；"
            "识别与上报行为不变）"
        )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("收到 KeyboardInterrupt，退出")
    finally:
        try:
            app.stop()
        except Exception as exc:  # 收尾失败不能阻止进程退出
            logger.warning("退出前收尾连续语音失败: %s", exc)
        server.server_close()
        try:
            service.reporter.flush_outbox()
        except Exception as exc:
            logger.warning("退出前补发离线事件失败: %s", exc)
        # 整句收尾线程已停止，最后关闭边缘直写消息的数据库连接
        close_service = getattr(service, "close", None)
        if callable(close_service):
            try:
                close_service()
            except Exception as exc:
                logger.debug("退出前关闭边缘直写消息失败（忽略）: %s", exc)
    logger.info("节点音频接入服务退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
