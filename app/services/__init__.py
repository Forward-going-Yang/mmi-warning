"""中心独立服务包（接口合同 §3）：ASR 8081 / 情绪 8082 / vector 8083。

本包只放与业务无关的公共件：健康响应、音频解码、错误体、懒加载、uvicorn 启动入口。
业务实现分别在 ``asr_service.py`` / ``emotion_service.py`` / ``vector_service.py``。

约定（三个服务保持一致，避免各自发明字段）：
- 健康：``GET /health`` -> ``{ok, ready, model_loaded, version, service}``（合同 §3.1）；
- 错误：``{"ok": false, "error": {"code": ..., "message": ...}}``，模型未就绪用 503；
- 推理：请求体一律 ``dict`` 手工校验，缺字段返回 400 ``E_INVALID_PAYLOAD``；
- 启动：``python -m app.services.<name> --port <port>`` 或 ``uvicorn app.services.<name>:app``。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, Optional, Sequence

from app import __version__

logger = logging.getLogger("wscf.services")

#: 健康响应里的服务版本（与中心服务同源）。
SERVICE_VERSION = __version__

#: 服务默认端口（合同 §1）。
SERVICE_PORTS: Dict[str, int] = {"asr": 8081, "emotion": 8082, "vector": 8083}


# ---------- 环境变量 ----------


def env_str(name: str, default: str) -> str:
    """读取字符串环境变量；空串视为未设置。"""
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_int(name: str, default: int) -> int:
    """读取整数环境变量；非法值回退默认值。"""
    try:
        return int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return int(default)


def env_float(name: str, default: float) -> float:
    """读取浮点环境变量；非法值回退默认值。"""
    try:
        return float(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return float(default)


def env_bool(name: str, default: bool) -> bool:
    """读取布尔环境变量：1/true/yes/on 为真，0/false/no/off 为假。"""
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "y")


# ---------- 音频 ----------


def normalize_audio_b64(value: Any, field: str = "audio_b64") -> str:
    """校验并归一化音频 base64：去掉换行与 ``data:audio/wav;base64,`` 前缀。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("missing field: %s" % field)
    if text.startswith("data:"):
        _, _, text = text.partition(",")
        text = text.strip()
        if not text:
            raise ValueError("invalid field: %s" % field)
    return "".join(text.split())


def decode_audio_b64(value: Any, field: str = "audio_b64") -> bytes:
    """把请求里的 audio_b64 解成原始音频字节；字段缺失/非法抛 ValueError。"""
    text = normalize_audio_b64(value, field=field)
    try:
        raw = base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid %s: %s" % (field, exc)) from exc
    if not raw:
        raise ValueError("invalid %s: empty audio" % field)
    return raw


# ---------- 响应 ----------


def health_payload(
    *,
    service: str,
    ready: bool,
    model_loaded: bool,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """合同 §3.1 健康响应：``{ok, ready, model_loaded, version}`` + 服务名/附加信息。"""
    payload: Dict[str, Any] = {
        "ok": True,
        "service": str(service),
        "ready": bool(ready),
        "model_loaded": bool(model_loaded),
        "version": SERVICE_VERSION,
    }
    if extra:
        for key, value in extra.items():
            payload.setdefault(str(key), value)
    return payload


def error_response(status_code: int, code: str, message: str):
    """服务统一错误体 ``{"ok": false, "error": {code, message}}``。"""
    from fastapi.responses import JSONResponse  # 延迟导入，保持本模块可独立加载

    return JSONResponse(
        {"ok": False, "error": {"code": str(code), "message": str(message)}},
        status_code=int(status_code),
    )


def install_health(app: Any, service_id: str, probe: Callable[[], Dict[str, Any]]) -> None:
    """注册合同 §3.1 的 ``GET /health``；``probe`` 返回 ready/model_loaded 及附加字段。"""

    @app.get("/health")
    def health() -> Dict[str, Any]:  # noqa: ANN202 - FastAPI 路由
        try:
            info = dict(probe() or {})
        except Exception as exc:  # 健康探测绝不让服务 500
            logger.warning("%s 健康探测异常: %s", service_id, exc)
            info = {"ready": False, "model_loaded": False, "error": str(exc)[:200]}
        ready = bool(info.pop("ready", False))
        model_loaded = bool(info.pop("model_loaded", False))
        return health_payload(
            service=service_id, ready=ready, model_loaded=model_loaded, extra=info
        )


# ---------- 模型懒加载 ----------


class LazyModel:
    """线程安全的模型懒加载：首次推理才载入，加载失败不缓存（下次可重试）。"""

    def __init__(self, loader: Callable[[], Any]) -> None:
        self._loader = loader
        self._model: Any = None
        self._error = ""
        self._lock = threading.RLock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def error(self) -> str:
        return self._error

    def get(self) -> Any:
        """返回已加载模型；失败抛原始异常（不缓存失败）。"""
        with self._lock:
            if self._model is None:
                try:
                    self._model = self._loader()
                    self._error = ""
                except Exception as exc:
                    self._error = str(exc)
                    raise
            return self._model

    def warmup(self) -> bool:
        """启动预热：成功返回 True，失败只记日志（服务仍要能起）。"""
        try:
            self.get()
            return True
        except Exception as exc:
            logger.warning("模型预热失败（服务继续启动，推理时再重试）: %s", exc)
            return False


# ---------- 生命周期与启动 ----------


def preload_requested() -> bool:
    """是否在启动时预热模型：``WSCF_SERVICE_PRELOAD=1``（默认 0，首次推理再加载）。"""
    return env_bool("WSCF_SERVICE_PRELOAD", False)


def make_lifespan(
    service_id: str,
    warmup: Optional[Callable[[], Any]] = None,
    preload: Optional[bool] = None,
):
    """服务 lifespan：记录启动/停止，按需预热模型（预热失败不影响启动）。

    ``preload`` 为 None 时读环境变量 ``WSCF_SERVICE_PRELOAD``；显式布尔值优先（测试用）。
    注意：开关在 lifespan 启动时读取，而不是 create_app 时读取，这样
    ``python -m app.services.x --preload``（先建 app 再解析参数）也能生效。
    """

    @asynccontextmanager
    async def lifespan(app: Any):  # noqa: ANN202 - FastAPI lifespan 签名
        warm_on_start = preload_requested() if preload is None else bool(preload)
        logger.info("%s 服务启动 version=%s preload=%s", service_id, SERVICE_VERSION, warm_on_start)
        if warmup is not None and warm_on_start:
            await asyncio.to_thread(warmup)
        try:
            yield
        finally:
            logger.info("%s 服务停止", service_id)

    return lifespan


def build_arg_parser(service_id: str, default_port: int) -> argparse.ArgumentParser:
    """``python -m app.services.<name>`` 的参数：--host/--port/--log-level/--preload。"""
    parser = argparse.ArgumentParser(description="WSCF %s 独立服务" % service_id)
    parser.add_argument("--host", default=env_str("WSCF_SERVICE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=env_int("WSCF_%s_PORT" % service_id.upper(), default_port))
    parser.add_argument("--log-level", default=env_str("WSCF_LOG_LEVEL", "info"))
    parser.add_argument("--preload", dest="preload", action="store_true", default=None, help="启动时预热模型")
    parser.add_argument("--no-preload", dest="preload", action="store_false", help="不预热模型（首次推理再加载）")
    return parser


def run_service(
    service_id: str,
    app: Any,
    default_port: int,
    argv: Optional[Sequence[str]] = None,
) -> None:
    """用 uvicorn 启动单个服务（``--port`` 覆盖合同端口）。"""
    args = build_arg_parser(service_id, default_port).parse_args(list(argv) if argv else None)
    if args.preload is not None:
        os.environ["WSCF_SERVICE_PRELOAD"] = "1" if args.preload else "0"
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - 依赖缺失
        raise SystemExit("缺少 uvicorn（requirements.txt 已声明）: %s" % exc) from exc
    logger.info("%s 监听 %s:%s", service_id, args.host, args.port)
    uvicorn.run(app, host=args.host, port=int(args.port), log_level=str(args.log_level))


__all__ = [
    "SERVICE_PORTS",
    "SERVICE_VERSION",
    "LazyModel",
    "build_arg_parser",
    "decode_audio_b64",
    "env_bool",
    "env_float",
    "env_int",
    "env_str",
    "error_response",
    "health_payload",
    "install_health",
    "make_lifespan",
    "normalize_audio_b64",
    "preload_requested",
    "run_service",
]
