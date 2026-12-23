"""边缘拆分服务共享运行时：WAV/base64、JSON HTTP 服务、下游调用与事件转发。

只依赖标准库 + numpy，不加载模型、不读密钥，因此 ingest/kws/aed 三个服务都能在
没有 sherpa-onnx / onnxruntime / cryptography 的环境里 import（模型由各服务自己加载）。

契约（plan/服务拆分-接口合同-2026-12-16.md）：
- GET /health -> {ok, ready, model_loaded, version, service, ...}；
- 音频请求统一 {audio_b64, sample_rate, channels, ts_ms, node_id}；
- kws/aed 命中事件沿用边缘既有 /v1/events 合同（复用 edge.reporter.build_event 校验）。
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import queue
import re
import signal
import threading
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import numpy as np

from . import __version__
from .config import SAMPLE_RATE
from .reporter import build_event, make_event_id, validate_event
from .trigger import rms_db

logger = logging.getLogger(__name__)

DEFAULT_MAX_BODY_BYTES = 8 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT_S = 2.0
JSON_CONTENT_TYPE = "application/json; charset=utf-8"


class AudioPayloadError(ValueError):
    """音频请求体不合法（对应 400 E_INVALID_PAYLOAD / E_BAD_AUDIO）。"""


class ServiceCallError(RuntimeError):
    """调用下游服务失败（网络不可达、超时或非 2xx）。"""

    def __init__(self, message: str, *, status: Optional[int] = None, code: str = "E_SERVICE_CALL") -> None:
        super().__init__(str(message))
        self.status = status
        self.code = str(code)


class ServiceError(Exception):
    """HTTP 业务处理主动抛出的错误（映射为统一错误体）。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(str(message))
        self.status = int(status)
        self.code = str(code)


def now_ms() -> int:
    """当前 Unix 毫秒时间戳。"""
    return int(time.time() * 1000)


def error_payload(code: str, message: str) -> Dict[str, Any]:
    """统一错误体：{ok:false, error:{code,message}}（与 ingest 旧接口一致）。"""
    return {"ok": False, "error": {"code": str(code), "message": str(message)}}


def health_payload(
    service_id: str,
    *,
    ready: bool,
    model_loaded: bool,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造合同 §3.1 的健康响应，并附加服务自有的只读字段。"""
    payload: Dict[str, Any] = {
        "ok": True,
        "ready": bool(ready),
        "model_loaded": bool(model_loaded),
        "version": str(__version__),
        "service": str(service_id),
        "status": "ok" if ready else "degraded",
        "ts_ms": now_ms(),
    }
    if extra:
        payload.update(extra)
    return payload


def encode_wav_b64(samples: Any, sample_rate: int = SAMPLE_RATE) -> str:
    """float32 单声道 [-1,1] -> PCM16 WAV -> base64（标准库 wave，无第三方依赖）。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim != 1:
        raise ValueError("音频必须是一维 float32 数组")
    rate = int(sample_rate)
    if rate <= 0:
        raise ValueError("sample_rate 必须为正数")
    pcm = np.clip(arr, -1.0, 1.0)
    pcm16 = np.round(pcm * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm16.tobytes())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def decode_wav_b64(audio_b64: str, sample_rate: int = SAMPLE_RATE, channels: int = 1) -> np.ndarray:
    """base64 WAV -> float32 单声道；只接受 16-bit PCM、指定采样率/声道数。"""
    text = str(audio_b64 or "").strip()
    if not text:
        raise AudioPayloadError("audio_b64 为空")
    try:
        blob = base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise AudioPayloadError("audio_b64 不是合法 base64: %s" % exc) from exc
    if not blob:
        raise AudioPayloadError("audio_b64 解码后为空")
    try:
        with wave.open(io.BytesIO(blob), "rb") as handle:
            wav_channels = int(handle.getnchannels())
            wav_rate = int(handle.getframerate())
            wav_width = int(handle.getsampwidth())
            frames = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError) as exc:
        raise AudioPayloadError("WAV 解码失败（只支持未压缩 PCM WAV）: %s" % exc) from exc
    if wav_channels != int(channels):
        raise AudioPayloadError("WAV 声道数=%d，必须是 %d" % (wav_channels, int(channels)))
    if wav_rate != int(sample_rate):
        raise AudioPayloadError("WAV 采样率=%d，必须是 %d" % (wav_rate, int(sample_rate)))
    if wav_width != 2:
        raise AudioPayloadError("WAV 采样位宽=%d 字节，必须是 16-bit PCM" % wav_width)
    if not frames or len(frames) % 2 != 0:
        raise AudioPayloadError("WAV 音频数据为空或不是 16-bit PCM")
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size == 0:
        raise AudioPayloadError("WAV 音频数据为空")
    return np.ascontiguousarray(samples, dtype=np.float32)


@dataclass
class AudioRequest:
    """解析后的音频请求（kws/aed 服务的入参）。"""

    samples: np.ndarray
    audio_b64: str
    sample_rate: int
    channels: int
    ts_ms: int
    node_id: str
    duration_ms: int
    energy_db: float


def parse_audio_request(
    payload: Any,
    *,
    default_node_id: str = "",
    sample_rate: int = SAMPLE_RATE,
) -> AudioRequest:
    """校验合同 §3.5/3.6 的音频请求体；非法时抛 AudioPayloadError。"""
    if not isinstance(payload, dict):
        raise AudioPayloadError("请求体必须是 JSON 对象")
    audio_b64 = payload.get("audio_b64")
    if not isinstance(audio_b64, str) or not audio_b64.strip():
        raise AudioPayloadError("缺少必填字段: audio_b64（base64 字符串）")
    rate_raw = payload.get("sample_rate")
    if isinstance(rate_raw, bool) or not isinstance(rate_raw, int):
        raise AudioPayloadError("缺少必填字段: sample_rate（整数）")
    if int(rate_raw) != int(sample_rate):
        raise AudioPayloadError("sample_rate=%s，必须是 %d" % (rate_raw, int(sample_rate)))
    channels_raw = payload.get("channels", 1)
    if isinstance(channels_raw, bool) or not isinstance(channels_raw, int):
        raise AudioPayloadError("channels 必须是整数")
    if int(channels_raw) != 1:
        raise AudioPayloadError("channels=%s，必须是单声道（1）" % channels_raw)
    ts_raw = payload.get("ts_ms")
    if ts_raw is None:
        ts_ms = now_ms()
    elif isinstance(ts_raw, bool) or not isinstance(ts_raw, int) or int(ts_raw) < 0:
        raise AudioPayloadError("ts_ms 必须为非负整数（Unix 毫秒）")
    else:
        ts_ms = int(ts_raw)
    node_raw = payload.get("node_id")
    if node_raw is None or node_raw == "":
        node_id = str(default_node_id or "")
    elif not isinstance(node_raw, str) or len(node_raw.strip()) > 128:
        raise AudioPayloadError("node_id 必须是不超过 128 字符的字符串")
    else:
        node_id = node_raw.strip()
    samples = decode_wav_b64(audio_b64, int(sample_rate), 1)
    duration_ms = int(round(samples.size * 1000.0 / float(sample_rate)))
    return AudioRequest(
        samples=samples,
        audio_b64=audio_b64.strip(),
        sample_rate=int(sample_rate),
        channels=1,
        ts_ms=ts_ms,
        node_id=node_id,
        duration_ms=duration_ms,
        energy_db=round(float(rms_db(samples)), 2),
    )


def post_json(url: str, payload: Dict[str, Any], timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S) -> Dict[str, Any]:
    """POST JSON 并解析 JSON 响应；网络/超时/非 2xx 抛 ServiceCallError。"""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        str(url),
        data=body,
        method="POST",
        headers={
            "Content-Type": JSON_CONTENT_TYPE,
            "Accept": "application/json",
            "User-Agent": "wscf-edge/%s" % __version__,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout_s)) as response:
            code = int(response.getcode() or 0)
            raw = response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(2048).decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise ServiceCallError(
            "HTTP %d: %s" % (int(exc.code or 0), detail),
            status=int(exc.code or 0),
            code="E_HTTP_STATUS",
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceCallError("网络不可达或超时: %s" % exc, code="E_NETWORK") from exc
    if not (200 <= code < 300):
        raise ServiceCallError("HTTP %d" % code, status=code, code="E_HTTP_STATUS")
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ServiceCallError("响应不是合法 JSON: %s" % exc, code="E_BAD_JSON") from exc
    if isinstance(data, dict):
        return data
    return {"data": data}


def get_json(url: str, timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S) -> Dict[str, Any]:
    """GET JSON（健康探测用）；失败抛 ServiceCallError。"""
    request = urllib.request.Request(
        str(url),
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "wscf-edge/%s" % __version__},
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout_s)) as response:
            code = int(response.getcode() or 0)
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise ServiceCallError("HTTP %d" % int(exc.code or 0), status=int(exc.code or 0)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceCallError("网络不可达或超时: %s" % exc, code="E_NETWORK") from exc
    if not (200 <= code < 300):
        raise ServiceCallError("HTTP %d" % code, status=code)
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise ServiceCallError("响应不是合法 JSON: %s" % exc) from exc
    return data if isinstance(data, dict) else {"data": data}


def build_clip_ref(box_id: str, ts_ms: int, seq: int = 0) -> str:
    """生成 {box_id}/{yyyymmdd}/{hhmmss}_{seq}.wav 形式的占位 clip_ref。

    kws/aed 命中事件沿用既有 /v1/events 合同，audio.clip_ref 必填；拆分布局下
    音频的权威缓存由 ingest 负责，这里给一个可读的合成引用，同时用
    audio.data_b64 附带原始音频，中心落盘后会回填真实 clip_ref。
    """
    safe_box = re.sub(r"[^0-9A-Za-z._-]", "_", str(box_id or "BOX"))[:40] or "BOX"
    moment = datetime.fromtimestamp(max(0, int(ts_ms)) / 1000.0)
    return "%s/%s/%s_%03d.wav" % (
        safe_box,
        moment.strftime("%Y%m%d"),
        moment.strftime("%H%M%S"),
        int(seq) % 1000,
    )


def build_hit_event(
    *,
    service_id: str,
    node_id: str,
    box_id: str,
    ts_ms: int,
    event_type: str,
    trigger: str,
    score: float,
    kws: Optional[List[Dict[str, Any]]] = None,
    aed: Optional[List[Dict[str, Any]]] = None,
    audio_b64: Optional[str] = None,
    sample_rate: int = SAMPLE_RATE,
    duration_ms: int = 0,
    energy_db: float = -120.0,
    seq: int = 0,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造 kws/aed 命中事件（复用 edge.reporter.build_event 做合同校验）。

    audio.data_b64 可选：带上后中心可直接落盘（_save_clip 会回填真实 clip_ref），
    不带则事件只有占位 clip_ref；默认由服务配置决定，便于控制上行带宽。
    """
    clip_ref = build_clip_ref(box_id, ts_ms, seq)
    audio: Dict[str, Any] = {
        "clip_ref": clip_ref,
        "duration_ms": max(0, int(duration_ms)),
        "energy_db": round(float(energy_db), 2),
    }
    if audio_b64:
        audio["data_b64"] = str(audio_b64)
        audio["audio_format"] = "wav"
        audio["sample_rate"] = int(sample_rate)
        audio["channels"] = 1
    payload_meta: Dict[str, Any] = {
        "source": "edge-%s" % str(service_id),
        "edge_version": str(__version__),
        "split_service": str(service_id),
    }
    if meta:
        for key, value in dict(meta).items():
            payload_meta[str(key)] = value
    event = build_event(
        event_id=make_event_id(box_id, int(ts_ms), int(seq)),
        ts=int(ts_ms),
        node_id=str(node_id or "unknown"),
        box_id=str(box_id or "BOX"),
        event_type=str(event_type),
        trigger=str(trigger or "hit"),
        score=float(score),
        audio=audio,
        kws=list(kws or []) or None,
        aed=list(aed or []) or None,
        meta=payload_meta,
    )
    if audio_b64:
        # reporter.build_event 只保留 contract §3.1 的 audio 必选三键；拆分模式额外附带
        # 原始音频（中心收到后可落盘/转写，事件自包含），这里补回可选键并重新校验。
        for key in ("data_b64", "audio_format", "sample_rate", "channels"):
            event["audio"][key] = audio[key]
        validate_event(event)
    return event


class EventForwarder:
    """后台单线程把命中事件 POST 到 {grading}/v1/events。

    /v1/kws/audio 与 /v1/aed/audio 必须快速返回（ingest 侧 2 s 超时），
    事件上报放到独立线程，队列满时丢弃并计数，绝不阻塞识别请求。
    """

    def __init__(
        self,
        grading_url: str,
        *,
        timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        retries: int = 1,
        max_queue: int = 256,
        dry_run: bool = False,
    ) -> None:
        base = str(grading_url or "").rstrip("/")
        self.grading_url = base
        self.endpoint = base + "/v1/events" if base else ""
        self.timeout_s = float(timeout_s)
        self.retries = max(1, int(retries))
        self.dry_run = bool(dry_run)
        self._queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=max(1, int(max_queue)))
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.delivered = 0
        self.failed = 0
        self.dropped = 0
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        """是否配置了可用的 grading 地址（未配置时事件只计数不发送）。"""
        return bool(self.endpoint)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="event-forwarder", daemon=True
            )
            self._thread.start()

    def submit(self, event: Dict[str, Any]) -> bool:
        """入队一条已校验事件；返回是否成功入队。"""
        if self.dry_run or not self.enabled:
            self.delivered += int(bool(self.dry_run))
            return True
        self._ensure_thread()
        try:
            self._queue.put_nowait(dict(event))
            return True
        except queue.Full:
            self.dropped += 1
            logger.warning("事件上报队列已满，丢弃事件 event_id=%s", event.get("event_id"))
            return False

    def _loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._stop.is_set():
                    break
                continue
            if item is None:
                break
            status = ""
            for attempt in range(1, self.retries + 1):
                try:
                    post_json(self.endpoint, item, timeout_s=self.timeout_s)
                    self.delivered += 1
                    status = "ok"
                    break
                except ServiceCallError as exc:
                    status = str(exc)
                    self.last_error = status
                    if attempt < self.retries:
                        time.sleep(0.2)
            if status != "ok":
                self.failed += 1
                logger.warning("命中事件上报失败: %s（event_id=%s）", status, item.get("event_id"))

    def health(self) -> Dict[str, Any]:
        """上报器只读状态（/health 用）。"""
        return {
            "endpoint": self.endpoint,
            "enabled": self.enabled,
            "delivered": int(self.delivered),
            "failed": int(self.failed),
            "dropped": int(self.dropped),
            "queued": int(self._queue.qsize()),
            "last_error": self.last_error,
        }

    def stop(self) -> None:
        """通知工作线程退出并等待（最多 3 s），未发送事件丢弃并计数。"""
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        if thread is not None and thread.is_alive():
            self.dropped += int(self._queue.qsize())


class _JsonHandler(BaseHTTPRequestHandler):
    """统一 JSON 处理器；业务逻辑全部在 server.app 上。"""

    protocol_version = "HTTP/1.1"
    server_version = "wscf-edge-split"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("http %s", fmt % args)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.server.app.dispatch(self, "GET")  # type: ignore[attr-defined]

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.server.app.dispatch(self, "POST")  # type: ignore[attr-defined]


_MISSING = object()


class JsonHttpServer:
    """标准库 ThreadingHTTPServer 的轻量 JSON 封装（/health + GET/POST 路由）。

    post_routes: {path: callable(payload: dict) -> (status:int, payload:dict)}
    get_routes:  {path: callable() -> (status:int, payload:dict)}
    health:      callable() -> dict（GET /health 直接返回）
    """

    def __init__(
        self,
        service_id: str,
        *,
        host: str = "0.0.0.0",
        port: int = 0,
        health: Callable[[], Dict[str, Any]],
        get_routes: Optional[Dict[str, Callable[[], Tuple[int, Dict[str, Any]]]]] = None,
        post_routes: Optional[Dict[str, Callable[[Dict[str, Any]], Tuple[int, Dict[str, Any]]]]] = None,
        max_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.service_id = str(service_id)
        self._health = health
        self._get_routes = dict(get_routes or {})
        self._post_routes = dict(post_routes or {})
        self._max_bytes = max(1024, int(max_bytes))
        self._lock = threading.Lock()
        self._requests = 0
        self._errors = 0
        self._started_at = time.monotonic()
        self._httpd = self._make_server(str(host), int(port))
        self._thread: Optional[threading.Thread] = None

    def _make_server(self, host: str, port: int) -> ThreadingHTTPServer:
        app = self

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

            def __init__(self, address: Tuple[str, int]) -> None:
                self.app = app
                super().__init__(address, _JsonHandler)

        return _Server((host, port))

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return "http://%s:%d" % (self.host, self.port)

    def counts(self) -> Dict[str, int]:
        with self._lock:
            return {"requests": int(self._requests), "errors": int(self._errors)}

    def dispatch(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        """统一入口：路由 -> 读体 -> 业务 -> JSON 响应 -> 计数。"""
        started = time.monotonic()
        path = urlsplit(handler.path).path
        status = 500
        with self._lock:
            self._requests += 1
        try:
            if method == "GET":
                if path == "/health":
                    status = 200
                    self._write_json(handler, status, self._health())
                    return
                route = self._get_routes.get(path)
                if route is None:
                    raise ServiceError(404, "E_NOT_FOUND", "未知路径: %s" % path)
                status, payload = route()
            else:
                route_post = self._post_routes.get(path)
                if route_post is None:
                    raise ServiceError(404, "E_NOT_FOUND", "未知路径: %s" % path)
                body = self._read_json(handler)
                if body is _MISSING:
                    return
                status, payload = route_post(body)
            status = int(status)
            self._write_json(handler, status, payload)
        except ServiceError as exc:
            with self._lock:
                self._errors += 1
            status = exc.status
            self._write_json(handler, exc.status, error_payload(exc.code, exc.message))
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("客户端提前断开: %s %s", method, path)
        except Exception:
            with self._lock:
                self._errors += 1
            status = 500
            logger.exception("拆分服务 %s 处理 %s %s 异常", self.service_id, method, path)
            try:
                self._write_json(handler, 500, error_payload("E_INTERNAL", "内部错误"))
            except Exception:
                pass
        finally:
            logger.info(
                "%s %s %s status=%d elapsed_ms=%.1f",
                self.service_id,
                method,
                path,
                status,
                (time.monotonic() - started) * 1000.0,
            )

    def _read_json(self, handler: BaseHTTPRequestHandler) -> Any:
        """读取并解析 JSON 请求体；失败时已写响应并返回 _MISSING。"""
        length_header = handler.headers.get("Content-Length")
        if length_header is None:
            self._write_json(handler, 411, error_payload("E_INVALID_PAYLOAD", "缺少 Content-Length"))
            return _MISSING
        try:
            length = int(str(length_header).strip())
        except (TypeError, ValueError):
            self._write_json(handler, 400, error_payload("E_INVALID_PAYLOAD", "Content-Length 非法"))
            return _MISSING
        if length <= 0:
            self._write_json(handler, 400, error_payload("E_INVALID_PAYLOAD", "请求体为空"))
            return _MISSING
        if length > self._max_bytes:
            self._write_json(
                handler,
                413,
                error_payload(
                    "E_PAYLOAD_TOO_LARGE",
                    "请求体 %d 字节超过上限 %d" % (length, self._max_bytes),
                ),
            )
            return _MISSING
        raw = handler.rfile.read(length)
        if len(raw) != length:
            self._write_json(handler, 400, error_payload("E_INVALID_PAYLOAD", "请求体读取不完整"))
            return _MISSING
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            self._write_json(
                handler, 400, error_payload("E_INVALID_PAYLOAD", "请求体不是合法 JSON: %s" % exc)
            )
            return _MISSING
        if not isinstance(payload, dict):
            self._write_json(handler, 400, error_payload("E_INVALID_PAYLOAD", "请求体必须是 JSON 对象"))
            return _MISSING
        return payload

    def _write_json(self, handler: BaseHTTPRequestHandler, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        handler.send_response(int(status))
        handler.send_header("Content-Type", JSON_CONTENT_TYPE)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()

    def start_background(self, name: Optional[str] = None) -> threading.Thread:
        """后台线程 serve_forever（测试/嵌入用）；返回线程对象。"""
        thread = threading.Thread(
            target=self._httpd.serve_forever,
            name=name or ("http-%s" % self.service_id),
            daemon=True,
        )
        thread.start()
        self._thread = thread
        return thread

    def serve_forever(self) -> None:
        """阻塞运行（main 用）。"""
        self._httpd.serve_forever()

    def stop(self, timeout_s: float = 5.0) -> None:
        """关闭监听并回收线程；可在任意线程调用。"""
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=float(timeout_s))


def serve_until_signal(server: JsonHttpServer) -> None:
    """安装 SIGINT/SIGTERM 处理并阻塞跑服务；信号到达时优雅关闭。"""
    def _stop(signum: int, _frame: Any) -> None:
        logger.info("收到信号 %s，准备退出 %s", signum, server.service_id)
        threading.Thread(target=server.stop, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass
    server.serve_forever()


def setup_logging(level: str = "INFO") -> None:
    """统一日志格式（三个拆分服务共用）。"""
    logging.basicConfig(
        level=getattr(logging, str(level or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

