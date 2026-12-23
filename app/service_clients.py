"""中心服务 HTTP 客户端：ASR(8081) / 情绪(8082) / vector(8083)。

合同见 ``plan/服务拆分-接口合同-2026-12-16.md`` §3（服务 HTTP 合同）与 §4（调用与降级）：
- 调用超时 5s、失败重试 1 次；失败标记该模块 unavailable，判级继续（不阻断主链路）；
- ``WSCF_SERVICE_MODE=split``（合同 §11 演示默认）时由 ``apply_service_clients()`` 把
  pipeline 里的 ``asr/emotion/vector`` 三个本地适配器替换成这里的客户端对象；
- ``WSCF_SERVICE_MODE=legacy`` 一键回退原单进程内嵌模型，本模块不参与。

三种用法：
1. 直接调用：``request_transcribe()`` / ``request_assess()`` / ``request_slang_search()``
   返回 ``{"available": bool, ...}``，失败不抛异常（给判级入口/测试用）；
2. 适配器兼容层：``transcribe()`` / ``infer()`` / ``search()`` 与本地适配器同签名，
   失败抛 ``ServiceUnavailable`` / ``VectorNotReady``，由 pipeline 现有的 try/except 降级；
3. 就绪探测：``health_ok()`` 带 5s 缓存，供 ``/v1/health`` 汇总各模块状态。

服务地址解析顺序：``WSCF_<SVC>_URL`` -> ``config/service_registry.yaml``（AI-1 注册表，
只读）-> 合同默认端口（127.0.0.1:8081/8082/8083）。
"""
from __future__ import annotations

import base64
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # httpx 是已有依赖（requirements.txt 的 portal 段声明）；缺失时整体降级为不可用。
    import httpx
except Exception:  # pragma: no cover - 依赖缺失
    httpx = None  # type: ignore[assignment]

from app.adapters.vector import VectorNotReady
from app.services import SERVICE_PORTS, normalize_audio_b64

logger = logging.getLogger("wscf.service_clients")

#: 服务模式开关（合同 §11）：legacy=原单进程内嵌模型；split=三服务独立进程。
MODE_ENV = "WSCF_SERVICE_MODE"
MODE_LEGACY = "legacy"
MODE_SPLIT = "split"

#: 合同 §4：grading 调 asr/emotion/vector 的默认超时与重试次数。
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_RETRIES = 1
#: 健康探测用更短超时且不重试，避免拖慢中心 /v1/health；探测结果缓存 5s。
HEALTH_TIMEOUT_S = 1.0
HEALTH_CACHE_S = 5.0

DEFAULT_HOST = "127.0.0.1"

REGISTRY_ENV = "WSCF_SERVICE_REGISTRY"
DEFAULT_REGISTRY_RELATIVE = "config/service_registry.yaml"

#: 注册表解析缓存（mtime 变化后自动重读，支持热改注册表）。
_REGISTRY_LOCK = threading.Lock()
_REGISTRY_CACHE: Dict[str, Any] = {"path": "", "mtime": None, "data": None}


class ServiceUnavailable(RuntimeError):
    """服务不可用：连接失败 / 超时 / 非 2xx / 响应非法。"""


# ---------- 服务模式 ----------


def service_mode() -> str:
    """当前服务模式：``split``（合同 §11 演示默认）或 ``legacy``（原单进程回退）。

    只有显式 ``WSCF_SERVICE_MODE=legacy`` 才回退单进程；未设置/其他值一律按 split，
    与合同 §11「演示前默认 split，出问题一键切 legacy」一致。
    """
    value = str(os.environ.get(MODE_ENV, "") or "").strip().lower()
    return MODE_LEGACY if value == MODE_LEGACY else MODE_SPLIT


def using_split_mode() -> bool:
    """是否处于三服务拆分模式。"""
    return service_mode() == MODE_SPLIT


def reset_service_caches() -> None:
    """清空注册表缓存（测试用；生产只在改注册表时自动失效）。"""
    with _REGISTRY_LOCK:
        _REGISTRY_CACHE["path"] = ""
        _REGISTRY_CACHE["mtime"] = None
        _REGISTRY_CACHE["data"] = None


# ---------- 服务地址解析 ----------


def _registry_path() -> Path:
    explicit = str(os.environ.get(REGISTRY_ENV, "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    repo_root = Path(__file__).resolve().parents[1]
    return repo_root / DEFAULT_REGISTRY_RELATIVE


def _load_registry() -> Dict[str, Any]:
    """读取 ``config/service_registry.yaml``；文件不存在/解析失败返回空字典。

    注册表是 AI-1 的写域，本模块只读。解析失败不能影响判级启动（降级到默认端口）。
    """
    path = _registry_path()
    try:
        mtime = path.stat().st_mtime if path.is_file() else None
    except OSError:
        mtime = None
    with _REGISTRY_LOCK:
        cached = dict(_REGISTRY_CACHE)
        if cached["path"] == str(path) and cached["mtime"] == mtime and cached["data"] is not None:
            return cached["data"]
    data: Dict[str, Any] = {}
    if mtime is not None:
        try:
            import yaml  # 已有依赖（PyYAML）

            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            services = loaded.get("services") if isinstance(loaded, dict) else None
            if isinstance(services, dict):
                data = services
        except Exception as exc:  # 注册表坏了只告警，不影响服务启动
            logger.warning("服务注册表解析失败，回退默认端口 %s: %s", path, exc)
            data = {}
    with _REGISTRY_LOCK:
        _REGISTRY_CACHE.update({"path": str(path), "mtime": mtime, "data": data})
    return data


def service_base_url(service_id: str) -> str:
    """返回服务根地址（不含尾部斜杠）。

    优先级：``WSCF_<SVC>_URL`` 显式地址 -> 注册表 host/port -> 合同默认 127.0.0.1:端口。
    """
    env_url = str(os.environ.get("WSCF_%s_URL" % service_id.upper(), "") or "").strip()
    if env_url:
        return env_url.rstrip("/")
    default_port = int(SERVICE_PORTS.get(service_id, 0) or 0)
    host = DEFAULT_HOST
    port = default_port
    entry = _load_registry().get(service_id)
    if isinstance(entry, dict):
        raw_host = str(entry.get("host") or "").strip()
        if raw_host and raw_host.lower() not in ("local", "localhost"):
            host = raw_host
        try:
            port = int(entry.get("port") or default_port)
        except (TypeError, ValueError):
            port = default_port
    return "http://%s:%d" % (host, port)


# ---------- 音频编码 ----------


def audio_payload(
    *,
    audio_b64: Optional[str] = None,
    audio_bytes: Optional[bytes] = None,
    audio_path: Optional[str] = None,
    sample_rate: int = 16000,
    channels: int = 1,
    request_id: str = "",
) -> Dict[str, Any]:
    """组装合同 §3.2/§3.3 的请求体：audio_b64 + sample_rate + channels + request_id。

    支持三种输入（互斥优先级 audio_b64 > audio_bytes > audio_path）；都没有时抛 ValueError。
    audio_path 是 pipeline 传本地切片路径的兼容入口，读文件后转 base64（不落额外临时文件）。
    """
    encoded = ""
    if audio_b64:
        encoded = normalize_audio_b64(audio_b64)
    elif audio_bytes is not None:
        raw = bytes(audio_bytes)
        if not raw:
            raise ValueError("未提供音频输入（audio_bytes 为空）")
        encoded = base64.b64encode(raw).decode("ascii")
    elif audio_path:
        raw = Path(str(audio_path)).read_bytes()
        if not raw:
            raise ValueError("未提供音频输入（音频文件为空）: %s" % audio_path)
        encoded = base64.b64encode(raw).decode("ascii")
    if not encoded:
        raise ValueError("未提供音频输入（audio_b64/audio_bytes/audio_path 均为空）")
    return {
        "audio_b64": encoded,
        "sample_rate": int(sample_rate or 16000),
        "channels": int(channels or 1),
        "request_id": str(request_id or uuid.uuid4().hex),
    }


# ---------- 客户端基类 ----------


class _RetryableServiceError(ServiceUnavailable):
    """可重试的失败（连接错误/超时/5xx）；4xx 不重试（重试也不会变）。"""


class ServiceClient:
    """单个服务的最小 HTTP 客户端：超时、重试、健康缓存。"""

    service_id = ""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        retries: int = DEFAULT_RETRIES,
        transport: Optional[Any] = None,
    ) -> None:
        self.base_url = str(base_url or service_base_url(self.service_id)).rstrip("/")
        self.timeout_s = float(timeout_s)
        self.retries = max(0, int(retries))
        #: 测试注入 httpx.MockTransport；生产为 None（真实网络）。
        self._transport = transport
        self._health_lock = threading.Lock()
        self._health_ok = False
        self._health_at = 0.0

    # ----- 传输 -----

    def _client(self, timeout_s: float) -> Any:
        if httpx is None:  # pragma: no cover - 依赖缺失
            raise ServiceUnavailable("httpx 未安装，无法调用 %s 服务" % self.service_id)
        kwargs: Dict[str, Any] = {"timeout": float(timeout_s)}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    @staticmethod
    def _decode_response(response: Any) -> Dict[str, Any]:
        status = int(getattr(response, "status_code", 0))
        if status >= 500:
            raise _RetryableServiceError("HTTP %d: %s" % (status, str(response.text)[:200]))
        if status >= 400:
            raise ServiceUnavailable("HTTP %d: %s" % (status, str(response.text)[:200]))
        try:
            data = response.json()
        except Exception as exc:
            raise ServiceUnavailable("响应不是合法 JSON: %s" % exc) from exc
        if not isinstance(data, dict):
            raise ServiceUnavailable("响应不是 JSON 对象: %r" % (data,))
        return data

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_s: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """发请求；可重试错误共尝试 ``retries + 1`` 次，最终失败抛 ServiceUnavailable。"""
        url = self.base_url + path
        timeout = float(self.timeout_s if timeout_s is None else timeout_s)
        attempts = (self.retries if retries is None else int(retries)) + 1
        last_error = ""
        for attempt in range(attempts):
            try:
                with self._client(timeout) as client:
                    if method == "GET":
                        response = client.get(url)
                    else:
                        response = client.post(url, json=payload)
                return self._decode_response(response)
            except _RetryableServiceError as exc:
                last_error = str(exc)
            except ServiceUnavailable:
                raise
            except Exception as exc:  # 连接拒绝/超时/协议错误 -> 可重试
                last_error = "%s: %s" % (type(exc).__name__, exc)
            if attempt + 1 < attempts:
                logger.debug("%s 服务第 %d 次调用失败，重试: %s", self.service_id, attempt + 1, last_error)
        raise ServiceUnavailable("%s 服务不可用: %s" % (self.service_id, last_error))

    # ----- 健康 -----

    def health(self) -> Dict[str, Any]:
        """``GET /health``（短超时、不重试）；不可用时抛 ServiceUnavailable。"""
        return self._request("GET", "/health", timeout_s=HEALTH_TIMEOUT_S, retries=0)

    def health_ok(self, *, use_cache: bool = True) -> bool:
        """服务是否健康（``ok`` 字段）；5s 缓存，避免 /v1/health 被拖慢。"""
        now = time.monotonic()
        with self._health_lock:
            if use_cache and self._health_at and (now - self._health_at) < HEALTH_CACHE_S:
                return self._health_ok
        ok = False
        try:
            data = self.health()
            ok = bool(data.get("ok", True))
        except Exception as exc:
            logger.debug("%s 服务健康检查失败: %s", self.service_id, exc)
            ok = False
        with self._health_lock:
            self._health_at = time.monotonic()
            self._health_ok = ok
        return ok

    def reset_health_cache(self) -> None:
        """清空健康缓存（测试/运维手动刷新用）。"""
        with self._health_lock:
            self._health_at = 0.0
            self._health_ok = False


# ---------- ASR ----------


class ASRClient(ServiceClient):
    """合同 §3.2 ASR 客户端；``transcribe()`` 兼容本地 SenseVoiceASR 的调用签名。"""

    service_id = "asr"

    def request_transcribe(
        self,
        *,
        audio_b64: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        audio_path: Optional[str] = None,
        sample_rate: int = 16000,
        channels: int = 1,
        request_id: str = "",
    ) -> Dict[str, Any]:
        """调用 ``POST /v1/transcribe``；失败返回 ``{"available": False, "error": ...}``。"""
        try:
            payload = audio_payload(
                audio_b64=audio_b64,
                audio_bytes=audio_bytes,
                audio_path=audio_path,
                sample_rate=sample_rate,
                channels=channels,
                request_id=request_id,
            )
        except (OSError, ValueError) as exc:
            return {"available": False, "error": str(exc), "text": "", "latency_ms": 0.0, "model": ""}
        try:
            data = self._request("POST", "/v1/transcribe", payload)
        except ServiceUnavailable as exc:
            logger.warning("ASR 服务不可用，本次判级无转写证据: %s", exc)
            return {"available": False, "error": str(exc), "text": "", "latency_ms": 0.0, "model": ""}
        return {
            "available": True,
            "text": str(data.get("text") or ""),
            "latency_ms": float(data.get("latency_ms") or 0.0),
            "model": str(data.get("model") or ""),
        }

    def transcribe(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        sample_rate: int = 16000,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        """pipeline 兼容层：失败抛 ServiceUnavailable（由 pipeline 记「ASR 转写失败」降级）。"""
        result = self.request_transcribe(
            audio_path=audio_path, audio_bytes=audio_bytes, sample_rate=sample_rate
        )
        if not result.get("available"):
            raise ServiceUnavailable("ASR 服务不可用: %s" % result.get("error", ""))
        text = str(result.get("text") or "")
        return {
            "text": text,
            "text_raw": text,
            "lang": "",
            "emotion_tag": "unknown",
            "source": "asr-service",
            "tags": [],
            "latency_ms": result.get("latency_ms"),
            "model": result.get("model"),
        }

    def is_ready(self) -> bool:
        """供 main.readiness()/pipeline 判断（等价于服务 /health.ok）。"""
        return self.health_ok()

    @property
    def loaded(self) -> bool:
        return self.health_ok()


# ---------- 情绪 ----------

_EMOTION_ZH = {
    "angry": "愤怒",
    "disgusted": "厌恶",
    "fearful": "恐惧",
    "happy": "开心",
    "neutral": "中立",
    "other": "其他",
    "sad": "低落",
    "surprised": "惊讶",
    "unknown": "未知",
}


class EmotionClient(ServiceClient):
    """合同 §3.3 情绪客户端；``infer()`` 兼容本地 EmotionTagger 的调用签名。"""

    service_id = "emotion"

    def request_assess(
        self,
        *,
        audio_b64: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        audio_path: Optional[str] = None,
        sample_rate: int = 16000,
        channels: int = 1,
        request_id: str = "",
    ) -> Dict[str, Any]:
        """调用 ``POST /v1/assess``；失败返回 ``{"available": False, "error": ...}``。"""
        empty = {
            "available": False,
            "error": "",
            "label": "unknown",
            "score": 0.0,
            "dims": {},
            "baseline_deviation": {},
            "latency_ms": 0.0,
        }
        try:
            payload = audio_payload(
                audio_b64=audio_b64,
                audio_bytes=audio_bytes,
                audio_path=audio_path,
                sample_rate=sample_rate,
                channels=channels,
                request_id=request_id,
            )
        except (OSError, ValueError) as exc:
            empty["error"] = str(exc)
            return empty
        try:
            data = self._request("POST", "/v1/assess", payload)
        except ServiceUnavailable as exc:
            logger.warning("情绪服务不可用，本次判级无情绪证据: %s", exc)
            empty["error"] = str(exc)
            return empty
        return {
            "available": True,
            "label": str(data.get("label") or "unknown"),
            "score": float(data.get("score") or 0.0),
            "dims": dict(data.get("dims") or {}),
            "baseline_deviation": dict(data.get("baseline_deviation") or {}),
            "latency_ms": float(data.get("latency_ms") or 0.0),
        }

    def infer(
        self,
        audio_path: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        """pipeline 兼容层：失败抛 ServiceUnavailable（pipeline 记「情绪推理异常」降级）。"""
        result = self.request_assess(audio_path=audio_path, audio_bytes=audio_bytes)
        if not result.get("available"):
            raise ServiceUnavailable("情绪服务不可用: %s" % result.get("error", ""))
        label = str(result.get("label") or "unknown")
        return {
            "label": label,
            "label_zh": _EMOTION_ZH.get(label, "未知"),
            "score": float(result.get("score") or 0.0),
            "scores": dict(result.get("dims") or {}),
            "ready": True,
        }

    def is_ready(self) -> bool:
        return self.health_ok()

    @property
    def loaded(self) -> bool:
        return self.health_ok()


# ---------- vector（黑话） ----------


class VectorClient(ServiceClient):
    """合同 §3.4 黑话客户端；``search()``/``entries``/``reload()`` 兼容本地 SlangIndex。

    服务端额外提供两个扩展接口（本合同只新增、不改 §3.4）：
    ``GET /v1/slang/entries`` 与 ``POST /v1/slang/reload``，供中心 rules 热更新时重建索引。
    """

    service_id = "vector"

    def request_slang_search(self, text: str) -> Dict[str, Any]:
        """调用 ``POST /v1/slang/search``；失败返回 ``{"available": False, ...}``。"""
        query = str(text or "").strip()
        if not query:
            return {"available": True, "hits": [], "latency_ms": 0.0}
        try:
            data = self._request("POST", "/v1/slang/search", {"text": query})
        except ServiceUnavailable as exc:
            logger.warning("黑话 vector 服务不可用，本次判级无黑话证据: %s", exc)
            return {"available": False, "error": str(exc), "hits": [], "latency_ms": 0.0}
        hits = data.get("hits")
        return {
            "available": True,
            "hits": list(hits) if isinstance(hits, list) else [],
            "latency_ms": float(data.get("latency_ms") or 0.0),
        }

    def search(
        self,
        text: str,
        top_k: Optional[int] = None,
        threshold: Optional[float] = None,
        semantic_gate: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """pipeline 兼容层：返回命中列表；服务不可用抛 VectorNotReady（pipeline 已捕获）。

        top_k/threshold/semantic_gate 由 vector 服务按自身配置决定，这里只保留签名兼容。
        """
        result = self.request_slang_search(text)
        if not result.get("available"):
            raise VectorNotReady("黑话 vector 服务不可用: %s" % result.get("error", ""))
        return [dict(item) for item in (result.get("hits") or []) if isinstance(item, dict)]

    @property
    def entries(self) -> List[Dict[str, Any]]:
        """当前生效的黑话词条（读 vector 服务索引）。"""
        try:
            data = self._request("GET", "/v1/slang/entries")
        except ServiceUnavailable as exc:
            raise VectorNotReady("读取黑话词条失败: %s" % exc) from exc
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise VectorNotReady("vector 服务返回的 entries 不是列表")
        return [dict(item) for item in entries if isinstance(item, dict)]

    def reload(self, entries: Optional[List[Dict[str, Any]]] = None) -> None:
        """用 rules 表词条重建 vector 服务索引（对应 /v1/rules 发布）。"""
        payload_entries = [dict(item) for item in (entries or []) if isinstance(item, dict)]
        if not payload_entries:
            raise VectorNotReady("黑话词条为空，无法重建索引")
        try:
            self._request("POST", "/v1/slang/reload", {"entries": payload_entries})
        except ServiceUnavailable as exc:
            raise VectorNotReady("黑话索引重建失败: %s" % exc) from exc

    def prime(self, entries: Optional[List[Dict[str, Any]]] = None) -> bool:
        """启动时把 rules 表词条推给 vector 服务；失败只告警（服务稍后自建内置索引）。"""
        if not entries:
            return False
        try:
            self.reload(entries)
            logger.info("已向 vector 服务预置黑话词条 %d 条", len(entries))
            return True
        except Exception as exc:
            logger.warning("向 vector 服务预置黑话词条失败（不影响启动）: %s", exc)
            return False

    def is_ready(self) -> bool:
        return self.health_ok()

    @property
    def loaded(self) -> bool:
        return self.health_ok()


# ---------- 组装 ----------


def build_clients(
    *,
    transport: Optional[Any] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = DEFAULT_RETRIES,
) -> Dict[str, ServiceClient]:
    """构建三服务客户端（split 模式统一入口；transport 供测试注入 MockTransport）。"""
    kwargs: Dict[str, Any] = {"timeout_s": timeout_s, "retries": retries, "transport": transport}
    return {
        "asr": ASRClient(**kwargs),
        "emotion": EmotionClient(**kwargs),
        "vector": VectorClient(**kwargs),
    }


def apply_service_clients(pipeline: Any) -> Dict[str, ServiceClient]:
    """split 模式把 pipeline 的 asr/emotion/vector 换成 HTTP 客户端。

    legacy 模式返回空字典且不改 pipeline —— 原单进程行为完全保留。
    这是「不改 pipeline.py」实现判级入口内部改用 clients 的注入点（任务书 §3.3）。
    """
    if not using_split_mode():
        return {}
    clients = build_clients()
    pipeline.asr = clients["asr"]
    # baseline 模式下 pipeline.emotion 为 None 且不会被调用；这里仍注入，
    # 以便 WSCF_EMOTION_MODE=legacy 时旧情绪链路也走独立服务。
    pipeline.emotion = clients["emotion"]
    pipeline.vector = clients["vector"]
    logger.info(
        "split 模式：pipeline 已切换到 HTTP 客户端 asr=%s emotion=%s vector=%s",
        clients["asr"].base_url,
        clients["emotion"].base_url,
        clients["vector"].base_url,
    )
    return clients


__all__ = [
    "ASRClient",
    "DEFAULT_RETRIES",
    "DEFAULT_TIMEOUT_S",
    "EmotionClient",
    "MODE_ENV",
    "MODE_LEGACY",
    "MODE_SPLIT",
    "ServiceClient",
    "ServiceUnavailable",
    "VectorClient",
    "apply_service_clients",
    "audio_payload",
    "build_clients",
    "reset_service_caches",
    "service_base_url",
    "service_mode",
    "using_split_mode",
]
