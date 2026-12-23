"""拆分模式音频入口（ingest，HTTP :8765）：断句 + 并行分发 + 判级上报。

与 legacy 单进程（edge.main / edge.ingest_server）的关系：
- HTTP 处理、来源白名单、连续语音合并（断句）、/admin/* 与 /v1/clips 全部复用
  edge.ingest_server.IngestApp，不改该文件；
- 唯一差异在「整句完成」这一段：本模块 override _handle_inner，不再调用
  EdgeService.handle_segment 做本地 KWS/AED/缓存/逐条上报，而是交给 AudioBus
  把同一句音频一次编码、并行分发到 KWS / AED 服务，同时 POST 到中心 grading
  /v1/audio（合同 §3.5–§3.7、§4）；
- legacy 模式（WSCF_SERVICE_MODE=legacy）下 build_app 直接拒绝启动，继续用原入口；
- 断句优化（合同 §1.3）：整句先按能量帧切成多段；>=2 段时整句只发 KWS/AED 一次
  （保持整句声学检索），每段单独 POST grading /v1/audio（meta 带 segment_id/
  start_ms/duration_ms/parent_duration_ms），一条音频可出多条线索；关闭断句或
  切不出多段时保持旧「整句单段」行为（逐字节不变）。

线程模型：HTTP 请求线程只做解码与入缓冲区；整句识别在 ingest 自带的
"ingest-utterance-finisher" 线程里串行执行，AudioBus 再并行发散到三个下游；
因此节点上传的 200 不会被下游超时拖住（与 legacy 合并路径一致）。
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from . import __version__
from .audio_bus import AudioBus, DispatchResult
from .cache import Cache, CacheError, CacheKeyError
from .config import SAMPLE_RATE, EdgeConfig
from .segmentation import samples_energy_db, split_samples
from .ingest_server import (
    IngestApp,
    _IngestHTTPServer,
    _RequestContext,
    _clip_error,
)
from .service_config import (
    DEFAULT_INGEST_PORT,
    SplitConfig,
    legacy_refusal,
    listen_address,
    load_split_config,
)
from .service_http import setup_logging

logger = logging.getLogger(__name__)

__all__ = ["SplitIngestApp", "SplitEdgeService", "build_app", "create_server", "main"]


class _NoopEngine:
    """split 模式下的空识别引擎：KWS/AED 在独立服务进程里，ingest 不加载模型。"""

    #: 保留与真实引擎同名的只读属性，ingest_server 的实例包装器可直接读取
    enabled = False
    loaded = False
    last_speech_prob = 0.0

    def process(self, samples: Any, start_ms: Optional[int] = None) -> List[Any]:
        """识别在远端服务完成，这里固定返回空命中（保持包装器调用约定）。"""
        del samples, start_ms
        self.last_speech_prob = 0.0
        return []

    def describe(self) -> Dict[str, Any]:
        """自检/健康用的只读描述。"""
        return {"enabled": False, "loaded": False, "mode": "remote-split"}


class _NoopReporter:
    """split 模式下的空上报器：命中随 /v1/audio 一起送判级，不再逐条 /v1/events。"""

    failed = 0
    permanent_failures = 0
    delivered = 0
    outbox_enabled = False

    def send(self, event: Dict[str, Any]) -> bool:
        """不发生网络请求，直接视为已送达（真实上报由 grading 的响应体现）。"""
        del event
        return True

    def flush_outbox(self) -> int:
        """split 模式没有 outbox（判级失败由 AudioBus 冷却/重试策略处理）。"""
        return 0

    def maybe_flush(self) -> int:
        """空实现，保持 Reporter 的调用约定。"""
        return 0

    def health(self) -> Dict[str, Any]:
        """健康响应里的上报器快照（明确标注 noop，避免误判为真实上报器）。"""
        return {
            "mode": "split-noop",
            "delivered": int(self.delivered),
            "failed": int(self.failed),
            "permanent_failures": int(self.permanent_failures),
        }


class SplitEdgeService:
    """split 模式 ingest 的业务替身：只保留 IngestApp 需要的 cfg/cache/counters 接口。

    IngestApp.__init__ 会调用 edge.ingest_server._instrument_service(service)，
    因此必须提供 kws.process / aed.process / reporter.send 三个可包装对象；
    这里用 _NoopEngine / _NoopReporter 占位，识别与上报都不在 ingest 进程内发生。
    """

    def __init__(self, cfg: EdgeConfig, cache: Optional[Cache] = None) -> None:
        """保存配置与可选缓存，初始化计数器与空引擎/空上报器。"""
        self.cfg = cfg
        self.cache = cache
        self.counters: Dict[str, int] = {
            "segments": 0,
            "audio_segments": 0,
            "events": 0,
            "reported": 0,
            "skipped_no_evidence": 0,
            "clips_cached": 0,
        }
        self.kws = _NoopEngine()
        self.aed = _NoopEngine()
        self.reporter = _NoopReporter()
        # IngestApp.health 会读 message_writer，这里显式置 None 表示未启用
        self.message_writer = None


def _grading_failure_reason(result: DispatchResult) -> Optional[str]:
    """把一次分发的 grading 失败翻译成给看板/日志看的可读原因（成功返回 None）。"""
    if result.grading_ok:
        return None
    detail = str(result.errors.get("grading") or "").strip()
    if detail:
        return "判级上报失败：%s" % detail
    if "grading" in result.skipped:
        return "判级服务冷却中或已关闭，本句未上报（音频已按配置本地缓存）"
    return "判级服务未确认接收"


class SplitIngestApp(IngestApp):
    """split 模式 ingest：复用 IngestApp 的接入/断句逻辑，整句完成处改为音频总线分发。"""

    def __init__(
        self,
        cfg: EdgeConfig,
        service: SplitEdgeService,
        bus: AudioBus,
        split: SplitConfig,
        segmentation: Optional[Any] = None,
    ) -> None:
        """初始化基类、保存音频总线与拆分配置，并关闭两级回传。"""
        super().__init__(cfg, service)
        self.bus = bus
        self.split = split
        # 断句参数来自 edge.yaml 的 segmentation 段（缺省用合同默认值），也可构造时显式传入
        self.segmentation = (
            segmentation if segmentation is not None else getattr(cfg, "segmentation", None)
        )
        self._segment_lock = threading.Lock()
        self._last_segmentation: Dict[str, Any] = {
            "count": 0,
            "utterance_ms": 0,
            "segments": [],
        }
        self._split_counters_lock = threading.Lock()
        # split 模式下 KWS/AED 命中判定在独立服务里，ingest 没有本地命中结果，
        # 因此不做「首传 4 s -> 命中后续传」的两级回传（续传合并会把同一句重复判级）
        try:
            self.ingest.continuation_enabled = False
        except Exception:  # noqa: BLE001 - 配置对象被冻结时仅告警，不阻断启动
            logger.warning("无法关闭 ingest.continuation_enabled（split 模式请手工置 false）")
        logger.info(
            "split ingest：两级回传已关闭（continuation_enabled=false）；断句/白名单复用 "
            "ingest_server，整句交给音频总线分发（kws=%s aed=%s grading=%s）",
            split.kws.url, split.aed.url, split.grading.url,
        )
        if self.segmentation is not None:
            logger.info("split ingest 断句参数：%s", self.segmentation.to_dict())

    # ---------- 整句处理：断句 + 分发 + 判级（不调用 handle_segment） ----------

    def _bump_counter(self, key: str, delta: int = 1) -> None:
        """线程安全地累加 split 进程计数（segments/events/reported/clips_cached）。"""
        if delta == 0:
            return
        with self._split_counters_lock:
            self.service.counters[key] = int(self.service.counters.get(key, 0)) + int(delta)

    def _save_clip(self, samples: np.ndarray, ts_ms: int) -> str:
        """整句加密落盘（可选），返回 clip_ref；任何缓存异常都不影响分发/判级。"""
        cache = getattr(self.service, "cache", None)
        if cache is None:
            return ""
        try:
            clip = cache.save_clip(samples, SAMPLE_RATE, self.cfg.box_id, int(ts_ms))
            self._bump_counter("clips_cached")
            return str(getattr(clip, "clip_ref", "") or "")
        except (CacheError, OSError) as exc:
            logger.warning("split ingest 音频落盘失败（不影响分发/判级）: %s", exc)
        except Exception as exc:  # noqa: BLE001 - 缓存问题不能影响主链路
            logger.warning("split ingest 音频落盘异常（不影响分发/判级）: %s", exc)
        return ""

    @staticmethod
    def _parent_start_ms(start_ms: Optional[int], ts_ms: int, duration_ms: int) -> int:
        """整句音频第一个采样点的绝对开始时刻（epoch ms）。"""
        if start_ms is not None:
            return max(0, int(start_ms))
        return max(0, int(ts_ms) - int(duration_ms))

    def _segmentation_config(self) -> Optional[Any]:
        """取断句配置；未配置或 enabled=false 时返回 None（回退整句单段旧行为）。"""
        cfg = getattr(self, "segmentation", None)
        if cfg is None:
            return None
        if not bool(getattr(cfg, "enabled", False)):
            return None
        return cfg

    def _split_utterance(
        self, samples: np.ndarray, node_id: str, ts_ms: int, duration_ms: int
    ) -> List[Any]:
        """整句按能量帧切段；关闭断句/无语音帧/异常时返回空列表（=整句单段）。"""
        cfg = self._segmentation_config()
        if cfg is None or duration_ms <= 0 or samples.size <= 0:
            return []
        try:
            stats: Dict[str, int] = {}
            segments = split_samples(
                samples,
                cfg,
                sample_rate=SAMPLE_RATE,
                node_id=node_id,
                base_ts_ms=int(ts_ms) - int(duration_ms),
                stats=stats,
            )
        except Exception as exc:  # noqa: BLE001 - 断句失败不能让整句丢失
            logger.warning("split ingest 断句失败（本句回退整句单段）: %s", exc)
            return []
        if int(stats.get("dropped_short", 0)) > 0:
            self._bump_counter("segmentation_dropped_short", int(stats["dropped_short"]))
        if len(segments) >= 2:
            logger.info(
                "split 断句：node=%s parent_ms=%d segments=%d cuts(silence=%d max_duration=%d) "
                "dropped_short=%d",
                node_id,
                duration_ms,
                len(segments),
                int(stats.get("silence_cuts", 0)),
                int(stats.get("max_duration_cuts", 0)),
                int(stats.get("dropped_short", 0)),
            )
        return segments

    def _segment_meta(
        self,
        segment: Any,
        *,
        parent_start_ms: int,
        parent_duration_ms: int,
        index: int,
        count: int,
        duration_ms: int,
        energy_db: float,
        cfg: Any,
    ) -> Dict[str, Any]:
        """构造单段 grading meta（段 id/相对起点/时长/父句时长等，合同 §1.3）。"""
        relative_start = max(0, int(segment.start_ms))
        relative_end = max(relative_start, int(segment.end_ms))
        return {
            "segment_id": str(segment.segment_id),
            "segment_index": int(index),
            "segment_count": int(count),
            "segment_start_ms": relative_start,
            "segment_end_ms": relative_end,
            # start_ms 沿用边缘旧口径：该段音频第一个采样点的绝对时刻（epoch ms）
            "start_ms": int(parent_start_ms) + relative_start,
            "duration_ms": int(duration_ms),
            "parent_duration_ms": int(parent_duration_ms),
            "energy_db": round(float(energy_db), 2),
            "segmentation_mode": str(getattr(cfg, "mode", "")),
            "segmentation_reason": str(getattr(segment, "reason", "")),
        }

    def _dispatch(
        self,
        *,
        samples: np.ndarray,
        node_id: str,
        ts_ms: int,
        meta: Dict[str, Any],
        clip_ref: str,
        duration_ms: int,
        energy_db: float,
        targets: Optional[Tuple[str, ...]] = None,
    ) -> DispatchResult:
        """调用音频总线；targets=None 时保持旧的「全部分发」行为不变。"""
        kwargs: Dict[str, Any] = {
            "samples": samples,
            "node_id": node_id,
            "ts_ms": int(ts_ms),
            "meta": meta,
            "clip_ref": clip_ref,
            "duration_ms": int(duration_ms),
            "energy_db": float(energy_db),
        }
        if targets is not None:
            kwargs["targets"] = tuple(targets)
        return self.bus.dispatch(**kwargs)

    @staticmethod
    def _segment_slice(samples: np.ndarray, segment: Any) -> np.ndarray:
        """按段的相对毫秒边界裁剪采样（段音频，供 grading 逐段判级）。"""
        total = int(samples.size)
        start = max(0, min(total, int(round(int(segment.start_ms) * SAMPLE_RATE / 1000.0))))
        end = max(start, min(total, int(round(int(segment.end_ms) * SAMPLE_RATE / 1000.0))))
        return np.ascontiguousarray(samples[start:end], dtype=np.float32)

    @staticmethod
    def _pick_action(kws_hits: List[Dict[str, Any]], aed_hits: List[Dict[str, Any]]) -> str:
        """按命中类型给出响应 action（与旧实现一致）。"""
        if kws_hits:
            return "keyword"
        if aed_hits:
            return "acoustic"
        return "segment"

    def _record_segmentation(self, segments: List[Any], duration_ms: int) -> None:
        """记录最近一次整句的断句结果（/health 排障用；只存段元数据，不含音频）。"""
        items = list(segments or [])
        self._bump_counter("audio_segments", len(items))
        payload = {
            "count": len(items),
            "utterance_ms": int(duration_ms),
            "segments": [
                {
                    "segment_id": str(getattr(item, "segment_id", "")),
                    "start_ms": int(getattr(item, "start_ms", 0)),
                    "end_ms": int(getattr(item, "end_ms", 0)),
                    "reason": str(getattr(item, "reason", "")),
                }
                for item in items
            ],
        }
        with self._segment_lock:
            self._last_segmentation = payload

    def _handle_inner(
        self,
        *,
        node_id: str,
        samples: np.ndarray,
        ts_ms: int,
        energy_db: float,
        meta: Dict[str, Any],
        extended: bool,
        source_label: str,
        report: bool = True,
        kws_window: Optional[np.ndarray] = None,
        kws_offset_shift: int = 0,
        start_ms: Optional[int] = None,
        noise_floor_db: Optional[float] = None,
        truncated: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int, _RequestContext]:
        """把一整句音频交给音频总线：本地落盘（可选）-> 断句 -> 并行分发 -> 更新计数/上下文。

        断句开启（cfg.segmentation.enabled，默认 true）且整句切出 >=2 段时：
        - 整句只分发 kws/aed 一次（保持整句声学检索，不重复出事件）；
        - 每段单独 POST grading /v1/audio（targets=("grading",)），一条音频出多条线索；
        - 每段 meta 带 segment_id/start_ms/duration_ms/parent_duration_ms 等。
        关闭断句、切不出多段或断句异常时整句单段分发，行为与旧版逐字节一致。
        """
        del report, kws_window, kws_offset_shift  # 保留签名兼容，split 模式不使用
        duration_ms = int(round(samples.size * 1000.0 / float(SAMPLE_RATE)))
        clip_ref = self._save_clip(samples, int(ts_ms))

        merged_meta: Dict[str, Any] = dict(meta or {})
        merged_meta["clip_ref"] = clip_ref
        merged_meta["duration_ms"] = duration_ms
        merged_meta["energy_db"] = round(float(energy_db), 2)
        merged_meta["extended"] = bool(extended)
        merged_meta["truncated"] = bool(truncated)
        merged_meta["source"] = str(source_label or ("node:%s" % node_id))
        merged_meta["edge_version"] = str(__version__)
        if start_ms is not None:
            merged_meta.setdefault("start_ms", max(0, int(start_ms)))
        if noise_floor_db is not None:
            merged_meta.setdefault("noise_floor_db", round(float(noise_floor_db), 2))

        parent_start_ms = self._parent_start_ms(start_ms, int(ts_ms), duration_ms)
        cfg = self._segmentation_config()
        segments = self._split_utterance(samples, node_id, int(ts_ms), duration_ms)
        self._record_segmentation(segments, duration_ms)

        if len(segments) <= 1:
            # 单段/无段：整句只分发一次（与旧行为逐字节一致），仅补 segment 元数据
            single_meta = dict(merged_meta)
            if segments:
                segment = segments[0]
                single_meta.update(
                    self._segment_meta(
                        segment,
                        parent_start_ms=parent_start_ms,
                        parent_duration_ms=duration_ms,
                        index=0,
                        count=1,
                        duration_ms=duration_ms,
                        energy_db=float(energy_db),
                        cfg=cfg,
                    )
                )
                # 单段时整句音频就是这一段的音频：相对边界就是 [0, duration]
                single_meta["segment_start_ms"] = 0
                single_meta["segment_end_ms"] = duration_ms
            elif cfg is not None:
                single_meta["segmentation_enabled"] = True
                single_meta["segment_count"] = 0
                single_meta["segmentation_fallback"] = "no_speech_frames"
            result = self._dispatch(
                samples=samples,
                node_id=node_id,
                ts_ms=int(ts_ms),
                meta=single_meta,
                clip_ref=clip_ref,
                duration_ms=duration_ms,
                energy_db=float(energy_db),
            )
            kws_hits = [dict(item) for item in result.kws_hits]
            aed_hits = [dict(item) for item in result.aed_hits]
            events_delta = 1 if (kws_hits or aed_hits) else 0
            reported_delta = 1 if result.grading_ok else 0
            self._bump_counter("segments")
            self._bump_counter("events", events_delta)
            self._bump_counter("reported", reported_delta)
            ctx = _RequestContext(
                node_id=str(node_id),
                meta=single_meta,
                report_all=bool(self.ingest.report_all),
            )
            ctx.kws_hits = list(kws_hits)
            ctx.aed_hits = list(aed_hits)
            ctx.speech_prob = round(float(result.speech_prob), 3)
            ctx.reported = bool(result.grading_ok)
            ctx.reporter_error = _grading_failure_reason(result)
            ctx.action = self._pick_action(kws_hits, aed_hits)
            logger.info(
                "split 整句完成：node=%s dur_ms=%d clip=%s segments=%d kws=%d aed=%d "
                "grading=%s skipped=%s elapsed_ms=%.1f",
                node_id,
                duration_ms,
                clip_ref or "-",
                1 if segments else 0,
                len(kws_hits),
                len(aed_hits),
                "ok" if result.grading_ok else "fail",
                ",".join(result.skipped) or "-",
                float(result.elapsed_ms),
            )
            return kws_hits, aed_hits, events_delta, reported_delta, ctx

        # 多段：整句 -> kws/aed 一次；逐段 -> grading（一条音频可出多条线索）
        parent_meta = dict(merged_meta)
        parent_meta["segmented"] = True
        parent_meta["segment_count"] = len(segments)
        parent_meta["parent_duration_ms"] = duration_ms
        parent_result = self._dispatch(
            samples=samples,
            node_id=node_id,
            ts_ms=int(ts_ms),
            meta=parent_meta,
            clip_ref=clip_ref,
            duration_ms=duration_ms,
            energy_db=float(energy_db),
            targets=("kws", "aed"),
        )
        kws_hits = [dict(item) for item in parent_result.kws_hits]
        aed_hits = [dict(item) for item in parent_result.aed_hits]
        seg_results: List[DispatchResult] = []
        seg_durations: List[int] = []
        for index, segment in enumerate(segments):
            seg_samples = self._segment_slice(samples, segment)
            if seg_samples.size <= 0:
                logger.warning(
                    "split 分段为空，跳过：node=%s segment=%s", node_id, segment.segment_id
                )
                continue
            seg_duration = int(round(seg_samples.size * 1000.0 / float(SAMPLE_RATE)))
            seg_energy = samples_energy_db(seg_samples)
            seg_meta = dict(merged_meta)
            seg_meta.update(
                self._segment_meta(
                    segment,
                    parent_start_ms=parent_start_ms,
                    parent_duration_ms=duration_ms,
                    index=index,
                    count=len(segments),
                    duration_ms=seg_duration,
                    energy_db=seg_energy,
                    cfg=cfg,
                )
            )
            result = self._dispatch(
                samples=seg_samples,
                node_id=node_id,
                ts_ms=parent_start_ms + max(0, int(segment.end_ms)),
                meta=seg_meta,
                clip_ref=clip_ref,
                duration_ms=seg_duration,
                energy_db=seg_energy,
                targets=("grading",),
            )
            seg_results.append(result)
            seg_durations.append(seg_duration)
            logger.info(
                "split 分段派发：node=%s seg=%d/%d id=%s start_ms=%d dur_ms=%d parent_ms=%d "
                "grading=%s skipped=%s elapsed_ms=%.1f",
                node_id,
                index + 1,
                len(segments),
                segment.segment_id,
                int(seg_meta["start_ms"]),
                seg_duration,
                duration_ms,
                "ok" if result.grading_ok else "fail",
                ",".join(result.skipped) or "-",
                float(result.elapsed_ms),
            )

        events_delta = 1 if (kws_hits or aed_hits) else 0
        reported_delta = sum(1 for item in seg_results if item.grading_ok)
        self._bump_counter("segments", len(seg_results))
        self._bump_counter("events", events_delta)
        self._bump_counter("reported", reported_delta)
        self._bump_counter("segmentation_multi")
        ctx = _RequestContext(
            node_id=str(node_id),
            meta=parent_meta,
            report_all=bool(self.ingest.report_all),
        )
        ctx.kws_hits = list(kws_hits)
        ctx.aed_hits = list(aed_hits)
        ctx.speech_prob = round(float(parent_result.speech_prob), 3)
        ctx.reported = bool(seg_results) and all(item.grading_ok for item in seg_results)
        if not ctx.reported:
            for item in seg_results:
                reason = _grading_failure_reason(item)
                if reason:
                    ctx.reporter_error = reason
                    break
        ctx.action = self._pick_action(kws_hits, aed_hits)
        logger.info(
            "split 整句完成（断句）：node=%s parent_ms=%d segments=%d durs=%s kws=%d aed=%d "
            "grading_ok=%d/%d elapsed_ms=%.1f",
            node_id,
            duration_ms,
            len(segments),
            ",".join(str(value) for value in seg_durations),
            len(kws_hits),
            len(aed_hits),
            reported_delta,
            len(seg_results),
            float(parent_result.elapsed_ms),
        )
        return kws_hits, aed_hits, events_delta, reported_delta, ctx

    # ---------- 健康 / 片段回听 / 退出 ----------

    def health(self) -> Dict[str, Any]:
        """合同 §3.1 健康响应 + 下游总线/拆分配置/缓存开关（不探网络）。

        ready 只表示 ingest 自己能收音频，不因 kws/aed/grading 挂掉而变 false
        （合同 §4：下游失败不影响主链路；降级信息在 data.downstream 里）。
        """
        base = super().health()
        data: Dict[str, Any] = dict(base.get("data") or {})
        data["downstream"] = self.bus.health()
        data["split"] = self.split.to_dict()
        data["cache_enabled"] = bool(getattr(self.service, "cache", None) is not None)
        data["segmentation"] = (
            self.segmentation.to_dict() if self.segmentation is not None else None
        )
        with self._segment_lock:
            snapshot = dict(self._last_segmentation)
            snapshot["segments"] = [
                dict(item) for item in self._last_segmentation.get("segments", [])
            ]
        data["last_segmentation"] = snapshot
        data["audio_segments"] = int(self.service.counters.get("audio_segments", 0))
        return {
            "ok": True,
            "ready": True,
            "model_loaded": False,
            "version": str(__version__),
            "service": "ingest",
            "status": "ok",
            "data": data,
            "error": None,
        }

    def handle_clip(
        self, clip_ref: str, client_ip: str, token: Optional[str]
    ) -> Tuple[int, bytes, Dict[str, str]]:
        """GET /v1/clips/<clip_ref>：没有加密缓存时统一返回 404 E_CLIP_NOT_FOUND。"""
        if getattr(self.service, "cache", None) is None:
            logger.info("split ingest 未启用缓存，拒绝片段回听 clip_ref=%r", clip_ref)
            return _clip_error("E_CLIP_NOT_FOUND")
        return super().handle_clip(clip_ref, client_ip, token)

    def stop(self) -> None:
        """先停基类（收尾线程/缓冲 flush），再关闭音频总线；可重复调用。"""
        try:
            super().stop()
        finally:
            bus = getattr(self, "bus", None)
            if bus is not None:
                try:
                    bus.close()
                except Exception as exc:  # noqa: BLE001 - 退出阶段异常只告警
                    logger.warning("关闭音频总线失败（忽略）: %s", exc)


def _build_cache(cfg: EdgeConfig) -> Optional[Cache]:
    """按 legacy ingest 的规则建 AES-GCM 缓存；密钥/依赖缺失时自动降级为 None。

    本机可能没有 cryptography（或没配 WSCF_CACHE_KEY）：split ingest 允许
    只存不判以外的模式启动，缓存不可用时 clip_ref 为空、/v1/clips 返回 404。
    """
    try:
        cache = Cache(
            cfg.cache.dir,
            retain_days=cfg.cache.retain_days,
            key_env=cfg.crypto.key_env,
            max_outbox=cfg.reporter.outbox_max,
        )
    except (CacheKeyError, CacheError) as exc:
        logger.warning("加密缓存不可用（split ingest 自动降级为不落盘）: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 - 启动不能因缓存意外错误失败
        logger.warning("加密缓存初始化异常（split ingest 自动降级为不落盘）: %s", exc)
        return None
    logger.info(
        "加密缓存就绪：dir=%s retain_days=%d", cfg.cache.dir, cfg.cache.retain_days
    )
    return cache


def build_app(
    config_path: Optional[str] = None,
    *,
    kws_url: Optional[str] = None,
    aed_url: Optional[str] = None,
    grading_url: Optional[str] = None,
    kws_enabled: Optional[bool] = None,
    aed_enabled: Optional[bool] = None,
    enable_cache: Optional[bool] = None,
) -> SplitIngestApp:
    """构建 split 模式 ingest 应用（配置 + 可选缓存 + 音频总线 + HTTP 业务层）。

    legacy 模式下抛 RuntimeError(legacy_refusal("ingest"))，由 main 打印并返回 2。
    enable_cache=None 表示默认开启，缓存建不起来（缺 cryptography/密钥）时自动降级。
    """
    split = load_split_config(
        config_path,
        kws_url=kws_url,
        aed_url=aed_url,
        grading_url=grading_url,
        kws_enabled=kws_enabled,
        aed_enabled=aed_enabled,
    )
    if split.legacy:
        raise RuntimeError(legacy_refusal("ingest"))
    cfg = split.raw_edge_config
    if cfg is None:  # 正常不会发生（load_split_config 总会带上），防御性兜底
        from .config import load_config

        cfg = load_config(config_path)
    use_cache = True if enable_cache is None else bool(enable_cache)
    cache = _build_cache(cfg) if use_cache else None
    service = SplitEdgeService(cfg, cache)
    bus = AudioBus(
        kws=split.kws,
        aed=split.aed,
        grading=split.grading,
        box_id=str(cfg.box_id),
    )
    return SplitIngestApp(cfg, service, bus, split)


def create_server(
    app: SplitIngestApp, host: str = "0.0.0.0", port: int = DEFAULT_INGEST_PORT
) -> _IngestHTTPServer:
    """绑定监听并返回复用 ingest_server HTTP 处理的服务器（构造即监听）。"""
    return _IngestHTTPServer((str(host), int(port)), app)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数：配置、监听地址、下游地址/开关与日志级别。"""
    parser = argparse.ArgumentParser(
        prog="python -m edge.ingest_service",
        description="WSCF 拆分模式音频入口（ingest）：/v1/node/audio + 断句 + 分发",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="edge.yaml 路径（默认 edge.yaml / WSCF_EDGE_CONFIG，缺省用内置默认配置）",
    )
    parser.add_argument("--host", default=None, help="覆盖 listen_address(ingest) 监听地址")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口（默认 8765）")
    parser.add_argument("--kws-url", default=None, help="覆盖 KWS 服务地址（WSCF_KWS_URL）")
    parser.add_argument("--aed-url", default=None, help="覆盖 AED 服务地址（WSCF_AED_URL）")
    parser.add_argument(
        "--grading-url", default=None, help="覆盖判级服务地址（WSCF_GRADING_URL）"
    )
    parser.add_argument("--no-kws", action="store_true", help="关闭 KWS 分发（不启动 KWS 服务时用）")
    parser.add_argument("--no-aed", action="store_true", help="关闭 AED 分发（不启动 AED 服务时用）")
    parser.add_argument(
        "--no-cache", action="store_true", help="不建加密缓存（无 cryptography/密钥时用）"
    )
    parser.add_argument("--log-level", default=None, help="日志级别（DEBUG/INFO/WARNING/...）")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """服务入口：构建 split ingest、绑定端口并常驻；legacy/绑定失败返回 2。"""
    args = _parse_args(argv)
    setup_logging(args.log_level or "INFO")
    try:
        app = build_app(
            args.config,
            kws_url=args.kws_url,
            aed_url=args.aed_url,
            grading_url=args.grading_url,
            kws_enabled=False if args.no_kws else None,
            aed_enabled=False if args.no_aed else None,
            enable_cache=False if args.no_cache else None,
        )
    except RuntimeError as exc:
        # legacy 模式拒绝启动（build_app 抛 legacy_refusal），也兜底配置/依赖致命错误
        logger.error("%s", exc)
        print(str(exc), file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError) as exc:
        logger.error("配置加载失败: %s", exc)
        print("配置加载失败: %s" % exc, file=sys.stderr)
        return 2
    cfg = app.cfg
    if args.log_level is None:
        # --log-level 未显式指定时跟随 edge.yaml 的 log.level（非法值回退 INFO）
        logging.getLogger().setLevel(
            getattr(logging, str(cfg.log.level or "INFO").upper(), logging.INFO)
        )

    default_host, default_port = listen_address(
        "ingest", cfg.ingest.host, int(cfg.ingest.port or DEFAULT_INGEST_PORT)
    )
    host = str(args.host if args.host is not None else default_host)
    port = int(args.port if args.port is not None else default_port)

    app.start()
    try:
        server = create_server(app, host=host, port=port)
    except OSError as exc:
        logger.error("绑定 %s:%d 失败: %s", host, port, exc)
        print(
            "绑定 %s:%d 失败: %s（检查端口占用：ss -lntp | grep %d）" % (host, port, exc, port),
            file=sys.stderr,
        )
        app.stop()
        return 2

    split = app.split
    logger.info(
        "wscf-edge-ingest(split) %s 启动，配置 %s",
        __version__, cfg.source_path or "<内置默认>",
    )
    logger.info(
        "监听 http://%s:%d/v1/node/audio（健康检查 GET /health；片段回听 /v1/clips/<clip_ref>）",
        host, port,
    )
    logger.info(
        "下游服务：kws=%s(enabled=%s) aed=%s(enabled=%s) grading=%s(enabled=%s)",
        split.kws.url, bool(split.kws.enabled),
        split.aed.url, bool(split.aed.enabled),
        split.grading.url, bool(split.grading.enabled),
    )
    logger.info(
        "加密缓存：%s",
        ("开（dir=%s）" % cfg.cache.dir)
        if getattr(app.service, "cache", None) is not None
        else "关（不落盘，meta.clip_ref 为空，/v1/clips 返回 404；缺 cryptography/密钥时会自动降级）",
    )
    logger.info("音频总线：%s", app.bus.describe())
    seg_cfg = getattr(cfg, "segmentation", None)
    if seg_cfg is not None:
        logger.info(
            "断句：enabled=%s min_speech=%.1fs min_silence=%.1fs max_segment=%.1fs "
            "max_chars=%d mode=%s silence_db=%.1fdBFS",
            bool(seg_cfg.enabled),
            float(seg_cfg.min_speech_s),
            float(seg_cfg.min_silence_s),
            float(seg_cfg.max_segment_s),
            int(seg_cfg.max_chars),
            str(seg_cfg.mode),
            float(seg_cfg.silence_db),
        )

    def _stop(signum: int, _frame: Any) -> None:
        """收到 SIGINT/SIGTERM 时在独立线程中优雅关闭 serve_forever。"""
        logger.info("收到信号 %s，准备退出", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # 非主线程/受限环境
            pass

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("收到 KeyboardInterrupt，退出")
    finally:
        try:
            app.stop()
        except Exception as exc:  # noqa: BLE001 - 收尾失败不能阻止进程退出
            logger.warning("退出前收尾失败: %s", exc)
        try:
            server.server_close()
        except Exception as exc:  # noqa: BLE001 - 关闭监听失败只告警
            logger.warning("关闭监听失败: %s", exc)
    logger.info("拆分模式 ingest 服务退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
