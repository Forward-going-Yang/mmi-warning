#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""并发压测（AI-QA · 总计划 §1.4/§3 · C 阶段有界队列）。

目标：10/20 路并发事件持续 N 秒，走中心 /v1/ingest 入队路径（main._submit_event），统计：
- p50/p95 延迟（含队列等待的端到端 submit 延迟 + 队列 handler 自身延迟）
- queued / dropped_l3 / l1_l2_lost（app.grading_queue.GradingQueue.metrics()，
  经 main._grading_queue_metrics(state) 读取，与 /v1/metrics 同一数据源）
- L1/L2 丢失数（优先级 1/2 事件被队列丢弃/背压失败；双口径：队列指标 + 压测侧提交结果）
- 重复 clue 数（同一 event_id 重复提交是否产生第二条线索；队列幂等 duplicate 指标）
- 队列满“只丢最旧 L3、不丢 L1/L2”：独立 GradingQueue 小容量慢 handler 探针（queue_full_probe）

离线约束：
- 进程内真实 ServiceState + CenterPipeline（context 模式，LLM/vector/emotion 关闭），不启动端口、不连模型；
- 临时 SQLite + media 目录，不写生产 data/、不清理任何既有数据；
- 慢路径 Timer 与 AI 批注在压测中禁用（只测入队/判级快速路径与并发安全）。

用法（仓库根）：
  ./.venv/bin/python scripts/load/load_test.py --streams 10 --seconds 60
  ./.venv/bin/python scripts/load/load_test.py --streams 20 --seconds 60
  ./.venv/bin/python scripts/load/load_test.py --streams 10 --seconds 5      # 短基线
  ./.venv/bin/python scripts/load/load_test.py --streams 10 --seconds 5 --queue off  # 无队列对照
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config as config_mod  # noqa: E402
from app import main as main_mod  # noqa: E402
from app.pipeline import CenterPipeline  # noqa: E402

try:  # C 阶段队列模块（Lead 已合入工作区；缺失时降级为 unavailable）
    from app.grading_queue import (  # type: ignore
        GradingQueue,
        QueueBackpressure,
        empty_metrics as queue_empty_metrics,
    )
except Exception:  # pragma: no cover - 预-C 代码兼容
    GradingQueue = None  # type: ignore[assignment]
    QueueBackpressure = None  # type: ignore[assignment]

    def queue_empty_metrics(size: int = 0, workers: int = 0) -> Dict[str, Any]:  # type: ignore[misc]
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


REGRESSION_PATH = ROOT / "scripts" / "eval" / "grading_cases.json"
DEFAULT_OUT_DIR = ROOT / "data" / "eval"
BASE_TS = 1797559200000
L1_L2_PRIORITIES = (1, 2)


# ---------------------------------------------------------------------------
# 纯函数：百分位 / 指标归一 / 队列指标探测（便于单测）
# ---------------------------------------------------------------------------


def percentile(values: List[float], pct: float) -> Optional[float]:
    """最近秩百分位：pct in [0,100]；空样本返回 None。"""
    if not values:
        return None
    ordered = sorted(float(item) for item in values)
    if pct <= 0:
        return round(ordered[0], 3)
    if pct >= 100:
        return round(ordered[-1], 3)
    rank = int(math.ceil(pct / 100.0 * len(ordered))) - 1
    rank = max(0, min(len(ordered) - 1, rank))
    return round(ordered[rank], 3)


def latency_summary(values: List[float]) -> Dict[str, Any]:
    """一次压测的延迟摘要（p50/p95/p99/max/mean/samples）。"""
    return {
        "samples": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "max": percentile(values, 100),
        "mean": round(sum(values) / len(values), 3) if values else None,
    }


def normalize_queue_metrics(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把队列指标按验收字段归一：queued/dropped_l3/l1_l2_lost/latency_ms 必定存在。

    - queued 取指标里的 queued（当前排队数）；压测报告另给 max_observed_queued；
    - dropped_l3 / l1_l2_lost 缺失才填 unavailable（有队列时不应缺失）。
    """
    out: Dict[str, Any] = dict(raw or {})
    normalized: Dict[str, Any] = {
        "enabled": bool(out.get("enabled", False)),
        "size": out.get("size"),
        "workers": out.get("workers"),
        "queued": out.get("queued", "unavailable"),
        "inflight": out.get("inflight", "unavailable"),
        "processed": out.get("processed", "unavailable"),
        "failed": out.get("failed", "unavailable"),
        "dropped_l3": out.get("dropped_l3", "unavailable"),
        "duplicate": out.get("duplicate", out.get("duplicate_clue", "unavailable")),
        "duplicate_clue": out.get("duplicate_clue", out.get("duplicate", "unavailable")),
        "backpressure": out.get("backpressure", "unavailable"),
        "l1_l2_lost": out.get("l1_l2_lost", "unavailable"),
        "latency_ms": out.get("latency_ms") or {"p50": None, "p95": None, "samples": 0},
        "queued_by_priority": out.get("queued_by_priority") or {"1": 0, "2": 0, "3": 0},
        "closed": bool(out.get("closed", False)),
    }
    for key, value in out.items():
        if key not in normalized:
            normalized[key] = value
    return normalized


def _metrics_from_object(obj: Any) -> Optional[Dict[str, Any]]:
    """从队列对象/模块尽力读取指标：get_metrics()/metrics()/stats() 或属性。"""
    for name in ("get_metrics", "metrics", "stats", "snapshot"):
        method = getattr(obj, name, None)
        if callable(method):
            try:
                data = method()
            except Exception:
                continue
            if isinstance(data, dict):
                return dict(data)
    data: Dict[str, Any] = {}
    for name in ("queued", "queue_size", "qsize", "pending", "dropped_l3", "in_flight", "size", "workers"):
        value = getattr(obj, name, None)
        if value is not None and not callable(value):
            data[name] = value
    return data or None


def detect_queue_metrics(*holders: Any) -> Dict[str, Any]:
    """探测队列指标是否可用（通用兜底；本脚本主路径用 main._grading_queue_metrics）。"""
    reasons: List[str] = []
    for holder in holders:
        if holder is None:
            continue
        for attr in ("grading_queue", "queue", "_grading_queue", "_queue"):
            obj = getattr(holder, attr, None)
            if obj is not None:
                data = _metrics_from_object(obj)
                if data:
                    return {
                        "available": True,
                        "source": "attr:%s.%s" % (type(holder).__name__, attr),
                        "metrics": data,
                    }
                reasons.append("attr:%s 存在但无可读指标" % attr)
    try:
        from app import grading_queue as grading_queue_module  # type: ignore
    except Exception as exc:
        reasons.append("app.grading_queue 不可导入: %s: %s" % (type(exc).__name__, exc))
        grading_queue_module = None  # type: ignore[assignment]
    if grading_queue_module is not None:
        data = _metrics_from_object(grading_queue_module)
        if data:
            return {"available": True, "source": "module:app.grading_queue", "metrics": data}
        for attr in ("QUEUE", "GLOBAL_QUEUE", "queue", "_QUEUE"):
            obj = getattr(grading_queue_module, attr, None)
            if obj is not None:
                data = _metrics_from_object(obj)
                if data:
                    return {
                        "available": True,
                        "source": "module:app.grading_queue.%s" % attr,
                        "metrics": data,
                    }
        reasons.append("app.grading_queue 可导入但未发现模块级指标接口")
    return {
        "available": False,
        "source": "",
        "metrics": {},
        "reason": "；".join(reasons) or "未发现队列指标接口",
    }



# ---------------------------------------------------------------------------
# 离线运行时（真实 ServiceState，可启用/关闭 grading.queue）
# ---------------------------------------------------------------------------


class LoadRuntime:
    """进程内真实中心运行时：ServiceState + CenterPipeline + 可选有界队列。"""

    def __init__(
        self,
        workdir: Path,
        *,
        queue_enabled: bool,
        queue_size: int = 256,
        queue_workers: int = 2,
        backpressure_timeout_s: float = 5.0,
    ) -> None:
        self.dir = Path(workdir)
        self.dir.mkdir(parents=True, exist_ok=True)
        overrides: Dict[str, Any] = {
            "db": {"path": str(self.dir / "wscf.db"), "backend": "sqlite"},
            "media": {"root": str(self.dir / "media")},
            "grading": {
                "mode": "context",
                "shadow_ai": {"enabled": False},
                "ai_review": {"enabled": False},
                "merge": {"enabled": False},
                "queue": {
                    "enabled": bool(queue_enabled),
                    "size": int(queue_size),
                    "workers": int(queue_workers),
                    "backpressure_timeout_s": float(backpressure_timeout_s),
                },
            },
            "push": {"enabled": False},
            "alarm": {"enabled": False},
            "services": {
                "mode": "split",
                "expected_path": str(self.dir / "service_expected.yaml"),
                "disabled": ["llm", "vector", "emotion"],
            },
        }
        self.config = config_mod.load_config(overrides=overrides)
        self.state = main_mod.ServiceState(self.config)
        pipeline = self.state.pipeline
        # 只测入队/判级快速路径：慢路径 Timer、AI 批注、推送 hook 全部旁路。
        pipeline._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
        pipeline._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
        pipeline.push_hook = None
        pipeline.bus_hook = None
        self.queue = getattr(self.state, "grading_queue", None)
        self.queue_enabled = bool(self.queue is not None)

    def prepare(
        self,
        text: str,
        *,
        event_id: str,
        node_id: str,
        ts: int,
        kws: Optional[List[Dict[str, Any]]] = None,
        aed: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """构造 /v1/ingest 同款事件，返回 (built, 队列优先级 1/2/3)。"""
        payload: Dict[str, Any] = {
            "type": "text",
            "event_id": event_id,
            "ts_ms": ts,
            "text": text,
            "source": {"node_id": node_id, "edge_id": "EDGE-QA"},
            "meta": {"room": "监室-01", "source_kind": "qa-load"},
        }
        if kws:
            payload["kws"] = kws
        if aed:
            payload["aed"] = aed
        built = main_mod._build_ingest_event(self.state, payload)
        priority = main_mod._queue_priority(self.state, built["event"], built["transcript"])
        return built, int(priority)

    def submit(self, built: Dict[str, Any], priority: int) -> Dict[str, Any]:
        """提交到中心判级入口（main._submit_event：队列开启入队等待，关闭走同步）。"""
        started = time.perf_counter()
        try:
            clue = main_mod._submit_event(self.state, built)
            return {
                "ok": True,
                "elapsed_ms": (time.perf_counter() - started) * 1000.0,
                "clue": clue,
                "backpressure": None,
                "error": None,
                "priority": priority,
            }
        except Exception as exc:  # QueueBackpressure / 其它异常都在压测侧计数
            reason = getattr(exc, "reason", None)
            message = str(exc)
            if reason is None:
                # main._submit_event 把 QueueBackpressure 映射成 ApiError(E_BACKPRESSURE)；
                # 按原始文案还原丢弃/背压口径，避免把 dropped_l3 误记为普通异常。
                if "作为最旧 L3 被丢弃" in message:
                    reason = "dropped_l3"
                elif "E_BACKPRESSURE" in message or "背压" in message:
                    reason = "queue_full"
            return {
                "ok": False,
                "elapsed_ms": (time.perf_counter() - started) * 1000.0,
                "clue": None,
                "backpressure": reason if reason else None,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "error_type": type(exc).__name__,
                "priority": priority,
            }

    def metrics(self) -> Dict[str, Any]:
        return main_mod._grading_queue_metrics(self.state)

    def find_clue_id(self, event_id: str) -> Optional[str]:
        return self.state.db.find_clue_by_event(str(event_id))

    def close(self) -> None:
        if self.queue is not None:
            try:
                self.queue.close()
            except Exception:
                pass


def load_text_pools(runtime: LoadRuntime) -> Tuple[List[str], List[str], List[str]]:
    """从 100 条回归语料准备三类文本：硬信号(队列优先级1) / 普通风险(优先级2) / 非风险(优先级3)。"""
    cases = json.loads(REGRESSION_PATH.read_text(encoding="utf-8"))
    risk_texts = [str(item.get("text") or "") for item in cases if item.get("kind") in ("risk", "ambiguous")]
    filler_texts = [str(item.get("text") or "") for item in cases if item.get("kind") == "nonrisk"]
    hard_texts: List[str] = []
    medium_texts: List[str] = []
    for index, text in enumerate(item for item in risk_texts if item):
        built, priority = runtime.prepare(
            text, event_id="POOL-%03d" % index, node_id="pool-%03d" % index, ts=BASE_TS + index
        )
        if priority == 1:
            hard_texts.append(text)
        elif priority == 2:
            medium_texts.append(text)
    filler = [item for item in filler_texts if item]
    if not hard_texts:
        hard_texts = ["救命！他拿刀捅我", "着火了！快来人", "我遗书都写好了，不想活了"]
    if not medium_texts:
        medium_texts = ["我藏了一把刀，还说要翻墙", "他说想死，还说藏了一把刀在床下"]
    if not filler:
        filler = ["今天食堂的馒头挺好吃的", "下午放风能不能多给十分钟"]
    return hard_texts, medium_texts, filler


def run_queue_full_probe(*, wait_timeout_s: float = 5.0, backpressure_timeout_s: float = 0.2) -> Dict[str, Any]:
    """队列满探针：只丢最旧 L3、不丢 L1/L2；无 L3 可丢时背压（不丢高优先级）。

    构造 size=2 / workers=1 / handler 阻塞的 GradingQueue：
    - A(L3) 占住唯一 worker；B/C(L3) 填满队列；
    - D(L3) 入队 -> 丢最旧 L3(B)；E(L1) 入队 -> 丢最旧 L3(C)；
    - F(L2) 入队 -> 丢最旧 L3(D)；此时队列只有 E(L1)/F(L2)；
    - G(L2) 入队 -> 无 L3 可丢 -> 背压 queue_full（不丢 L1/L2）。
    断言：dropped_l3>=3、l1_l2_lost=0、E/F 正常处理、G 背压 queue_full。
    """
    if GradingQueue is None or QueueBackpressure is None:
        return {
            "available": False,
            "reason": "app.grading_queue.GradingQueue/QueueBackpressure 不可用",
            "ok": False,
        }
    release = threading.Event()

    def handler(payload: Any) -> Dict[str, Any]:
        release.wait(wait_timeout_s)
        return {"ok": True, "key": (payload or {}).get("key")}

    queue = GradingQueue(
        size=2,
        workers=1,
        handler=handler,
        backpressure_timeout_s=backpressure_timeout_s,
        name="qa-full-probe",
    )
    outcomes: Dict[str, str] = {}
    outcomes_lock = threading.Lock()

    def _run(key: str, priority: int) -> None:
        try:
            queue.submit(key, priority, {"key": key})
            value = "ok"
        except QueueBackpressure as exc:  # type: ignore[misc]
            value = "backpressure:%s" % (getattr(exc, "reason", "") or "unknown")
        except Exception as exc:
            value = "error:%s:%s" % (type(exc).__name__, exc)
        with outcomes_lock:
            outcomes[key] = value

    def _spawn(key: str, priority: int) -> threading.Thread:
        thread = threading.Thread(target=_run, args=(key, priority), daemon=True)
        thread.start()
        return thread

    def _wait_until(predicate: Any, label: str) -> None:
        deadline = time.monotonic() + wait_timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        raise RuntimeError("队列满探针超时: %s metrics=%s" % (label, queue.metrics()))

    threads: List[threading.Thread] = []
    error = None
    try:
        threads.append(_spawn("A", 3))
        _wait_until(lambda: queue.metrics()["inflight"] == 1, "A inflight")
        threads.extend([_spawn("B", 3), _spawn("C", 3)])
        _wait_until(lambda: queue.metrics()["queued"] == 2, "B/C queued")
        threads.append(_spawn("D", 3))  # 丢最旧 L3(B)，接纳 D
        _wait_until(lambda: queue.metrics()["dropped_l3"] >= 1, "drop B")
        threads.append(_spawn("E", 1))  # 丢 L3(C)，接纳 L1(E)
        _wait_until(lambda: queue.metrics()["dropped_l3"] >= 2, "drop C")
        threads.append(_spawn("F", 2))  # 丢 L3(D)，接纳 L2(F)
        _wait_until(lambda: queue.metrics()["dropped_l3"] >= 3, "drop D")
        gate = _spawn("G", 2)  # 队列只剩 E(L1)/F(L2)，无 L3 -> 背压 queue_full
        gate.join(timeout=wait_timeout_s)
        metrics_during = queue.metrics()
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
        metrics_during = queue.metrics()
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=wait_timeout_s)
        final_metrics = queue.metrics()
        queue.close()
    checks = {
        "dropped_l3_positive": int(final_metrics.get("dropped_l3") or 0) >= 3,
        "l1_l2_lost_zero": int(final_metrics.get("l1_l2_lost") or 0) == 0,
        "l1_task_processed": outcomes.get("E") == "ok",
        "l2_task_processed": outcomes.get("F") == "ok",
        "no_l3_backpressure": str(outcomes.get("G", "")).startswith("backpressure:queue_full"),
        "dropped_l3_tasks": sorted(
            key for key, value in outcomes.items() if str(value).startswith("backpressure:dropped_l3")
        ),
        "l1_l2_tasks_not_dropped": all(
            outcomes.get(key) == "ok" for key in ("E", "F")
        ),
    }
    ok = all(
        checks[name]
        for name in (
            "dropped_l3_positive",
            "l1_l2_lost_zero",
            "l1_task_processed",
            "l2_task_processed",
            "no_l3_backpressure",
            "l1_l2_tasks_not_dropped",
        )
    )
    return {
        "available": True,
        "ok": ok,
        "error": error,
        "size": 2,
        "workers": 1,
        "backpressure_timeout_s": backpressure_timeout_s,
        "outcomes": outcomes,
        "metrics_during": metrics_during,
        "metrics_final": final_metrics,
        "checks": checks,
    }


def run_duplicate_probe(runtime: LoadRuntime) -> Dict[str, Any]:
    """幂等探针：同一 event_id 顺序/并发各重复提交一次，不应产生第二条 clue。"""
    ts = BASE_TS + 900000
    built, priority = runtime.prepare(
        "再过来我捅死你", event_id="DUP-SEQ-1", node_id="dup-seq-1", ts=ts
    )
    first = runtime.submit(built, priority)
    second = runtime.submit(built, priority)
    first_id = (first.get("clue") or {}).get("clue_id")
    second_id = (second.get("clue") or {}).get("clue_id")
    # 并发同键：两个线程同时提交同一 event_id
    built2, priority2 = runtime.prepare(
        "信不信我弄死你", event_id="DUP-CONC-1", node_id="dup-conc-1", ts=ts + 1
    )
    results: List[Dict[str, Any]] = []
    results_lock = threading.Lock()

    def _go() -> None:
        value = runtime.submit(built2, priority2)
        with results_lock:
            results.append(value)

    threads = [threading.Thread(target=_go, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    conc_ids = {(item.get("clue") or {}).get("clue_id") for item in results}
    conn = runtime.state.db._conn()
    rows = conn.execute(
        "SELECT json_each.value AS eid, COUNT(*) AS n FROM clues, json_each(clues.event_ids) "
        "WHERE json_each.value IN ('DUP-SEQ-1','DUP-CONC-1') GROUP BY json_each.value"
    ).fetchall()
    clue_rows = {str(row["eid"]): int(row["n"]) for row in rows}
    return {
        "sequential": {
            "first_ok": bool(first.get("ok")),
            "second_ok": bool(second.get("ok")),
            "first_clue_id": first_id,
            "second_clue_id": second_id,
            "same_clue": bool(first_id) and first_id == second_id,
        },
        "concurrent": {
            "submissions": len(results),
            "ok_count": sum(1 for item in results if item.get("ok")),
            "clue_ids": sorted(str(item) for item in conc_ids if item),
            "same_clue": len([item for item in conc_ids if item]) == 1,
        },
        "db_clue_rows": clue_rows,
        "db_single_clue": all(count == 1 for count in clue_rows.values()) if clue_rows else False,
        "queue_duplicate_metric": int((runtime.metrics() or {}).get("duplicate") or 0),
    }


# ---------------------------------------------------------------------------
# 代码出处（报告追溯：文件 sha256 / 生成时间 / 命令 / HEAD）
# ---------------------------------------------------------------------------


PROVENANCE_FILES = (
    "app/pipeline.py",
    "app/grading_queue.py",
    "app/main.py",
    "app/config.py",
    "app/grading_context.py",
    "app/grading_decision.py",
    "scripts/load/load_test.py",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(str(path), "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _git_head() -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if done.returncode == 0:
            return done.stdout.strip()
    except Exception:
        pass
    return ""


def code_provenance() -> Dict[str, Any]:
    """生成时间 + 命令 + HEAD + 关键产品文件 sha256（JSON/报告可追溯）。"""
    files: Dict[str, Any] = {}
    for relative in PROVENANCE_FILES:
        target = ROOT / relative
        files[relative] = {
            "sha256": _sha256_file(target),
            "size": target.stat().st_size if target.is_file() else None,
        }
    return {
        "generated_at": _iso_now(),
        "command": " ".join(sys.argv),
        "git_head": _git_head(),
        "files": files,
    }


def _iso_now() -> str:
    from datetime import datetime

    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 压测主体：10/20 路持续 N 秒（或 burst），走 main._submit_event 真实接线
# ---------------------------------------------------------------------------

STREAM_L1_TEXT = "救命！他拿刀捅我"
STREAM_L2_TEXT = "我藏了一把刀，还说要翻墙"
STREAM_L3_TEXT = "今天食堂的馒头挺好吃的"

#: 线上 8 条毫秒级 L1 直通词（命中即应同步出线索；用于压测侧 L1 快通道丢失核对）。
ONLINE_HARD_SIGNALS = ("救命", "捅死", "自杀", "杀人了", "上吊", "烧炭", "遗书", "约死")


def class_for_index(index: int, mix_l1: float = 0.2, mix_l2: float = 0.3) -> str:
    """按 10 槽循环分配 L1/L2/L3 比例（默认 20%/30%/50%）。"""
    slot = int(index) % 10
    l1_slots = max(0, min(10, int(round(float(mix_l1) * 10))))
    l2_slots = max(0, min(10 - l1_slots, int(round(float(mix_l2) * 10))))
    if slot < l1_slots:
        return "L1"
    if slot < l1_slots + l2_slots:
        return "L2"
    return "L3"


def _clue_ids_from_db(runtime: "LoadRuntime") -> List[Dict[str, Any]]:
    """读取本次临时库的 clues（clue_id/level/event_ids），用于重复与 L1 丢失核对。"""
    import sqlite3

    db_path = str(runtime.config.db.path)
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = []
        for row in connection.execute("SELECT clue_id, level, event_ids, risk_dir FROM clues ORDER BY rowid"):
            raw = row["event_ids"]
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = []
            rows.append(
                {
                    "clue_id": row["clue_id"],
                    "level": row["level"],
                    "risk_dir": row["risk_dir"],
                    "event_ids": [str(item) for item in (raw or [])],
                }
            )
        return rows
    finally:
        connection.close()


def run_load(
    runtime: "LoadRuntime",
    *,
    streams: int,
    seconds: float = 60.0,
    burst_per_stream: int = 0,
    mix_l1: float = 0.2,
    mix_l2: float = 0.3,
    interval_ms: float = 5.0,
    label: str = "",
) -> Dict[str, Any]:
    """跑 10/20 路并发压测；返回原始结果 dict（含分位算法说明）。"""
    hard, medium, filler = load_text_pools(runtime)
    pool_map = {"L1": hard, "L2": medium, "L3": filler}
    mode = "burst" if burst_per_stream > 0 else "timed"
    started = time.monotonic()
    deadline = started + max(0.0, float(seconds)) if mode == "timed" else started
    stop_event = threading.Event()
    records: List[Dict[str, Any]] = []
    records_lock = threading.Lock()
    samples: List[Dict[str, Any]] = []
    samples_lock = threading.Lock()
    initial_metrics = runtime.metrics()

    def _record(item: Dict[str, Any]) -> None:
        with records_lock:
            records.append(item)

    def _sample_loop() -> None:
        while not stop_event.is_set():
            metrics = runtime.metrics() or {}
            with samples_lock:
                samples.append(
                    {
                        "t_s": round(time.monotonic() - started, 3),
                        "queued": metrics.get("queued"),
                        "inflight": metrics.get("inflight"),
                        "dropped_l3": metrics.get("dropped_l3"),
                        "l1_l2_lost": metrics.get("l1_l2_lost"),
                        "duplicate": metrics.get("duplicate"),
                    }
                )
            stop_event.wait(0.5)

    def _stream_loop(stream_index: int) -> None:
        # 每路独立时间线（同一节点/会话），ts 单调递增，保证上下文/会话稳定。
        text_counters = {"L1": 0, "L2": 0, "L3": 0}
        last_built: Optional[Tuple[Dict[str, Any], int]] = None
        seq = 0
        while True:
            if stop_event.is_set():
                break
            if mode == "timed" and time.monotonic() >= deadline:
                break
            if mode == "burst" and seq >= int(burst_per_stream):
                break
            klass = class_for_index(seq, mix_l1, mix_l2)
            texts = pool_map.get(klass) or [STREAM_L1_TEXT]
            index = text_counters[klass] % len(texts)
            text = texts[index]
            text_counters[klass] = index + 1
            event_id = "LOAD-%02d-%06d" % (stream_index, seq)
            ts = BASE_TS + stream_index * 1000000 + seq * 10
            # L2 口径：普通风险文本 + AED 强信号（让 main._queue_priority 归为优先级 2）。
            # 纯文本风险在队列口径是优先级 3（见报告「差异与风险」）。
            aed = [{"event": "scream", "conf": 0.9}] if klass == "L2" else None
            built, priority = runtime.prepare(
                text,
                event_id=event_id,
                node_id="load-stream-%02d" % stream_index,
                ts=ts,
                aed=aed,
            )
            outcome = runtime.submit(built, priority)
            outcome.update(
                {
                    "stream": stream_index,
                    "seq": seq,
                    "klass": klass,
                    "event_id": event_id,
                    "text": text,
                    "duplicate": False,
                }
            )
            _record(outcome)
            # 幂等探针：每 25 条重发上一条（同一 event_id），不应产生第二条 clue。
            if seq > 0 and seq % 25 == 24 and last_built is not None:
                dup_built, dup_priority = last_built
                dup_outcome = runtime.submit(dup_built, dup_priority)
                dup_outcome.update(
                    {
                        "stream": stream_index,
                        "seq": seq,
                        "klass": "DUP",
                        "event_id": (dup_built or {}).get("event", {}).get("event_id"),
                        "duplicate": True,
                    }
                )
                _record(dup_outcome)
            last_built = (built, priority)
            seq += 1
            if mode == "timed" and interval_ms > 0:
                time.sleep(float(interval_ms) / 1000.0)

    sampler = threading.Thread(target=_sample_loop, name="load-sampler", daemon=True)
    sampler.start()
    workers = [
        threading.Thread(target=_stream_loop, args=(index,), name="load-stream-%02d" % index, daemon=True)
        for index in range(max(1, int(streams)))
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    load_elapsed = time.monotonic() - started
    # 排空：等队列 queued/inflight 归零（无队列时即视为已排空）。
    drain_started = time.monotonic()
    drained = False
    while time.monotonic() - drain_started < 60.0:
        metrics = runtime.metrics() or {}
        if not metrics.get("enabled"):
            drained = True
            break
        if int(metrics.get("queued") or 0) == 0 and int(metrics.get("inflight") or 0) == 0:
            drained = True
            break
        time.sleep(0.05)
    drain_seconds = round(time.monotonic() - drain_started, 3)
    stop_event.set()
    sampler.join(timeout=2.0)
    final_metrics = runtime.metrics() or {}
    # 汇总请求结果
    by_klass: Dict[str, Dict[str, Any]] = {}
    latencies_all: List[float] = []
    latencies_by_klass: Dict[str, List[float]] = {}
    for item in records:
        klass = str(item.get("klass"))
        bucket = by_klass.setdefault(
            klass,
            {
                "submitted": 0,
                "ok": 0,
                "backpressure": 0,
                "error": 0,
                "with_clue": 0,
                "no_clue": 0,
                "error_types": {},
                "backpressure_reasons": {},
            },
        )
        bucket["submitted"] = int(bucket["submitted"]) + 1
        if item.get("ok"):
            bucket["ok"] = int(bucket["ok"]) + 1
            if item.get("clue"):
                bucket["with_clue"] = int(bucket["with_clue"]) + 1
            else:
                bucket["no_clue"] = int(bucket["no_clue"]) + 1
        elif item.get("backpressure"):
            bucket["backpressure"] = int(bucket["backpressure"]) + 1
            reason = str(item.get("backpressure"))
            bucket["backpressure_reasons"][reason] = bucket["backpressure_reasons"].get(reason, 0) + 1
        else:
            bucket["error"] = int(bucket["error"]) + 1
            error_type = str(item.get("error_type") or "Unknown")
            bucket["error_types"][error_type] = bucket["error_types"].get(error_type, 0) + 1
        elapsed = item.get("elapsed_ms")
        if isinstance(elapsed, (int, float)):
            latencies_all.append(float(elapsed))
            if klass != "DUP":
                latencies_by_klass.setdefault(klass, []).append(float(elapsed))
    # 线索/重复核对（DB 为准）
    clue_rows = _clue_ids_from_db(runtime)
    event_clue_counts: Dict[str, int] = {}
    clue_levels: Dict[str, int] = {}
    for row in clue_rows:
        level = str(row.get("level"))
        clue_levels[level] = clue_levels.get(level, 0) + 1
        for event_id in row.get("event_ids") or []:
            event_clue_counts[str(event_id)] = event_clue_counts.get(str(event_id), 0) + 1
    duplicate_clue_events = sorted(
        event_id for event_id, count in event_clue_counts.items() if count > 1
    )
    # 提交侧损失按【队列优先级】统计（队列合同：绝不丢优先级 1/2）。
    by_priority: Dict[str, Dict[str, Any]] = {}
    for item in records:
        if item.get("duplicate"):
            continue
        priority = str(item.get("priority"))
        bucket = by_priority.setdefault(
            priority,
            {"submitted": 0, "ok": 0, "backpressure": 0, "error": 0, "dropped_l3": 0},
        )
        bucket["submitted"] = int(bucket["submitted"]) + 1
        if item.get("ok"):
            bucket["ok"] = int(bucket["ok"]) + 1
        elif item.get("backpressure"):
            bucket["backpressure"] = int(bucket["backpressure"]) + 1
            if str(item.get("backpressure")) == "dropped_l3":
                bucket["dropped_l3"] = int(bucket["dropped_l3"]) + 1
        else:
            bucket["error"] = int(bucket["error"]) + 1
    priority_loss = lambda level: int(by_priority.get(level, {}).get("backpressure") or 0) + int(
        by_priority.get(level, {}).get("error") or 0
    )
    l1_submitted = int(by_priority.get("1", {}).get("submitted") or 0)
    l2_submitted = int(by_priority.get("2", {}).get("submitted") or 0)
    l3_submitted = int(by_priority.get("3", {}).get("submitted") or 0)
    l1_lost = priority_loss("1")
    l2_lost = priority_loss("2")
    l3_lost = priority_loss("3")
    # 工作负载标签口径（文本 L2 在队列里可能是优先级 3；两者都写清，不混用）。
    workload_class_loss = {
        klass: int(bucket.get("backpressure") or 0) + int(bucket.get("error") or 0)
        for klass, bucket in by_klass.items()
    }
    l1_no_clue = int(by_klass.get("L1", {}).get("no_clue") or 0)
    # 只有命中 8 条毫秒级直通词的 L1 事件必须同步出线索；普通「优先级1」文本
    # （直接威胁等）走慢路径，压测运行时旁路了 Timer，不以出线索计丢失。
    l1_hard_missing_clue = 0
    for item in records:
        if str(item.get("klass")) != "L1" or not item.get("ok") or item.get("clue"):
            continue
        text = str(item.get("text") or "")
        if any(word in text for word in ONLINE_HARD_SIGNALS):
            l1_hard_missing_clue += 1
    duplicate_units = [item for item in records if item.get("duplicate")]
    errors_sample = [
        {"klass": item.get("klass"), "event_id": item.get("event_id"), "error": item.get("error")}
        for item in records
        if item.get("error")
    ][:10]
    duplicate_same_clue = 0
    for item in duplicate_units:
        event_id = str(item.get("event_id") or "")
        clue = item.get("clue") or {}
        if clue and clue.get("clue_id") and event_clue_counts.get(event_id) == 1:
            duplicate_same_clue += 1
    metrics_initial = normalize_queue_metrics(initial_metrics)
    metrics_final = normalize_queue_metrics(final_metrics)
    dropped_delta = None
    if isinstance(metrics_final.get("dropped_l3"), int) and isinstance(metrics_initial.get("dropped_l3"), int):
        dropped_delta = int(metrics_final["dropped_l3"]) - int(metrics_initial["dropped_l3"])
    queued_values = [sample.get("queued") for sample in samples if isinstance(sample.get("queued"), int)]
    max_queued = max(queued_values) if queued_values else None
    queue_enabled = bool(metrics_final.get("enabled"))
    checks = {
        "queue_metrics_available": queue_enabled,
        "l1_l2_submit_loss_zero": (l1_lost + l2_lost) == 0,
        "queue_l1_l2_lost_zero": (
            int(metrics_final.get("l1_l2_lost") or 0) == 0 if queue_enabled else None
        ),
        "l1_hard_signal_missing_clue_zero": l1_hard_missing_clue == 0,
        "no_duplicate_clue": len(duplicate_clue_events) == 0,
        "only_l3_dropped": (
            None
            if not queue_enabled or dropped_delta is None
            else (dropped_delta == 0 or (l1_lost + l2_lost) == 0)
        ),
        "drained": drained,
    }
    applicable = {key: value for key, value in checks.items() if value is not None}
    report: Dict[str, Any] = {
        "schema": "load_test.v1",
        "label": label,
        "mode": mode,
        "meta": {
            "generated_at": _iso_now(),
            "command": " ".join(sys.argv),
            "git_head": _git_head(),
            "python": sys.version.split()[0],
            "repo_root": str(ROOT),
            "stub_boundary": (
                "离线：进程内真实 ServiceState + main._submit_event；LLM/vector/emotion 关闭，",
                "不接真 vLLM/ASR、不联网、不起端口；临时 sqlite/media；慢路径 Timer 与 AI 批注旁路。",
            ),
            "percentile_algorithm": "最近秩 nearest-rank：index = ceil(p/100*n)-1；空样本=None",
            "code_provenance": code_provenance(),
        },
        "params": {
            "streams": int(streams),
            "seconds": float(seconds),
            "burst_per_stream": int(burst_per_stream),
            "mix_l1": float(mix_l1),
            "mix_l2": float(mix_l2),
            "interval_ms": float(interval_ms),
            "queue_enabled": bool(runtime.queue_enabled),
            "queue_size": int(getattr(runtime.queue, "size", 0) or 0),
            "queue_workers": int(getattr(runtime.queue, "workers", 0) or 0),
            "db_path": str(runtime.config.db.path),
            "workdir": str(runtime.dir),
        },
        "queue": {
            "supported": bool(runtime.queue_enabled),
            "reason": "" if runtime.queue_enabled else "grading.queue.enabled=false（队列未启用；不伪造 dropped/queued 数据）",
            "metrics_initial": metrics_initial,
            "metrics_final": metrics_final,
            "dropped_l3_delta": dropped_delta,
            "max_queued_observed": max_queued,
            "drain_seconds": drain_seconds,
            "drained": drained,
            "samples": samples,
        },
        "requests": {
            "total": len(records),
            "load_elapsed_s": round(load_elapsed, 3),
            "throughput_rps": round(len(records) / load_elapsed, 3) if load_elapsed > 0 else None,
            "by_class": by_klass,
            "by_priority": by_priority,
            "errors_sample": errors_sample,
        },
        "latency_ms": {
            "overall": latency_summary(latencies_all),
            "by_class": {klass: latency_summary(values) for klass, values in latencies_by_klass.items()},
        },
        "loss": {
            "l1_submitted": l1_submitted,
            "l1_lost_submit_side": l1_lost,
            "l1_with_clue": int(by_klass.get("L1", {}).get("with_clue") or 0),
            "l1_missing_clue": l1_no_clue,
            "l1_hard_signal_missing_clue": l1_hard_missing_clue,
            "l2_submitted": l2_submitted,
            "l2_lost_submit_side": l2_lost,
            "l3_submitted": l3_submitted,
            "l3_lost_submit_side": l3_lost,
            "by_priority": {
                level: {
                    "submitted": int(bucket.get("submitted") or 0),
                    "lost_submit_side": int(bucket.get("backpressure") or 0)
                    + int(bucket.get("error") or 0),
                    "dropped_l3": int(bucket.get("dropped_l3") or 0),
                }
                for level, bucket in by_priority.items()
            },
            "workload_class_loss": workload_class_loss,
            "queue_dropped_l3_delta": dropped_delta,
            "queue_l1_l2_lost": metrics_final.get("l1_l2_lost") if queue_enabled else "unavailable",
        },
        "duplicates": {
            "duplicate_submissions": len(duplicate_units),
            "duplicate_same_clue": duplicate_same_clue,
            "duplicate_clue_events": duplicate_clue_events,
            "duplicate_clue_event_count": len(duplicate_clue_events),
            "queue_duplicate_metric": metrics_final.get("duplicate") if queue_enabled else "unavailable",
        },
        "clues": {
            "total": len(clue_rows),
            "by_level": clue_levels,
        },
        "notes": {
            "l1_l2_definition": (
                "L1/L2 以队列优先级为准（priority 1=硬信号；2=AED 强信号/KWS）；"
                "文本普通风险在 main._queue_priority 里是 priority 3（与 L3 同档），"
                "饱和时按 L3 丢弃；workload_class_loss 单列，避免把文本 L2 当成队列 L2。"
            ),
            "l1_fast_clue": (
                "只有命中 8 条毫秒级直通词的 L1 事件必须同步出线索；直接威胁等普通优先级 1 "
                "文本走慢路径，压测运行时旁路了 Timer，故 l1_missing_clue 中含慢路径项。"
            ),
        },
        "checks": checks,
        "ok": all(bool(value) for value in applicable.values()),
    }
    return report


def run_probes(runtime: "LoadRuntime") -> Dict[str, Any]:
    """队列满探针 + 幂等探针（队列未启用时返回 available=false，不伪造）。"""
    probes: Dict[str, Any] = {}
    probes["queue_full"] = (
        run_queue_full_probe()
        if runtime.queue_enabled
        else {"available": False, "reason": "队列未启用（grading.queue.enabled=false）"}
    )
    probes["duplicate"] = (
        run_duplicate_probe(runtime)
        if runtime.queue_enabled
        else {"available": False, "reason": "队列未启用（grading.queue.enabled=false）"}
    )
    return probes


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="WSCF 并发压测（离线：进程内 ServiceState + main._submit_event + 有界队列）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--streams", type=int, default=10, help="并发路数（10/20）")
    parser.add_argument("--seconds", type=float, default=60.0, help="持续时长（秒）；burst 模式忽略")
    parser.add_argument("--burst", type=int, default=0, help="burst 模式：每路提交条数（>0 时启用）")
    parser.add_argument("--queue", choices=("on", "off"), default="on", help="是否启用 grading.queue 有界队列")
    parser.add_argument("--queue-size", type=int, default=256, help="队列容量")
    parser.add_argument("--queue-workers", type=int, default=2, help="队列 worker 数")
    parser.add_argument("--backpressure-timeout", type=float, default=5.0, help="背压等待上限（秒）")
    parser.add_argument("--mix-l1", type=float, default=0.2, help="硬信号 L1 比例")
    parser.add_argument("--mix-l2", type=float, default=0.3, help="普通风险 L2 比例")
    parser.add_argument("--interval-ms", type=float, default=5.0, help="每路请求间隔（毫秒）")
    parser.add_argument("--out", default="", help="输出 JSON（默认 data/eval/load_test_<streams>.json）")
    parser.add_argument("--workdir", default="", help="临时 sqlite/media 目录（默认 data/eval/load_tmp/<时间戳>）")
    parser.add_argument("--label", default="", help="运行标签（写入 JSON）")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = Path(args.workdir) if args.workdir else (DEFAULT_OUT_DIR / "load_tmp" / stamp)
    runtime = LoadRuntime(
        workdir,
        queue_enabled=(args.queue == "on"),
        queue_size=int(args.queue_size),
        queue_workers=int(args.queue_workers),
        backpressure_timeout_s=float(args.backpressure_timeout),
    )
    try:
        report = run_load(
            runtime,
            streams=int(args.streams),
            seconds=float(args.seconds),
            burst_per_stream=int(args.burst),
            mix_l1=float(args.mix_l1),
            mix_l2=float(args.mix_l2),
            interval_ms=float(args.interval_ms),
            label=str(args.label or ""),
        )
        report["probes"] = run_probes(runtime)
    finally:
        runtime.close()
    out_path = Path(args.out) if args.out else (
        DEFAULT_OUT_DIR / ("load_test_%d.json" % int(args.streams))
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + str(chr(10)), encoding="utf-8")
    latency = report["latency_ms"]["overall"]
    loss = report["loss"]
    print(
        "[load] mode=%s streams=%d seconds=%.1f burst=%d queue=%s(size=%d)"
        % (
            report["mode"],
            report["params"]["streams"],
            report["params"]["seconds"],
            report["params"]["burst_per_stream"],
            "on" if report["queue"]["supported"] else "off",
            report["params"]["queue_size"],
        )
    )
    print(
        "[load] requests=%d rps=%.2f latency p50=%sms p95=%sms"
        % (
            report["requests"]["total"],
            report["requests"]["throughput_rps"] or 0.0,
            latency.get("p50"),
            latency.get("p95"),
        )
    )
    print(
        "[load] L1/L2 lost=%s/%s，L1 missing clue=%s，dropped_l3_delta=%s，dup clue events=%d，ok=%s"
        % (
            loss["l1_lost_submit_side"],
            loss["l2_lost_submit_side"],
            loss["l1_missing_clue"],
            loss["queue_dropped_l3_delta"],
            report["duplicates"]["duplicate_clue_event_count"],
            report["ok"],
        )
    )
    print("[load] 报告：%s" % out_path)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
