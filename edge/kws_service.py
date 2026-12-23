"""边缘 KWS 拆分服务（端口 8770）：sherpa-onnx 关键词识别 + 命中事件异步上报。

职责边界（plan/服务拆分-接口合同-2026-12-16.md §3.1/§3.5/§4）：
- GET  /health        -> {ok, ready, model_loaded, version, service, mock, engine, counters, events}；
- POST /v1/kws/audio  -> body {audio_b64, sample_rate, channels, ts_ms, node_id}
                        返回 {ok, service:"kws", hits:[{word, conf, offset_ms}], latency_ms,
                              audio_ms, model, event_queued}；
- 命中时沿用边缘既有 /v1/events 合同构造 type=keyword 事件，交给 EventForwarder 异步
  POST 到 {grading}/v1/events；识别请求不等待上报结果（ingest 侧超时仅 2 s）。

进程内只做本服务的事：不连数据库、不调 LLM、不访问 grading 以外的地址。模型不可用时
启动失败并以退出码 2 结束；没有 sherpa-onnx / 模型权重的机器可用 MockKeywordEngine 或
--mock 跑通整条 HTTP + 事件链路。

依赖约定：本模块顶层不 import sherpa_onnx / onnxruntime（真实模型只在 build_engine()
内延迟 import edge.main._build_kws），因此可在无模型依赖的开发机上直接 import 自测。
"""
from __future__ import annotations

import argparse
import logging
import math
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from .kws import SAMPLE_RATE, KeywordHit
from .service_config import env_bool, legacy_refusal, listen_address, load_split_config
from .service_http import (
    DEFAULT_MAX_BODY_BYTES,
    AudioPayloadError,
    EventForwarder,
    JsonHttpServer,
    build_hit_event,
    error_payload,
    health_payload,
    parse_audio_request,
    serve_until_signal,
    setup_logging,
)

if TYPE_CHECKING:  # 仅类型提示用，运行期不额外引入模块
    from .config import EdgeConfig
    from .service_config import SplitConfig

logger = logging.getLogger(__name__)

SERVICE_ID = "kws"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8770
MODEL_NAME = "sherpa-onnx-kws"
MOCK_MODEL_NAME = "mock-kws"
DB_FLOOR = -120.0
FALLBACK_KEYWORD = "救命"
MAX_FILE_KEYWORDS = 20  # mock 演示只取前 20 个显示词，避免 /health 过长


def _rms_db(samples: np.ndarray) -> float:
    """计算 RMS 能量（dBFS）；全零/空片段返回 -120 dB（与 edge.trigger.rms_db 一致）。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return DB_FLOOR
    power = float(np.mean(np.square(arr, dtype=np.float64)))
    if power <= 1e-12:
        return DB_FLOOR
    return max(DB_FLOOR, 20.0 * math.log10(math.sqrt(power)))


def _clamp01(value: Any) -> float:
    """把置信度收敛到 [0,1]；非数值/NaN/Inf 记为 0，保证事件合同校验与 JSON 序列化不失败。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return min(1.0, max(0.0, number))


def _normalize_scripted_hits(hits: Optional[Iterable[Any]]) -> Optional[List[KeywordHit]]:
    """把脚本化命中统一成 KeywordHit 列表：支持 KeywordHit 与 (word, conf, offset_ms) 三元组。"""
    if hits is None:
        return None
    normalized: List[KeywordHit] = []
    for item in hits:
        if isinstance(item, KeywordHit):
            normalized.append(
                KeywordHit(word=str(item.word), conf=float(item.conf), offset_ms=int(item.offset_ms))
            )
            continue
        if isinstance(item, (tuple, list)) and len(item) >= 3:
            normalized.append(
                KeywordHit(word=str(item[0]), conf=float(item[1]), offset_ms=int(item[2]))
            )
            continue
        raise TypeError(
            "MockKeywordEngine.hits 仅支持 KeywordHit 或 (word, conf, offset_ms) 三元组: %r" % (item,)
        )
    return normalized


def _hit_to_dict(item: Any) -> Dict[str, Any]:
    """把引擎命中（KeywordHit 或兼容字典）转成合同 §3.5 的 {word, conf, offset_ms}。"""
    if isinstance(item, dict):
        word = item.get("word", item.get("keyword", ""))
        conf = item.get("conf", 0.0)
        offset_ms = item.get("offset_ms", 0)
    else:
        word = getattr(item, "word", "")
        conf = getattr(item, "conf", 0.0)
        offset_ms = getattr(item, "offset_ms", 0)
    try:
        offset = int(offset_ms)
    except (TypeError, ValueError):
        offset = 0
    return {"word": str(word)[:64], "conf": round(_clamp01(conf), 3), "offset_ms": offset}


class MockKeywordEngine:
    """无模型/无 sherpa-onnx 时的演示与自测引擎。

    用 RMS 能量门限模拟命中：片段能量 >= threshold_db 时返回预置命中，静音返回空列表，
    从而在不加载任何权重的机器上验证 /v1/kws/audio 与事件上报全链路。
    hits 非 None 时用脚本化命中替代默认单条命中（仍受能量门限约束），便于构造多词命中。
    """

    def __init__(
        self,
        keywords: Optional[Sequence[str]] = None,
        hits: Optional[Iterable[Any]] = None,
        threshold_db: float = -35.0,
        conf: float = 0.9,
        offset_ms: int = 500,
    ) -> None:
        words = [str(item).strip() for item in (keywords or []) if str(item).strip()]
        self.keywords: List[str] = words or [FALLBACK_KEYWORD]
        self.hits: Optional[List[KeywordHit]] = _normalize_scripted_hits(hits)
        self.threshold_db = float(threshold_db)
        self.conf = float(conf)
        self.offset_ms = int(offset_ms)
        self.sample_rate = SAMPLE_RATE
        self.loaded = True
        self.enabled = True

    def process(self, samples: np.ndarray, start_ms: Optional[int] = None) -> List[KeywordHit]:
        """对一段 float32 16 kHz 音频返回模拟命中；静音/低能量返回空列表。"""
        del start_ms  # 偏移相对片段起点，与 KeywordSpotterEngine.process 语义一致
        audio = np.asarray(samples, dtype=np.float32)
        if audio.size == 0 or _rms_db(audio) < self.threshold_db:
            return []
        if self.hits is not None:
            return [
                KeywordHit(word=item.word, conf=item.conf, offset_ms=item.offset_ms)
                for item in self.hits
            ]
        return [KeywordHit(word=self.keywords[0], conf=self.conf, offset_ms=self.offset_ms)]

    def describe(self) -> Dict[str, Any]:
        """健康响应里的引擎信息（与 KeywordSpotterEngine.describe 同构的只读字段）。"""
        return {
            "backend": "mock",
            "keywords": list(self.keywords),
            "threshold_db": round(self.threshold_db, 2),
        }


class KwsService:
    """KWS 拆分服务业务对象：同步推理 + 异步事件上报，供 JsonHttpServer 挂载。

    engine 只需满足 process(samples)->List[命中]、loaded、describe()（后两者按 getattr 容错），
    因此真实 KeywordSpotterEngine、MockKeywordEngine 与测试替身都能直接注入。
    """

    def __init__(
        self,
        *,
        engine: Any,
        split: "SplitConfig",
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        mock: bool = False,
    ) -> None:
        self.engine = engine
        self.split = split
        self.host = str(host)
        self.port = int(port)
        # mock 引擎即使调用方没显式传 mock=True，也按 mock 报告（health/model 字段不误导排障）
        self.mock = bool(mock) or isinstance(engine, MockKeywordEngine)
        self.model_name = MOCK_MODEL_NAME if self.mock else MODEL_NAME
        self.forwarder = EventForwarder(
            split.grading.url,
            timeout_s=split.grading.timeout_s,
            retries=split.event_retries,
            dry_run=not split.grading.enabled,
        )
        self._lock = threading.Lock()  # 保护 engine.process、_seq 与命中计数
        self._seq = 0
        self.counters: Dict[str, int] = {"requests": 0, "hits": 0, "errors": 0}

    # ---------- 健康 ----------

    def health(self) -> Dict[str, Any]:
        """GET /health：合同 §3.1 字段 + KWS 自有只读状态（引擎/计数器/上报器）。"""
        describe = getattr(self.engine, "describe", None)
        engine_info: Any = {}
        if callable(describe):
            try:
                engine_info = describe()
            except Exception as exc:  # 健康检查不应因引擎自描述异常而 500
                logger.warning("KWS 引擎 describe() 失败: %s", exc)
                engine_info = {"error": str(exc)}
        if not isinstance(engine_info, dict):
            engine_info = {"describe": str(engine_info)}
        return health_payload(
            SERVICE_ID,
            ready=True,
            model_loaded=bool(getattr(self.engine, "loaded", False)),
            extra={
                "mock": bool(self.mock),
                "engine": engine_info,
                "counters": dict(self.counters),
                "events": self.forwarder.health(),
                "grading_url": str(self.split.grading.url),
                "keywords": len(getattr(self.engine, "keywords", []) or []),
            },
        )

    # ---------- 识别 ----------

    def handle_audio(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """POST /v1/kws/audio：解析音频 -> 推理 -> 命中则构造并异步上报事件。"""
        self.counters["requests"] += 1
        try:
            request = parse_audio_request(payload, default_node_id=self.split.node_id)
        except AudioPayloadError as exc:
            logger.warning("KWS 音频请求不合法: %s", exc)
            return 400, error_payload("E_BAD_AUDIO", str(exc))

        with self._lock:
            started = time.monotonic()
            try:
                raw_hits = list(self.engine.process(request.samples) or [])
            except Exception as exc:
                self.counters["errors"] += 1
                logger.exception("KWS 推理失败")
                return 500, error_payload("E_INFERENCE", "KWS 推理失败: %s" % exc)
            latency_ms = (time.monotonic() - started) * 1000.0
            hits = [_hit_to_dict(item) for item in raw_hits]
            seq = 0
            if hits:
                self._seq += 1
                seq = self._seq
                self.counters["hits"] += 1

        response: Dict[str, Any] = {
            "ok": True,
            "service": SERVICE_ID,
            "hits": hits,
            "latency_ms": int(latency_ms),
            "audio_ms": int(request.duration_ms),
            "model": self.model_name,
            "event_queued": bool(hits),
        }
        if not hits:
            return 200, response

        # 最强命中作为事件 trigger：先比 conf，再取更早的 offset
        best = max(hits, key=lambda item: (item["conf"], -item["offset_ms"]))
        event = build_hit_event(
            service_id=SERVICE_ID,
            node_id=request.node_id or self.split.node_id,
            box_id=self.split.box_id,
            ts_ms=request.ts_ms,
            event_type="keyword",
            trigger=best["word"],
            score=best["conf"],
            kws=hits,
            audio_b64=(request.audio_b64 if self.split.attach_audio else None),
            sample_rate=SAMPLE_RATE,
            duration_ms=request.duration_ms,
            energy_db=request.energy_db,
            seq=seq,
            meta={"node_id": request.node_id},
        )
        response["event_queued"] = bool(self.forwarder.submit(event))
        return 200, response

    # ---------- HTTP 服务 ----------

    def _make_server(self, host: str, port: int) -> JsonHttpServer:
        """按给定监听地址构造 JSON HTTP 服务（模块级 create_server 亦复用）。"""
        return JsonHttpServer(
            SERVICE_ID,
            host=str(host),
            port=int(port),
            health=self.health,
            post_routes={"/v1/kws/audio": self.handle_audio},
            max_bytes=DEFAULT_MAX_BODY_BYTES,
        )

    def create_server(self) -> JsonHttpServer:
        """用本服务自身的 host/port 创建 JsonHttpServer。"""
        return self._make_server(self.host, self.port)

    def stop(self) -> None:
        """停止事件上报线程（幂等；进程退出时调用）。"""
        self.forwarder.stop()


# ---------- 装配入口 ----------


def _keywords_from_file(keywords_file: Optional[str]) -> List[str]:
    """从 KWS 关键词文件读取 "@" 后的中文显示词（最多 20 条）；读不到返回 ["救命"]。"""
    fallback = [FALLBACK_KEYWORD]
    path_text = str(keywords_file or "").strip()
    if not path_text:
        return fallback
    try:
        lines = Path(path_text).expanduser().read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("读取 KWS 关键词文件失败，mock 关键词回退 %s: %s", fallback, exc)
        return fallback
    words: List[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        display = stripped.split("@", 1)[1].strip() if "@" in stripped else stripped
        if not display:
            continue
        words.append(display[:32])
        if len(words) >= MAX_FILE_KEYWORDS:
            break
    return words or fallback


def build_engine(cfg: "EdgeConfig", mock: bool) -> Any:
    """构建 KWS 引擎：mock=True 用 MockKeywordEngine，否则加载真实 sherpa-onnx 模型。

    真实模型路径在函数内延迟 import edge.main._build_kws，避免模块顶层拉入模型依赖；
    加载失败抛 KwsModelError（RuntimeError 子类），由 main() 打印原因并以退出码 2 结束。
    """
    if mock:
        return MockKeywordEngine(keywords=_keywords_from_file(cfg.kws.keywords))
    from .main import _build_kws  # 延迟 import：只有真实模型路径需要 edge.main

    engine = _build_kws(cfg)
    engine.load()
    return engine


def build_service(
    config_path: Optional[str] = None,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    grading_url: Optional[str] = None,
    mock: Optional[bool] = None,
    engine: Optional[Any] = None,
) -> KwsService:
    """按拆分配置装配 KwsService：host/port/mock 缺省走环境变量与 edge.yaml。

    legacy 模式（WSCF_SERVICE_MODE=legacy）直接拒绝：拆分入口不接管原单进程行为。
    engine 显式传入时跳过 build_engine，便于测试/演示注入 MockKeywordEngine。
    """
    split = load_split_config(config_path, grading_url=grading_url)
    if split.legacy:
        raise RuntimeError(legacy_refusal(SERVICE_ID))
    default_host, default_port = listen_address(SERVICE_ID, DEFAULT_HOST, DEFAULT_PORT)
    resolved_host = str(host) if host is not None else str(default_host)
    resolved_port = int(port) if port is not None else int(default_port)
    resolved_mock = env_bool("WSCF_EDGE_MOCK", False) if mock is None else bool(mock)
    kws_engine = engine
    if kws_engine is None:
        # load_split_config 一定会带出边缘配置；这里保持与合同一致的装配路径
        kws_engine = build_engine(split.raw_edge_config, resolved_mock)  # type: ignore[arg-type]
    return KwsService(
        engine=kws_engine,
        split=split,
        host=resolved_host,
        port=resolved_port,
        mock=resolved_mock,
    )


def create_server(
    service: KwsService,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> JsonHttpServer:
    """创建 HTTP 服务：显式 host/port 优先，缺省取 WSCF_KWS_HOST/PORT 与服务自身地址。"""
    default_host, default_port = listen_address(SERVICE_ID, service.host, service.port)
    bind_host = str(host) if host is not None else str(default_host)
    bind_port = int(port) if port is not None else int(default_port)
    return service._make_server(bind_host, bind_port)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 入口：python -m edge.kws_service --config edge.yaml。

    返回码：0 正常退出；2 配置/legacy/模型加载失败。
    """
    parser = argparse.ArgumentParser(
        description="WSCF 边缘 KWS 拆分服务（默认端口 %d）" % DEFAULT_PORT
    )
    parser.add_argument(
        "--config", default=None, help="edge.yaml 路径（缺省 edge.yaml / WSCF_EDGE_CONFIG）"
    )
    parser.add_argument(
        "--host", default=None, help="监听地址（缺省 WSCF_KWS_HOST 或 %s）" % DEFAULT_HOST
    )
    parser.add_argument(
        "--port", type=int, default=None, help="监听端口（缺省 WSCF_KWS_PORT 或 %d）" % DEFAULT_PORT
    )
    parser.add_argument(
        "--grading-url", default=None, help="判级服务地址（缺省 WSCF_GRADING_URL / center_url）"
    )
    parser.add_argument(
        "--mock", action="store_true", help="使用 MockKeywordEngine（无模型演示/自测）"
    )
    parser.add_argument(
        "--log-level", default="INFO", help="日志级别：DEBUG/INFO/WARNING/ERROR（缺省 INFO）"
    )
    args = parser.parse_args(argv)
    setup_logging(args.log_level)

    try:
        service = build_service(
            args.config,
            host=args.host,
            port=args.port,
            grading_url=args.grading_url,
            mock=True if args.mock else None,
        )
    except RuntimeError as exc:  # legacy_refusal 与 KwsModelError（模型/关键词不可用）
        print("KWS 服务启动失败: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:  # 配置文件缺失/解析失败、参数非法
        print("KWS 服务配置错误: %s" % exc, file=sys.stderr)
        return 2

    server = create_server(service, host=args.host, port=args.port)
    logger.info(
        "KWS 服务就绪：%s（service=%s, mock=%s, model=%s, grading=%s）",
        server.base_url,
        SERVICE_ID,
        service.mock,
        service.model_name,
        service.split.grading.url,
    )
    try:
        serve_until_signal(server)
    finally:
        server.stop()
        service.stop()
    return 0


if __name__ == "__main__":  # pragma: no cover - 进程入口
    raise SystemExit(main())
