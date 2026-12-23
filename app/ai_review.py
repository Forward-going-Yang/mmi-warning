# -*- coding: utf-8 -*-
"""R3：快通道 L1 的异步 AI 复核（只写 explain.ai_review，不改判级）。

约束：
- 快通道 L1 秒出后异步复核；有界队列 + daemon worker，失败静默；
- 同一线索只复核一次（进程内 seen + 已有 ready 跳过）；
- 复核结果复用 app.shadow_judge 的严格 JSON 校验（evidence_quote 必须原文子串）；
- 只合并 explain.ai_review，绝不改 level/push/sign/其他 explain 字段。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Dict, List, Optional

from app import grading_context, shadow_judge
from app.adapters.llm import LLMClient

logger = logging.getLogger(__name__)

DEFAULT_WORKERS = 2
DEFAULT_QUEUE_SIZE = 128
DEFAULT_TIMEOUT_S = 2.5
DEFAULT_MAX_TOKENS = 512


def _source_texts(payload: Dict[str, Any]) -> List[str]:
    texts = [str(payload.get("text") or payload.get("transcript") or "")]
    for key in ("context_prev", "context_next"):
        for item in payload.get(key) or []:
            if isinstance(item, dict):
                texts.append(str(item.get("text") or ""))
    return texts


class AIReviewer:
    """L1 快通道异步复核器。"""

    def __init__(
        self,
        config: Any = None,
        db: Any = None,
        *,
        enabled: Optional[bool] = None,
        llm: Any = None,
        timeout_s: Optional[float] = None,
        max_tokens: Optional[int] = None,
        workers: Optional[int] = None,
        queue_size: Optional[int] = None,
    ) -> None:
        settings = None
        if config is not None:
            settings = getattr(getattr(config, "grading", None), "ai_review", None)
        self.enabled = bool(
            getattr(settings, "enabled", False) if enabled is None else enabled
        )
        self.timeout_s = float(
            timeout_s if timeout_s is not None else getattr(settings, "timeout_s", DEFAULT_TIMEOUT_S)
        )
        self.max_tokens = int(
            max_tokens if max_tokens is not None else getattr(settings, "max_tokens", DEFAULT_MAX_TOKENS)
        )
        self.workers = max(
            1, int(workers if workers is not None else getattr(settings, "workers", DEFAULT_WORKERS))
        )
        self.queue_size = max(
            1,
            int(
                queue_size
                if queue_size is not None
                else getattr(settings, "queue_size", DEFAULT_QUEUE_SIZE)
            ),
        )
        self.db = db
        self.llm = llm
        self.model_name = str(getattr(llm, "model", "") or "")
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=self.queue_size)
        self._lock = threading.Lock()
        self._seen: set = set()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._active = 0
        self._counters: Dict[str, int] = {
            "submitted": 0,
            "completed": 0,
            "failed": 0,
            "dropped": 0,
        }
        if not self.enabled:
            return
        if self.db is None:
            logger.warning("AI 复核未提供 DB，已关闭")
            self.enabled = False
            return
        if self.llm is None:
            try:
                self.llm = self._build_llm(config)
            except Exception as exc:
                logger.warning("AI 复核初始化 7B 客户端失败，已关闭: %s", exc)
                self.enabled = False
                return
        self.model_name = str(getattr(self.llm, "model", "") or self.model_name)
        for index in range(self.workers):
            thread = threading.Thread(
                target=self._worker,
                name="ai-review-%d" % index,
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        logger.info(
            "AI 复核启用：workers=%s queue=%s timeout=%.1fs max_tokens=%s",
            self.workers,
            self.queue_size,
            self.timeout_s,
            self.max_tokens,
        )

    def _build_llm(self, config: Any) -> LLMClient:
        llm_cfg = getattr(config, "llm", None)
        return LLMClient(
            base_url=str(getattr(llm_cfg, "base_url", "http://127.0.0.1:8000/v1")),
            model=str(getattr(llm_cfg, "model", "qwen2.5-7b-instruct-awq")),
            max_tokens=self.max_tokens,
            context_limit=int(getattr(llm_cfg, "context_limit", 2048) or 2048),
            timeout_s=self.timeout_s,
            temperature=float(getattr(llm_cfg, "temperature", 0.2) or 0.2),
            max_retries=0,
            max_concurrency=self.workers,
        )

    # ---------- 生命周期/指标 ----------
    def close(self, timeout: float = 5.0) -> None:
        if not self.enabled:
            return
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self.enabled = False

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._lock:
                pending = self._queue.qsize()
                active = self._active
            if pending == 0 and active == 0:
                return True
            time.sleep(0.02)
        return False

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            counters["queued"] = self._queue.qsize()
            counters["active"] = self._active
        counters["enabled"] = self.enabled
        return counters

    # ---------- 投递 ----------
    def submit(self, clue_id: Any, payload: Dict[str, Any]) -> bool:
        """异步提交复核；非阻塞、队列满标记 failed，不影响判级。"""
        clue_id_text = str(clue_id or "").strip()
        if not self.enabled or not clue_id_text or not isinstance(payload, dict):
            return False
        with self._lock:
            if clue_id_text in self._seen:
                return False
            self._seen.add(clue_id_text)
            self._counters["submitted"] += 1
        self._ensure_pending(clue_id_text)
        try:
            self._queue.put_nowait((clue_id_text, dict(payload)))
            return True
        except queue.Full:
            with self._lock:
                self._counters["dropped"] += 1
            self._write_review(
                clue_id_text,
                self._failed_review(
                    "复核队列已满",
                    latency_ms=None,
                    role=str(payload.get("review_role") or "review"),
                ),
            )
            logger.warning("AI 复核队列已满，线索 %s 标记 failed", clue_id_text)
            return False

    # ---------- worker ----------
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                clue_id, payload = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                self._active += 1
            try:
                self._process(str(clue_id), payload)
            except Exception:  # 复核失败静默，不影响任何判级
                logger.exception("AI 复核任务异常（忽略）")
                with self._lock:
                    self._counters["failed"] += 1
                self._write_review(
                    str(clue_id),
                    self._failed_review(
                        "复核异常",
                        latency_ms=None,
                        role=str((payload or {}).get("review_role") or "review"),
                    ),
                )
            finally:
                with self._lock:
                    self._active -= 1
                self._queue.task_done()

    def _process(self, clue_id: str, payload: Dict[str, Any]) -> None:
        existing = self._get_existing(clue_id)
        if isinstance(existing, dict) and existing.get("status") == "ready":
            return  # 跨进程幂等：已有 ready 结果
        started = time.monotonic()
        raw: Any = {}
        error = ""
        try:
            messages = shadow_judge.build_shadow_messages(payload)
            if messages:
                messages[-1]["content"] = str(messages[-1].get("content") or "") + (
                    "\n复核要求：evidence_quote 必须逐字复制「目标句」中的连续原文，"
                    "不得改写引号/标点，不得引用前后句。"
                )
            raw = self.llm.chat_json(
                messages,
                schema_hint=shadow_judge.SCHEMA_HINT,
                attempts=1,
                max_tokens=self.max_tokens,
                timeout_s=self.timeout_s,
                retries=0,
            )
        except Exception as exc:
            error = "AI 复核超时/不可用：%s" % str(exc)[:160]
            raw = {}
        latency_ms = int(round((time.monotonic() - started) * 1000.0))
        result, valid, validation_error = shadow_judge.validate_shadow_output(
            raw, _source_texts(payload)
        )
        if error:
            valid = False
            validation_error = error
        scene = grading_context.scene_from_review(raw if isinstance(raw, dict) else {})
        hint = grading_context.scene_hint_from_text(
            payload.get("text") or payload.get("transcript")
        )
        if hint.get("state") == "unknown":
            hint = grading_context.scene_hint_from_node(
                payload.get("node_id"), payload.get("room")
            )
        if hint.get("state") != "unknown" and (
            scene.get("state") == "unknown"
            or scene.get("kind") in ("unknown", "other")
        ):
            scene = hint
        review = {
            "status": "ready" if valid else "failed",
            "role": str(payload.get("review_role") or "review"),
            "semantic": result.get("shadow_semantic"),
            "risk_dir": result.get("shadow_risk_dir"),
            "confidence": result.get("shadow_confidence"),
            "plan": bool(result.get("plan")),
            "reason": result.get("shadow_reason") or "",
            "evidence_quote": result.get("evidence_quote") or "",
            "latency_ms": latency_ms,
            "model": self.model_name,
            "error": None if valid else (validation_error or "invalid"),
        }
        self._write_review(clue_id, review, scene=scene)
        with self._lock:
            self._counters["completed"] += 1
            if not valid:
                self._counters["failed"] += 1
        logger.debug(
            "AI 复核完成 clue=%s status=%s latency=%sms",
            clue_id,
            review["status"],
            latency_ms,
        )

    # ---------- DB（只合并 explain.ai_review） ----------
    def _get_explain(self, clue_id: str) -> Dict[str, Any]:
        try:
            explain = self.db.get_clue_explain(clue_id)
        except Exception:
            return {}
        return explain if isinstance(explain, dict) else {}

    def _get_existing(self, clue_id: str) -> Optional[Dict[str, Any]]:
        review = self._get_explain(clue_id).get("ai_review")
        return review if isinstance(review, dict) else None

    def _write_review(
        self,
        clue_id: str,
        review: Dict[str, Any],
        scene: Optional[Dict[str, Any]] = None,
    ) -> bool:
        try:
            explain = self._get_explain(clue_id)
            if not explain:
                explain = {"schema": "explain.v1"}
            existing = explain.get("ai_review")
            if isinstance(existing, dict) and existing.get("status") == "ready":
                return False
            explain["ai_review"] = review
            explain["plan"] = bool(review.get("plan"))
            if isinstance(scene, dict):
                current = explain.get("scene") if isinstance(explain.get("scene"), dict) else None
                current_state = str((current or {}).get("state") or "unknown")
                # 快通道 L1 已有场景/慢路径已判场景时，不让复核的 unknown 覆盖。
                if scene.get("state") != "unknown" or current_state == "unknown":
                    explain["scene"] = scene
            self.db.update_clue_explain(clue_id, explain)
            return True
        except Exception as exc:
            logger.warning("AI 复核写 explain 失败 clue=%s: %s", clue_id, exc)
            return False

    def _ensure_pending(self, clue_id: str) -> None:
        existing = self._get_existing(clue_id)
        if isinstance(existing, dict):
            return  # 已有 pending/ready（快通道初始 explain 已写 pending）
        self._write_review(
            clue_id,
            {
                "status": "pending",
                "role": "review",
                "semantic": None,
                "risk_dir": None,
                "confidence": None,
                "reason": "",
                "evidence_quote": "",
                "latency_ms": None,
                "model": self.model_name,
                "error": None,
            },
        )

    def _failed_review(
        self,
        error: str,
        latency_ms: Optional[int],
        role: str = "review",
    ) -> Dict[str, Any]:
        return {
            "status": "failed",
            "role": role,
            "semantic": None,
            "risk_dir": None,
            "confidence": None,
            "reason": "",
            "evidence_quote": "",
            "latency_ms": latency_ms,
            "model": self.model_name,
            "error": error,
        }


__all__ = ["AIReviewer"]
