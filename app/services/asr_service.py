"""ASR 独立服务（端口 8081）：复用 SenseVoiceASR，模型懒加载，失败按合同降级。

独立进程承载语音转写（合同 §3.2）：``GET /health`` 报活，``POST /v1/transcribe``
收 base64 音频返回文本。模型不在导入/启动时加载：``LazyModel`` 包住
``SenseVoiceASR.load()``，首次推理才落权重；启动预热由 ``WSCF_SERVICE_PRELOAD``
环境变量或 ``--preload/--no-preload`` 参数控制。

降级语义（合同 §4/§8）：本机缺权重或加载失败时进程照常存活——``/health`` 仍返回
200 但 ``ready=false``，转写返回 503 ``E_MODEL_NOT_READY``，grading 侧据此把 ASR
标记 unavailable 后继续判级；请求体非法 400 ``E_INVALID_PAYLOAD``，推理异常 500
``E_INFER_FAILED``。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI

from app.adapters.asr import ASRNotReady, SenseVoiceASR
from app.services import (
    SERVICE_VERSION,
    LazyModel,
    decode_audio_b64,
    env_bool,
    env_str,
    error_response,
    install_health,
    make_lifespan,
    run_service,
)

logger = logging.getLogger(__name__)

#: 服务 id（注册表、日志与健康响应共用，合同 §1）。
SERVICE_ID = "asr"
#: 合同 §1 约定的默认端口；``--port``/``WSCF_ASR_PORT`` 可覆盖。
DEFAULT_PORT = 8081

#: 健康响应与转写成功体里的模型名（合同 §3.2 的 ``model`` 字段）。
WSCF_ASR_MODEL_NAME = "SenseVoiceSmall"

# 错误码：请求体非法 400、模型未就绪 503（可降级）、推理失败 500。
E_INVALID_PAYLOAD = "E_INVALID_PAYLOAD"
E_MODEL_NOT_READY = "E_MODEL_NOT_READY"
E_INFER_FAILED = "E_INFER_FAILED"


def create_backend() -> SenseVoiceASR:
    """按环境变量构造 ASR 适配器（只构造，不加载模型）。"""
    return SenseVoiceASR(
        model_dir=env_str("WSCF_ASR_MODEL_DIR", "~/wscf/models/SenseVoiceSmall"),
        device=env_str("WSCF_ASR_DEVICE", "cpu"),
        language=env_str("WSCF_ASR_LANGUAGE", "zh"),
        # 默认开 ITN：播报里的数字/时间转书面语，判级规则更好命中。
        use_itn=env_bool("WSCF_ASR_USE_ITN", True),
    )


def _is_ready(adapter: Any) -> bool:
    """安全探测适配器就绪状态；探测异常按「未就绪」处理（服务仍存活）。"""
    try:
        return bool(adapter.is_ready())
    except Exception:  # 健康/转写都不该因探测异常直接 500
        logger.warning("ASR is_ready() 探测异常", exc_info=True)
        return False


def create_app(backend: Any = None, preload: Optional[bool] = None) -> FastAPI:
    """构造 ASR 服务应用；``backend`` 可注入测试桩，``preload`` 覆盖启动预热。"""
    adapter = create_backend() if backend is None else backend
    # 用 LazyModel 而不是启动时 adapter.load()：导入模块/起进程都不碰权重，
    # 首次转写才加载；加载失败不缓存，补齐权重后无需重启即可恢复。
    lazy = LazyModel(adapter.load)

    def probe() -> Dict[str, Any]:
        """健康探测：ready 只看权重可用性，model_loaded 看是否真的载入过。"""
        return {
            "ready": _is_ready(adapter),
            "model_loaded": lazy.loaded,
            "model": WSCF_ASR_MODEL_NAME,
        }

    application = FastAPI(
        title="WSCF ASR Service",
        version=SERVICE_VERSION,
        lifespan=make_lifespan(SERVICE_ID, lazy.warmup, preload),
    )
    install_health(application, SERVICE_ID, probe)

    @application.post("/v1/transcribe")
    def transcribe(payload: Dict[str, Any] = Body(...)) -> Any:
        """合同 §3.2：base64 音频 → 转写文本；400/503/500 三档错误。"""
        started = time.perf_counter()
        try:
            raw = decode_audio_b64(payload.get("audio_b64"))
        except ValueError as exc:  # 缺字段/非法 base64 都算请求体问题
            return error_response(400, E_INVALID_PAYLOAD, str(exc))
        try:
            sample_rate = int(payload.get("sample_rate") or 16000)
        except (TypeError, ValueError):
            return error_response(400, E_INVALID_PAYLOAD, "sample_rate 必须是整数")
        # channels 按合同可传但当前实现忽略（单路切片，混音交给上游 ingest）。
        language = payload.get("language")
        language = str(language) if language not in (None, "") else None
        request_id = str(payload.get("request_id") or "-")

        # 权重不在就别进加载锁：未就绪直接 503，由 grading 降级继续判级。
        if not _is_ready(adapter):
            return error_response(
                503, E_MODEL_NOT_READY, "ASR 模型未就绪（权重缺失或未加载）"
            )
        try:
            lazy.get()  # 触发（或复用）加载；异常统一按模型不可用处理
        except ASRNotReady as exc:
            logger.warning("ASR 模型未就绪: %s", exc)
            return error_response(503, E_MODEL_NOT_READY, str(exc))
        except Exception as exc:  # 依赖/显存等加载期异常同样不可判级
            logger.exception("ASR 模型加载失败")
            return error_response(503, E_MODEL_NOT_READY, "ASR 模型加载失败: %s" % exc)

        try:
            result = adapter.transcribe(
                audio_bytes=raw, sample_rate=sample_rate, language=language
            )
            # 适配器返回 {"text", ...}；兜底空串，保证响应字段恒为 str。
            text = str((result or {}).get("text") or "")
        except ASRNotReady as exc:
            # 推理时才发现模型不可用（如权重被删）仍归未就绪，让 grading 降级。
            logger.warning("ASR 推理时模型不可用: %s", exc)
            return error_response(503, E_MODEL_NOT_READY, str(exc))
        except Exception as exc:
            logger.exception("ASR 推理失败 request_id=%s", request_id)
            return error_response(500, E_INFER_FAILED, "ASR 推理失败: %s" % exc)

        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        logger.info(
            "ASR 转写完成 request_id=%s chars=%d latency_ms=%.1f",
            request_id,
            len(text),
            latency_ms,
        )
        # 字段严格按合同 §3.2，不夹带适配器的原始标签（tag/lang 等）。
        return {"text": text, "latency_ms": latency_ms, "model": WSCF_ASR_MODEL_NAME}

    return application


# 模块级 app 供 ``uvicorn app.services.asr_service:app`` 与测试导入；
# 构造时不加载模型（create_app 内部只建适配器 + LazyModel）。
app = create_app()


def main() -> None:
    """命令行入口：``python -m app.services.asr_service --port 8081``。"""
    run_service(SERVICE_ID, app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
