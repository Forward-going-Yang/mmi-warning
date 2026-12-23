"""情绪独立服务（合同 §3.3，端口 8082）。

复用 ``app.adapters.emotion.EmotionTagger``（emotion2vec+base，默认 CPU）做单句
情绪识别；模型懒加载：进程启动不碰权重，首次推理才加载。模型缺失时服务仍可
启动（``/health`` 返回 ``ready=false``），推理返回 503，由中心判级降级处理。

接口：
- ``GET /health``：合同 §3.1 健康响应，``ready`` 只看模型目录是否就绪；
- ``POST /v1/assess``：合同 §3.3，返回 top-1 情绪、全维分数与耗时。

无状态约定：``baseline_deviation`` 恒为 ``{}``。个人基线是按 node_id 持久化的
中心侧数据（``app/emotion_store.py``），偏离值由 pipeline 按节点计算；情绪服务
自己不存基线，才能被独立重启/多机部署而不丢状态。

启动：``python -m app.services.emotion_service --port 8082``。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI

from app.adapters.emotion import EmotionNotReady, EmotionTagger
from app.services import (
    SERVICE_VERSION,
    LazyModel,
    decode_audio_b64,
    env_str,
    error_response,
    install_health,
    make_lifespan,
    run_service,
)

logger = logging.getLogger(__name__)

#: 服务 id（注册表、日志与健康响应共用，合同 §1）。
SERVICE_ID = "emotion"
#: 合同 §1 约定的默认端口；``--port`` / ``WSCF_EMOTION_PORT`` 可覆盖。
DEFAULT_PORT = 8082

#: 健康响应与推理成功体里的模型名（合同 §3.3 的 ``model`` 字段）。
WSCF_EMOTION_MODEL_NAME = "emotion2vec+base"

#: 默认模型目录/设备：与中心 ``EmotionConfig`` 的默认值保持一致。
DEFAULT_MODEL_DIR = "~/wscf/models/emotion2vec-base"
DEFAULT_DEVICE = "cpu"

# 错误码：请求体非法 400、模型未就绪 503（可降级）、推理失败 500。
E_INVALID_PAYLOAD = "E_INVALID_PAYLOAD"
E_MODEL_NOT_READY = "E_MODEL_NOT_READY"
E_INFER_FAILED = "E_INFER_FAILED"


def create_backend() -> EmotionTagger:
    """按环境变量构造情绪适配器（只构造，不加载模型权重）。"""
    model_dir = env_str("WSCF_EMOTION_MODEL_DIR", DEFAULT_MODEL_DIR)
    device = env_str("WSCF_EMOTION_DEVICE", DEFAULT_DEVICE)
    logger.info("情绪后端配置: model_dir=%s device=%s", model_dir, device)
    return EmotionTagger(model_dir=model_dir, device=device)


def _is_ready(adapter: Any) -> bool:
    """安全探测适配器就绪状态；探测异常按「未就绪」处理（服务仍存活）。"""
    try:
        return bool(adapter.is_ready())
    except Exception:  # 健康/推理都不该因探测异常直接 500
        logger.warning("情绪 is_ready() 探测异常", exc_info=True)
        return False


def create_app(backend: Any = None, preload: Optional[bool] = None) -> FastAPI:
    """构造情绪服务应用；``backend`` 可注入测试桩，``preload`` 覆盖启动预热。"""
    tagger = create_backend() if backend is None else backend
    # 用 LazyModel 而不是启动时 adapter.load()：导入模块/起进程都不碰权重，
    # 首次推理才加载；加载失败不缓存，补齐权重后无需重启即可恢复。
    lazy = LazyModel(tagger.load)

    def probe() -> Dict[str, Any]:
        """健康探测：ready 只看模型目录是否就绪，model_loaded 看是否真载入过。"""
        return {
            "ready": _is_ready(tagger),
            "model_loaded": lazy.loaded,
            "model": WSCF_EMOTION_MODEL_NAME,
        }

    application = FastAPI(
        title="WSCF Emotion Service",
        version=SERVICE_VERSION,
        lifespan=make_lifespan(SERVICE_ID, lazy.warmup, preload),
    )
    install_health(application, SERVICE_ID, probe)

    @application.post("/v1/assess")
    def assess(payload: Optional[Dict[str, Any]] = Body(default=None)) -> Any:
        """合同 §3.3：base64 音频 → 情绪与全维分数；400/503/500 三档错误。

        请求字段 ``audio_b64`` 必填；``sample_rate`` / ``channels`` /
        ``request_id`` 是合同兼容字段，adapter 按 16kHz 单声道 wav 处理原始字节，
        本服务不重采样、不落临时文件。``dims`` 取 adapter 归一化后的英文标签。
        """
        data: Dict[str, Any] = payload if isinstance(payload, dict) else {}
        started = time.perf_counter()
        try:
            raw = decode_audio_b64(data.get("audio_b64"))
        except ValueError as exc:  # 缺字段/非法 base64 都算请求体问题
            return error_response(400, E_INVALID_PAYLOAD, str(exc))
        request_id = str(data.get("request_id") or "-")

        # 权重不在就别进加载锁：未就绪直接 503，由 grading 降级继续判级。
        if not _is_ready(tagger):
            hint = getattr(tagger, "model_dir", WSCF_EMOTION_MODEL_NAME)
            return error_response(503, E_MODEL_NOT_READY, "情绪模型未就绪: %s" % hint)
        try:
            lazy.get()  # 触发（或复用）加载；失败不缓存，下次请求可重试
            # 适配器返回 {"label","score","scores":{英文标签: 分数},...}。
            result = dict(tagger.infer(audio_bytes=raw) or {})
            raw_scores = dict(result.get("scores") or {})
            dims = {str(k): float(v) for k, v in raw_scores.items()}
            label = str(result.get("label") or "unknown")
            score = float(result.get("score") or 0.0)
        except EmotionNotReady as exc:
            logger.warning("情绪模型未就绪: %s", exc)
            return error_response(503, E_MODEL_NOT_READY, str(exc))
        except Exception as exc:
            logger.exception("情绪推理失败 request_id=%s", request_id)
            return error_response(500, E_INFER_FAILED, "情绪推理失败: %s" % exc)

        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        logger.info(
            "情绪推理完成 request_id=%s label=%s dims=%d latency_ms=%.1f",
            request_id,
            label,
            len(dims),
            latency_ms,
        )
        # 字段严格按合同 §3.3；dims 是归一化英文标签的全维分数。
        return {
            "label": label,
            "score": score,
            "dims": dims,
            # 服务无状态：个人基线偏离由中心 pipeline 按节点算，恒返回空对象。
            "baseline_deviation": {},
            "latency_ms": latency_ms,
            "model": WSCF_EMOTION_MODEL_NAME,
        }

    return application


# 模块级 app 供 ``uvicorn app.services.emotion_service:app`` 与测试导入；
# 构造时不加载模型（create_app 内部只建适配器 + LazyModel）。
app = create_app()


def main() -> None:
    """命令行入口：``python -m app.services.emotion_service --port 8082``。"""
    run_service(SERVICE_ID, app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
