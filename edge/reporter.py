"""事件上报：按 api-contract §3.1 构造并 POST 到 {center_url}/v1/events。

职责边界：
- 只访问 center_url（内网中心），不调用任何其他地址、不调用 LLM；
- 上报失败按指数退避重试；网络不可达/5xx 的事件写入加密 outbox（cache 模块），
  网络恢复后按时间顺序补发；4xx 视为不可重试的载荷错误，不入 outbox（避免毒丸）；
- 事件字段构造与校验集中在本模块，main 只传识别结果，避免契约字段散落。

重试语义：attempts = reporter.retries（默认 3 次，含首次）；仅对网络错误、
超时、HTTP 408/425/429/5xx 重试。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from . import __version__
from .config import check_center_url

logger = logging.getLogger(__name__)

# segment：演示模式「边缘什么都放」的无命中片段（center 做情绪/转写用）
EVENT_TYPES = ("keyword", "acoustic", "segment")  # 传感器类事件已删除（2026-12-05）
AED_EVENTS = ("scream", "impact", "glass_break", "metal_scrape")
RETRYABLE_HTTP = frozenset({408, 425, 429})

EVENT_KEYS = (
    "event_id", "ts", "node_id", "box_id", "type", "trigger", "score", "audio",
    "kws", "aed", "meta",
    # 2026-12-05 边缘推理：整句转写文本 + 个人基线偏离结果（契约 §3.1 可选扩展）
    "text", "emotion",
)
#: 边缘情绪块允许的键（与中心 baseline_assessment 同构）
EMOTION_KEYS = (
    "usable", "reason", "deviation", "direction", "label", "level",
    "top_features", "emotion_detail", "baseline_quality", "baseline_sample_count", "source",
)
# 契约 §3.1 的 audio 必选字段 + 可选内嵌音频字段（中心需要转写时由边缘附带）
AUDIO_KEYS = (
    "clip_ref",
    "duration_ms",
    "energy_db",
    "data_b64",
    "audio_format",
    "sample_rate",
    "channels",
)
KWS_KEYS = ("word", "conf", "offset_ms")
AED_KEYS = ("event", "conf")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _to_native(value: Any) -> Any:
    """把 numpy 标量等转换为 JSON 原生类型；不支持的对象直接报错而不是静默丢失。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(key): _to_native(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_native(item) for item in value]
    item = getattr(value, "item", None)
    if callable(item):
        return _to_native(item())
    raise TypeError("事件字段无法 JSON 序列化: %r" % (type(value),))


def validate_event(event: Dict[str, Any]) -> None:
    """按 api-contract §3.1 校验事件；错误信息直接用于排查上报 400。"""
    if not isinstance(event, dict):
        raise ValueError("事件必须是 JSON 对象")
    unknown = [key for key in event if key not in EVENT_KEYS]
    if unknown:
        raise ValueError("事件含契约外顶层字段: %s" % ", ".join(unknown))
    for key in ("event_id", "ts", "node_id", "box_id", "type", "trigger", "score", "audio"):
        if key not in event:
            raise ValueError("事件缺少必填字段: %s" % key)
    if not isinstance(event["event_id"], str) or not event["event_id"].strip():
        raise ValueError("event_id 必须为非空字符串")
    if len(event["event_id"]) > 128:
        raise ValueError("event_id 过长（>128）")
    if not _is_int(event["ts"]) or int(event["ts"]) < 0:
        raise ValueError("ts 必须为非负整数（Unix 毫秒）")
    for key in ("node_id", "box_id"):
        if not isinstance(event[key], str) or not event[key].strip():
            raise ValueError("%s 必须为非空字符串" % key)
    if event["type"] not in EVENT_TYPES:
        raise ValueError("type 必须是 %s 之一，当前 %r" % ("/".join(EVENT_TYPES), event["type"]))
    if not isinstance(event["trigger"], str) or not event["trigger"].strip():
        raise ValueError("trigger 必须为非空字符串")
    if len(event["trigger"]) > 64:
        raise ValueError("trigger 过长（>64）")
    if not _is_number(event["score"]) or not (0.0 <= float(event["score"]) <= 1.0):
        raise ValueError("score 必须在 0.0~1.0 之间")

    if "text" in event:
        if not isinstance(event["text"], str):
            raise ValueError("text 必须是字符串")
        if len(event["text"]) > 2000:
            raise ValueError("text 过长（>2000）")
    if "emotion" in event:
        if not isinstance(event["emotion"], dict):
            raise ValueError("emotion 必须是对象")
        extra = [key for key in event["emotion"] if key not in EMOTION_KEYS]
        if extra:
            raise ValueError("emotion 含契约外字段: %s" % ", ".join(extra))

    audio = event["audio"]
    if not isinstance(audio, dict):
        raise ValueError("audio 必须是对象")
    extra = [key for key in audio if key not in AUDIO_KEYS]
    if extra:
        raise ValueError("audio 含契约外字段: %s" % ", ".join(extra))
    if not isinstance(audio.get("clip_ref"), str) or not audio.get("clip_ref", "").strip():
        raise ValueError("audio.clip_ref 必须为非空字符串")
    if not _is_int(audio.get("duration_ms")) or int(audio["duration_ms"]) < 0:
        raise ValueError("audio.duration_ms 必须为非负整数")
    if not _is_number(audio.get("energy_db")):
        raise ValueError("audio.energy_db 必须为数值（dBFS）")

    kws = event.get("kws")
    if kws is not None:
        if not isinstance(kws, list):
            raise ValueError("kws 必须是数组")
        if len(kws) > 16:
            raise ValueError("kws 条目过多（>16）")
        for item in kws:
            if not isinstance(item, dict):
                raise ValueError("kws 条目必须是对象")
            extra = [key for key in item if key not in KWS_KEYS]
            if extra:
                raise ValueError("kws 条目含契约外字段: %s" % ", ".join(extra))
            if not isinstance(item.get("word"), str) or not item.get("word", "").strip():
                raise ValueError("kws[].word 必须为非空字符串")
            if not _is_number(item.get("conf")) or not (0.0 <= float(item["conf"]) <= 1.0):
                raise ValueError("kws[].conf 必须在 0~1 之间")
            if not _is_int(item.get("offset_ms")) or int(item["offset_ms"]) < 0:
                raise ValueError("kws[].offset_ms 必须为非负整数")

    aed = event.get("aed")
    if aed is not None:
        if not isinstance(aed, list):
            raise ValueError("aed 必须是数组")
        if len(aed) > 4:
            raise ValueError("aed 条目过多（>4）")
        for item in aed:
            if not isinstance(item, dict):
                raise ValueError("aed 条目必须是对象")
            extra = [key for key in item if key not in AED_KEYS]
            if extra:
                raise ValueError("aed 条目含契约外字段: %s" % ", ".join(extra))
            if item.get("event") not in AED_EVENTS:
                raise ValueError("aed[].event 必须是 %s 之一" % "/".join(AED_EVENTS))
            if not _is_number(item.get("conf")) or not (0.0 <= float(item["conf"]) <= 1.0):
                raise ValueError("aed[].conf 必须在 0~1 之间")

    meta = event.get("meta")
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("meta 必须是对象")


def build_event(
    *,
    event_id: str,
    ts: int,
    node_id: str,
    box_id: str,
    event_type: str,
    trigger: str,
    score: float,
    audio: Dict[str, Any],
    kws: Optional[List[Dict[str, Any]]] = None,
    aed: Optional[List[Dict[str, Any]]] = None,
    meta: Optional[Dict[str, Any]] = None,
    text: Optional[str] = None,
    emotion: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造契约事件并做一次校验；空 kws/aed 不写入（契约中为可选字段）。

    text/emotion：边缘端 ASR 与情绪基线偏离的结果（可选）。中心优先使用，
    缺失时回退到中心本地 ASR / 情绪计算。
    """
    event: Dict[str, Any] = {
        "event_id": str(event_id),
        "ts": int(ts),
        "node_id": str(node_id),
        "box_id": str(box_id),
        "type": str(event_type),
        "trigger": str(trigger),
        "score": round(float(score), 3),
        "audio": {
            "clip_ref": str(audio.get("clip_ref", "")),
            "duration_ms": int(audio.get("duration_ms", 0)),
            "energy_db": round(float(audio.get("energy_db", -120.0)), 2),
        },
    }
    if kws:
        event["kws"] = [
            {
                "word": str(item["word"])[:64],
                "conf": round(float(item["conf"]), 3),
                "offset_ms": int(item["offset_ms"]),
            }
            for item in kws
        ]
    if aed:
        event["aed"] = [
            {"event": str(item["event"]), "conf": round(float(item["conf"]), 3)} for item in aed
        ]
    if text:
        event["text"] = str(text)
    if isinstance(emotion, dict) and emotion:
        # 不在这里静默过滤未知键：交给 validate_event 明确报错，避免契约漂移
        event["emotion"] = {str(key): _to_native(value) for key, value in emotion.items()}
    if meta:
        event["meta"] = {str(key): _to_native(value) for key, value in meta.items()}
    event = _to_native(event)
    validate_event(event)
    return event


def attach_audio(event: Dict[str, Any], samples: Any, sample_rate: int = 16000) -> Dict[str, Any]:
    """把片段音频以 WAV(base64) 附到事件上，供中心转写；失败时退化为只传元数据。"""
    import base64
    import io

    try:
        import numpy as np
        import soundfile as sf

        data = np.asarray(samples, dtype=np.float32)
        buf = io.BytesIO()
        sf.write(buf, data, int(sample_rate), format="WAV", subtype="PCM_16")
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as exc:  # noqa: BLE001 - 附件失败不能阻断事件上报
        import logging

        logging.getLogger("edge.reporter").warning("附带音频失败，退化为仅元数据：%s", exc)
        return event

    audio = event.setdefault("audio", {})
    audio["data_b64"] = encoded
    audio["audio_format"] = "wav"
    audio["sample_rate"] = int(sample_rate)
    audio["channels"] = 1
    return event


def make_event_id(box_id: str, ts_ms: int, seq: int) -> str:
    """生成 {box_id}-{ts}-{seq} 形式的事件号（契约建议格式）。"""
    safe_box = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(box_id or "BOX"))[:40] or "BOX"
    return "%s-%d-%04d" % (safe_box, int(ts_ms), int(seq))


def _endpoint(center_url: str, allow_public_ip: bool) -> str:
    check_center_url(center_url, allow_public_ip)
    return str(center_url).rstrip("/") + "/v1/events"


class Reporter:
    """单线程 HTTP 上报器；所有网络访问仅指向 center_url。"""

    def __init__(
        self,
        center_url: str,
        cache: Optional[Any] = None,
        timeout_s: float = 5.0,
        retries: int = 3,
        backoff_s: float = 1.0,
        outbox_enabled: bool = True,
        flush_interval_s: int = 300,
        allow_public_ip: bool = False,
        user_agent: Optional[str] = None,
        dry_run: bool = False,
    ) -> None:
        self.center_url = str(center_url)
        self.endpoint = _endpoint(self.center_url, allow_public_ip)
        self.cache = cache
        self.timeout_s = float(timeout_s)
        self.retries = max(1, int(retries))
        self.backoff_s = max(0.0, float(backoff_s))
        self.outbox_enabled = bool(outbox_enabled and cache is not None)
        self.flush_interval_s = max(0, int(flush_interval_s))
        self.user_agent = user_agent or ("wscf-edge/%s" % __version__)
        self.dry_run = bool(dry_run)  # --no-report：只校验与计数，不发网络、不写 outbox
        self._last_flush = 0.0
        self.delivered = 0
        self.failed = 0
        self.permanent_failures = 0

    # ---------- 发送 ----------

    def send(self, event: Dict[str, Any]) -> bool:
        """上报单个事件；返回是否已送达。失败时网络类错误写入 outbox。"""
        try:
            event = _to_native(dict(event))
            validate_event(event)
        except (TypeError, ValueError) as exc:
            logger.error("事件校验失败，丢弃: %s", exc)
            self.permanent_failures += 1
            return False

        if self.dry_run:
            self.delivered += 1
            logger.info(
                "dry-run 未发送事件: event_id=%s type=%s trigger=%s",
                event.get("event_id"),
                event.get("type"),
                event.get("trigger"),
            )
            return True

        status = self._post_with_retries(event)
        if status == "ok":
            self.delivered += 1
            logger.info(
                "事件已上报: event_id=%s type=%s trigger=%s score=%.2f",
                event.get("event_id"),
                event.get("type"),
                event.get("trigger"),
                float(event.get("score") or 0.0),
            )
            return True
        self.failed += 1
        if status == "permanent":
            self.permanent_failures += 1
            return False
        if self.outbox_enabled and self.cache is not None:
            try:
                self.cache.save_outbox(event)
            except Exception as exc:  # 缓存失败不能让主循环崩溃
                logger.error("事件写入 outbox 失败，本事件丢失: %s", exc)
        return False

    def _post_with_retries(self, event: Dict[str, Any]) -> str:
        status = "retry"
        for attempt in range(1, self.retries + 1):
            status = self._post_once(event)
            if status == "ok" or status == "permanent":
                return status
            if attempt < self.retries:
                delay = min(10.0, self.backoff_s * (2 ** (attempt - 1))) if self.backoff_s else 0.0
                if delay:
                    logger.warning(
                        "上报失败，第 %d/%d 次重试将在 %.1f s 后进行", attempt, self.retries, delay
                    )
                    time.sleep(delay)
        return "retry"

    def _post_once(self, event: Dict[str, Any]) -> str:
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                code = int(response.getcode() or 0)
                body = response.read(4096)
            if 200 <= code < 300:
                logger.debug("中心响应 %d: %s", code, body[:200])
                return "ok"
            logger.warning("中心返回非 2xx: HTTP %d", code)
            return "retry" if code >= 500 or code in RETRYABLE_HTTP else "permanent"
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read(2048)
            except Exception:
                pass
            code = int(exc.code or 0)
            message = body.decode("utf-8", errors="replace")[:300]
            if code >= 500 or code in RETRYABLE_HTTP:
                logger.warning("上报 HTTP %d（可重试）: %s", code, message)
                return "retry"
            logger.error("上报 HTTP %d（不可重试，检查事件结构）: %s", code, message)
            return "permanent"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.warning("上报网络异常（可重试）: %s", exc)
            return "retry"

    # ---------- 断线补发 ----------

    def flush_outbox(self) -> int:
        """尝试补发 outbox；遇到网络错误即停止（保留剩余事件）。返回送达条数。"""
        self._last_flush = time.time()
        if self.dry_run or not self.outbox_enabled or self.cache is None:
            return 0
        delivered = 0
        try:
            items = self.cache.load_outbox()
        except Exception as exc:
            logger.error("读取 outbox 失败: %s", exc)
            return 0
        if items:
            logger.info("尝试补发离线事件 %d 条", len(items))
        for path, event in items:
            try:
                validate_event(event)
            except ValueError as exc:
                logger.error("离线事件结构非法，丢弃 %s: %s", path.name, exc)
                self.cache.delete_outbox(path)
                continue
            status = self._post_once(event)
            if status == "ok":
                self.cache.delete_outbox(path)
                self.delivered += 1
                delivered += 1
                continue
            if status == "permanent":
                logger.error("离线事件被中心拒绝，丢弃 %s", path.name)
                self.permanent_failures += 1
                self.cache.delete_outbox(path)
                continue
            # 网络仍不可用：保留当前及后续事件，等待下个周期
            break
        if delivered:
            logger.info("离线事件补发完成：%d 条", delivered)
        return delivered

    def maybe_flush(self) -> int:
        """按 flush_interval_s 节流补发；主循环每秒调用一次。"""
        if not self.outbox_enabled:
            return 0
        now = time.time()
        if now - self._last_flush < self.flush_interval_s:
            return 0
        return self.flush_outbox()
