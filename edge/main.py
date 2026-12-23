"""边缘服务入口：串联采集 -> 能量触发 -> KWS/AED -> 加密缓存 -> 事件上报。

CLI：
    python -m edge.main --config edge.yaml                # 常驻（systemd）
    python -m edge.main --config edge.yaml --once         # 处理一个文件后退出
    python -m edge.main --config edge.yaml --once --no-report  # 只跑本地链路，不联网
    python -m edge.main --selftest                        # 自检：配置/密钥/模型/触发/缓存

行为约定：
- 音频链路固定 16 kHz 单声道 float32；能量触发负责切 4 s（默认最长 15 s，可配置）片段；
- 片段先做 KWS 与 AED；命中关键词 -> type=keyword，命中声学类 -> type=acoustic，
  两者都命中时按 keyword 上报并同时携带 kws[] 与 aed[]；
- 无任何识别命中的片段只做加密留档，不上报（事件枚举无 energy，避免无证据事件
  污染中心）；事件 type 只取 api-contract 枚举；
- 声学通道特征（P1-13）：对每个整句估计「电话窄带/手机音质/对讲回声」，命中时把
  tag phone_call 写入事件 meta.acoustic_channel；检测失败/静音/关闭时不写该字段，
  判级侧按纯内容判断（不报错、不阻断）；
- 不调用 LLM、不做语义判断、不访问 center_url 以外地址。
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from . import __version__
from . import acoustic_channel
from .aed import CATEGORY_LABELS_ZH, WINDOW_MS, AedModelError, AudioTaggingEngine
from .cache import Cache, CacheError, CacheKeyError
from .capture import AudioSourceError, make_source
from .config import EdgeConfig, SAMPLE_RATE, load_config
from .kws import KeywordSpotterEngine, KwsModelError
from .asr import AsrEngine
from .emotion import EmotionEngine
from .message_writer import (
    STATUS_DUPLICATE,
    STATUS_WRITTEN,
    MessageWriter,
    build_message_writer,
)
from .reporter import Reporter, build_event, make_event_id
from .trigger import EnergyTrigger, Segment

logger = logging.getLogger(__name__)

PURGE_INTERVAL_S = 3600.0
# 采集运行统计日志周期（秒）：60 s 冒烟测试至少要能看到 1~2 条 queued/dropped 快照
INFERENCE_STATS_INTERVAL_S = 30.0
# 队列满告警限频（秒）：持续丢片段时避免刷爆日志，同时保证首条不丢
DROP_WARN_INTERVAL_S = 10.0
# 停机时等待推理线程收完队列的上限（秒）；超时后记录未处理片段数并放弃剩余
STOP_WORKERS_TIMEOUT_S = 10.0


# ---------- 日志 ----------


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=str(level).upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def _handler(signum: int, _frame: Any) -> None:
        logger.info("收到信号 %s，准备退出", signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):  # 非主线程/受限环境
            pass


# ---------- 单片段处理 ----------


class EdgeService:
    """主循环与单片段处理。

    采集线程：read -> trigger -> submit_segment(入队) -> 继续读块，不做识别；
    推理线程：消费有界队列 -> handle_segment(KWS/AED/缓存/上报)。
    ingest_server 复用本类时直接同步调用 handle_segment（线程局部 _CTX 依赖同线程）。
    """

    def __init__(
        self,
        cfg: EdgeConfig,
        cache: Cache,
        reporter: Reporter,
        kws: KeywordSpotterEngine,
        aed: AudioTaggingEngine,
    ) -> None:
        self.cfg = cfg
        self.cache = cache
        self.reporter = reporter
        self.kws = kws
        self.aed = aed
        # 边缘端推理（2026-12-05，可选）：SenseVoice 实时转写 + 个人基线情绪偏离。
        # 关闭时不加载任何模型；开启后结果随事件上行，中心优先使用（缺省再本地兜底）。
        self.asr = AsrEngine(cfg.asr) if getattr(cfg, "asr", None) and cfg.asr.enabled else None
        self.emotion = (
            EmotionEngine(cfg.emotion, cfg.node_id)
            if getattr(cfg, "emotion", None) and cfg.emotion.enabled
            else None
        )
        # 是否把片段音频随事件上报给中心（中心据此做整句转写）。
        # 默认关闭：边缘只传元数据与事件；打开会增加上行流量。
        env_upload = os.environ.get("WSCF_UPLOAD_AUDIO", "").strip().lower()
        if env_upload:
            self._upload_audio = env_upload in ("1", "true", "yes")
        else:
            self._upload_audio = bool(getattr(self.cfg.reporter, "upload_audio", False))
        self.frame_samples = max(1, int(round(SAMPLE_RATE * cfg.trigger.frame_ms / 1000.0)))
        self.trigger = EnergyTrigger(
            sample_rate=SAMPLE_RATE,
            frame_ms=cfg.trigger.frame_ms,
            pre_roll_s=cfg.trigger.pre_roll_s,
            post_roll_s=cfg.trigger.post_roll_s,
            max_clip_s=cfg.trigger.max_clip_s,
            noise_floor_percentile=cfg.trigger.noise_floor_percentile,
            floor_window_s=cfg.trigger.floor_window_s,
            initial_floor_db=cfg.trigger.initial_floor_db,
            open_db=cfg.trigger.open_db,
            close_db=cfg.trigger.close_db,
            trigger_frames=cfg.trigger.trigger_frames,
            release_frames=cfg.trigger.release_frames,
            silence_abs_db=cfg.trigger.silence_abs_db,
        )
        self.seq = 0
        self.counters: Dict[str, int] = {
            "blocks": 0,
            "segments": 0,
            "events": 0,
            "reported": 0,
            "skipped_no_evidence": 0,
            "clips_cached": 0,
            "segments_queued": 0,
            "segments_dropped": 0,
            "queue_depth": 0,
        }
        self._last_purge = time.monotonic()

        # ---------- 识别线程模型 ----------
        # 采集线程只做 read -> trigger -> 入队；KWS/AED/缓存/上报在推理线程执行，
        # 避免 30~60 s 长片段处理（3.3~8 s）阻塞 arecord 管道丢音频。
        # 队列有界：满时按 inference.drop_policy 丢弃（默认丢最旧）并计数 + 限频告警。
        self._inference = cfg.inference
        # 引擎/缓存/上报器均非线程安全；handle_segment 全程持锁串行。
        # ingest 路径同步调用 handle_segment，因此也共享这把锁。
        self._segment_lock = threading.Lock()
        self._queue_cv = threading.Condition()
        self._segment_queue: "deque[Tuple[Segment, str]]" = deque()
        self._workers: List[threading.Thread] = []
        self._workers_stop = threading.Event()
        self._force_exit = threading.Event()
        self._workers_started = False
        self._workers_alive = 0
        self._last_drop_warn = 0.0
        # 边缘直写实时消息（默认关闭）：整句识别完成、NodeEvent 构造后写中心 PG，
        # 中心只判级。关闭/缺 DSN/缺 psycopg 时是 no-op，不影响识别与上报。
        self.message_writer: MessageWriter = build_message_writer(cfg)

    # ---------- 主循环 ----------

    def run(self, once: bool = False, stop_event: Optional[threading.Event] = None) -> Dict[str, int]:
        stop_event = stop_event or threading.Event()
        if str(self.cfg.audio.source) == "none":
            # 演示/纯节点模式：不做本地回放或采集，节点音频由 wscf-edge-ingest 独立服务接收
            logger.info("audio.source=none：本地采集已禁用，等待节点 HTTP 上传（ingest 服务）")
            try:
                while not stop_event.is_set():
                    time.sleep(0.5)
            finally:
                self.close()
            return dict(self.counters)
        source = make_source(
            self.cfg.audio,
            block_samples=self.frame_samples,
            max_files=1 if once else None,
            loop=False if once else None,
            realtime=False if once else None,
        )
        self.counters["blocks"] = 0
        base_ms = int(time.time() * 1000)
        fed_samples = 0
        last_tick = time.monotonic()
        last_stats = last_tick
        logger.info(
            "开始处理：source=%s once=%s frame=%d 采样 block=%.0f ms center=%s",
            self.cfg.audio.source,
            once,
            self.frame_samples,
            self.frame_samples * 1000.0 / SAMPLE_RATE,
            self.cfg.center_url,
        )
        try:
            for block in source.iter_blocks(stop_event=stop_event):
                if stop_event.is_set():
                    break
                ts_ms = base_ms + int(fed_samples * 1000.0 / SAMPLE_RATE)
                fed_samples += int(block.size)
                self.counters["blocks"] += 1
                label = "mic"
                current_file = getattr(source, "current_file", None)
                if current_file:
                    label = Path(str(current_file)).name
                for segment in self.trigger.feed(block, ts_ms):
                    try:
                        # 采集线程只入队，长片段识别不再阻塞 arecord 管道
                        self.submit_segment(segment, source_label=label)
                    except Exception:  # 单片段异常不退出服务
                        logger.exception("提交片段失败（trigger=%d）", segment.trigger_ms)
                now = time.monotonic()
                if now - last_tick >= 1.0:
                    last_tick = now
                    # 队列启用时由推理线程做周期维护；回退到同步模式时才在采集线程做
                    if not self._workers_started:
                        self.reporter.maybe_flush()
                        self._maybe_purge()
                if now - last_stats >= INFERENCE_STATS_INTERVAL_S:
                    last_stats = now
                    self._log_runtime_stats()
            tail = self.trigger.flush()
            if tail is not None:
                tail_label = "mic"
                current_file = getattr(source, "current_file", None)
                if current_file:
                    tail_label = Path(str(current_file)).name
                try:
                    self.submit_segment(tail, source_label=tail_label)
                except Exception:
                    logger.exception("提交尾部片段失败")
        finally:
            source.close()
            # 先让推理线程收完队列（有限等待），再补发离线事件
            self.stop_workers()
            if self._workers_alive:
                logger.warning("推理线程仍在处理，跳过退出前 outbox 补发以避免并发写")
            else:
                try:
                    self.reporter.flush_outbox()
                except Exception as exc:
                    logger.warning("退出前补发离线事件失败: %s", exc)
            # 最后关闭边缘直写消息连接（推理线程已停止，不会再有写入）
            self.close()
        logger.info(
            "处理结束：blocks=%d segments=%d events=%d reported=%d failed=%d "
            "skipped_no_evidence=%d clips_cached=%d outbox=%d "
            "segments_queued=%d segments_dropped=%d queue_depth=%d segments_unprocessed=%d",
            self.counters["blocks"],
            self.counters["segments"],
            self.counters["events"],
            self.counters["reported"],
            self.reporter.failed,
            self.counters["skipped_no_evidence"],
            self.counters["clips_cached"],
            self.cache.outbox_count,
            self.counters["segments_queued"],
            self.counters["segments_dropped"],
            self.counters["queue_depth"],
            self.counters.get("segments_unprocessed", 0),
        )
        return dict(self.counters)

    # ---------- 识别线程模型（采集与推理解耦） ----------

    def submit_segment(self, segment: Segment, source_label: str = "mic", async_mode: bool = True) -> None:
        """提交一个片段：采集路径默认入队立即返回；ingest 路径必须 async_mode=False 同步执行。

        ingest_server 依赖线程局部 _CTX 在同一线程捕获 kws/aed 命中与上报结果，
        因此 ingest 调用方必须传 async_mode=False（或继续直接调用 handle_segment）。
        """
        if not async_mode or not bool(self._inference.enabled):
            # 回退/ingest：同步执行，调用线程即处理线程
            self.handle_segment(segment, source_label=source_label)
            return

        self.start_workers()
        dropped_old = 0
        rejected_new = False
        with self._queue_cv:
            limit = max(1, int(self._inference.queue_max))
            if len(self._segment_queue) >= limit:
                if str(self._inference.drop_policy) == "newest":
                    # 丢新到的片段（不推荐；默认 oldest）
                    rejected_new = True
                    self.counters["segments_dropped"] += 1
                else:
                    # 默认：先丢最旧，腾出位置后再放入新片段（保留刚发生的事）
                    while len(self._segment_queue) >= limit:
                        self._segment_queue.popleft()
                        dropped_old += 1
                        self.counters["segments_dropped"] += 1
            if not rejected_new:
                self._segment_queue.append((segment, source_label))
                self.counters["segments_queued"] += 1
                self._queue_cv.notify()
            self.counters["queue_depth"] = len(self._segment_queue)
        if dropped_old or rejected_new:
            self._warn_drop()

    def start_workers(self) -> None:
        """按 inference.workers 启动 daemon 推理线程（幂等）。"""
        if not bool(self._inference.enabled):
            return
        with self._queue_cv:
            if self._workers_started:
                return
            self._workers_started = True
            self._workers_stop.clear()
            self._force_exit.clear()
            workers = max(1, int(self._inference.workers))
            for index in range(workers):
                thread = threading.Thread(
                    target=self._inference_loop,
                    name="edge-infer-%d" % (index + 1),
                    daemon=True,
                )
                thread.start()
                self._workers.append(thread)
            logger.info(
                "推理线程已启动：workers=%d queue_max=%d drop_policy=%s（采集线程不再跑 KWS/AED）",
                workers,
                int(self._inference.queue_max),
                self._inference.drop_policy,
            )

    def _inference_loop(self) -> None:
        """推理线程主循环：消费有界队列；任何片段异常都不能让线程退出。"""
        while True:
            if self._force_exit.is_set():
                break
            with self._queue_cv:
                while not self._segment_queue and not self._workers_stop.is_set():
                    self._queue_cv.wait(0.5)
                if self._force_exit.is_set():
                    break
                if self._segment_queue:
                    segment, label = self._segment_queue.popleft()
                    self.counters["queue_depth"] = len(self._segment_queue)
                elif self._workers_stop.is_set():
                    break
                else:  # 等待超时且仍空闲：继续等
                    continue
            try:
                self.handle_segment(segment, source_label=label)
            except Exception:  # 推理线程必须存活：单片段失败只记录
                logger.exception("推理线程处理片段失败（trigger=%d）", segment.trigger_ms)
            self._periodic_housekeeping()

    def _periodic_housekeeping(self) -> None:
        """推理线程空闲/片段间做上报补发与缓存清理；异常不影响线程存活。"""
        try:
            self.reporter.maybe_flush()
        except Exception as exc:
            logger.debug("推理线程补发检查失败: %s", exc)
        try:
            self._maybe_purge()
        except Exception as exc:
            logger.debug("推理线程缓存清理失败: %s", exc)

    def stop_workers(self, timeout_s: float = STOP_WORKERS_TIMEOUT_S) -> int:
        """停机：通知推理线程收完队列并 join；超时则记录未处理片段数。返回残留数。"""
        if not self._workers_started:
            return 0
        with self._queue_cv:
            pending = len(self._segment_queue)
            self._workers_stop.set()
            self._queue_cv.notify_all()
        if pending:
            logger.info("停止推理线程：队列中仍有 %d 个片段，等待收尾（上限 %.1f s）", pending, timeout_s)

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        for thread in list(self._workers):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        alive = [thread for thread in self._workers if thread.is_alive()]
        if alive:
            # 仍在处理长片段：放弃队列剩余，避免阻塞进程退出（threads 是 daemon）
            self._force_exit.set()
            with self._queue_cv:
                self._queue_cv.notify_all()
            for thread in alive:
                thread.join(timeout=1.0)
        with self._queue_cv:
            leftover = len(self._segment_queue)
            self.counters["segments_unprocessed"] = leftover
            self.counters["queue_depth"] = leftover
            self._workers_alive = len([thread for thread in alive if thread.is_alive()])
            self._workers.clear()
            self._workers_started = False
        if leftover or alive:
            logger.warning(
                "推理线程未完全收尾：仍在运行 %d 个、未处理片段 %d 个（segments_dropped=%d）",
                len([thread for thread in alive if thread.is_alive()]),
                leftover,
                self.counters["segments_dropped"],
            )
        else:
            logger.info("推理线程已全部退出，队列已清空（segments_queued=%d segments_dropped=%d）",
                        self.counters["segments_queued"], self.counters["segments_dropped"])
        return leftover

    def _warn_drop(self) -> None:
        """队列满丢片段告警（限频），带累计计数便于现场判断是否持续过载。"""
        now = time.monotonic()
        if now - self._last_drop_warn < DROP_WARN_INTERVAL_S:
            return
        self._last_drop_warn = now
        logger.warning(
            "推理队列已满（queue_max=%d），按 drop_policy=%s 丢弃片段，累计 dropped=%d；"
            "采集线程未被阻塞。若持续出现请调大 inference.queue_max 或排查识别耗时",
            int(self._inference.queue_max),
            self._inference.drop_policy,
            self.counters["segments_dropped"],
        )

    def _log_runtime_stats(self) -> None:
        """周期打印采集/队列快照（60 s 冒烟与现场巡检用）。"""
        logger.info(
            "采集运行：blocks=%d segments=%d queued=%d dropped=%d queue_depth=%d "
            "events=%d reported=%d clips_cached=%d",
            self.counters["blocks"],
            self.counters["segments"],
            self.counters["segments_queued"],
            self.counters["segments_dropped"],
            len(self._segment_queue),
            self.counters["events"],
            self.counters["reported"],
            self.counters["clips_cached"],
        )

    # ---------- 单片段 ----------

    def handle_segment(
        self, segment: Segment, source_label: str = "mic", report: bool = True
    ) -> None:
        """同步处理一个片段（ingest 依赖同线程执行）；全程持锁串行保护引擎。

        report=False 时只做识别与加密落盘、不上报——用于「两级回传」的首传：
        先看 4 秒片段是否命中，命中后由 ingest 请求节点续传，合并后再一次上报。
        """
        with self._segment_lock:
            self._handle_segment_locked(segment, source_label, report=report)

    def _handle_segment_locked(
        self, segment: Segment, source_label: str, report: bool = True
    ) -> None:
        self.counters["segments"] += 1
        logger.info(
            "处理片段：trigger=%d duration=%d ms energy=%.1f dBFS floor=%.1f dBFS extended=%s",
            segment.trigger_ms,
            segment.duration_ms,
            segment.energy_db,
            segment.noise_floor_db,
            segment.extended,
        )
        kws_hits = self.kws.process(segment.samples) if self.cfg.kws.enabled else []
        aed_hits = self.aed.process(segment.samples) if self.cfg.aed.enabled else []

        # 边缘端推理：先转写与情绪，再把结果随事件发给中心（失败只降级，不影响上报）
        edge_text = None
        edge_emotion = None
        if self.asr is not None:
            edge_text = self.asr.transcribe(segment.samples, SAMPLE_RATE)
        if self.emotion is not None:
            edge_emotion = self.emotion.assess(segment.samples, SAMPLE_RATE)

        clip = None
        try:
            clip = self.cache.save_clip(
                segment.samples,
                SAMPLE_RATE,
                self.cfg.box_id,
                segment.trigger_ms,
            )
            self.counters["clips_cached"] += 1
        except CacheError as exc:
            logger.error("片段加密落盘失败（仍尝试上报事件）: %s", exc)

        if kws_hits:
            best_kws = max(kws_hits, key=lambda hit: (hit.conf, -hit.offset_ms))
            event_type = "keyword"
            trigger = best_kws.word
            score = best_kws.conf
        elif aed_hits:
            best_aed = aed_hits[0]
            event_type = "acoustic"
            trigger = best_aed.event
            score = best_aed.conf
        elif self.cfg.ingest.report_all:
            # 演示模式：没有关键词/声学命中也要送中心（中心做情绪检测与实时转写）
            event_type = "segment"
            trigger = "segment"
            score = 0.5
            logger.info("片段无命中，演示模式全量上报（samples=%d）", len(segment.samples))
        else:
            self.counters["skipped_no_evidence"] += 1
            logger.info("片段无 KWS/AED 命中，仅加密留档不上报")
            return

        score = max(0.0, min(1.0, float(score)))
        self.seq += 1
        event_id = make_event_id(self.cfg.box_id, segment.trigger_ms, self.seq)
        clip_ref = clip.clip_ref if clip is not None else self._fallback_clip_ref(segment.trigger_ms)
        meta: Dict[str, Any] = {
            "source": source_label,
            "edge_version": __version__,
            "noise_floor_db": segment.noise_floor_db,
            "frame_db": segment.frame_db,
            "pre_roll_ms": int(round(self.cfg.trigger.pre_roll_s * 1000)),
            "post_roll_ms": int(round(self.cfg.trigger.post_roll_s * 1000)),
            "extended": segment.extended,
            "truncated": segment.truncated,
            "kws_threshold": self.cfg.kws.keywords_threshold,
            "kws_conf_source": "nominal",  # sherpa-onnx 2.0.3 不返回后验分
            "aed_hop_ms": self.cfg.aed.hop_ms,
            "aed_window_ms": WINDOW_MS,
            "aed_min_conf": self.cfg.aed.min_conf,
            "clip_cached": clip is not None,
            # AudioSet Speech 类的最大概率：边缘当"这段到底有没有人声"的判据，
            # 中心用它给情绪计分设门（纯噪声会被 emotion2vec 判成高置信负性）。
            "speech_prob": round(float(getattr(self.aed, "last_speech_prob", 0.0) or 0.0), 3),
            "edge_asr": bool(edge_text),
            "edge_emotion": edge_emotion is not None,
        }
        if aed_hits:
            meta["aed_offsets"] = [
                {"event": hit.event, "offset_ms": int(hit.offset_ms)} for hit in aed_hits
            ]
        # P1-13 声学通道特征：窄带/手机音质/对讲回声 -> acoustic tag phone_call。
        # 只是判级侧的「场景强提示」，不参与定罪；任何异常都不允许影响识别/上报。
        try:
            aed_cfg = getattr(self.cfg, "aed", None)
            channel_cfg = getattr(self.cfg, "acoustic_channel", None)
            channel_hint = acoustic_channel.detect_phone_channel(
                segment.samples,
                SAMPLE_RATE,
                speech_prob=(
                    float(getattr(self.aed, "last_speech_prob", 0.0) or 0.0)
                    if aed_cfg is not None and bool(getattr(aed_cfg, "enabled", False))
                    else None
                ),
                enabled=bool(getattr(channel_cfg, "enabled", True)),
                min_confidence=float(getattr(channel_cfg, "min_confidence", 0.55)),
            )
            channel_payload = acoustic_channel.public_hint(channel_hint)
            if channel_payload:
                meta["acoustic_channel"] = channel_payload
                logger.debug(
                    "声学通道：tag=%s conf=%.2f narrowband=%.2f echo=%.2f",
                    channel_payload.get("tag"),
                    float(channel_payload.get("confidence") or 0.0),
                    float((channel_payload.get("evidence") or {}).get("narrowband") or 0.0),
                    float((channel_payload.get("evidence") or {}).get("intercom_echo") or 0.0),
                )
        except Exception:  # noqa: BLE001 - 通道特征失败绝不能影响识别/上报
            logger.debug("声学通道特征失败（忽略，不影响识别/上报）", exc_info=True)
        event = build_event(
            event_id=event_id,
            ts=segment.trigger_ms,
            node_id=self.cfg.node_id,
            box_id=self.cfg.box_id,
            event_type=event_type,
            trigger=trigger,
            score=score,
            audio={
                "clip_ref": clip_ref,
                "duration_ms": segment.duration_ms,
                "energy_db": segment.energy_db,
            },
            kws=[
                {"word": hit.word, "conf": hit.conf, "offset_ms": int(hit.offset_ms)}
                for hit in kws_hits
            ],
            aed=[{"event": hit.event, "conf": hit.conf} for hit in aed_hits],
            text=edge_text,
            emotion=edge_emotion,
            meta=meta,
        )
        if not report:
            logger.info(
                "片段命中但暂不上报（等待续传合并）：trigger=%s kws=%d aed=%d",
                trigger, len(kws_hits), len(aed_hits),
            )
            return
        self.counters["events"] += 1
        # 整句识别完成、NodeEvent 已构造：先落本地库（public.message/core.transcripts），
        # 再上报中心；写库失败只记日志，绝不影响上报与识别。
        write_status = "error"
        try:
            write_status = self.message_writer.write_event(event)
        except Exception:  # MessageWriter 内部已兜底，这里再防配置/未来实现异常
            logger.exception("边缘直写消息异常（不影响上报）event_id=%s", event_id)
        # 把"边缘是否真的写成"随事件带给中心：written/duplicate=true，其余
        # （skipped/disabled/error/no text）为 false；中心在 false 时兜底写 transcripts。
        # 该键始终存在（含默认关闭时 writer 返回 disabled 的情况）；旧中心忽略它，
        # 新中心在"开关=true + 缺键"时按已写处理，兼容未升级的边缘。
        meta_payload = event.get("meta")
        if isinstance(meta_payload, dict):
            meta_payload["message_written"] = write_status in (STATUS_WRITTEN, STATUS_DUPLICATE)
        logger.info(
            "事件：%s type=%s trigger=%s score=%.2f kws=%d aed=%d clip=%s",
            event_id,
            event_type,
            trigger,
            score,
            len(kws_hits),
            len(aed_hits),
            clip_ref,
        )
        # 中心需要做整句转写时，把片段音频随事件一起带上（默认关闭，
        # 因为弱网下会显著增加流量；由 WSCF_UPLOAD_AUDIO=1 打开）。
        if self._upload_audio:
            from edge.reporter import attach_audio

            attach_audio(event, segment.samples, self.cfg.audio.sample_rate)
            meta_for_log = "audio_uploaded"
        else:
            meta_for_log = "meta_only"
        logger.debug("事件附件模式：%s", meta_for_log)
        if self.reporter.send(event):
            self.counters["reported"] += 1

    def close(self) -> None:
        """退出前收尾：关闭边缘直写消息的数据库连接（幂等，未启用时 no-op）。"""
        writer = getattr(self, "message_writer", None)
        if writer is None:
            return
        try:
            writer.close()
        except Exception as exc:  # 收尾失败不能阻止进程退出
            logger.debug("关闭边缘直写消息失败（忽略）: %s", exc)

    def _fallback_clip_ref(self, ts_ms: int) -> str:
        """缓存写失败时的契约占位 clip_ref（事件仍可上报，meta.clip_cached=false）。"""
        moment = datetime.fromtimestamp(int(ts_ms) / 1000.0)
        safe_box = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in self.cfg.box_id)[:40]
        return "%s/%s/%s_001.wav" % (safe_box or "BOX", moment.strftime("%Y%m%d"), moment.strftime("%H%M%S"))

    def _maybe_purge(self) -> None:
        now = time.monotonic()
        if now - self._last_purge < PURGE_INTERVAL_S:
            return
        self._last_purge = now
        try:
            self.cache.purge_expired()
        except CacheError as exc:
            logger.warning("缓存清理失败: %s", exc)


# ---------- 自检 ----------


def _tone(duration_s: float, freq: float = 440.0, amplitude: float = 0.1) -> np.ndarray:
    t = np.arange(int(round(duration_s * SAMPLE_RATE)), dtype=np.float32) / SAMPLE_RATE
    return (amplitude * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _noise(duration_s: float, rms: float = 0.001, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.normal(0.0, rms, int(round(duration_s * SAMPLE_RATE)))).astype(np.float32)


def _dummy_event(clip_ref: str = "BOX01/20260101/000000_001.wav") -> Dict[str, Any]:
    return build_event(
        event_id="BOX01-1732514046000-0001",
        ts=1732514046000,
        node_id="cell-07-bed-01",
        box_id="BOX01",
        event_type="keyword",
        trigger="救命",
        score=0.8,
        audio={"clip_ref": clip_ref, "duration_ms": 4000, "energy_db": -18.4},
        kws=[{"word": "救命", "conf": 0.8, "offset_ms": 1200}],
        meta={"selftest": True},
    )


def _feed_all(trigger: EnergyTrigger, audio: np.ndarray, base_ms: int) -> List[Segment]:
    """把整段音频按帧喂给触发器，返回所有片段（含 flush 的尾部片段）。"""
    frame = trigger.frame_samples
    segments: List[Segment] = []
    for start in range(0, len(audio), frame):
        block = audio[start : start + frame]
        if block.size < frame:
            block = np.concatenate([block, np.zeros(frame - block.size, dtype=np.float32)])
        segments.extend(trigger.feed(block, base_ms + int(start * 1000.0 / SAMPLE_RATE)))
    tail = trigger.flush()
    if tail is not None:
        segments.append(tail)
    return segments


def _check_trigger() -> str:
    """合成音频验证门限、4 s 片段、短脉冲抑制、默认 15 s 封顶与稳定噪声 0 误触发。"""
    base_ms = 1732514046000

    def quiet(seconds: float, seed: int) -> np.ndarray:
        return _noise(seconds, rms=0.001, seed=seed)

    # 1) 标准触发：安静 -> 1 s 突发 -> 安静，应恰好一个约 4 s 片段
    standard = np.concatenate([quiet(3.0, 11), _tone(1.0), quiet(3.0, 12)]).astype(np.float32)
    segments = _feed_all(EnergyTrigger(), standard, base_ms)
    if len(segments) != 1:
        raise AssertionError("标准音频应触发 1 个片段，实际 %d 个" % len(segments))
    seg = segments[0]
    if not (3900 <= seg.duration_ms <= 4300):
        raise AssertionError("片段应约 4000 ms，实际 %d ms" % seg.duration_ms)
    rel_trigger = seg.trigger_ms - base_ms
    if not (2800 <= rel_trigger <= 4300):
        raise AssertionError("触发时刻异常：相对起点 %d ms" % rel_trigger)

    # 2) 短脉冲抑制：3 帧不触发，4 帧触发（静音按整帧对齐，避免边界帧混入）
    for nframes, expected in ((3, 0), (4, 1)):
        audio = np.concatenate(
            [quiet(2.01, 31), _tone(nframes * 0.03), quiet(2.01, 32)]
        ).astype(np.float32)
        got = len(_feed_all(EnergyTrigger(), audio, base_ms))
        if got != expected:
            raise AssertionError("%d 帧突发应触发 %d 次，实际 %d 次" % (nframes, expected, got))

    # 3) 70 s 持续声：默认 15 s 封顶且只产生一个片段（封顶后抑制重触发）
    long_audio = np.concatenate([quiet(2.01, 41), _tone(70.0), quiet(2.01, 42)]).astype(np.float32)
    capped = _feed_all(EnergyTrigger(), long_audio, base_ms)
    if len(capped) != 1:
        raise AssertionError("70 s 持续声应只产生 1 个片段，实际 %d 个" % len(capped))
    if abs(capped[0].duration_ms - 15000) > 30 or not capped[0].truncated:
        raise AssertionError(
            "默认封顶片段应为 15000 ms 且 truncated=true，实际 %d ms truncated=%s"
            % (capped[0].duration_ms, capped[0].truncated)
        )
    # 3b) 显式配置 max_clip_s=60 的现场仍按 60 s 封顶（配置优先于默认值）
    capped60 = _feed_all(EnergyTrigger(max_clip_s=60.0), long_audio, base_ms)
    if len(capped60) != 1:
        raise AssertionError("显式 60 s 封顶应只产生 1 个片段，实际 %d 个" % len(capped60))
    if abs(capped60[0].duration_ms - 60000) > 30 or not capped60[0].truncated:
        raise AssertionError(
            "显式 60 s 封顶片段应为 60000 ms 且 truncated=true，实际 %d ms truncated=%s"
            % (capped60[0].duration_ms, capped60[0].truncated)
        )

    # 4) 稳定噪声不触发
    if _feed_all(EnergyTrigger(), quiet(8.0, 21), base_ms):
        raise AssertionError("稳定噪声不应触发")

    return (
        "合成验证通过：标准 %.0f ms、3/4 帧门限、默认封顶 %.0f ms（显式 60 s 时 %.0f ms）、"
        "稳定噪声 0 误触发"
        % (seg.duration_ms, capped[0].duration_ms, capped60[0].duration_ms)
    )


def _check_utterance(cfg: EdgeConfig) -> str:
    """合成音频验证连续语音合并：4 s 分片按静音断句、整句时长正确、不逐片产出。"""
    from .utterance import UtteranceBuffer, UtteranceParams

    ic = cfg.ingest
    tr = cfg.trigger
    params = UtteranceParams(
        sample_rate=SAMPLE_RATE,
        frame_ms=int(ic.utterance_frame_ms),
        silence_s=float(ic.utterance_silence_s),
        pre_roll_s=float(ic.utterance_pre_roll_s),
        tail_s=float(ic.utterance_tail_s),
        min_s=float(ic.utterance_min_s),
        max_s=float(ic.utterance_max_s),
        open_db=float(tr.open_db),
        close_db=float(tr.close_db),
        initial_floor_db=float(tr.initial_floor_db),
        noise_floor_percentile=float(tr.noise_floor_percentile),
        floor_window_s=float(tr.floor_window_s),
        trigger_frames=int(tr.trigger_frames),
        highpass_hz=float(ic.highpass_hz) if ic.highpass_enabled else 0.0,
        start_min_db=float(ic.silence_abs_db),
        silence_abs_db=float(tr.silence_abs_db),
    )
    base_ms = 1732514046000
    audio = np.concatenate(
        [
            _noise(2.0, rms=0.001, seed=71),
            _tone(2.0, freq=440.0, amplitude=0.1),
            _noise(4.0, rms=0.001, seed=72),
            _tone(2.0, freq=440.0, amplitude=0.1),
            _noise(6.0, rms=0.001, seed=73),
        ]
    ).astype(np.float32)
    buffer = UtteranceBuffer("selftest", params)
    segments = []
    chunk = int(round(SAMPLE_RATE * 4.0))  # 节点固件每 4 s 传一片
    for start in range(0, audio.size, chunk):
        piece = audio[start : start + chunk]
        ts = base_ms + int(round((start + piece.size) * 1000.0 / SAMPLE_RATE))
        segments.extend(buffer.feed(piece, ts))
    # 4 s 语音间隔 < silence_s（默认 5 s）→ 合并为 1 句；若现场把 silence_s 调到 <4 s 则应切 2 句
    silence_s = float(ic.utterance_silence_s)
    if silence_s > 4.2:
        expected = {1}
    elif silence_s < 3.8:
        expected = {2}
    else:  # 恰好等于语音间隔时断句存在边界竞争，两种都接受
        expected = {1, 2}
    if len(segments) not in expected:
        raise AssertionError(
            "4 s 语音间隔在 silence_s=%.1fs 下应产出 %s 个整句，实际 %d 个"
            % (silence_s, "/".join(str(item) for item in sorted(expected)), len(segments))
        )
    for segment in segments:
        if segment.duration_ms < int(float(ic.utterance_min_s) * 1000.0):
            raise AssertionError("整句短于 min_s：%d ms" % segment.duration_ms)
        if segment.duration_ms > int(float(ic.utterance_max_s) * 1000.0) + 10:
            raise AssertionError("整句超过 max_s：%d ms" % segment.duration_ms)
    total_s = sum(segment.duration_ms for segment in segments) / 1000.0
    return (
        "%d 个整句、合计 %.2fs（安静 %.1fs 断句、最长 %.0fs、高通 %s）"
        % (
            len(segments),
            total_s,
            float(ic.utterance_silence_s),
            float(ic.utterance_max_s),
            ("%.0fHz" % float(ic.highpass_hz)) if ic.highpass_enabled else "关",
        )
    )


def _check_cache(cfg: EdgeConfig) -> str:
    cache = Cache(
        cfg.cache.dir,
        retain_days=cfg.cache.retain_days,
        key_env=cfg.crypto.key_env,
        max_outbox=cfg.reporter.outbox_max,
    )
    audio = _tone(0.4, freq=220.0, amplitude=0.05)
    clip = cache.save_clip(audio, SAMPLE_RATE, cfg.box_id, int(time.time() * 1000))
    try:
        restored, rate = cache.load_clip(clip.clip_ref)
        if rate != SAMPLE_RATE:
            raise AssertionError("片段采样率异常: %s" % rate)
        if abs(len(restored) - len(audio)) > 2:
            raise AssertionError("片段长度不一致: %d vs %d" % (len(restored), len(audio)))
        error = float(np.max(np.abs(restored - audio))) if len(restored) else 0.0
        if error > 0.001:
            raise AssertionError("PCM16 往返误差过大: %.6f" % error)

        event = _dummy_event(clip.clip_ref)
        outbox_path = cache.save_outbox(event)
        items = cache.load_outbox()
        if len(items) != 1 or items[0][1].get("event_id") != event["event_id"]:
            raise AssertionError("outbox 加解密往返失败")
        for path, _event in items:
            cache.delete_outbox(path)
        if outbox_path.exists():
            raise AssertionError("outbox 清理失败")
    finally:
        try:
            cache.delete_clip(clip.clip_ref)
        except CacheError:
            pass
        # 自检失败时也不能把 selftest 事件留在 outbox，否则下次启动会真的上报到中心
        try:
            for path, item in cache.load_outbox():
                if isinstance(item.get("meta"), dict) and item["meta"].get("selftest"):
                    cache.delete_outbox(path)
        except CacheError:
            pass
    return "AES-256-GCM 片段/outbox 加解密正常，clip_ref=%s" % clip.clip_ref


def _build_kws(cfg: EdgeConfig) -> KeywordSpotterEngine:
    return KeywordSpotterEngine(
        model_dir=cfg.kws.model_dir,
        keywords=cfg.kws.keywords,
        model_prefix=cfg.kws.model_prefix,
        int8=cfg.kws.int8,
        provider=cfg.kws.provider,
        num_threads=cfg.kws.num_threads,
        keywords_score=cfg.kws.keywords_score,
        keywords_threshold=cfg.kws.keywords_threshold,
        max_active_paths=cfg.kws.max_active_paths,
        num_trailing_blanks=cfg.kws.num_trailing_blanks,
        default_conf=cfg.kws.default_conf,
        detection_latency_ms=cfg.kws.detection_latency_ms,
        work_dir=cfg.cache.dir,
        enabled=cfg.kws.enabled,
    )


def _build_aed(cfg: EdgeConfig) -> AudioTaggingEngine:
    return AudioTaggingEngine(
        model=cfg.aed.model,
        labels=cfg.aed.labels,
        hop_ms=cfg.aed.hop_ms,
        top_k=cfg.aed.top_k,
        min_conf=cfg.aed.min_conf,
        min_conf_by_category=cfg.aed.min_conf_by_category,
        provider=cfg.aed.provider,
        num_threads=cfg.aed.num_threads,
        max_audio_s=cfg.aed.max_audio_s,
        enabled=cfg.aed.enabled,
    )


def run_selftest(cfg: EdgeConfig) -> int:
    results: List[Tuple[str, str, str]] = []  # (状态, 名称, 说明)
    failures = 0

    def check(name: str, func: Any) -> None:
        nonlocal failures
        try:
            detail = func()
            results.append(("PASS", name, str(detail)))
        except Exception as exc:
            failures += 1
            results.append(("FAIL", name, str(exc)))
            logger.debug("自检失败 %s", name, exc_info=True)

    check("配置", lambda: "center_url=%s node=%s box=%s" % (cfg.center_url, cfg.node_id, cfg.box_id))
    check("加密缓存", lambda: _check_cache(cfg))
    check("能量触发", _check_trigger)
    check("连续语音合并", lambda: _check_utterance(cfg))

    kws: Optional[KeywordSpotterEngine] = None
    aed: Optional[AudioTaggingEngine] = None

    def _kws_check() -> str:
        nonlocal kws
        kws = _build_kws(cfg)
        if not cfg.kws.enabled:
            return "kws.enabled=false，跳过"
        kws.load()
        if len(kws.keywords) < 10:
            logger.warning("关键词仅 %d 条，建议至少 10 条", len(kws.keywords))
        hits = kws.process(np.zeros(SAMPLE_RATE, dtype=np.float32))
        if hits:
            raise AssertionError("静音片段不应有 KWS 命中")
        return "加载成功，关键词 %d 条（%s）" % (len(kws.keywords), "、".join(kws.keywords[:5]) + "…")

    def _aed_check() -> str:
        nonlocal aed
        aed = _build_aed(cfg)
        if not cfg.aed.enabled:
            return "aed.enabled=false，跳过"
        aed.load()
        counts = aed.validate_mapping()
        hits = aed.process(np.zeros(WINDOW_MS * SAMPLE_RATE // 1000, dtype=np.float32))
        if aed.last_error:
            raise AssertionError(aed.last_error)
        if hits:
            raise AssertionError("静音片段不应有 AED 命中")
        mapping = " ".join(
            "%s(%s)=%d类" % (cat, CATEGORY_LABELS_ZH.get(cat, cat), counts.get(cat, 0))
            for cat in counts
        )
        return "加载成功；四类映射 " + mapping

    check("KWS", _kws_check)
    check("AED", _aed_check)

    def _audio_check() -> str:
        if str(cfg.audio.source) != "file":
            return "跳过（mic 模式不在自检中占用采集设备）"
        try:
            source = make_source(
                cfg.audio,
                block_samples=max(1, int(round(SAMPLE_RATE * cfg.trigger.frame_ms / 1000.0))),
                max_files=1,
                loop=False,
                realtime=False,
            )
        except AudioSourceError as exc:
            return "跳过（%s）" % exc
        try:
            block = next(iter(source.iter_blocks()))
        except StopIteration as exc:
            raise AssertionError("音频源未产出任何数据") from exc
        finally:
            source.close()
        if block.dtype != np.float32 or block.ndim != 1:
            raise AssertionError("音频块类型异常: dtype=%s ndim=%d" % (block.dtype, block.ndim))
        if float(np.max(np.abs(block))) > 1.0:
            raise AssertionError("音频块未归一化到 [-1,1]")
        return "首块 %d 采样 float32 单声道，峰值 %.3f" % (block.size, float(np.max(np.abs(block))))

    check("音频输入", _audio_check)

    def _reporter_check() -> str:
        reporter = Reporter(
            cfg.center_url,
            cache=None,
            timeout_s=cfg.reporter.timeout_s,
            retries=1,
            outbox_enabled=False,
            allow_public_ip=cfg.reporter.allow_public_ip,
        )
        _dummy_event()
        return "端点校验通过：%s（自检不发起网络请求）" % reporter.endpoint

    check("上报端点", _reporter_check)

    print("== wscf-edge selftest %s ==" % __version__)
    print("配置: %s" % (cfg.source_path or "<内置默认>"))
    for status, name, detail in results:
        print("[%s] %-8s %s" % (status, name, detail))
    print("SELFTEST %s（%d 项失败）" % ("PASS" if failures == 0 else "FAIL", failures))
    return 0 if failures == 0 else 1


# ---------- CLI ----------


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m edge.main", description="WSCF 边缘推理服务")
    parser.add_argument(
        "--config",
        default=os.environ.get("WSCF_EDGE_CONFIG", "edge.yaml"),
        help="edge.yaml 路径（默认 edge.yaml / WSCF_EDGE_CONFIG）",
    )
    parser.add_argument("--selftest", action="store_true", help="执行自检后退出（不联网）")
    parser.add_argument("--once", action="store_true", help="只处理一个音频文件后退出")
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="不上报中心（只做本地识别与加密缓存，用于离线联调）",
    )
    parser.add_argument("--log-level", default=None, help="覆盖 log.level（DEBUG/INFO/WARNING/ERROR）")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print("配置加载失败: %s" % exc, file=sys.stderr)
        return 2
    _setup_logging(args.log_level or cfg.log.level)
    logger.info("wscf-edge %s 启动，配置 %s", __version__, cfg.source_path or "<内置默认>")
    logger.debug("配置内容: %s", cfg.to_dict())

    if args.selftest:
        return run_selftest(cfg)

    if args.once and str(cfg.audio.source) != "file":
        print("--once 只支持 audio.source=file（当前 %s）；mic 模式请常驻运行" % cfg.audio.source, file=sys.stderr)
        return 2

    cache: Optional[Cache] = None
    reporter: Optional[Reporter] = None
    try:
        cache = Cache(
            cfg.cache.dir,
            retain_days=cfg.cache.retain_days,
            key_env=cfg.crypto.key_env,
            max_outbox=cfg.reporter.outbox_max,
        )
        reporter = Reporter(
            cfg.center_url,
            cache=cache,
            timeout_s=cfg.reporter.timeout_s,
            retries=cfg.reporter.retries,
            backoff_s=cfg.reporter.backoff_s,
            outbox_enabled=cfg.reporter.outbox_enabled,
            flush_interval_s=cfg.reporter.flush_interval_s,
            allow_public_ip=cfg.reporter.allow_public_ip,
            dry_run=args.no_report,
        )
        kws = _build_kws(cfg)
        aed = _build_aed(cfg)
        kws.load()
        aed.load()
        reporter.flush_outbox()
    except (CacheKeyError, CacheError, KwsModelError, AedModelError) as exc:
        logger.error("启动失败: %s", exc)
        print("启动失败: %s" % exc, file=sys.stderr)
        return 2

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)
    service = EdgeService(cfg, cache, reporter, kws, aed)
    try:
        counters = service.run(once=args.once, stop_event=stop_event)
    except AudioSourceError as exc:
        logger.error("音频输入失败: %s", exc)
        print("音频输入失败: %s" % exc, file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        logger.info("收到 KeyboardInterrupt，退出")
        counters = service.counters
    finally:
        service.close()
    logger.info("统计: %s", counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
