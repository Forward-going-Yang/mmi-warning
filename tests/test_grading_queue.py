# -*- coding: utf-8 -*-
"""判级并发队列（总计划 §1.4 / AI-3 任务书 C）测试。

覆盖：
- 队列语义：有界、优先级 L1>L2>L3、队列满只丢最旧 L3、L1/L2 零丢失（背压/503）、
  幂等重复只处理一次、指标 p50/p95、close 语义；
- 配置接线：grading.queue 默认关闭 + overrides/env/标量归一化；
- main 接线：ServiceState 仅 enabled 建队列；/v1/ingest、/v1/audio 在 enabled 时提交
  队列且响应契约不变；/v1/metrics 暴露 grading_queue；关闭时走旧同步路径；
- 10 路 / 20 路并发短冒烟：L1/L2 lost=0、只丢 L3、duplicate 不重复处理。
"""

from __future__ import annotations

import base64
import io
import json
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config as config_mod  # noqa: E402
from app import grading  # noqa: E402
from app import main as main_mod  # noqa: E402
from app.db import Database  # noqa: E402
from app.grading_queue import (  # noqa: E402
    PRIORITY_L1,
    PRIORITY_L2,
    PRIORITY_L3,
    GradingFuture,
    GradingQueue,
    QueueBackpressure,
    QueueClosed,
    empty_metrics,
    make_idempotency_key,
)


# ---------------------------------------------------------------------------
# 通用测试工具
# ---------------------------------------------------------------------------


def _wait_until(predicate: Any, timeout: float = 3.0, interval: float = 0.005) -> bool:
    """轮询等待条件成立（用于等队列 inflight/queued 状态，避免裸 sleep 抖动）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _spawn(target: Any, *args: Any, **kwargs: Any) -> Any:
    """后台线程执行 target，返回 (thread, box)；box 收集 value/error。"""
    box: Dict[str, Any] = {}

    def _run() -> None:
        try:
            box["value"] = target(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 测试需要收集任意异常
            box["error"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, box


def _join(threads: List[threading.Thread], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
        assert not thread.is_alive(), "测试线程未在 %.1fs 内结束" % timeout


def _log_metrics(queue: GradingQueue, label: str) -> Dict[str, Any]:
    """打印真实指标 JSON（pytest -s 时作为交付证据）并返回。"""
    data = queue.metrics()
    print("[%s] %s" % (label, json.dumps(data, ensure_ascii=False, sort_keys=True)))
    return data


class _FakeBus:
    """EventBus 桩：只记录 publish，不碰 SSE/告警总线。"""

    def __init__(self) -> None:
        self.events: List[Any] = []

    def publish(self, name: str, payload: Any) -> None:
        self.events.append((name, payload))


class _FakePipeline:
    """CenterPipeline 桩：run() 记录调用并返回固定形状线索（不联网/不落线索表）。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.gate: Optional[threading.Event] = None
        self._lock = threading.Lock()

    def run(self, event: Any, transcript: Any = None, audio_path: Any = None) -> Dict[str, Any]:
        with self._lock:
            self.calls.append(dict(event))
            index = len(self.calls)
        if self.gate is not None:
            self.gate.wait(5.0)
        return {
            "clue_id": "C-%04d" % index,
            "level": 2,
            "confidence": "medium",
            "risk_dir": "danger",
            "node_id": event.get("node_id"),
            "ts": event.get("ts"),
            "kind": "clue",
            "is_conclusion": False,
        }


class _FakePush:
    """PushService 桩：notify_clue 只记录。"""

    def __init__(self) -> None:
        self.clues: List[Any] = []

    def notify_clue(self, clue: Any) -> None:
        self.clues.append(clue)


def _fake_state(
    tmp_path: Path,
    *,
    queue_enabled: bool = False,
    size: int = 8,
    workers: int = 2,
    backpressure_timeout_s: float = 2.0,
    handler: Any = None,
    pipeline: Any = None,
) -> Any:
    """构造最小 ServiceState 替身：真实 sqlite DB + 假 pipeline/bus/push + 真队列。"""
    cfg = config_mod.load_config(
        overrides={
            "db": {"path": str(tmp_path / "wscf.db"), "backend": "sqlite"},
            "media": {"root": str(tmp_path / "clips")},
            "push": {"enabled": False},
            "services": {
                "mode": "legacy",
                "registry_path": str(tmp_path / "service_registry.yaml"),
                "expected_path": str(tmp_path / "service_expected.yaml"),
            },
            "grading": {
                "mode": "per_utterance",
                "queue": {
                    "enabled": bool(queue_enabled),
                    "size": size,
                    "workers": workers,
                    "backpressure_timeout_s": backpressure_timeout_s,
                },
            },
        }
    )
    db = Database(path=cfg.db.path, backend="sqlite")
    db.seed_rules(grading.default_rule_items(cfg))
    fake_pipeline = pipeline if pipeline is not None else _FakePipeline()
    state = SimpleNamespace(
        config=cfg,
        db=db,
        pipeline=fake_pipeline,
        bus=_FakeBus(),
        push=_FakePush(),
        limiter=main_mod.RateLimiter(0),
        service_mode="legacy",
        service_clients={},
        grading_queue=None,
    )
    fake_pipeline.push_hook = state.push.notify_clue
    if queue_enabled:
        queue_handler = handler
        if queue_handler is None:
            queue_handler = lambda payload: main_mod._process_event(  # noqa: E731
                state,
                payload["event"],
                payload["transcript"],
                payload["audio_path"],
                payload["raw"],
            )
        state.grading_queue = GradingQueue(
            size=size,
            workers=workers,
            handler=queue_handler,
            backpressure_timeout_s=backpressure_timeout_s,
        )
    return state, fake_pipeline


@pytest.fixture()
def make_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """TestClient(main.app) 工厂：不跑 lifespan，手工注入 state，鉴权中间件放行。"""
    monkeypatch.setenv("WSCF_AUTH_DISABLED", "1")

    def _make(state: Any) -> TestClient:
        main_mod.app.state.wscf = state
        return TestClient(main_mod.app)

    yield _make
    try:
        del main_mod.app.state.wscf
    except AttributeError:
        pass


def _silence_wav(seconds: float = 0.1, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# 队列语义：有界 / 优先级 / 指标
# ---------------------------------------------------------------------------


def test_defaults_and_metrics_shape() -> None:
    """默认 size/workers 可配；metrics 字段齐全且 l1_l2_lost 恒 0。"""
    queue = GradingQueue(size=8, workers=2, handler=lambda payload: payload)
    try:
        metrics = queue.metrics()
        assert metrics["enabled"] is True
        assert metrics["size"] == 8
        assert metrics["workers"] == 2
        for key in (
            "queued",
            "inflight",
            "processed",
            "failed",
            "dropped_l3",
            "duplicate",
            "duplicate_clue",
            "backpressure",
            "l1_l2_lost",
            "latency_ms",
            "queued_by_priority",
            "closed",
        ):
            assert key in metrics, "缺少指标 %s" % key
        assert set(metrics["latency_ms"]) == {"p50", "p95", "samples"}
        assert metrics["l1_l2_lost"] == 0
        assert queue.submit("E-shape", PRIORITY_L3, "v") == "v"
    finally:
        queue.close()
    assert queue.metrics()["closed"] is True
    with pytest.raises(QueueClosed):
        queue.submit("E-after-close", PRIORITY_L1, "v")


def test_submit_returns_handler_result_and_latency_metrics() -> None:
    """submit 返回 handler 结果；processed/latency samples/p50/p95 同步更新。"""

    def handler(payload: Any) -> Dict[str, Any]:
        time.sleep(0.012)
        return {"clue_id": "C-%s" % payload, "level": 1}

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        assert queue.submit("E-1", PRIORITY_L3, 7) == {"clue_id": "C-7", "level": 1}
        metrics = _log_metrics(queue, "single-task")
        assert metrics["processed"] == 1
        assert metrics["queued"] == 0
        assert metrics["inflight"] == 0
        latency = metrics["latency_ms"]
        assert latency["samples"] == 1
        assert 5.0 <= latency["p50"] <= 500.0
        assert latency["p95"] >= latency["p50"]
    finally:
        queue.close()


def test_priority_order_l1_then_l2_then_l3() -> None:
    """单 worker 排队时按优先级出队：L1 > L2 > L3（同级按提交顺序）。"""
    gate = threading.Event()
    order: List[str] = []
    lock = threading.Lock()

    def handler(payload: str) -> str:
        if payload == "gate":
            gate.wait(5.0)
        with lock:
            order.append(payload)
        return payload

    queue = GradingQueue(size=8, workers=1, handler=handler)
    try:
        threads: List[threading.Thread] = []
        thread, _box = _spawn(queue.submit, "gate", PRIORITY_L3, "gate")
        threads.append(thread)
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        # 故意先提交 L3，再提交 L2/L1：worker 空闲后必须按优先级取。
        for key, priority in (("l3-a", PRIORITY_L3), ("l3-b", PRIORITY_L3), ("l2", PRIORITY_L2), ("l1", PRIORITY_L1)):
            thread, _box = _spawn(queue.submit, key, priority, key)
            threads.append(thread)
            assert _wait_until(lambda: queue.metrics()["queued"] == len(threads) - 1)
        gate.set()
        _join(threads, 5.0)
        assert order == ["gate", "l1", "l2", "l3-a", "l3-b"]
    finally:
        gate.set()
        queue.close()


# ---------------------------------------------------------------------------
# 幂等：重复 key 只处理一次，返回缓存结果
# ---------------------------------------------------------------------------


def test_duplicate_sequential_only_processed_once() -> None:
    """同键第二次提交命中缓存：handler 只跑一次，duplicate 计数 +1。"""
    calls: List[Any] = []

    def handler(payload: Any) -> Dict[str, Any]:
        calls.append(payload)
        return {"clue_id": "C-1", "payload": payload}

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        first = queue.submit("E-dup", PRIORITY_L1, "payload-A")
        second = queue.submit("E-dup", PRIORITY_L1, "payload-A")
        assert first == second == {"clue_id": "C-1", "payload": "payload-A"}
        assert calls == ["payload-A"]
        metrics = _log_metrics(queue, "duplicate-sequential")
        assert metrics["processed"] == 1
        assert metrics["duplicate"] == 1
        assert metrics["duplicate_clue"] == 1
    finally:
        queue.close()


def test_duplicate_none_result_is_cached() -> None:
    """handler 返回 None 时缓存仍生效（不能用 None 当作未缓存）。"""
    calls: List[Any] = []

    def handler(payload: Any) -> None:
        calls.append(payload)
        return None

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        assert queue.submit("E-none", PRIORITY_L3, None) is None
        assert queue.submit("E-none", PRIORITY_L3, None) is None
        assert calls == [None]
        assert queue.metrics()["duplicate"] == 1
    finally:
        queue.close()


def test_duplicate_inflight_shares_future_and_not_reprocessed() -> None:
    """同键在途并发提交共享同一 future：handler 只跑一次，两个调用方拿到同一结果。"""
    gate = threading.Event()
    calls: List[Any] = []

    def handler(payload: Any) -> str:
        calls.append(payload)
        gate.wait(5.0)
        return "done"

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        thread1, box1 = _spawn(queue.submit, "E-same", PRIORITY_L3, "p")
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        thread2, box2 = _spawn(queue.submit, "E-same", PRIORITY_L3, "p")
        assert _wait_until(lambda: queue.metrics()["duplicate"] == 1)
        gate.set()
        _join([thread1, thread2], 5.0)
        assert box1["value"] == box2["value"] == "done"
        assert calls == ["p"]
        metrics = _log_metrics(queue, "duplicate-inflight")
        assert metrics["processed"] == 1
        assert metrics["duplicate"] == 1
    finally:
        gate.set()
        queue.close()


# ---------------------------------------------------------------------------
# 队列满：只丢最旧 L3；L1/L2 走背压，绝不丢
# ---------------------------------------------------------------------------


def test_full_queue_drops_oldest_l3_only() -> None:
    """队列满时丢弃「最旧 L3」并让第三个 L3 入队；被丢弃方拿到 dropped_l3 语义。"""
    gate = threading.Event()
    processed: List[str] = []
    lock = threading.Lock()

    def handler(payload: str) -> str:
        if payload == "blocker":
            gate.wait(5.0)
        with lock:
            processed.append(payload)
        return payload

    queue = GradingQueue(size=2, workers=1, handler=handler)
    try:
        threads: List[threading.Thread] = []
        thread, _box = _spawn(queue.submit, "blocker", PRIORITY_L3, "blocker")
        threads.append(thread)
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        ta, box_a = _spawn(queue.submit, "l3-a", PRIORITY_L3, "l3-a")
        threads.append(ta)
        assert _wait_until(lambda: queue.metrics()["queued"] == 1)
        tb, _box_b = _spawn(queue.submit, "l3-b", PRIORITY_L3, "l3-b")
        threads.append(tb)
        assert _wait_until(lambda: queue.metrics()["queued"] == 2)
        tc, box_c = _spawn(queue.submit, "l3-c", PRIORITY_L3, "l3-c")
        threads.append(tc)
        assert _wait_until(lambda: "error" in box_a)
        error = box_a["error"]
        print(
            "[full-queue-drop] oldest_key=l3-a error=%r reason=%r"
            % (type(error).__name__, getattr(error, "reason", None))
        )
        assert isinstance(error, QueueBackpressure)
        assert error.reason == "dropped_l3"
        gate.set()
        _join(threads, 5.0)
        assert box_c["value"] == "l3-c"
        metrics = _log_metrics(queue, "full-queue-drop-l3")
        assert metrics["dropped_l3"] == 1
        assert metrics["l1_l2_lost"] == 0
        # 最旧的 l3-a 被丢弃；l3-b / l3-c 正常处理
        assert "l3-a" not in processed
        assert "l3-b" in processed and "l3-c" in processed
    finally:
        gate.set()
        queue.close()


def test_l1_l2_never_dropped_when_queue_full_backpressure() -> None:
    """队列满且队列中没有 L3 时：L1 背压等待超时 -> 503 语义，绝不丢弃 L1/L2。"""
    gate = threading.Event()
    done: List[str] = []

    def handler(payload: str) -> str:
        if payload == "blocker":
            gate.wait(5.0)
        done.append(payload)
        return payload

    queue = GradingQueue(
        size=1, workers=1, handler=handler, backpressure_timeout_s=0.15
    )
    try:
        tb, _box_b = _spawn(queue.submit, "blocker", PRIORITY_L3, "blocker")
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        tl2, box_l2 = _spawn(queue.submit, "l2", PRIORITY_L2, "l2")
        assert _wait_until(lambda: queue.metrics()["queued"] == 1)
        # 队列里只有 L2（没有 L3 可丢）=> L1 必须背压等待，而不是被丢弃
        tl1, box_l1 = _spawn(queue.submit, "l1", PRIORITY_L1, "l1")
        _join([tl1], 3.0)
        error = box_l1.get("error")
        print(
            "[l1-backpressure] error=%r reason=%r metrics=%s"
            % (
                type(error).__name__,
                getattr(error, "reason", None),
                json.dumps(queue.metrics(), ensure_ascii=False, sort_keys=True),
            )
        )
        assert isinstance(error, QueueBackpressure)
        assert error.reason == "queue_full"
        metrics = queue.metrics()
        assert metrics["backpressure"] >= 1
        assert metrics["dropped_l3"] == 0
        assert metrics["l1_l2_lost"] == 0
        assert metrics["queued"] == 1  # L2 仍在队列，没有被丢
        gate.set()
        _join([tb, tl2], 5.0)
        assert box_l2["value"] == "l2"
        # 背压方按 503 语义失败后可重试；重试成功且 L1 未被丢弃
        assert queue.submit("l1-retry", PRIORITY_L1, "l1-retry") == "l1-retry"
        final = _log_metrics(queue, "l1-backpressure-retry")
        assert final["l1_l2_lost"] == 0
        assert final["dropped_l3"] == 0
    finally:
        gate.set()
        queue.close()


def test_backpressure_waits_then_l1_succeeds() -> None:
    """L1 背压等待期间 worker 释放空位：L1 最终正常出结果（阻塞而非丢弃）。"""
    gate = threading.Event()

    def handler(payload: str) -> str:
        if payload == "blocker":
            gate.wait(5.0)
        return payload

    queue = GradingQueue(
        size=1, workers=1, handler=handler, backpressure_timeout_s=3.0
    )
    try:
        tb, _box_b = _spawn(queue.submit, "blocker", PRIORITY_L3, "blocker")
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        # 先占满唯一的等待位（L1），再提交 L2 触发背压等待
        tl1, box_l1 = _spawn(queue.submit, "l1", PRIORITY_L1, "l1")
        assert _wait_until(lambda: queue.metrics()["queued"] == 1)
        tl2, box_l2 = _spawn(queue.submit, "l2", PRIORITY_L2, "l2")
        assert _wait_until(lambda: queue.metrics()["backpressure"] >= 1)
        gate.set()
        _join([tb, tl1, tl2], 5.0)
        assert box_l1["value"] == "l1"
        assert box_l2["value"] == "l2"
        assert queue.metrics()["dropped_l3"] == 0
    finally:
        gate.set()
        queue.close()


# ---------------------------------------------------------------------------
# close / 异常 / 延迟百分位
# ---------------------------------------------------------------------------


def test_close_rejects_new_submit_and_is_idempotent() -> None:
    """close() 后拒绝新任务；重复 close 不抛异常。"""
    queue = GradingQueue(size=4, workers=1, handler=lambda payload: payload)
    assert queue.submit("k", PRIORITY_L3, "v") == "v"
    queue.close(timeout_s=2.0)
    assert queue.metrics()["closed"] is True
    with pytest.raises(QueueClosed):
        queue.submit("k2", PRIORITY_L3, "v2")
    queue.close()


def test_close_releases_queued_submitter_after_timeout() -> None:
    """close 超时未排空时，排队中的 submit 方收到 QueueClosed（不挂死）；在途任务结局不变。"""
    gate = threading.Event()

    def handler(payload: str) -> str:
        gate.wait(5.0)
        return payload

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        tb, box_b = _spawn(queue.submit, "blocker", PRIORITY_L3, "blocker")
        assert _wait_until(lambda: queue.metrics()["inflight"] == 1)
        tq, box_q = _spawn(queue.submit, "queued", PRIORITY_L3, "queued")
        assert _wait_until(lambda: queue.metrics()["queued"] == 1)
        queue.close(timeout_s=0.1)
        _join([tq], 2.0)
        assert isinstance(box_q.get("error"), QueueClosed)
        assert queue.metrics()["queued"] == 0
        gate.set()
        _join([tb], 2.0)
        assert box_b["value"] == "blocker"
    finally:
        gate.set()
        queue.close(timeout_s=0.5)


def test_handler_exception_propagates_and_not_cached() -> None:
    """handler 异常回传 submit 方且不写缓存：重试会重新处理，failed 计数累加。"""
    calls: List[Any] = []

    def handler(payload: Any) -> Any:
        calls.append(payload)
        raise ValueError("boom")

    queue = GradingQueue(size=4, workers=1, handler=handler)
    try:
        with pytest.raises(ValueError):
            queue.submit("E-boom", PRIORITY_L3, "p")
        with pytest.raises(ValueError):
            queue.submit("E-boom", PRIORITY_L3, "p")
        assert calls == ["p", "p"]
        metrics = queue.metrics()
        assert metrics["failed"] == 2
        assert metrics["processed"] == 0
    finally:
        queue.close()


def test_latency_percentiles_track_slow_handlers() -> None:
    """latency_ms p50/p95 来自真实耗时采样（nearest-rank，样本数正确）。"""

    def handler(payload: float) -> float:
        time.sleep(payload)
        return payload

    queue = GradingQueue(size=8, workers=1, handler=handler)
    try:
        for seconds in (0.010, 0.020, 0.030):
            queue.submit("E-lat-%s" % seconds, PRIORITY_L3, seconds)
        metrics = _log_metrics(queue, "latency-percentiles")
        latency = metrics["latency_ms"]
        assert latency["samples"] == 3
        assert 8.0 <= latency["p50"] <= 200.0
        assert latency["p95"] >= latency["p50"]
        assert latency["p95"] <= 1000.0
    finally:
        queue.close()


def test_invalid_priority_falls_back_to_l3_and_key_required() -> None:
    """非法 priority 回落 L3；空 key / 无 handler 直接 ValueError；size/workers 下限 1。"""
    queue = GradingQueue(size=2, workers=1, handler=lambda payload: payload)
    try:
        assert queue.submit("k-bogus", "bogus", "v1") == "v1"
        assert queue.submit("k-out", 99, "v2") == "v2"
        with pytest.raises(ValueError):
            queue.submit("", PRIORITY_L1, None)
    finally:
        queue.close()
    with pytest.raises(ValueError):
        GradingQueue(size=1, workers=1)
    clamped = GradingQueue(size=0, workers=-3, handler=lambda payload: payload)
    try:
        assert (clamped.size, clamped.workers) == (1, 1)
    finally:
        clamped.close()


def test_make_idempotency_key_event_id_and_hash_fallback() -> None:
    """幂等键：event_id 优先（去空白）；缺省按 node_id+ts+text 的 sha1，稳定可复现。"""
    assert make_idempotency_key({"event_id": " E-1 "}) == "E-1"
    event = {"node_id": "N1", "ts": 123, "trigger": "x"}
    key = make_idempotency_key(event, "hello")
    assert key.startswith("sha1:")
    assert len(key) == len("sha1:") + 40
    assert make_idempotency_key({"node_id": "N1", "ts": 123}, "hello") == key
    assert make_idempotency_key({"node_id": "N1", "ts": 124}, "hello") != key
    assert make_idempotency_key({"node_id": "N1", "ts": 123}, "other") != key
    # 无转写时退化为 trigger，同一事件仍稳定
    assert make_idempotency_key(event) == make_idempotency_key(event, None)


def test_empty_metrics_matches_metrics_shape() -> None:
    """队列未启用时 /v1/metrics 的零值形态与启用形态字段一致（看板可统一解析）。"""
    queue = GradingQueue(size=2, workers=1, handler=lambda payload: payload)
    try:
        assert set(empty_metrics()) == set(queue.metrics())
        assert empty_metrics()["enabled"] is False
        assert queue.metrics()["enabled"] is True
    finally:
        queue.close()


# ---------------------------------------------------------------------------
# 10/20 路并发短冒烟
# ---------------------------------------------------------------------------


def test_concurrency_10_routes_no_loss_and_duplicates_cached() -> None:
    """10 路并发（2×L1 + 3×L2 + 5×L3）：零丢失、零重复处理；重复提交命中缓存。"""
    calls: List[str] = []
    lock = threading.Lock()

    def handler(payload: Dict[str, Any]) -> Dict[str, Any]:
        with lock:
            calls.append(payload["route"])
        time.sleep(0.01)
        return {"route": payload["route"]}

    queue = GradingQueue(size=16, workers=2, handler=handler, backpressure_timeout_s=10.0)
    try:
        plan: List[Any] = []
        for index in range(10):
            if index < 2:
                priority = PRIORITY_L1
            elif index < 5:
                priority = PRIORITY_L2
            else:
                priority = PRIORITY_L3
            plan.append(("r%02d" % index, priority))
        barrier = threading.Barrier(len(plan))

        def _submit(key: str, priority: int) -> Any:
            barrier.wait(5.0)
            return queue.submit(key, priority, {"route": key})

        threads: List[threading.Thread] = []
        boxes: List[Dict[str, Any]] = []
        for key, priority in plan:
            thread, box = _spawn(_submit, key, priority)
            threads.append(thread)
            boxes.append(box)
        _join(threads, 10.0)
        assert [box["error"] for box in boxes if "error" in box] == []
        assert all("value" in box for box in boxes)
        before = len(calls)
        for key, priority in plan[:4]:
            assert queue.submit(key, priority, {"route": key}) == {"route": key}
        assert len(calls) == before == 10
        metrics = _log_metrics(queue, "10-way")
        assert metrics["processed"] == 10
        assert metrics["duplicate"] == 4
        assert metrics["dropped_l3"] == 0
        assert metrics["l1_l2_lost"] == 0
        assert metrics["latency_ms"]["samples"] == 10
    finally:
        queue.close()


def test_concurrency_20_routes_only_l3_dropped() -> None:
    """20 路并发（2×L1 + 3×L2 + 15×L3，队列容量 2）：只丢 L3，L1/L2 全部处理完成。"""
    calls: List[str] = []
    lock = threading.Lock()

    def handler(payload: Dict[str, Any]) -> Dict[str, Any]:
        with lock:
            calls.append(payload["route"])
        time.sleep(0.02)
        return {"route": payload["route"]}

    queue = GradingQueue(size=2, workers=1, handler=handler, backpressure_timeout_s=30.0)
    try:
        plan: List[Any] = []
        for index in range(20):
            if index < 2:
                priority = PRIORITY_L1
            elif index < 5:
                priority = PRIORITY_L2
            else:
                priority = PRIORITY_L3
            plan.append(("r%02d" % index, priority))
        barrier = threading.Barrier(len(plan))

        def _submit(key: str, priority: int) -> Any:
            barrier.wait(10.0)
            return queue.submit(key, priority, {"route": key}, timeout_s=30.0)

        threads: List[threading.Thread] = []
        boxes: List[Dict[str, Any]] = []
        for key, priority in plan:
            thread, box = _spawn(_submit, key, priority)
            threads.append(thread)
            boxes.append(box)
        _join(threads, 30.0)
        dropped = 0
        for (key, priority), box in zip(plan, boxes):
            if "error" in box:
                error = box["error"]
                assert isinstance(error, QueueBackpressure), "L3 之外出现了非背压异常: %r" % (error,)
                assert priority == PRIORITY_L3, "L1/L2 绝不能被丢弃: key=%s priority=%s" % (key, priority)
                assert error.reason == "dropped_l3"
                dropped += 1
            else:
                assert box["value"] == {"route": key}
        metrics = _log_metrics(queue, "20-way")
        processed_keys = set(calls)
        assert dropped >= 1, "队列容量 2 + 单 worker 下 20 路并发应触发 L3 丢弃"
        assert metrics["dropped_l3"] == dropped
        assert metrics["l1_l2_lost"] == 0
        assert metrics["processed"] == 20 - dropped
        assert len(processed_keys) == metrics["processed"]
        assert metrics["duplicate"] == 0
        for key, priority in plan:
            if priority in (PRIORITY_L1, PRIORITY_L2):
                assert key in processed_keys, "L1/L2 任务必须全部处理: %s" % key
    finally:
        queue.close()


# ---------------------------------------------------------------------------
# 配置接线（app/config.py）
# ---------------------------------------------------------------------------


def test_config_queue_defaults_disabled() -> None:
    """默认 grading.queue.enabled=false（保旧行为），size/workers/timeout 为合同默认值。"""
    cfg = config_mod.load_config(overrides={})
    queue = cfg.grading.queue
    assert queue.enabled is False
    assert queue.size == 256
    assert queue.workers == 2
    assert queue.backpressure_timeout_s == 5.0
    dumped = cfg.to_dict()["grading"]["queue"]
    assert dumped == {
        "enabled": False,
        "size": 256,
        "workers": 2,
        "backpressure_timeout_s": 5.0,
    }


def test_config_queue_overrides_and_scalar_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """queue 配置支持 dict/标量/环境变量；非法值回落默认，0 容量/0 worker 归一为 1。"""
    cfg = config_mod.load_config(
        overrides={
            "grading": {
                "queue": {
                    "enabled": True,
                    "size": 12,
                    "workers": 3,
                    "backpressure_timeout_s": 2.5,
                }
            }
        }
    )
    queue = cfg.grading.queue
    assert (queue.enabled, queue.size, queue.workers, queue.backpressure_timeout_s) == (
        True,
        12,
        3,
        2.5,
    )
    invalid = config_mod.load_config(
        overrides={
            "grading": {
                "queue": {
                    "enabled": "yes",
                    "size": 0,
                    "workers": 0,
                    "backpressure_timeout_s": -3,
                }
            }
        }
    ).grading.queue
    assert (invalid.enabled, invalid.size, invalid.workers, invalid.backpressure_timeout_s) == (
        True,
        256,
        2,
        5.0,
    )
    assert config_mod.load_config(overrides={"grading": {"queue": True}}).grading.queue.enabled is True
    assert config_mod.load_config(overrides={"grading": {"queue": "off"}}).grading.queue.enabled is False
    monkeypatch.setenv("WSCF_GRADING_QUEUE", "true")
    assert config_mod.load_config(overrides={}).grading.queue.enabled is True


def test_servicestate_builds_queue_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ServiceState 仅在 grading.queue.enabled=true 时建队列；关闭时 grading_queue=None。"""
    fake_pipeline = _FakePipeline()
    monkeypatch.setattr(main_mod, "get_pipeline", lambda cfg, db: fake_pipeline)
    monkeypatch.setattr(main_mod, "apply_service_clients", lambda pipeline: {})
    monkeypatch.setattr(main_mod, "service_mode", lambda: "legacy")
    base = {
        "db": {"path": str(tmp_path / "wscf.db"), "backend": "sqlite"},
        "media": {"root": str(tmp_path / "clips")},
        "push": {"enabled": False},
    }
    enabled_cfg = config_mod.load_config(
        overrides={
            **base,
            "grading": {
                "queue": {
                    "enabled": True,
                    "size": 4,
                    "workers": 1,
                    "backpressure_timeout_s": 0.2,
                }
            },
        }
    )
    enabled_cfg.ensure_dirs()
    state = main_mod.ServiceState(enabled_cfg)
    try:
        assert isinstance(state.grading_queue, GradingQueue)
        assert state.grading_queue.size == 4
        assert state.grading_queue.workers == 1
        assert state.grading_queue.backpressure_timeout_s == 0.2
    finally:
        state.grading_queue.close()
    disabled_cfg = config_mod.load_config(overrides=base)
    disabled_cfg.ensure_dirs()
    disabled_state = main_mod.ServiceState(disabled_cfg)
    assert disabled_state.grading_queue is None


def test_queue_priority_hard_aed_kws_normal() -> None:
    """优先级预判：硬信号->1，AED 强信号/KWS->2，普通文本->3。"""
    state = SimpleNamespace(config=config_mod.load_config(overrides={}))
    priority = main_mod._queue_priority
    assert priority(state, {"kws": [{"word": "救命", "conf": 0.9}]}, None) == PRIORITY_L1
    assert priority(state, {}, "救命") == PRIORITY_L1
    assert priority(state, {"aed": [{"event": "scream", "conf": 0.9}]}, None) == PRIORITY_L2
    assert priority(state, {"aed": [{"event": "scream", "conf": 0.1}]}, None) == PRIORITY_L3
    assert priority(state, {"kws": [{"word": "翻墙", "conf": 0.8}]}, None) == PRIORITY_L2
    assert priority(state, {"type": "text"}, "今天天气不错") == PRIORITY_L3
    assert main_mod.QUEUE_PRIORITY_HARD == 1
    assert main_mod.QUEUE_PRIORITY_SIGNAL == 2
    assert main_mod.QUEUE_PRIORITY_NORMAL == 3


# ---------------------------------------------------------------------------
# API 集成（TestClient，queue enabled/disabled）
# ---------------------------------------------------------------------------


def _ingest_payload(event_id: str = "E-IDEM-1", text: str = "他说他要逃跑") -> Dict[str, Any]:
    return {
        "type": "text",
        "text": text,
        "event_id": event_id,
        "ts_ms": 1_700_000_000_000,
        "source": {"node_id": "N01", "edge_id": "EDGE-01"},
    }


def test_ingest_queue_enabled_idempotent_contract(tmp_path: Path, make_client: Any) -> None:
    """queue enabled：/v1/ingest 响应契约不变；同 event_id 重复提交幂等且不重复判级。"""
    state, pipeline = _fake_state(tmp_path, queue_enabled=True, size=8, workers=2)
    client = make_client(state)
    try:
        payload = _ingest_payload()
        first = client.post("/v1/ingest", json=payload)
        second = client.post("/v1/ingest", json=payload)
        assert first.status_code == second.status_code == 201
        body1 = first.json()
        body2 = second.json()
        assert set(body1) == {"ok", "data", "error"}
        assert body1["ok"] is True and body1["error"] is None
        assert body1["data"]["accepted"] is True
        assert body1["data"]["is_conclusion"] is False
        assert body1["data"]["clue_id"] == body2["data"]["clue_id"] == "C-0001"
        assert len(pipeline.calls) == 1  # 重复提交不重复判级
        metrics = client.get("/v1/metrics").json()["data"]["grading_queue"]
        print("[ingest-queue-enabled] metrics=%s" % json.dumps(metrics, ensure_ascii=False, sort_keys=True))
        assert metrics["enabled"] is True
        assert metrics["processed"] == 1
        assert metrics["duplicate"] == 1
        assert metrics["queued"] == 0
        row = state.db._conn().execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_id=?", ("E-IDEM-1",)
        ).fetchone()
        assert int(row["n"]) == 1
    finally:
        state.grading_queue.close()


def test_audio_queue_enabled_contract(tmp_path: Path, make_client: Any) -> None:
    """queue enabled：/v1/audio 仍返回扁平 {ok, clue_id, level}，判级经队列完成。"""
    state, pipeline = _fake_state(tmp_path, queue_enabled=True, size=8, workers=2)
    client = make_client(state)
    try:
        response = client.post(
            "/v1/audio",
            json={
                "audio_b64": base64.b64encode(_silence_wav()).decode("ascii"),
                "sample_rate": 16000,
                "node_id": "N01",
                "ts_ms": 1_700_000_001_000,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"ok", "clue_id", "level"}
        assert body["ok"] is True
        assert body["clue_id"] == "C-0001"
        assert body["level"] == 2
        assert len(pipeline.calls) == 1
        metrics = client.get("/v1/metrics").json()["data"]["grading_queue"]
        assert metrics["processed"] == 1
        assert metrics["duplicate"] == 0
        assert list((tmp_path / "clips").rglob("*.wav")), "音频应落盘到 media.root"
    finally:
        state.grading_queue.close()


def test_ingest_queue_disabled_sync_contract(tmp_path: Path, make_client: Any) -> None:
    """默认关闭队列：/v1/ingest 走旧同步路径，响应契约不变，指标 enabled=false。"""
    state, pipeline = _fake_state(tmp_path, queue_enabled=False)
    client = make_client(state)
    response = client.post("/v1/ingest", json=_ingest_payload("E-SYNC-1"))
    assert response.status_code == 201
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["clue_id"] == "C-0001"
    assert len(pipeline.calls) == 1
    metrics = client.get("/v1/metrics").json()["data"]["grading_queue"]
    print("[queue-disabled] metrics=%s" % json.dumps(metrics, ensure_ascii=False, sort_keys=True))
    assert metrics["enabled"] is False
    assert metrics["processed"] == 0
    assert set(client.get("/v1/metrics").json()["data"]) == {"kws_only", "grading_queue"}


def test_ingest_backpressure_maps_503(tmp_path: Path, make_client: Any) -> None:
    """队列满且无 L3 可丢：/v1/ingest 返回 503 E_BACKPRESSURE（L1/L2 不被丢弃）。"""
    gate = threading.Event()

    def blocking_handler(payload: Any) -> Dict[str, Any]:
        gate.wait(5.0)
        return {"clue_id": "C-BP", "level": 2, "confidence": "medium", "risk_dir": "danger"}

    state, _pipeline = _fake_state(
        tmp_path,
        queue_enabled=True,
        size=1,
        workers=1,
        backpressure_timeout_s=0.1,
        handler=blocking_handler,
    )
    client = make_client(state)
    threads: List[threading.Thread] = []
    try:
        thread, _box = _spawn(state.grading_queue.submit, "hold", PRIORITY_L2, {"k": "hold"})
        threads.append(thread)
        assert _wait_until(lambda: state.grading_queue.metrics()["inflight"] == 1)
        thread, _box2 = _spawn(state.grading_queue.submit, "queued", PRIORITY_L1, {"k": "queued"})
        threads.append(thread)
        assert _wait_until(lambda: state.grading_queue.metrics()["queued"] == 1)
        response = client.post("/v1/ingest", json=_ingest_payload("E-BP-1", text="今天天气不错"))
        body = response.json()
        print("[ingest-503] status=%s body=%s" % (response.status_code, json.dumps(body, ensure_ascii=False)))
        assert response.status_code == 503
        assert body["ok"] is False
        assert body["data"] is None
        assert body["error"]["code"] == "E_BACKPRESSURE"
        metrics = state.grading_queue.metrics()
        assert metrics["backpressure"] >= 1
        assert metrics["dropped_l3"] == 0
        assert metrics["l1_l2_lost"] == 0
    finally:
        gate.set()
        _join(threads, 5.0)
        state.grading_queue.close()



def test_future_result_and_timeout_semantics() -> None:
    """GradingFuture：未完成时 result(timeout) 抛背压；完成后多线程可重复读结果。"""
    future = GradingFuture()
    assert future.wait(0.01) is False
    with pytest.raises(QueueBackpressure):
        future.result(timeout=0.01)
    future.set_result({"ok": 1})
    assert future.done() is True
    assert future.wait(0) is True
    assert future.result() == {"ok": 1}
    failed = GradingFuture()
    failed.set_error(ValueError("x"))
    assert isinstance(failed.exception(), ValueError)
    with pytest.raises(ValueError):
        failed.result()
