"""单测：边缘采集/推理解耦（有界队列 + 推理线程），对应丢音频缺陷修复。

运行（边缘机，依赖 numpy/PyYAML；采集链路不加载模型）：
    cd ~/wscf && python3 scripts/test_edge_async_inference.py

覆盖：
1. 慢 handle_segment（2 s/片段）时，10 个片段的入队总耗时远小于 20 s（采集不被阻塞）；
2. 队列满按 drop_policy=oldest 丢最旧并计数、出现限频告警、保序消费剩余片段；
3. 单个片段处理抛异常不会杀死推理线程；
4. ingest 同步路径在同一线程执行（线程局部上下文 _CTX 不跨线程）；
5. inference.enabled=false 回退到采集线程同步处理（回滚开关）。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

from edge.config import SAMPLE_RATE, EdgeConfig, InferenceConfig  # noqa: E402
from edge.main import EdgeService  # noqa: E402
from edge.trigger import Segment  # noqa: E402


class FakeReporter:
    """最小 Reporter 替身：推理线程的周期维护会调用 maybe_flush。"""

    failed = 0

    def maybe_flush(self) -> int:
        return 0

    def flush_outbox(self) -> int:
        return 0


class FakeCache:
    """最小 Cache 替身：周期清理会调用 purge_expired。"""

    outbox_count = 0

    def purge_expired(self) -> int:
        return 0


def make_segment(index: int, duration_ms: int = 4000, trigger_ms: int | None = None) -> Segment:
    """构造一个 4 s 静音片段（不加载任何模型）。"""
    samples = np.zeros(int(SAMPLE_RATE * duration_ms / 1000.0), dtype=np.float32)
    ts = int(index * 1000) if trigger_ms is None else int(trigger_ms)
    return Segment(
        samples=samples,
        start_ms=ts,
        trigger_ms=ts,
        duration_ms=duration_ms,
        energy_db=-20.0,
        noise_floor_db=-55.0,
        extended=False,
        truncated=False,
        frame_db=-20.0,
    )


def make_service(**inference: object) -> EdgeService:
    """构造不加载模型的 EdgeService，并覆盖 inference 配置。"""
    cfg = EdgeConfig()
    cfg.inference = InferenceConfig(**inference)  # type: ignore[arg-type]
    return EdgeService(cfg, FakeCache(), FakeReporter(), None, None)  # type: ignore[arg-type]


def install_handler(service: EdgeService, handler) -> None:
    """把慢/异常/探针 handler 挂到实例上（worker 通过 self.handle_segment 调用）。"""
    service.handle_segment = handler  # type: ignore[method-assign]


def capture_logs() -> tuple[logging.Logger, list[str]]:
    """抓取 edge.main 的日志消息，用于断言告警出现。"""
    messages: list[str] = []
    logger = logging.getLogger("edge.main")
    handler = logging.Handler()

    def _emit(record: logging.LogRecord) -> None:
        messages.append(record.getMessage())

    handler.emit = _emit  # type: ignore[method-assign]
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger, messages


def test_slow_segment_does_not_block_capture() -> str:
    """10 个 2 s 慢片段：入队耗时应远小于 20 s，证明采集线程未被阻塞。"""
    service = make_service(enabled=True, workers=1, queue_max=32, drop_policy="oldest")
    cancel = threading.Event()
    processed: list[int] = []

    def slow_handler(segment: Segment, source_label: str = "mic") -> None:
        started = time.monotonic()
        while time.monotonic() - started < 2.0 and not cancel.is_set():
            time.sleep(0.01)
        processed.append(segment.trigger_ms)

    install_handler(service, slow_handler)
    t0 = time.monotonic()
    for index in range(10):
        service.submit_segment(make_segment(index))
    enqueue_s = time.monotonic() - t0
    queued = service.counters["segments_queued"]
    depth = service.counters["queue_depth"]
    dropped = service.counters["segments_dropped"]
    assert enqueue_s < 1.0, "入队 10 个片段耗时 %.2fs，采集线程疑似被识别阻塞（慢处理共需 20s）" % enqueue_s
    assert queued == 10, "segments_queued 应为 10，实际 %d" % queued
    assert dropped == 0, "未满队列不应丢片段，实际 dropped=%d" % dropped
    assert depth >= 8, "慢处理期间队列深度应 >=8，实际 %d" % depth
    time.sleep(0.05)
    assert len(processed) <= 1, "推理线程不应在 0.05 s 内处理多个 2 s 片段"
    cancel.set()
    leftover = service.stop_workers(timeout_s=3.0)
    assert leftover == 0, "取消慢处理后应能收完队列，残留 %d" % leftover
    assert len(processed) == 10, "应处理全部 10 个片段，实际 %d" % len(processed)
    return "入队 10 个耗时 %.3fs（远小于慢处理 20s），queue_depth=%d，收尾后 processed=%d" % (
        enqueue_s,
        depth,
        len(processed),
    )


def test_queue_full_drops_oldest_and_counts() -> str:
    """worker 被占住时灌 10 个片段进 queue_max=3：应丢 7 个最旧，保留 7/8/9。"""
    logger, messages = capture_logs()
    service = make_service(enabled=True, workers=1, queue_max=3, drop_policy="oldest")
    gate = threading.Event()
    entered = threading.Event()
    processed: list[int] = []

    def handler(segment: Segment, source_label: str = "mic") -> None:
        if not entered.is_set():
            entered.set()
            gate.wait(5.0)  # 占住 worker，制造队列满
        processed.append(segment.trigger_ms)

    install_handler(service, handler)
    service.submit_segment(make_segment(0, trigger_ms=0))
    assert entered.wait(2.0), "worker 未在 2 s 内开始处理第一个片段"
    for index in range(1, 10):
        service.submit_segment(make_segment(index, trigger_ms=index * 1000))
    dropped = service.counters["segments_dropped"]
    depth = service.counters["queue_depth"]
    # worker 已取走 1 个（占住），队列保留 3 个，剩下 10-1-3=6 个被丢弃
    assert dropped == 6, "queue_max=3 灌 10 个应丢 6 个，实际 dropped=%d" % dropped
    assert depth == 3, "队列深度应为 3，实际 %d" % depth
    assert service.counters["segments_queued"] == 10, "入队计数应为 10"
    gate.set()
    leftover = service.stop_workers(timeout_s=5.0)
    assert leftover == 0, "队列应被收完，残留 %d" % leftover
    assert processed == [0, 7000, 8000, 9000], "应丢最旧、保序消费最新 3 个，实际 %r" % (processed,)
    warnings = [msg for msg in messages if "推理队列已满" in msg]
    assert warnings, "队列满时应打印告警，实际日志: %r" % (messages[-5:],)
    logger.removeHandler(logger.handlers[-1])
    return "dropped=%d depth=%d processed=%r，限频告警 %d 条" % (
        dropped,
        depth,
        processed,
        len(warnings),
    )


def test_worker_survives_handler_exception() -> str:
    """片段处理抛异常后推理线程仍存活并能继续消费后续片段。"""
    service = make_service(enabled=True, workers=1, queue_max=8, drop_policy="oldest")
    processed: list[int] = []

    def handler(segment: Segment, source_label: str = "mic") -> None:
        processed.append(segment.trigger_ms)
        if segment.trigger_ms == 1000:
            raise RuntimeError("boom")

    install_handler(service, handler)
    for index in range(3):
        service.submit_segment(make_segment(index, trigger_ms=index * 1000))
    leftover = service.stop_workers(timeout_s=3.0)
    assert leftover == 0, "应无残留片段，实际 %d" % leftover
    assert processed == [0, 1000, 2000], "异常后应继续处理后续片段，实际 %r" % (processed,)
    return "异常片段后仍处理了 %r，推理线程未退出" % (processed,)


def test_ingest_sync_path_same_thread_with_thread_local() -> str:
    """async_mode=False 时在调用线程同步执行，线程局部上下文可见（ingest 约束）。"""
    service = make_service(enabled=True, workers=1, queue_max=32, drop_policy="oldest")
    caller_ident = threading.get_ident()
    tls = threading.local()
    tls.marker = "ingest-ctx"
    seen: dict[str, object] = {}

    def probe(segment: Segment, source_label: str = "mic") -> None:
        seen["ident"] = threading.get_ident()
        seen["marker"] = getattr(tls, "marker", None)
        seen["label"] = source_label

    install_handler(service, probe)
    service.submit_segment(make_segment(0), source_label="node:test", async_mode=False)
    assert seen["ident"] == caller_ident, "ingest 同步路径必须在调用线程执行"
    assert seen["marker"] == "ingest-ctx", "线程局部上下文在同步路径应可见"
    assert seen["label"] == "node:test"
    assert service.counters["segments_queued"] == 0, "同步路径不应入队"
    assert service._workers_started is False, "同步路径不应启动推理线程"
    # 直接调用 handle_segment（ingest 现状）同样必须在调用线程执行
    seen.clear()
    service.handle_segment(make_segment(1), source_label="node:direct")
    assert seen["ident"] == caller_ident, "handle_segment 直接调用必须同线程"
    assert seen["label"] == "node:direct"
    return "async_mode=False 与 handle_segment 均在同线程执行，线程局部上下文可见"


def test_disabled_falls_back_to_sync() -> str:
    """inference.enabled=false 回退旧行为：submit_segment 同步执行、不建线程。"""
    service = make_service(enabled=False, workers=1, queue_max=32, drop_policy="oldest")
    caller_ident = threading.get_ident()
    seen: dict[str, object] = {}

    def probe(segment: Segment, source_label: str = "mic") -> None:
        seen["ident"] = threading.get_ident()

    install_handler(service, probe)
    t0 = time.monotonic()
    service.submit_segment(make_segment(0))
    elapsed = time.monotonic() - t0
    assert seen.get("ident") == caller_ident, "回退模式应在采集线程同步执行"
    assert service._workers_started is False, "回退模式不应启动推理线程"
    assert service.counters["segments_queued"] == 0
    assert elapsed < 1.0
    return "回退模式在调用线程同步执行（%.3fs），未创建推理线程" % elapsed


def test_config_defaults() -> str:
    """InferenceConfig 默认值与设计约束一致。"""
    inference = InferenceConfig()
    assert inference.enabled is True
    assert inference.workers == 1
    assert inference.queue_max == 32
    assert inference.drop_policy == "oldest"
    return "enabled=%s workers=%d queue_max=%d drop_policy=%s" % (
        inference.enabled,
        inference.workers,
        inference.queue_max,
        inference.drop_policy,
    )


def test_stop_workers_timeout_records_leftover() -> str:
    """worker 卡在长片段时 stop_workers 超时退出并记录未处理片段数（不挂死）。"""
    logger, messages = capture_logs()
    service = make_service(enabled=True, workers=1, queue_max=8, drop_policy="oldest")
    entered = threading.Event()
    release = threading.Event()

    def handler(segment: Segment, source_label: str = "mic") -> None:
        entered.set()
        release.wait(5.0)  # 模拟长片段识别，不响应停机事件

    install_handler(service, handler)
    service.submit_segment(make_segment(0))
    assert entered.wait(2.0), "worker 未开始处理"
    for index in range(1, 5):
        service.submit_segment(make_segment(index))
    t0 = time.monotonic()
    leftover = service.stop_workers(timeout_s=0.1)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, "stop_workers 超时后应在有限时间返回，实际 %.2fs" % elapsed
    assert leftover == 4, "队列中应残留 4 个片段，实际 %d" % leftover
    assert service.counters["segments_unprocessed"] == 4, "segments_unprocessed 应记录 4"
    warnings = [msg for msg in messages if "未处理片段" in msg or "未完全收尾" in msg]
    assert warnings, "超时应记录残留告警，实际日志: %r" % (messages[-3:],)
    release.set()
    time.sleep(0.2)  # 让 daemon 线程自行退出
    logger.removeHandler(logger.handlers[-1])
    return "%.2fs 超时返回，残留片段=4、告警 1 条，未挂死" % elapsed


TESTS = [
    test_slow_segment_does_not_block_capture,
    test_queue_full_drops_oldest_and_counts,
    test_worker_survives_handler_exception,
    test_ingest_sync_path_same_thread_with_thread_local,
    test_disabled_falls_back_to_sync,
    test_stop_workers_timeout_records_leftover,
    test_config_defaults,
]


def main() -> int:
    """逐项运行并打印 PASS/FAIL；返回退出码。"""
    failures = 0
    started = time.monotonic()
    print("== wscf edge async inference tests ==")
    for test in TESTS:
        try:
            detail = test()
            print("[PASS] %-52s %s" % (test.__name__, detail))
        except Exception as exc:  # 单测失败不影响其余项
            failures += 1
            print("[FAIL] %-52s %s: %s" % (test.__name__, type(exc).__name__, exc))
    print(
        "RESULT %s（%d 项失败，耗时 %.2fs）"
        % ("PASS" if failures == 0 else "FAIL", failures, time.monotonic() - started)
    )
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
