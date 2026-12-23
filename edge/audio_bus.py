"""拆分模式音频总线：一次编码、并行分发到 KWS / AED / 中心判级。

职责（plan/服务拆分-接口合同-2026-12-16.md §3.5–§3.7、§4）：
- ingest 断句后把整句音频编码一次（float32 -> PCM16 WAV -> base64），三个下游共用同一份字符串；
- KWS / AED 走合同 §3.5/§3.6 的 {audio_b64, sample_rate, channels, ts_ms, node_id}；
- 同一句音频同时 POST 到 {grading}/v1/audio（§3.7，body 额外带 box_id 与 meta）；
- 三个 POST 在常驻线程池里并行提交，任一目标失败都只写 errors/健康计数，绝不抛给主链路；
- 失败目标进入 cooldown_s 冷却（冷却期内跳过，冷却结束再试一次），避免每一句都等超时。

设计约束：
- 只 import service_http / service_config.ServiceEndpoint，不 import edge.main、
  edge.ingest_server，避免拆分服务之间互相导入形成循环依赖；
- 本模块不加载模型、不读密钥；没有 sherpa-onnx / onnxruntime / cryptography 的环境也能 import。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import service_http
from .service_config import ServiceEndpoint

logger = logging.getLogger(__name__)

#: 合同统一采样率/声道（音频提交接口固定 16 kHz 单声道）
SAMPLE_RATE = 16000
CHANNELS = 1
DEFAULT_COOLDOWN_S = 10.0
DEFAULT_MAX_WORKERS = 3
DEFAULT_ENERGY_DB = -120.0
#: 沿用边缘包版本号（service_http 已 import edge.__version__，这里不重复 import 包本身）
EDGE_VERSION = str(getattr(service_http, "__version__", "unknown"))

#: 服务 id -> 该服务内的音频提交路径（合同 §3.5 / §3.6 / §3.7）
AUDIO_PATHS: Dict[str, str] = {
    "kws": "/v1/kws/audio",
    "aed": "/v1/aed/audio",
    "grading": "/v1/audio",
}
#: 分发目标固定顺序（健康响应与日志都按这个顺序输出，便于 grep）
TARGET_IDS: Tuple[str, ...] = ("kws", "aed", "grading")


def _as_float(value: Any, default: float = 0.0) -> float:
    """尽量把任意值转成 float；bool/非法值回退默认（下游 JSON 不可信）。"""
    if isinstance(value, bool):
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value: Any, default: int = 0) -> int:
    """尽量把任意值转成 int；bool/非法值回退默认。"""
    if isinstance(value, bool):
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _clamp01(value: float) -> float:
    """把概率类字段裁剪到 [0, 1] 并保留 3 位小数。"""
    return round(max(0.0, min(1.0, float(value))), 3)


def _base64_size(audio_b64: str) -> int:
    """由 base64 字符串长度反推原始 WAV 字节数（不重复解码，省 CPU）。"""
    text = str(audio_b64 or "")
    if not text:
        return 0
    padding = text.count("=")
    return max(0, len(text) * 3 // 4 - padding)


def _normalize_hits(data: Optional[Dict[str, Any]], *, kind: str) -> List[Dict[str, Any]]:
    """把下游返回的 hits 规范化为 [{word/event, conf, offset_ms}]，跳过非法项。

    kws 用 word、aed 用 event；conf/offset_ms 缺失或非数值时回退 0，
    下游响应不可信，但也不能因为一条脏数据把整句结果丢掉。
    """
    if not isinstance(data, dict):
        return []
    raw = data.get("hits")
    if not isinstance(raw, list):
        return []
    key = "word" if kind == "kws" else "event"
    hits: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        hits.append(
            {
                key: str(item.get(key) or ""),
                "conf": round(_as_float(item.get("conf"), 0.0), 3),
                "offset_ms": max(0, _as_int(item.get("offset_ms"), 0)),
            }
        )
    return hits


@dataclass
class DispatchResult:
    """一次音频分发的汇总结果（三个目标互相独立，失败只体现在 ok/errors 上）。"""

    kws_hits: List[Dict[str, Any]] = field(default_factory=list)
    aed_hits: List[Dict[str, Any]] = field(default_factory=list)
    kws_ok: bool = False
    aed_ok: bool = False
    grading_ok: bool = False
    grading: Optional[Dict[str, Any]] = None
    speech_prob: float = 0.0
    errors: Dict[str, str] = field(default_factory=dict)
    skipped: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    audio_bytes: int = 0
    #: 本次实际选中的分发目标（默认=全部三个；按 targets 过滤后的快照，供日志/测试核对）
    targets: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        """转成可直接 JSON 序列化的字典（含命中与错误，但不含 audio_b64）。"""
        return {
            "kws_hits": [dict(item) for item in self.kws_hits],
            "aed_hits": [dict(item) for item in self.aed_hits],
            "kws_ok": bool(self.kws_ok),
            "aed_ok": bool(self.aed_ok),
            "grading_ok": bool(self.grading_ok),
            "grading": dict(self.grading) if isinstance(self.grading, dict) else None,
            "speech_prob": round(float(self.speech_prob), 3),
            "errors": dict(self.errors),
            "skipped": list(self.skipped),
            "elapsed_ms": round(float(self.elapsed_ms), 2),
            "audio_bytes": int(self.audio_bytes),
            "targets": list(self.targets),
        }


@dataclass
class _TargetState:
    """单个下游目标的运行状态（只在 AudioBus 内部读写，非线程安全）。"""

    endpoint: ServiceEndpoint
    enabled: bool = True
    last_error: str = ""
    last_ok_ms: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    #: monotonic 秒；0 表示当前不在冷却
    unavailable_until: float = 0.0
    #: 最近一次调用是否成功；None = 还没调用过
    last_ok: Optional[bool] = None


class AudioBus:
    """音频一次编码、并行分发到 KWS / AED / grading，并做失败隔离与冷却。

    线程模型：dispatch 可以由任意线程调用（ingest 的整句收尾线程）；内部用一把锁
    保护目标状态/计数器，三个 HTTP POST 交给常驻 ThreadPoolExecutor 并行执行，
    dispatch 只等响应（每个目标都有 endpoint.timeout_s）后汇总，不会把异常抛给调用方。
    """

    def __init__(
        self,
        *,
        kws: ServiceEndpoint,
        aed: ServiceEndpoint,
        grading: ServiceEndpoint,
        box_id: str,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        """保存三个服务端点并启动常驻分发线程池（不探网络）。"""
        self.box_id = str(box_id or "BOX")
        self.cooldown_s = max(0.0, float(cooldown_s))
        self.max_workers = max(1, int(max_workers))
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix="audio-bus"
        )
        self._lock = threading.Lock()
        self._closed = False
        self._targets: Dict[str, _TargetState] = {
            "kws": _TargetState(endpoint=kws, enabled=bool(kws.enabled)),
            "aed": _TargetState(endpoint=aed, enabled=bool(aed.enabled)),
            "grading": _TargetState(endpoint=grading, enabled=bool(grading.enabled)),
        }
        self._counters: Dict[str, Any] = {
            "dispatches": 0,
            "kws_ok": 0,
            "aed_ok": 0,
            "grading_ok": 0,
            "errors": 0,
            "skipped": 0,
            "last_elapsed_ms": 0.0,
        }
        logger.info(
            "音频总线就绪：kws=%s(enabled=%s) aed=%s(enabled=%s) grading=%s(enabled=%s) "
            "cooldown=%.1fs workers=%d",
            kws.url, bool(kws.enabled), aed.url, bool(aed.enabled), grading.url,
            bool(grading.enabled), self.cooldown_s, self.max_workers,
        )

    # ---------- 分发主链路 ----------

    def dispatch(
        self,
        *,
        samples: Any,
        node_id: str,
        ts_ms: int,
        meta: Optional[Dict[str, Any]] = None,
        clip_ref: str = "",
        duration_ms: int = 0,
        energy_db: float = DEFAULT_ENERGY_DB,
        targets: Optional[Iterable[str]] = None,
    ) -> DispatchResult:
        """编码整句一次并并行分发到 kws/aed/grading；任何失败都只写进返回值。

        samples 为 16 kHz 单声道 float32（numpy 数组）；返回的 kws_hits/aed_hits
        已规范化为 dict 列表，grading 为下游原始响应 dict（失败时 None）。
        本方法绝不抛异常：编码失败、网络失败、线程池关闭都只记录 errors。

        targets：可选分发目标白名单（"kws"/"aed"/"grading" 的任意子集）。
        None（默认）= 全部分发，行为与旧版完全一致；ingest 断句后逐段只发 grading、
        整句只发 kws/aed 时显式传入。未知目标/空列表属于调用方 bug，抛 ValueError。
        """
        started = time.monotonic()
        result = DispatchResult()
        selected = self._select_targets(targets)
        result.targets = selected
        with self._lock:
            closed = self._closed
        if closed:
            result.errors = {name: "音频总线已关闭" for name in TARGET_IDS}
            return self._record_early_failure(result, started)

        try:
            audio_b64 = service_http.encode_wav_b64(samples, SAMPLE_RATE)
        except Exception as exc:  # noqa: BLE001 - 编码失败同样不能打断主链路
            logger.warning("音频编码失败，本句不分发: %s", exc)
            result.errors = {"encode": str(exc) or exc.__class__.__name__}
            return self._record_early_failure(result, started)

        result.audio_bytes = _base64_size(audio_b64)
        node_text = str(node_id or "unknown")
        try:
            ts_value = int(ts_ms)
        except (TypeError, ValueError):
            ts_value = service_http.now_ms()
        # 三个 body 共用同一个 audio_b64 字符串（只编码一次，不重复 base64）
        base_body: Dict[str, Any] = {
            "audio_b64": audio_b64,
            "sample_rate": SAMPLE_RATE,
            "channels": CHANNELS,
            "ts_ms": ts_value,
            "node_id": node_text,
        }
        grading_meta = self._merge_grading_meta(
            node_id=node_text,
            meta=meta,
            clip_ref=clip_ref,
            duration_ms=duration_ms,
            energy_db=energy_db,
        )
        payloads: Dict[str, Dict[str, Any]] = {
            "kws": dict(base_body),
            "aed": dict(base_body),
            "grading": dict(base_body, box_id=self.box_id, meta=grading_meta),
        }

        # ① 冷却/开关判定：冷却期内不提交，直接记 skipped（避免每句都等超时）
        skipped: List[str] = []
        timeout_by_target: Dict[str, float] = {}
        now_monotonic = time.monotonic()
        with self._lock:
            for name in selected:
                target = self._targets[name]
                if not target.enabled:
                    skipped.append(name)
                    continue
                if target.unavailable_until > now_monotonic:
                    skipped.append(name)
                    continue
                timeout_by_target[name] = max(0.1, float(target.endpoint.timeout_s))

        # ② 并行提交；提交失败（线程池已关闭）按该目标调用失败处理
        futures: Dict[str, Future] = {}
        errors: Dict[str, str] = {}
        for name, timeout_s in timeout_by_target.items():
            try:
                futures[name] = self._executor.submit(
                    self._call_target, name, payloads[name], timeout_s
                )
            except Exception as exc:  # noqa: BLE001 - 线程池已关闭等
                errors[name] = "提交分发任务失败: %s" % exc

        # ③ 汇总响应：总等待上限 = 最长单目标超时 + 2 s，超时未返回也算失败
        ok_map: Dict[str, bool] = {name: False for name in TARGET_IDS}
        data_map: Dict[str, Optional[Dict[str, Any]]] = {}
        if futures:
            overall_timeout = max(timeout_by_target.values()) + 2.0
            wait(list(futures.values()), timeout=overall_timeout)
            for name, future in futures.items():
                if not future.done():
                    errors[name] = "等待响应超时（>%.1fs）" % overall_timeout
                    future.cancel()
                    continue
                try:
                    ok, data, message = future.result()
                except Exception as exc:  # noqa: BLE001 - 工作线程异常兜底
                    ok, data, message = False, None, "%s: %s" % (type(exc).__name__, exc)
                if ok:
                    ok_map[name] = True
                    data_map[name] = data or {}
                else:
                    errors[name] = str(message or "调用失败")

        # ④ 解析响应：kws/aed 取 hits，aed 可选 speech_prob，grading 原样保留
        if ok_map["kws"]:
            result.kws_hits = _normalize_hits(data_map.get("kws"), kind="kws")
        if ok_map["aed"]:
            aed_data = data_map.get("aed") or {}
            result.aed_hits = _normalize_hits(aed_data, kind="aed")
            result.speech_prob = _clamp01(_as_float(aed_data.get("speech_prob"), 0.0))
        if ok_map["grading"]:
            grading_data = data_map.get("grading")
            result.grading = grading_data if isinstance(grading_data, dict) else None

        # ⑤ 更新目标状态/冷却与计数器（一次 dispatch 只加一次锁，避免与健康查询互斥过久）
        ok_ts = service_http.now_ms()
        with self._lock:
            for name in selected:
                target = self._targets[name]
                if name in skipped:
                    continue
                if ok_map.get(name):
                    target.last_ok = True
                    target.last_ok_ms = ok_ts
                    target.consecutive_failures = 0
                    target.unavailable_until = 0.0
                    self._counters["%s_ok" % name] = int(self._counters["%s_ok" % name]) + 1
                else:
                    target.last_ok = False
                    target.last_error = str(errors.get(name) or "调用失败")
                    target.failures += 1
                    target.consecutive_failures += 1
                    target.unavailable_until = time.monotonic() + self.cooldown_s
                    self._counters["errors"] = int(self._counters["errors"]) + 1
            self._counters["dispatches"] = int(self._counters["dispatches"]) + 1
            self._counters["skipped"] = int(self._counters["skipped"]) + len(skipped)

        result.kws_ok = bool(ok_map["kws"])
        result.aed_ok = bool(ok_map["aed"])
        result.grading_ok = bool(ok_map["grading"])
        result.errors = errors
        result.skipped = skipped
        result.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        with self._lock:
            self._counters["last_elapsed_ms"] = result.elapsed_ms
        logger.info(
            "音频分发：node=%s bytes=%d dur_ms=%d kws=%s/%d aed=%s/%d grading=%s "
            "skipped=%s errors=%s elapsed_ms=%.1f",
            node_text, result.audio_bytes, _as_int(duration_ms),
            "ok" if result.kws_ok else "fail", len(result.kws_hits),
            "ok" if result.aed_ok else "fail", len(result.aed_hits),
            "ok" if result.grading_ok else "fail",
            ",".join(skipped) or "-", ",".join(sorted(errors)) or "-", result.elapsed_ms,
        )
        return result

    def _select_targets(self, targets: Optional[Iterable[str]]) -> Tuple[str, ...]:
        """规范化分发目标：None=全部三个（旧行为）；未知/空列表抛 ValueError（调用方 bug）。"""
        if targets is None:
            return TARGET_IDS
        requested = {str(item) for item in targets}
        unknown = requested.difference(TARGET_IDS)
        if unknown:
            raise ValueError(
                "未知分发目标: %s（可选: %s）"
                % (",".join(sorted(unknown)), ",".join(TARGET_IDS))
            )
        selected = tuple(name for name in TARGET_IDS if name in requested)
        if not selected:
            raise ValueError("targets 不能为空")
        return selected

    def _call_target(
        self, name: str, payload: Dict[str, Any], timeout_s: float
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """在分发线程池里 POST 一个目标；返回 (是否成功, 响应 dict, 错误描述)。"""
        endpoint = self._targets[name].endpoint
        url = endpoint.url_for(AUDIO_PATHS[name])
        try:
            data = service_http.post_json(url, payload, timeout_s=float(timeout_s))
            if isinstance(data, dict):
                return True, data, ""
            return True, {"data": data}, ""
        except service_http.ServiceCallError as exc:
            return False, None, "%s: %s" % (exc.code, exc)
        except Exception as exc:  # noqa: BLE001 - 任何异常都不影响其它目标
            return False, None, "%s: %s" % (type(exc).__name__, exc)

    def _merge_grading_meta(
        self,
        *,
        node_id: str,
        meta: Optional[Dict[str, Any]],
        clip_ref: str,
        duration_ms: int,
        energy_db: float,
    ) -> Dict[str, Any]:
        """组装 grading /v1/audio 的 meta：基础字段 + 调用方 meta（不丢扩展键）。"""
        merged: Dict[str, Any] = dict(meta or {})
        if clip_ref:
            merged["clip_ref"] = str(clip_ref)
        else:
            merged.setdefault("clip_ref", "")
        if _as_int(duration_ms) > 0:
            merged["duration_ms"] = _as_int(duration_ms)
        else:
            merged.setdefault("duration_ms", 0)
        energy_value = _as_float(energy_db, DEFAULT_ENERGY_DB)
        if energy_value > DEFAULT_ENERGY_DB:
            merged["energy_db"] = round(energy_value, 2)
        else:
            merged.setdefault("energy_db", round(energy_value, 2))
        merged.setdefault("source", "node:%s" % node_id)
        merged["split"] = True
        merged.setdefault("edge_version", EDGE_VERSION)
        return merged

    def _record_early_failure(self, result: DispatchResult, started: float) -> DispatchResult:
        """记录「未真正分发」（总线关闭/编码失败）的 dispatch 计数并返回结果。"""
        result.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        with self._lock:
            self._counters["dispatches"] = int(self._counters["dispatches"]) + 1
            self._counters["errors"] = int(self._counters["errors"]) + max(1, len(result.errors))
            self._counters["last_elapsed_ms"] = result.elapsed_ms
        return result

    # ---------- 状态 / 健康 ----------

    def health(self) -> Dict[str, Any]:
        """返回最近一次 dispatch 的下游状态（不探网络，毫秒级，可放 /health 里）。

        targets.<id>.ok 表示「最近一次调用是否成功」，还没调用过时为 True；
        顶层 ok 表示音频总线整体可用：还没分发时 True，分发过则要求至少一个
        启用的目标最近一次成功（下游全挂不影响 ingest 自身 ready，见合同 §4）。
        """
        now_monotonic = time.monotonic()
        with self._lock:
            targets: Dict[str, Dict[str, Any]] = {}
            for name in TARGET_IDS:
                target = self._targets[name]
                targets[name] = {
                    "url": str(target.endpoint.url),
                    "enabled": bool(target.enabled),
                    "ok": True if target.last_ok is None else bool(target.last_ok),
                    "last_error": str(target.last_error or ""),
                    "last_ok_ms": int(target.last_ok_ms),
                    "failures": int(target.failures),
                    "cooldown_remaining_s": round(
                        max(0.0, float(target.unavailable_until) - now_monotonic), 3
                    ),
                }
            counters = {
                "dispatches": int(self._counters["dispatches"]),
                "kws_ok": int(self._counters["kws_ok"]),
                "aed_ok": int(self._counters["aed_ok"]),
                "grading_ok": int(self._counters["grading_ok"]),
                "errors": int(self._counters["errors"]),
                "skipped": int(self._counters["skipped"]),
                "last_elapsed_ms": round(float(self._counters["last_elapsed_ms"]), 2),
            }
            dispatched = int(self._counters["dispatches"]) > 0
            closed = bool(self._closed)
        any_enabled_ok = any(
            targets[name]["enabled"] and targets[name]["ok"] for name in TARGET_IDS
        )
        if closed:
            ok = False
        else:
            ok = True if not dispatched else bool(any_enabled_ok)
        return {"ok": bool(ok), "targets": targets, "counters": counters}

    def describe(self) -> Dict[str, Any]:
        """配置快照（启动日志/排障用，不含密钥、不探网络）。"""
        with self._lock:
            targets = {
                name: {
                    "id": str(self._targets[name].endpoint.id),
                    "url": str(self._targets[name].endpoint.url),
                    "timeout_s": round(float(self._targets[name].endpoint.timeout_s), 3),
                    "enabled": bool(self._targets[name].enabled),
                }
                for name in TARGET_IDS
            }
            closed = bool(self._closed)
        return {
            "box_id": self.box_id,
            "cooldown_s": self.cooldown_s,
            "max_workers": self.max_workers,
            "closed": closed,
            "targets": targets,
        }

    def close(self) -> None:
        """关闭分发线程池（幂等）；之后的 dispatch 只返回错误、不再发网络。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._executor.shutdown(wait=True, cancel_futures=False)
        except Exception as exc:  # noqa: BLE001 - 关闭阶段的异常不影响退出
            logger.warning("关闭音频总线线程池失败（忽略）: %s", exc)
        logger.info("音频总线已关闭：%s", self.health().get("counters"))
