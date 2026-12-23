# -*- coding: utf-8 -*-
"""P1 语义模型影子判级（Shadow Judge）。

目标：把每条 ASR 成句异步送 7B 做语义判定，结果只写影子日志，**不参与判级**。
硬约束：
- 不阻塞主流水线：有界优先队列 + daemon worker 线程，队列满即丢弃并计数；
- 候选句（原本会进慢通道）优先于普通消息；
- 模型不可用/超时/输出非法：静默丢弃或记 invalid，不影响判级；
- 按天写 data/shadow/YYYYMMDD.jsonl，保留 7 天；不建表、不加依赖。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app import acoustic_channel, grading_context
from app.adapters.llm import LLMClient

logger = logging.getLogger(__name__)

#: 影子输出允许的语义枚举（需求 §2 严格 5 类）。
SHADOW_SEMANTICS: Tuple[str, ...] = (
    "real_risk",
    "reported",
    "fiction",
    "uncertain",
    "none",
)
SHADOW_RISK_DIRS: Tuple[str, ...] = (
    "suicide", "self_harm", "assault", "danger",
    "escape", "contraband", "collusion", "none",
)
SHADOW_LEVEL_HINTS: Tuple[str, ...] = ("L1", "L2", "L3", "none")

DEFAULT_WORKERS = 2
DEFAULT_QUEUE_SIZE = 512
DEFAULT_TIMEOUT_S = 12.0
DEFAULT_MAX_TOKENS = 512
DEFAULT_RETENTION_DAYS = 7

SCHEMA_HINT = (
    '{"in_scope":"in_scope|exception|excluded|unknown",'
    '"scene_kind":"cell|family_call|lawyer|staff|media|news|chat|other|unknown",'
    '"scene_reason":"一句话说明场景判断",'
    '"scene_confidence":0.0,'
    '"semantic":"real_risk|reported|fiction|uncertain|none",'
    '"risk_dir":"suicide|self_harm|assault|danger|escape|contraband|collusion|none",'
    '"level_hint":"L1|L2|L3|none",'
    '"confidence":0.0,'
    '"reason":"...",'
    '"evidence_quote":"原文子串",'
    '"plan":true,'
    '"concealment":false}'
)

SYSTEM_PROMPT = (
    "你是语义复核模型，只对目标句做语义判定，不参与任何判决。"
    "严格按给定 JSON 结构输出，不要 Markdown、不要解释。"
    "同时判定场景 in_scope：监室/劳动/提审/放风=in_scope；家属通话/律师/工作人员=exception；"
    "影视/电视/广播/新闻/书籍/朗读/纯闲聊=excluded；没有把握输出 unknown，禁止默认 in_scope。"
    "evidence_quote 必须逐字引用目标句或上下文中的连续原文，不得拼接多句、不得改写标点/引号；"
    "引不出原文时 semantic 用 uncertain 且不要编造。"
    "semantic 只能是 real_risk/reported/fiction/uncertain/none；"
    "risk_dir 只能是 suicide/self_harm/assault/danger/escape/contraband/collusion/none；"
    "level_hint 只能是 L1/L2/L3/none；confidence 取 0~1。"
    "判级标准 v2：L1 必须有转写原文证据+confidence>=0.6+无护栏+正在发生/明确时间+手段/可执行条件；"
    "L2 为明确意图/计划/威胁但条件不明、转述或例外场景明确威胁；低置信/KWS 单路最高 L2；"
    "L3 为情绪模糊/玩笑影视/低置信；不要按分数拍级。"
)

_SEMANTIC_ALIASES: Dict[str, str] = {
    "real_risk": "real_risk",
    "real": "real_risk",
    "risk": "real_risk",
    "真实风险": "real_risk",
    "现实风险": "real_risk",
    "reported": "reported",
    "report": "reported",
    "转述": "reported",
    "听说": "reported",
    "fiction": "fiction",
    "media": "fiction",
    "影视": "fiction",
    "虚构": "fiction",
    "uncertain": "uncertain",
    "unknown": "uncertain",
    "不确定": "uncertain",
    "含糊": "uncertain",
    "none": "none",
    "no_risk": "none",
    "无风险": "none",
    "无": "none",
    "正常": "none",
}

_RISK_ALIASES: Dict[str, str] = {
    "suicide": "suicide",
    "自杀": "suicide",
    "self_harm": "self_harm",
    "selfharm": "self_harm",
    "自伤": "self_harm",
    "assault": "assault",
    "伤人": "assault",
    "danger": "danger",
    "危险": "danger",
    "escape": "escape",
    "越狱": "escape",
    "脱逃": "escape",
    "逃跑": "escape",
    "contraband": "contraband",
    "违禁品": "contraband",
    "违禁": "contraband",
    "collusion": "collusion",
    "串供": "collusion",
    "串通": "collusion",
    "none": "none",
    "无": "none",
}

_LEVEL_ALIASES: Dict[str, str] = {
    "l1": "L1",
    "1": "L1",
    "一级": "L1",
    "l2": "L2",
    "2": "L2",
    "二级": "L2",
    "l3": "L3",
    "3": "L3",
    "三级": "L3",
    "none": "none",
    "无": "none",
}

#: 7B 在无风险/不确定时常用占位词，按空引用处理（不算 invalid）。
_EMPTY_QUOTE_VALUES = {"", "无", "none", "n/a", "na", "null", "—", "-"}

#: evidence_quote 校验前的标点/引号归一：容忍 ASR/模型的全半角、引号、逗号差异，
#: 但连续原文内容仍必须命中（明显幻觉仍记 invalid）。
_EVIDENCE_PUNCTUATION = set(" \t\r\n，,。.！!？?；;：:、…—~·\"'‘’“”「」『』()（）[]【】")


def _normalize_evidence_text(value: Any) -> str:
    text = str(value or "")
    return "".join(char for char in text if char not in _EVIDENCE_PUNCTUATION)


def _has_meaningful_text(value: Any) -> bool:
    return any(char.isalnum() or "\u4e00" <= char <= "\u9fff" for char in str(value or ""))


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _coerce_confidence(value: Any) -> float:
    """confidence -> 0~1；支持 0~100 的百分数写法。非数字返回 0。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number > 1.0 and number <= 100.0:
        number = number / 100.0
    return max(0.0, min(1.0, number))


def _canonical(value: Any, aliases: Dict[str, str]) -> Optional[str]:
    key = _clean_text(value).lower()
    return aliases.get(key)


def _source_haystack(source_texts: Sequence[Any]) -> str:
    return " ".join(_clean_text(item) for item in source_texts if _clean_text(item))


def validate_shadow_output(
    raw: Any, source_texts: Sequence[Any]
) -> Tuple[Dict[str, Any], bool, str]:
    """校验 7B 影子输出；返回 (归一结果, valid, error)。

    规则（需求 §2）：
    - semantic / risk_dir / level_hint 枚举必须合法；
    - evidence_quote 必须能在目标句+上下文原文中逐字命中；风险类语义缺 quote 记 invalid；
    - confidence 归一 0~1（容忍 0~100 百分数）；非法输出不抛异常，只记 invalid。
    """
    errors: List[str] = []
    data = raw if isinstance(raw, dict) else {}
    if not isinstance(raw, dict):
        errors.append("输出不是 JSON 对象")

    semantic_raw = data.get("semantic")
    semantic = _canonical(semantic_raw, _SEMANTIC_ALIASES)
    if semantic not in SHADOW_SEMANTICS:
        semantic = None
        errors.append("semantic 非法：%s" % _clean_text(semantic_raw)[:32])

    risk_raw = data.get("risk_dir")
    risk_dir = _canonical(risk_raw, _RISK_ALIASES)
    if risk_dir not in SHADOW_RISK_DIRS:
        risk_dir = None
        errors.append("risk_dir 非法：%s" % _clean_text(risk_raw)[:32])

    level_raw = data.get("level_hint")
    level_hint = _canonical(level_raw, _LEVEL_ALIASES)
    if level_hint not in SHADOW_LEVEL_HINTS:
        level_hint = None
        errors.append("level_hint 非法：%s" % _clean_text(level_raw)[:32])

    quote = _clean_text(data.get("evidence_quote"))
    if quote.lower() in _EMPTY_QUOTE_VALUES:
        quote = ""
    quote_normalized = _normalize_evidence_text(quote)
    if quote_normalized:
        haystack = _source_haystack(source_texts)
        if not haystack or quote_normalized not in _normalize_evidence_text(haystack):
            errors.append("evidence_quote 非原文子串")
    elif semantic in ("real_risk", "reported", "fiction"):
        errors.append("evidence_quote 缺失")

    confidence = _coerce_confidence(data.get("confidence"))
    reason = _clean_text(data.get("reason"))[:500]
    plan = grading_context.normalize_plan(data.get("plan"))
    concealment = data.get("concealment")
    if not isinstance(concealment, bool):
        concealment = bool(concealment)
    result = {
        "shadow_semantic": semantic,
        "shadow_risk_dir": risk_dir,
        "shadow_level": level_hint if level_hint in ("L1", "L2", "L3") else None,
        "shadow_level_hint": level_hint,
        "shadow_confidence": round(confidence, 4),
        "evidence_quote": quote,
        "shadow_reason": reason,
        "plan": plan,
        "concealment": concealment,
    }
    return result, not errors, "；".join(errors)


def build_shadow_messages(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """构造影子 7B prompt：目标句 + 前 2/后 2 句 + 声学/情绪特征（只描述不判决）。"""
    data = payload or {}
    target = _clean_text(data.get("text"))
    parts: List[str] = ["目标句：%s" % target]
    for index, item in enumerate(data.get("context_prev") or []):
        if not isinstance(item, dict):
            continue
        text = _clean_text(item.get("text"))
        if text:
            parts.append("前句%d：%s" % (index + 1, text[:200]))
    for index, item in enumerate(data.get("context_next") or []):
        if not isinstance(item, dict):
            continue
        text = _clean_text(item.get("text"))
        if text:
            parts.append("后句%d：%s" % (index + 1, text[:200]))
    events = []
    for item in (data.get("acoustic_events") or [])[:5]:
        if not isinstance(item, dict):
            continue
        name = _clean_text(item.get("event") or item.get("label") or item.get("type"))
        conf = item.get("conf")
        if name:
            events.append("%s(%.2f)" % (name, float(conf)) if isinstance(conf, (int, float)) else name)
    baseline = data.get("baseline") if isinstance(data.get("baseline"), dict) else {}
    features = [
        "声学事件：%s" % ("、".join(events) if events else "无"),
        "情绪偏离：%s" % (
            "标签=%s 方向=%s 偏离=%.2f"
            % (
                _clean_text(baseline.get("label")) or "无",
                _clean_text(baseline.get("direction")) or "无",
                float(baseline.get("deviation") or 0.0),
            )
            if baseline
            else "无"
        ),
    ]
    scene_hint = grading_context.scene_hint_from_text(target)
    channel_text = acoustic_channel.prompt_block(data.get("acoustic_channel"))
    user = (
        "\n".join(parts)
        + "\n"
        + "\n".join(features)
        + "\n场景线索（仅辅助，不得单独定罪）："
        + json.dumps(scene_hint, ensure_ascii=False)
        + (channel_text if channel_text else "")
        + "\n请只输出一个 JSON 对象，字段严格为：in_scope/scene_kind/scene_reason/scene_confidence/"
        "semantic/risk_dir/level_hint/confidence/reason/evidence_quote/plan/concealment。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


class ShadowJudge:
    """有界优先队列 + daemon worker 的 7B 影子判级器（只写日志，不改判级）。"""

    def __init__(
        self,
        config: Any = None,
        *,
        enabled: Optional[bool] = None,
        llm: Any = None,
        log_dir: Optional[str] = None,
        workers: Optional[int] = None,
        queue_size: Optional[int] = None,
        timeout_s: Optional[float] = None,
        max_tokens: Optional[int] = None,
        retention_days: Optional[int] = None,
    ) -> None:
        settings = None
        if config is not None:
            settings = getattr(getattr(config, "grading", None), "shadow_ai", None)
        self.enabled = bool(
            getattr(settings, "enabled", False) if enabled is None else enabled
        )
        self.log_dir = Path(
            str(log_dir or getattr(settings, "log_dir", None) or "data/shadow")
        ).expanduser()
        self.workers = max(1, int(workers or getattr(settings, "workers", DEFAULT_WORKERS) or 1))
        self.queue_size = max(1, int(queue_size or getattr(settings, "queue_size", DEFAULT_QUEUE_SIZE) or 1))
        self.timeout_s = float(timeout_s or getattr(settings, "timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S)
        self.max_tokens = max(16, int(max_tokens or getattr(settings, "max_tokens", DEFAULT_MAX_TOKENS) or DEFAULT_MAX_TOKENS))
        self.retention_days = max(1, int(retention_days or getattr(settings, "retention_days", DEFAULT_RETENTION_DAYS) or 1))
        self.llm = llm
        self.model_name = str(getattr(llm, "model", "") or "")
        self._queue: "queue.PriorityQueue[Tuple[int, int, Dict[str, Any]]]" = queue.PriorityQueue(
            maxsize=self.queue_size
        )
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._active = 0
        self._counters: Dict[str, int] = {
            "submitted": 0,
            "completed": 0,
            "dropped": 0,
            "invalid": 0,
            "errors": 0,
        }
        self._last_cleanup_day = ""
        self._metrics_path = self.log_dir / "metrics.json"
        if not self.enabled:
            return
        if self.llm is None:
            try:
                self.llm = self._build_llm(config)
            except Exception as exc:  # 模型不可用：静默关闭影子，不影响主流程
                logger.warning("影子判级初始化 7B 客户端失败，已关闭: %s", exc)
                self.enabled = False
                return
        self.model_name = str(getattr(self.llm, "model", "") or self.model_name)
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._cleanup_old_logs()
        except Exception as exc:
            logger.warning("影子日志目录初始化失败，已关闭: %s", exc)
            self.enabled = False
            return
        for index in range(self.workers):
            thread = threading.Thread(
                target=self._worker,
                name="shadow-judge-%d" % index,
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        logger.info(
            "影子判级启用：workers=%s queue=%s log_dir=%s timeout=%.0fs model=%s",
            self.workers,
            self.queue_size,
            self.log_dir,
            self.timeout_s,
            self.model_name,
        )

    # ---------- 生命周期 ----------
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

    def close(self, timeout: float = 5.0) -> None:
        """停止 worker 并落 final metrics（测试/停机用；daemon 线程不阻塞进程退出）。"""
        if not self.enabled:
            return
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._write_metrics()
        self.enabled = False

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """等待队列与 worker 清空（测试用）。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._lock:
                pending = self._queue.qsize()
                active = self._active
                counters = dict(self._counters)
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
        counters["workers"] = self.workers
        return counters

    # ---------- 投递 ----------
    def submit(self, payload: Dict[str, Any], priority: Optional[int] = None) -> bool:
        """非阻塞投递；队列满直接丢弃并计数（绝不阻塞主流水线）。"""
        if not self.enabled or not isinstance(payload, dict):
            return False
        text = _clean_text(payload.get("text"))
        # 纯标点/空 ASR 噪声不算一条有效消息（避免拉高 invalid 与覆盖率口径噪声）。
        if not text or not _has_meaningful_text(text):
            return False
        prio = int(payload.get("priority", 1) if priority is None else priority)
        prio = 0 if prio <= 0 else 1
        with self._lock:
            self._counters["submitted"] += 1
            self._seq += 1
            seq = self._seq
        try:
            item_payload = dict(payload)
            item_payload["priority"] = prio
            self._queue.put_nowait((prio, seq, item_payload))
            return True
        except queue.Full:
            with self._lock:
                self._counters["dropped"] += 1
            logger.debug("影子判级队列已满，丢弃 message=%s", payload.get("message_id"))
            self._write_metrics()
            return False

    # ---------- worker ----------
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                _prio, _seq, payload = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                self._active += 1
            try:
                self._process(payload)
            except Exception:  # 影子任务任何异常都不能影响主流程
                logger.exception("影子判级任务异常（忽略）")
                with self._lock:
                    self._counters["errors"] += 1
            finally:
                with self._lock:
                    self._active -= 1
                self._queue.task_done()
                self._write_metrics()

    def _process(self, payload: Dict[str, Any]) -> None:
        started = time.monotonic()
        raw: Any = {}
        error = ""
        try:
            messages = build_shadow_messages(payload)
            raw = self.llm.chat_json(
                messages,
                schema_hint=SCHEMA_HINT,
                attempts=1,
                max_tokens=self.max_tokens,
                timeout_s=self.timeout_s,
                retries=0,
            )
        except Exception as exc:
            error = "调用失败：%s" % str(exc)[:200]
            raw = {}
        latency_ms = int(round((time.monotonic() - started) * 1000.0))
        source_texts = [payload.get("text")]
        for key in ("context_prev", "context_next"):
            for item in payload.get(key) or []:
                if isinstance(item, dict):
                    source_texts.append(item.get("text"))
        result, valid, validation_error = validate_shadow_output(raw, source_texts)
        if error:
            valid = False
            validation_error = (validation_error + "；" + error).strip("；")
        record = {
            "ts": int(payload.get("ts") or int(time.time() * 1000)),
            "message_id": payload.get("message_id"),
            "event_id": payload.get("event_id"),
            "clue_id": payload.get("clue_id"),
            "node_id": payload.get("node_id"),
            "text": str(payload.get("text") or "")[:500],
            "current_level": payload.get("current_level"),
            "current_rule": str(payload.get("current_rule") or ""),
            "current_ai_called": bool(payload.get("current_ai_called")),
            "current_reason": str(payload.get("current_reason") or "")[:300],
            "shadow_level": result.get("shadow_level"),
            "shadow_level_hint": result.get("shadow_level_hint"),
            "shadow_risk": result.get("shadow_risk_dir"),
            "shadow_semantic": result.get("shadow_semantic"),
            "shadow_confidence": result.get("shadow_confidence"),
            "evidence_quote": result.get("evidence_quote") or "",
            "latency_ms": latency_ms,
            "valid": bool(valid),
            "model": self.model_name,
            "priority": 0 if int(payload.get("priority", 1)) <= 0 else 1,
            "shadow_reason": result.get("shadow_reason") or "",
            "plan": result.get("plan") or "",
            "concealment": bool(result.get("concealment")),
            "error": None if valid else (validation_error or "invalid"),
        }
        try:
            self._append_jsonl(record)
        except Exception as exc:
            logger.warning("影子日志写入失败: %s", exc)
        with self._lock:
            self._counters["completed"] += 1
            if not valid:
                self._counters["invalid"] += 1
        logger.debug(
            "影子判级完成 message=%s valid=%s shadow=%s/%s %sms",
            record.get("message_id"),
            valid,
            record.get("shadow_level"),
            record.get("shadow_semantic"),
            latency_ms,
        )

    # ---------- 日志 ----------
    def _day_key(self, ts_ms: Any) -> str:
        try:
            value = float(ts_ms) / 1000.0
        except (TypeError, ValueError):
            value = time.time()
        return time.strftime("%Y%m%d", time.localtime(value))

    def _append_jsonl(self, record: Dict[str, Any]) -> None:
        path = self.log_dir / ("%s.jsonl" % self._day_key(record.get("ts")))
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._file_lock:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        self._maybe_cleanup(record.get("ts"))

    def _maybe_cleanup(self, ts_ms: Any) -> None:
        day = self._day_key(ts_ms)
        if day == self._last_cleanup_day:
            return
        self._last_cleanup_day = day
        self._cleanup_old_logs()

    def _cleanup_old_logs(self) -> None:
        """按文件日期清理超过 retention_days 的 JSONL；坏文件名忽略。"""
        cutoff = time.time() - self.retention_days * 86400
        for path in self.log_dir.glob("*.jsonl"):
            try:
                day = time.mktime(time.strptime(path.stem, "%Y%m%d"))
            except (ValueError, OSError):
                continue
            if day < cutoff:
                try:
                    path.unlink()
                except OSError:
                    pass

    def _write_metrics(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            counters = dict(self._counters)
        data = {"updated_at": int(time.time() * 1000), **counters}
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._metrics_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._metrics_path)
        except Exception as exc:
            logger.debug("影子 metrics 写入失败: %s", exc)
