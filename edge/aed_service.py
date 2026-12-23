"""AED 独立拆分服务：PANNs CNN14 声学事件识别（合同 §3.6，端口 8771）。

职责边界（plan/服务拆分-接口合同-2026-12-16.md §3.1/§3.6/§4）：
- 只暴露 GET /health 与 POST /v1/aed/audio，不采集音频、不做断句、不调用 ASR/LLM；
  音频由 ingest 一次采集后分发（合同 §4），本服务保持无状态快速应答；
- 推理复用 edge/aed.AudioTaggingEngine（PANNs CNN14 滑窗打标 + 四类映射），
  模型构造复用 edge/main._build_aed，避免两套加载参数漂移；
- 命中时构造边缘既有 /v1/events 合同事件（type=acoustic，携带 aed[]、
  audio.clip_ref、meta.split_service=aed），由 EventForwarder 后台线程异步 POST
  到 {grading}/v1/events；识别请求只入队，绝不等待中心网络；
- 本机没有 onnxruntime / 模型权重时用 MockAedEngine 演示与自测（--mock）；
- WSCF_SERVICE_MODE=legacy 时拒绝启动，提示改用原单进程 edge.main；
- 顶层不 import onnxruntime / sherpa_onnx；edge.main 只在 build_engine 内延迟
  import，保证无模型依赖的机器也能 import 本模块并跑 mock 自测。

线程模型：ThreadingHTTPServer 每连接一线程；engine.process() 由一把锁串行化
（onnxruntime session 与序号/计数器不是线程安全的），forwarder 是独立后台线程。

CLI：
    python -m edge.aed_service --config edge.yaml          # 常驻（systemd）
    python -m edge.aed_service --mock --port 8771          # 无模型演示/自测
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .aed import CATEGORY_MAP, AedHit, AedModelError
from .config import SAMPLE_RATE, EdgeConfig, load_config
from .service_config import (
    SplitConfig,
    env_bool,
    legacy_refusal,
    listen_address,
    load_split_config,
)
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

logger = logging.getLogger(__name__)

SERVICE_ID = "aed"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8771
MOCK_ENV = "WSCF_EDGE_MOCK"
#: 契约允许的四类声学事件（与 edge.aed.CATEGORY_MAP 的键一一对应）
AED_EVENTS: Tuple[str, ...] = tuple(CATEGORY_MAP.keys())
#: mock 引擎默认能量门限（dBFS）：低于它的片段按静音处理
DEFAULT_MOCK_THRESHOLD_DB = -35.0
DB_FLOOR = -120.0


def _rms_db(samples: Any) -> float:
    """计算片段 RMS 能量（dBFS）；空/全零返回 -120 dB，与 edge.trigger.rms_db 口径一致。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return DB_FLOOR
    power = float(np.mean(np.square(arr, dtype=np.float64)))
    if power <= 1e-8:
        return DB_FLOOR
    return max(DB_FLOOR, 20.0 * math.log10(math.sqrt(power)))


def _coerce_mock_hits(raw: Any) -> List[AedHit]:
    """把 AedHit / dict / (event, conf, offset_ms) 统一成 AedHit 列表（校验四类）。"""
    if isinstance(raw, (AedHit, dict)):
        raw = [raw]
    hits: List[AedHit] = []
    for item in list(raw or []):
        if isinstance(item, AedHit):
            event, conf, offset_ms = item.event, item.conf, item.offset_ms
        elif isinstance(item, dict):
            event = item.get("event")
            conf = item.get("conf", 0.0)
            offset_ms = item.get("offset_ms", 0)
        elif isinstance(item, (tuple, list)) and len(item) >= 3:
            event, conf, offset_ms = item[0], item[1], item[2]
        else:
            raise TypeError("hits 条目必须是 AedHit / dict / (event, conf, offset_ms)")
        event = str(event or "")
        if event not in AED_EVENTS:
            raise ValueError("hits[].event 必须是 %s 之一，当前 %r" % ("/".join(AED_EVENTS), event))
        hits.append(
            AedHit(
                event=event,
                conf=round(max(0.0, min(1.0, float(conf))), 3),
                offset_ms=max(0, int(offset_ms)),
            )
        )
    return hits


class MockAedEngine:
    """无模型演示/自测引擎：按 RMS 能量门限返回固定的四类命中，不加载任何模型。

    接口与 edge.aed.AudioTaggingEngine 对齐（process/describe/loaded/enabled/
    last_speech_prob），AedService 不需要区分真假引擎。hits 非 None 时用脚本化命中
    替换默认单条命中（仍受能量门限约束），便于自测构造尖叫/玻璃破碎等指定类别。
    """

    def __init__(
        self,
        hits: Optional[List[Any]] = None,
        threshold_db: float = DEFAULT_MOCK_THRESHOLD_DB,
        conf: float = 0.88,
        offset_ms: int = 700,
        event: str = "impact",
        speech_prob: float = 0.62,
    ) -> None:
        if str(event) not in AED_EVENTS:
            raise ValueError("event 必须是 %s 之一，当前 %r" % ("/".join(AED_EVENTS), event))
        self.threshold_db = float(threshold_db)
        self.conf = round(max(0.0, min(1.0, float(conf))), 3)
        self.offset_ms = max(0, int(offset_ms))
        self.event = str(event)
        self.speech_prob = round(max(0.0, min(1.0, float(speech_prob))), 3)
        self._hits: Optional[List[AedHit]] = None if hits is None else _coerce_mock_hits(hits)
        # 与真实引擎一致的健康字段：演示引擎视为已加载且开启
        self.loaded = True
        self.enabled = True
        self.last_speech_prob = 0.0
        self.last_rms_db = DB_FLOOR
        self.last_error = ""

    def process(self, samples: Any, start_ms: Optional[int] = None) -> List[AedHit]:
        """按能量门限返回命中；hits 非 None 时用脚本化命中替换默认单条命中。"""
        del start_ms  # 偏移相对片段起点，mock 不需要时间轴
        audio = np.asarray(samples, dtype=np.float32)
        valid = audio.ndim == 1 and audio.size > 0
        self.last_rms_db = _rms_db(audio) if valid else DB_FLOOR
        loud = valid and self.last_rms_db >= self.threshold_db
        self.last_speech_prob = self.speech_prob if loud else 0.0
        if not loud:
            return []
        if self._hits is not None:
            return [AedHit(event=h.event, conf=h.conf, offset_ms=h.offset_ms) for h in self._hits]
        return [AedHit(event=self.event, conf=self.conf, offset_ms=self.offset_ms)]

    def describe(self) -> Dict[str, Any]:
        """健康检查用的只读描述（backend/events/threshold_db）。"""
        if self._hits is not None:
            events = sorted({hit.event for hit in self._hits})
        else:
            events = [self.event]
        return {
            "backend": "mock",
            "events": events,
            "threshold_db": round(self.threshold_db, 1),
        }


def _normalize_hits(raw_hits: Any) -> List[Dict[str, Any]]:
    """把引擎命中统一成契约 §3.6 的 hits 结构，只保留四类合法事件。

    引擎输出越界（未知类别、非数值 conf、NaN）时直接丢弃该条，避免污染
    /v1/events 事件合同；conf 夹到 0~1，offset_ms 夹到非负。
    """
    hits: List[Dict[str, Any]] = []
    for item in list(raw_hits or []):
        event = str(getattr(item, "event", "") or "")
        if event not in AED_EVENTS:
            continue
        try:
            conf = float(getattr(item, "conf"))
            offset_ms = int(getattr(item, "offset_ms", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if not math.isfinite(conf):
            continue
        hits.append(
            {
                "event": event,
                "conf": round(max(0.0, min(1.0, conf)), 3),
                "offset_ms": max(0, offset_ms),
            }
        )
    return hits


class AedService:
    """AED 服务业务对象：/health、/v1/aed/audio 与命中事件异步转发。"""

    def __init__(
        self,
        *,
        engine: Any,
        split: SplitConfig,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        mock: bool = False,
    ) -> None:
        self.engine = engine
        self.split = split
        self.host = str(host)
        self.port = int(port)
        # 注入 MockAedEngine 但没显式传 mock=True 时也按 mock 报告，避免健康/模型名误导排障
        self.mock = bool(mock) or isinstance(engine, MockAedEngine)
        # 命中事件异步转发：grading 关闭时 dry_run，只计数不发网络
        self.forwarder = EventForwarder(
            split.grading.url,
            timeout_s=split.grading.timeout_s,
            retries=split.event_retries,
            dry_run=not split.grading.enabled,
        )
        self._lock = threading.Lock()
        self._seq = 0
        self.counters: Dict[str, int] = {"requests": 0, "hits": 0, "errors": 0}
        self.model_name = "panns-cnn14" if not self.mock else "mock-aed"

    # ---------- 健康 ----------

    def health(self) -> Dict[str, Any]:
        """合同 §3.1 健康响应 + AED 只读运行状态。"""
        with self._lock:
            counters = dict(self.counters)
        engine_info: Dict[str, Any] = {}
        describe = getattr(self.engine, "describe", None)
        if callable(describe):
            try:
                info = describe()
                if isinstance(info, dict):
                    engine_info = dict(info)
            except Exception:
                logger.warning("读取 AED 引擎描述失败（不影响健康响应）", exc_info=True)
        if not engine_info:
            engine_info = {"backend": type(self.engine).__name__}
        try:
            speech_prob = round(float(getattr(self.engine, "last_speech_prob", 0.0) or 0.0), 3)
        except (TypeError, ValueError):
            speech_prob = 0.0
        return health_payload(
            SERVICE_ID,
            ready=True,
            model_loaded=bool(getattr(self.engine, "loaded", False)),
            extra={
                "mock": bool(self.mock),
                "engine": engine_info,
                "speech_prob": speech_prob,
                "counters": counters,
                "events": self.forwarder.health(),
                "grading_url": str(self.split.grading.url),
            },
        )

    # ---------- 推理 ----------

    def handle_audio(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """POST /v1/aed/audio：校验音频 -> 推理 -> 命中事件入队 -> 快速返回。"""
        with self._lock:
            self.counters["requests"] += 1
        try:
            req = parse_audio_request(payload, default_node_id=self.split.node_id)
        except AudioPayloadError as exc:
            logger.warning("AED 音频请求不合法: %s", exc)
            return 400, error_payload("E_BAD_AUDIO", str(exc))

        with self._lock:
            started = time.monotonic()
            try:
                raw_hits = self.engine.process(req.samples)
            except Exception as exc:  # noqa: BLE001 - 引擎异常统一转 E_INFERENCE
                self.counters["errors"] += 1
                logger.exception("AED 推理失败（node=%s audio_ms=%d）", req.node_id, req.duration_ms)
                return 500, error_payload("E_INFERENCE", "声学事件推理失败: %s" % str(exc)[:200])
            latency_ms = (time.monotonic() - started) * 1000.0
            hits = _normalize_hits(raw_hits)
            try:
                speech_prob = float(getattr(self.engine, "last_speech_prob", 0.0) or 0.0)
            except (TypeError, ValueError):
                speech_prob = 0.0
            if hits:
                self._seq += 1
                self.counters["hits"] += 1
                best = max(hits, key=lambda item: (item["conf"], -item["offset_ms"]))
                event = build_hit_event(
                    service_id=SERVICE_ID,
                    node_id=req.node_id,
                    box_id=self.split.box_id,
                    ts_ms=req.ts_ms,
                    event_type="acoustic",
                    trigger=best["event"],
                    score=best["conf"],
                    aed=hits,
                    audio_b64=(req.audio_b64 if self.split.attach_audio else None),
                    sample_rate=SAMPLE_RATE,
                    duration_ms=req.duration_ms,
                    energy_db=req.energy_db,
                    seq=self._seq,
                    meta={
                        "speech_prob": round(speech_prob, 3),
                        "aed_offsets": [
                            {"event": item["event"], "offset_ms": item["offset_ms"]}
                            for item in hits
                        ],
                    },
                )
                self.forwarder.submit(event)

        return 200, {
            "ok": True,
            "service": SERVICE_ID,
            "hits": hits,
            "speech_prob": round(speech_prob, 3),
            "latency_ms": int(latency_ms),
            "audio_ms": req.duration_ms,
            "model": self.model_name,
            "event_queued": bool(hits),
        }

    # ---------- HTTP / 生命周期 ----------

    def create_server(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
    ) -> JsonHttpServer:
        """构造 JSON HTTP 服务（POST /v1/aed/audio + GET /health，8 MB 上限）。"""
        bind_host = self.host if host is None else str(host)
        bind_port = self.port if port is None else int(port)
        return JsonHttpServer(
            SERVICE_ID,
            host=bind_host,
            port=bind_port,
            health=self.health,
            post_routes={"/v1/aed/audio": self.handle_audio},
            max_bytes=DEFAULT_MAX_BODY_BYTES,
        )

    def stop(self) -> None:
        """停止后台事件转发线程（未发送事件丢弃并计数）。"""
        self.forwarder.stop()


# ---------- 构造 / CLI ----------


def build_engine(cfg: EdgeConfig, mock: bool = False) -> Any:
    """构造 AED 引擎：mock=True 用演示引擎，否则复用 _build_aed 并 load()。

    真实模型路径（onnxruntime/权重/标签文件缺失）由 AudioTaggingEngine.load()
    抛 AedModelError，main() 捕获后以退出码 2 提示部署方。
    """
    if mock:
        logger.info("AED 使用 mock 引擎（不加载 PANNs 模型）")
        return MockAedEngine()
    from .main import _build_aed  # 延迟 import：避免无模型机器 import 主循环

    engine = _build_aed(cfg)
    engine.load()
    logger.info("AED 引擎已加载：%s", getattr(engine, "model_path", ""))
    return engine


def build_service(
    config_path: Optional[str] = None,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    grading_url: Optional[str] = None,
    mock: Optional[bool] = None,
    engine: Optional[Any] = None,
) -> AedService:
    """按 SplitConfig 构造 AedService；legacy 模式直接拒绝。

    地址优先级：显式参数 > 环境变量 > edge.yaml services 段 > 内置默认值
    （listen_address 读 WSCF_AED_HOST / WSCF_AED_PORT）。
    """
    split = load_split_config(config_path, grading_url=grading_url)
    if split.legacy:
        raise RuntimeError(legacy_refusal(SERVICE_ID))
    default_host, default_port = listen_address(SERVICE_ID, DEFAULT_HOST, DEFAULT_PORT)
    bind_host = default_host if host is None else str(host)
    bind_port = int(default_port if port is None else int(port))
    use_mock = env_bool(MOCK_ENV, False) if mock is None else bool(mock)
    if engine is None:
        cfg = split.raw_edge_config or load_config(config_path)
        engine = build_engine(cfg, use_mock)
    return AedService(
        engine=engine,
        split=split,
        host=bind_host,
        port=bind_port,
        mock=use_mock,
    )


def create_server(
    service: AedService,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> JsonHttpServer:
    """按服务监听地址构造 JsonHttpServer（可显式覆盖 host/port，测试用 port=0）。"""
    return service.create_server(host=host, port=port)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m edge.aed_service",
        description="WSCF 边缘 AED 拆分服务（PANNs CNN14，监听 8771）",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("WSCF_EDGE_CONFIG"),
        help="edge.yaml 路径（缺省 WSCF_EDGE_CONFIG / edge.yaml；文件不存在时用内置默认配置）",
    )
    parser.add_argument("--host", default=None, help="监听地址（默认 WSCF_AED_HOST / 0.0.0.0）")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（默认 WSCF_AED_PORT / 8771）",
    )
    parser.add_argument(
        "--grading-url",
        default=None,
        help="覆盖 grading 地址（命中事件 POST 到 {grading}/v1/events）",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=None,
        help="使用 MockAedEngine（不加载 PANNs 模型，演示/自测用）",
    )
    parser.add_argument("--log-level", default=None, help="日志级别（DEBUG/INFO/WARNING/ERROR）")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 入口：加载配置/模型 -> 起 HTTP 服务 -> 等 SIGINT/SIGTERM。"""
    args = _parse_args(argv)
    try:
        service = build_service(
            args.config,
            host=args.host,
            port=args.port,
            grading_url=args.grading_url,
            mock=args.mock,
        )
        server = create_server(service)
    except AedModelError as exc:
        print("AED 模型不可用: %s" % exc, file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError, OSError, RuntimeError) as exc:
        print("AED 服务启动失败: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 启动期未知异常也用 2 退出，便于 systemd 判失败
        print("AED 服务启动异常: %s" % exc, file=sys.stderr)
        return 2

    cfg = service.split.raw_edge_config
    log_level = args.log_level or getattr(getattr(cfg, "log", None), "level", None) or "INFO"
    setup_logging(str(log_level))
    logger.info(
        "wscf aed 服务启动：host=%s port=%d model=%s mock=%s grading=%s",
        server.host,
        server.port,
        service.model_name,
        service.mock,
        service.forwarder.endpoint or "<未配置>",
    )
    try:
        serve_until_signal(server)
    except KeyboardInterrupt:
        logger.info("收到 KeyboardInterrupt，退出")
    finally:
        service.stop()
        server.stop()
    logger.info("wscf aed 服务已退出：%s", service.counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
