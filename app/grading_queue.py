"""判级并发队列（总计划 §1.4 / AI-3 任务书 C）：有界优先级 + 幂等 + 背压。

设计口径（合同冻结，2026-12-18）：
- 有界队列：默认 size=256，worker 数可配（默认 2），线程 daemon，可 close()；
- 优先级：L1/hard_signal(1) > L2/aed+kws(2) > L3/普通(3)，数值越小越优先；
- 队列满：先丢「队列中最旧的 L3」并计数 dropped_l3；队列里没有 L3 时**阻塞背压**
  （计数 backpressure），超时抛 QueueBackpressure（HTTP 层映射 503 E_BACKPRESSURE）；
- 绝不丢弃 L1/L2：l1_l2_lost 指标恒为 0（丢弃分支只允许命中 priority==3）；
- 幂等：submit 以 key（event_id，缺省 node_id+ts+text 的 sha1）去重；重复提交返回
  已缓存结果（或共享同一个在途 future），并计数 duplicate/duplicate_clue，不重复处理；
- 指标：queued/inflight/processed/failed/dropped_l3/duplicate/backpressure/latency_ms
  （p50/p95，最近 LATENCY_WINDOW 次成功任务）+ size/workers/l1_l2_lost/closed。

本模块只做「排队 + 等待」，不感知判级业务；handler(payload) 由 app/main.py 注入。
"""
from __future__ import annotations

import hashlib
import heapq
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: 优先级常量：数值越小越优先（1=L1/硬信号，2=L2/AED/KWS，3=L3/普通）。
PRIORITY_L1 = 1
PRIORITY_L2 = 2
PRIORITY_L3 = 3
PRIORITIES: Tuple[int, ...] = (PRIORITY_L1, PRIORITY_L2, PRIORITY_L3)

#: 队列默认容量（总计划 §1.4：grading.queue_size 默认 256）。
DEFAULT_SIZE = 256
#: 默认 worker 数（与中心 GPU 服务并发口径一致：2 路足够，可配）。
DEFAULT_WORKERS = 2
#: 默认背压等待超时（秒）：队列满且无 L3 可丢时最多阻塞这么久。
DEFAULT_BACKPRESSURE_TIMEOUT_S = 5.0
#: 延迟采样窗口（最近 N 次成功任务的毫秒耗时，用于 p50/p95）。
LATENCY_WINDOW = 1024


class QueueBackpressure(RuntimeError):
    """队列背压：队列满且无 L3 可丢 / 等待结果超时（HTTP 层映射 503）。

    reason 取值：``queue_full``（队列满且无 L3）、``dropped_l3``（本任务作为最旧 L3
    被丢弃）、``timeout``（等待结果超过 timeout_s）。
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "queue_full",
        timeout_s: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.timeout_s = timeout_s


class QueueClosed(RuntimeError):
    """队列已 close()，不再接收新任务；在途/排队任务按 close 语义处理。"""


class GradingFuture:
    """一次队列任务的等待句柄（线程安全，可被多个重复提交共享）。"""

    __slots__ = ("_event", "_value", "_error", "_created_at")

    def __init__(self) -> None:
        self._event = threading.Event()
        self._value: Any = None
        self._error: Optional[BaseException] = None
        self._created_at = time.monotonic()

    def set_result(self, value: Any) -> None:
        self._value = value
        self._event.set()

    def set_error(self, error: BaseException) -> None:
        self._error = error
        self._event.set()

    def done(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """等待完成；返回是否在 timeout 内完成（None=无限等待）。"""
        if timeout is None:
            return self._event.wait()
        return self._event.wait(max(0.0, float(timeout)))

    def exception(self) -> Optional[BaseException]:
        if not self._event.is_set():
            raise RuntimeError("GradingFuture 尚未完成")
        return self._error

    def result(self, timeout: Optional[float] = None) -> Any:
        """等待并返回 handler 结果；超时抛 QueueBackpressure(reason=timeout)。"""
        if not self.wait(timeout):
            raise QueueBackpressure("等待判级结果超时", reason="timeout", timeout_s=timeout)
        if self._error is not None:
            raise self._error
        return self._value


_Entry = Tuple[int, int, str, Any, float, GradingFuture]


def _percentile(sorted_values: List[float], pct: float) -> float:
    """最近秩百分位（nearest-rank）：n=3 时 p50=中间值，p95=最大值。"""
    if not sorted_values:
        return 0.0
    rank = int(math.ceil(max(0.0, min(100.0, float(pct))) / 100.0 * len(sorted_values)))
    rank = max(1, min(len(sorted_values), rank))
    return float(sorted_values[rank - 1])


def empty_metrics(size: int = 0, workers: int = 0) -> Dict[str, Any]:
    """队列未启用（或指标为零）时的稳定 JSON 形态（字段与 metrics() 对齐）。"""
    return {
        "enabled": False,
        "size": int(size),
        "workers": int(workers),
        "queued": 0,
        "inflight": 0,
        "processed": 0,
        "failed": 0,
        "dropped_l3": 0,
        "duplicate": 0,
        "duplicate_clue": 0,
        "backpressure": 0,
        "l1_l2_lost": 0,
        "latency_ms": {"p50": 0.0, "p95": 0.0, "samples": 0},
        "queued_by_priority": {"1": 0, "2": 0, "3": 0},
        "closed": False,
    }


def make_idempotency_key(event: Any, transcript: Optional[str] = None) -> str:
    """幂等键：优先 event_id；缺省用 node_id+ts+text 的 sha1（总计划 §1.4）。

    text 取转写文本；没有转写时退化为事件 trigger，保证同一事件重复提交得到同一键。
    """
    item = event if isinstance(event, dict) else {}
    event_id = str(item.get("event_id") or "").strip()
    if event_id:
        return event_id
    node = str(item.get("node_id") or "").strip()
    ts = str(item.get("ts") or "").strip()
    text = ""
    if isinstance(transcript, str) and transcript.strip():
        text = transcript.strip()
    else:
        text = str(item.get("trigger") or "").strip()
    raw = "%s\x1f%s\x1f%s" % (node, ts, text)
    return "sha1:%s" % hashlib.sha1(raw.encode("utf-8")).hexdigest()


class GradingQueue:
    """有界优先级判级队列：submit 入队并等待结果，worker 线程执行 handler。

    用法::

        queue = GradingQueue(size=256, workers=2, handler=fn)
        try:
            clue = queue.submit(event_id, priority=1, payload=payload)
        except QueueBackpressure:
            ...  # HTTP 层映射 503
        finally:
            queue.close()
    """

    def __init__(
        self,
        size: int = DEFAULT_SIZE,
        workers: int = DEFAULT_WORKERS,
        handler: Optional[Callable[[Any], Any]] = None,
        backpressure_timeout_s: float = DEFAULT_BACKPRESSURE_TIMEOUT_S,
        *,
        name: str = "grading-queue",
        max_results: Optional[int] = None,
    ) -> None:
        if handler is None or not callable(handler):
            raise ValueError("GradingQueue 需要可调用的 handler")
        self.size = max(1, int(size))
        self.workers = max(1, int(workers))
        self.handler = handler
        self.backpressure_timeout_s = max(0.0, float(backpressure_timeout_s))
        self._cond = threading.Condition(threading.Lock())
        self._heap: List[_Entry] = []
        self._pending: Dict[str, GradingFuture] = {}
        self._cache: "OrderedDict[str, Any]" = OrderedDict()
        self._cache_limit = max(64, int(max_results or max(1024, self.size * 8)))
        self._seq = 0
        self._closed = False
        self._inflight = 0
        self._stats: Dict[str, int] = {
            "processed": 0,
            "failed": 0,
            "dropped_l3": 0,
            "duplicate": 0,
            "backpressure": 0,
        }
        self._latencies: Deque[float] = deque(maxlen=LATENCY_WINDOW)
        self._threads: List[threading.Thread] = [
            threading.Thread(
                target=self._worker_loop,
                name="%s-%d" % (name, index),
                daemon=True,
            )
            for index in range(self.workers)
        ]
        for thread in self._threads:
            thread.start()
        logger.info(
            "判级队列启动 size=%s workers=%s backpressure_timeout_s=%s",
            self.size,
            self.workers,
            self.backpressure_timeout_s,
        )

    # ---------- 对外接口 ----------

    def submit(
        self,
        key: str,
        priority: int,
        payload: Any,
        timeout_s: Optional[float] = None,
    ) -> Any:
        """提交一个判级任务并等待结果（阻塞当前线程）。

        - key：幂等键（同键重复提交只处理一次，返回缓存/同一 future 的结果）；
        - priority：1/2/3（非法值回落 L3）；
        - timeout_s：等待结果的总超时（None=一直等到结果；队列满背压另有
          backpressure_timeout_s 限制）；
        - 队列满：先丢最旧 L3；没有 L3 则阻塞等待（背压），超时抛 QueueBackpressure；
        - handler 抛出的异常原样抛给 submit 方（不缓存，重试会重新处理）。
        """
        key = str(key or "").strip()
        if not key:
            raise ValueError("判级队列 key 不能为空")
        priority = self._normalize_priority(priority)
        deadline: Optional[float] = None
        if timeout_s is not None:
            deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            if self._closed:
                raise QueueClosed("判级队列已关闭")
            if key in self._cache:
                self._stats["duplicate"] += 1
                return self._cache[key]
            existing = self._pending.get(key)
            if existing is not None:
                # 同键在途：共享同一 future，不重复处理（总计划 §1.4 幂等）。
                self._stats["duplicate"] += 1
                future = existing
            else:
                self._ensure_space_locked(deadline)
                future = GradingFuture()
                self._seq += 1
                heapq.heappush(
                    self._heap,
                    (priority, self._seq, key, payload, time.monotonic(), future),
                )
                self._pending[key] = future
                self._cond.notify_all()
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        return future.result(timeout=remaining)

    def metrics(self) -> Dict[str, Any]:
        """返回当前队列指标（JSON 可序列化；main 的 /v1/metrics 直接暴露）。"""
        with self._cond:
            latencies = sorted(self._latencies)
            heap = self._heap
            queued_by_priority = {"1": 0, "2": 0, "3": 0}
            for entry in heap:
                key = str(entry[0])
                if key in queued_by_priority:
                    queued_by_priority[key] += 1
            stats = dict(self._stats)
            data: Dict[str, Any] = {
                "enabled": True,
                "size": self.size,
                "workers": self.workers,
                "queued": len(heap),
                "inflight": self._inflight,
                "processed": stats["processed"],
                "failed": stats["failed"],
                "dropped_l3": stats["dropped_l3"],
                "duplicate": stats["duplicate"],
                # 任务书口径字段名 duplicate_clue 与 duplicate 同值（兼容两种读法）
                "duplicate_clue": stats["duplicate"],
                "backpressure": stats["backpressure"],
                # 绝不丢 L1/L2：丢弃分支只允许命中 priority==3，故恒为 0
                "l1_l2_lost": 0,
                "latency_ms": {
                    "p50": round(_percentile(latencies, 50), 2),
                    "p95": round(_percentile(latencies, 95), 2),
                    "samples": len(latencies),
                },
                "queued_by_priority": queued_by_priority,
                "closed": self._closed,
            }
        return data

    def close(self, timeout_s: float = 5.0) -> None:
        """关闭队列：停止接收新任务；worker 先排空队列再退出（daemon 线程兜底）。

    超时仍未排空的任务 future 置 QueueClosed，保证阻塞中的 submit 方不被挂死。
    可重复调用（幂等）。
        """
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        deadline = time.monotonic() + max(0.0, float(timeout_s or 0.0))
        for thread in self._threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(remaining)
        alive = [thread for thread in self._threads if thread.is_alive()]
        if alive:
            with self._cond:
                pending = [entry for entry in self._heap]
                self._heap.clear()
                for entry in pending:
                    self._pending.pop(entry[2], None)
                    entry[5].set_error(QueueClosed("判级队列已关闭，任务未执行"))
                self._cond.notify_all()
            logger.warning(
                "判级队列关闭超时，仍有 worker 未退出；未执行任务 %d 个", len(pending)
            )

    def __enter__(self) -> "GradingQueue":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ---------- 内部实现 ----------

    @staticmethod
    def _normalize_priority(priority: Any) -> int:
        try:
            value = int(priority)
        except (TypeError, ValueError):
            return PRIORITY_L3
        return value if value in PRIORITIES else PRIORITY_L3

    def _ensure_space_locked(self, deadline: Optional[float]) -> None:
        """保证队列入队前有空位：优先丢最旧 L3，否则背压等待（不丢 L1/L2）。"""
        limit = time.monotonic() + self.backpressure_timeout_s
        if deadline is not None:
            limit = min(limit, deadline)
        counted = False
        while len(self._heap) >= self.size:
            if self._closed:
                raise QueueClosed("判级队列已关闭")
            if self._drop_oldest_l3_locked():
                return
            if not counted:
                self._stats["backpressure"] += 1
                counted = True
            remaining = limit - time.monotonic()
            if remaining <= 0:
                raise QueueBackpressure(
                    "判级队列已满且无可丢弃的 L3（背压超时）",
                    reason="queue_full",
                    timeout_s=self.backpressure_timeout_s,
                )
            self._cond.wait(remaining)

    def _drop_oldest_l3_locked(self) -> bool:
        """从等待队列中丢弃「最旧的 L3」；没有 L3 返回 False（绝不丢 L1/L2）。"""
        oldest_index: Optional[int] = None
        oldest_seq = 0
        for index, entry in enumerate(self._heap):
            if entry[0] != PRIORITY_L3:
                continue
            if oldest_index is None or entry[1] < oldest_seq:
                oldest_index = index
                oldest_seq = entry[1]
        if oldest_index is None:
            return False
        entry = self._heap.pop(oldest_index)
        heapq.heapify(self._heap)
        self._stats["dropped_l3"] += 1
        key = entry[2]
        self._pending.pop(key, None)
        entry[5].set_error(
            QueueBackpressure("队列已满，本任务作为最旧 L3 被丢弃", reason="dropped_l3")
        )
        logger.warning("判级队列满：丢弃最旧 L3 key=%s（dropped_l3=%d）", key, self._stats["dropped_l3"])
        self._cond.notify_all()
        return True

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._heap and not self._closed:
                    self._cond.wait()
                if not self._heap:
                    return
                _priority, _seq, key, payload, _enqueued, future = heapq.heappop(self._heap)
                self._inflight += 1
                self._cond.notify_all()  # 空位让给背压等待的提交方
            started = time.monotonic()
            value: Any = None
            error: Optional[BaseException] = None
            try:
                value = self.handler(payload)
            except BaseException as exc:  # handler 的业务异常原样回传给 submit 方
                error = exc
            latency_ms = (time.monotonic() - started) * 1000.0
            with self._cond:
                self._inflight = max(0, self._inflight - 1)
                self._pending.pop(key, None)
                if error is None:
                    self._cache[key] = value
                    while len(self._cache) > self._cache_limit:
                        self._cache.popitem(last=False)
                    self._stats["processed"] += 1
                    self._latencies.append(latency_ms)
                    future.set_result(value)
                else:
                    self._stats["failed"] += 1
                    future.set_error(error)
                self._cond.notify_all()
