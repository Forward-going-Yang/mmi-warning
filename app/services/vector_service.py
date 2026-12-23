"""黑话向量独立服务（合同 §3.4，端口 8083）。

把原本跑在 ``wscf-api`` 进程里的 bge-m3 + FAISS 黑话检索拆成独立进程：
- 复用 :class:`app.adapters.vector.SlangIndex`，不重写模型加载；模型懒加载，
  首次检索（或 ``--preload`` 启动预热）才加载 bge-m3 并建/读 FAISS 索引；
- 索引可热更新：``POST /v1/slang/reload`` 按中心 rules 下发的词条重建；
- 健康响应遵循合同 §3.1：``{ok, ready, model_loaded, version, service, model}``。

启动方式::

    python -m app.services.vector_service --port 8083
    uvicorn app.services.vector_service:app --port 8083
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI

from app.adapters.vector import SlangIndex, VectorNotReady
from app.services import (
    SERVICE_VERSION,
    env_float,
    env_int,
    env_str,
    error_response,
    install_health,
    make_lifespan,
    run_service,
)

logger = logging.getLogger("wscf.services.vector")

SERVICE_ID = "vector"
DEFAULT_PORT = 8083

#: 健康响应里上报的模型名（合同 §3.4 为 bge-m3，允许环境变量覆盖以便换模型）。
WSCF_VECTOR_MODEL_NAME = env_str("WSCF_VECTOR_MODEL_NAME", "bge-m3")
#: 代码内部的短别名；与上面的模块常量同源，避免误以为这是个纯环境变量名。
MODEL_NAME = WSCF_VECTOR_MODEL_NAME


# ---------- 配置与后端 ----------


def _top_k() -> int:
    """检索条数：环境变量 ``WSCF_VECTOR_TOP_K``（默认 5），非法值回退默认。

    每次检索按需读取而不是模块级缓存，保证与 ``create_backend`` 里同名环境变量
    只有一个来源；``max(1, ...)`` 与 adapter 的取值口径保持一致。
    """
    return max(1, env_int("WSCF_VECTOR_TOP_K", 5))


def create_backend() -> SlangIndex:
    """按环境变量构造黑话检索后端；只建对象不加载模型（懒加载在首次检索/预热）。"""
    return SlangIndex(
        model_dir=env_str("WSCF_VECTOR_MODEL_DIR", "~/wscf/models/bge-m3"),
        index_dir=env_str("WSCF_VECTOR_INDEX_DIR", "data/faiss"),
        device=env_str("WSCF_VECTOR_DEVICE", "cpu"),
        top_k=_top_k(),
        semantic_gate=env_float("WSCF_VECTOR_SEMANTIC_GATE", 0.82),
    )


# ---------- 响应归一 ----------


def _backend_ready(backend: Any) -> bool:
    """容错就绪探测：桩对象没有 ``is_ready`` 时视为就绪，避免健康/检索误报 503。"""
    probe = getattr(backend, "is_ready", None)
    if probe is None:
        return True
    return bool(probe() if callable(probe) else probe)


def _normalize_hit(item: Any) -> Dict[str, Any]:
    """把 adapter 命中归一成合同 §3.4 形状；score/exact/note 是新增可选字段。

    合同只要求 term/meaning/risk_dir，中心判级做证据加权时还需要 score/exact/note，
    因此原样保留 adapter 的同名键；缺失时补默认值，保证字段集合稳定。
    """
    entry = item if isinstance(item, dict) else {}
    try:
        score = float(entry.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    return {
        "term": str(entry.get("term", "")),
        "meaning": str(entry.get("meaning", "")),
        "risk_dir": str(entry.get("risk_dir", "none")),
        "score": score,
        "exact": bool(entry.get("exact", False)),
        "note": str(entry.get("note", "")),
    }


def _not_ready(exc: Exception) -> Any:
    """模型/索引未就绪 -> 503 ``E_MODEL_NOT_READY``（合同 §4 降级口径）。"""
    return error_response(503, "E_MODEL_NOT_READY", "黑话向量模型/索引未就绪: %s" % exc)


def _infer_failed(exc: Exception) -> Any:
    """其它异常 -> 500 ``E_INFER_FAILED``；完整堆栈只进日志，不暴露给调用方。"""
    logger.exception("黑话向量服务处理失败")
    return error_response(500, "E_INFER_FAILED", "黑话向量处理失败: %s" % exc)


# ---------- 应用装配 ----------


def create_app(backend: Any = None, preload: Optional[bool] = None) -> FastAPI:
    """组装 vector 服务 app。

    ``backend`` 可注入桩对象（测试用）；``preload`` 显式覆盖环境变量
    ``WSCF_SERVICE_PRELOAD``（None 表示按环境变量决定是否启动预热）。
    """
    backend = create_backend() if backend is None else backend

    def warmup() -> None:
        """预热 = 加载 bge-m3 并建/读 FAISS 索引；失败只告警，首次检索会再重试。"""
        try:
            backend.ensure_index()
        except Exception as exc:
            # 预热失败不能挡住服务启动（与 LazyModel.warmup 同口径）。
            logger.warning("vector 预热失败（服务继续启动，首次检索再重试）: %s", exc)

    app = FastAPI(
        title="WSCF 黑话向量服务",
        description="bge-m3 + FAISS 黑话语义检索（合同 §3.4，端口 8083）",
        version=SERVICE_VERSION,
        lifespan=make_lifespan(SERVICE_ID, warmup=warmup, preload=preload),
    )
    # 便于测试与运维从 app 上直接拿到当前后端实例（不影响路由协议）。
    app.state.backend = backend

    def probe() -> Dict[str, Any]:
        """健康探测：ready/model_loaded 取后端实时状态，model 用于前端展示。"""
        return {
            "ready": _backend_ready(backend),
            "model_loaded": bool(getattr(backend, "loaded", False)),
            "model": MODEL_NAME,
        }

    install_health(app, SERVICE_ID, probe)

    # ---------- 合同 §3.4 黑话检索 ----------

    @app.post("/v1/slang/search")
    def slang_search(payload: Any = Body(default=None)) -> Any:
        """黑话检索：body ``{text}`` -> ``{hits, latency_ms}``。

        空/缺失 text 返回空结果而不是 400：没有可检索内容不算错误，也不该为它加载模型。
        """
        raw_text = payload.get("text") if isinstance(payload, dict) else None
        text = "" if raw_text is None else str(raw_text).strip()
        if not text:
            # 不查模型：无文本时既没有语义可算，也不该把空输入误判成 503。
            return {"hits": [], "latency_ms": 0.0}
        try:
            # 模型目录缺失时 is_ready()=False，先短路成 503，避免每次请求都触发一次
            # 注定失败的加载；adapter 自己抛 VectorNotReady 的路径由下面的 except 兜住。
            if not _backend_ready(backend):
                raise VectorNotReady("模型目录或索引不可用")
            started = time.perf_counter()
            raw_hits = backend.search(text, top_k=_top_k())
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            hits = [_normalize_hit(item) for item in (raw_hits or [])]
        except VectorNotReady as exc:
            return _not_ready(exc)
        except Exception as exc:  # 服务边界统一收口，保证调用方拿到合同错误体
            return _infer_failed(exc)
        return {"hits": hits, "latency_ms": latency_ms}

    # ---------- 扩展接口（合同未定义，只新增不改旧） ----------

    @app.get("/v1/slang/entries")
    def slang_entries() -> Any:
        """扩展：返回当前索引里的黑话词条，供中心对账/调试。"""
        try:
            entries = list(backend.entries or [])
        except VectorNotReady as exc:
            return _not_ready(exc)
        except Exception as exc:
            return _infer_failed(exc)
        return {"entries": entries, "count": len(entries)}

    @app.post("/v1/slang/reload")
    def slang_reload(payload: Any = Body(default=None)) -> Any:
        """扩展：按中心 rules 下发的词条重建 FAISS 索引（热更新，不重启进程）。"""
        raw_entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(raw_entries, list) or not raw_entries:
            # 空词条不能热更新：会清空索引，语义上等同非法请求。
            return error_response(400, "E_INVALID_PAYLOAD", "entries 必须是非空数组")
        try:
            backend.reload(raw_entries)
        except VectorNotReady as exc:
            return _not_ready(exc)
        except Exception as exc:
            return _infer_failed(exc)
        return {"ok": True, "count": len(raw_entries)}

    return app


app = create_app()


def main() -> None:
    """命令行入口：``python -m app.services.vector_service --port 8083``。"""
    run_service(SERVICE_ID, app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
