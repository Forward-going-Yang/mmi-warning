"""连续语音合并：节点 4 秒分片 -> 整句（per-node VAD + 能量触发）。

背景：节点固件 STREAM_MODE=1 每 4 秒上传一片到边缘。若边缘逐片做 KWS/AED/上报，
中心的 ASR 会被 4 秒边界切断，同一句话被拆成多条转写；安静时的碎片还会白占带宽和
中心算力。本模块在“每个节点”维度维护一个 UtteranceBuffer：

1. 节点 PCM 先做轻量高通（默认 80 Hz，可配置/可关，不做重降噪）；
2. 按固定帧长（默认 30 ms）喂 EnergyTrigger（双门限 + 预录环形缓冲，复用
   edge/trigger.py，不重复实现门限算法）；
3. 有声就继续累积，连续安静 utterance_silence_s 秒（默认 1.5 s）才收尾；最长
   utterance_max_s（默认 30 s，安全上限）由 EnergyTrigger 封顶并标 truncated；
   起始帧还要高于绝对门限 start_min_db（由 ingest.silence_abs_db 映射，默认
   -35 dBFS），远处/低能量音源不会开启新句子；片段进行中帧 RMS 低于绝对静音门限
   silence_abs_db（由 trigger.silence_abs_db 映射，默认 -40 dBFS）时，无论噪声地板
   如何都计入连续安静帧，房间持续低位噪声下也能按时收尾；
4. 收尾得到“合并后的 Segment”：去掉尾部多余静音（保留 utterance_tail_s 余量）、
   过短的碎片（< utterance_min_s）直接丢弃，再交给
   edge.main.EdgeService.handle_segment 走既有 KWS/AED/加密缓存/上报链路；
5. 节点断流或服务退出时由调用方 flush，把进行中的半句也交出去，避免丢事件。

本模块只做切分、缓存与轻量滤波，不做识别或语义判断；线程安全由内部
threading.Lock 保证（HTTP 请求线程与断流清扫线程会并发访问同一节点的缓冲区）。
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

import numpy as np

from .trigger import EnergyTrigger, Segment

logger = logging.getLogger(__name__)

_DB_FLOOR = -120.0
_EPS = 1e-8


@dataclass
class UtteranceParams:
    """连续语音合并参数（由 edge.config.IngestConfig / TriggerConfig 组装）。"""

    sample_rate: int = 16000
    frame_ms: int = 30
    silence_s: float = 1.5      # 连续安静多久算一句结束
    pre_roll_s: float = 0.8     # 句首回听（0.5~1 s）
    tail_s: float = 0.5         # 上报音频保留的句尾静音（只影响音频长度，不影响断句）
    min_s: float = 1.0          # 短于该时长的碎片丢弃
    max_s: float = 30.0         # 单句安全上限（EnergyTrigger max_clip_s）
    open_db: float = 12.0       # 触发门限 = 噪声地板 + open_db
    close_db: float = 6.0       # 释放门限 = 噪声地板 + close_db（必须 < open_db）
    initial_floor_db: float = -55.0
    noise_floor_percentile: float = 20.0
    floor_window_s: float = 5.0
    trigger_frames: int = 4
    highpass_hz: float = 80.0   # 轻量高通截止频率；<=0 表示关闭
    # 绝对起始门限（dBFS）：只有能量高于它才允许开始新一句，防止极安静环境下
    # 远处/低能量音源触发；None = 不启用。已开始的句子仍按释放门限延续。
    start_min_db: Optional[float] = -35.0
    # 绝对静音门限（dBFS）：句子进行中一帧 RMS 低于它即计入连续安静帧，与上面的
    # 起始门限独立；默认 -40，解决房间低位持续噪声导致句子永不休止、被上限截断。
    silence_abs_db: float = -40.0


class HighPassFilter:
    """二阶 Butterworth 高通（RBJ biquad，Direct Form II Transposed）。

    只做 80 Hz 以下的低频抑制（风扇/空调/桌面震动/直流偏置），不做重降噪，
    避免损伤语音共振峰。滤波状态跨块保留，4 秒分片拼接处不会出现阶跃。
    边缘环境不保证有 scipy，这里用逐样本递推实现（16 kHz 下每 4 s 片约 64 k 次
    乘加，耗时毫秒级）。
    """

    def __init__(self, sample_rate: int = 16000, cutoff_hz: float = 80.0) -> None:
        """按采样率与截止频率计算 biquad 系数并清零状态。"""
        rate = float(sample_rate)
        cutoff = float(cutoff_hz)
        if rate <= 0:
            raise ValueError("sample_rate 必须为正数")
        if not (0.0 < cutoff < rate / 2.0):
            raise ValueError("highpass 截止频率需在 (0, sample_rate/2) 内: %s" % cutoff_hz)
        wc = 2.0 * math.pi * cutoff / rate
        cos_wc = math.cos(wc)
        alpha = math.sin(wc) / (2.0 * math.sqrt(0.5))  # Q = 1/sqrt(2)（Butterworth）
        b0 = (1.0 + cos_wc) / 2.0
        b1 = -(1.0 + cos_wc)
        b2 = b0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_wc
        a2 = 1.0 - alpha
        self._b = (b0 / a0, b1 / a0, b2 / a0)
        self._a = (a1 / a0, a2 / a0)
        self._z1 = 0.0
        self._z2 = 0.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        """对一段 float32 单声道音频做高通，返回新数组（状态跨调用保留）。"""
        arr = np.asarray(samples, dtype=np.float32)
        if arr.size == 0:
            return arr
        if arr.ndim != 1:
            arr = arr.reshape(-1)
        b0, b1, b2 = self._b
        a1, a2 = self._a
        z1, z2 = self._z1, self._z2
        out = np.empty(arr.size, dtype=np.float32)
        # 逐样本递推（DF2T）；先转 Python float 避免 numpy 标量运算开销
        src = arr.tolist()
        for index, value in enumerate(src):
            x = float(value)
            y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            out[index] = y
        self._z1, self._z2 = z1, z2
        return out

    def reset(self) -> None:
        """清零滤波器状态（节点断流重连后避免旧状态污染）。"""
        self._z1 = 0.0
        self._z2 = 0.0


def _frame_db(matrix: np.ndarray) -> np.ndarray:
    """按行计算 30 ms 帧的 RMS 能量（dBFS），全零帧返回 -120 dB。"""
    if matrix.size == 0:
        return np.zeros(0, dtype=np.float64)
    power = np.mean(np.square(matrix.astype(np.float64)), axis=1)
    return np.maximum(10.0 * np.log10(np.maximum(power, _EPS)), _DB_FLOOR)


class UtteranceBuffer:
    """单节点的连续语音缓冲：feed() 送 4 s 分片，返回已收尾的整句 Segment。"""

    def __init__(self, node_id: str, params: Optional[UtteranceParams] = None) -> None:
        """按参数创建触发器和可选高通滤波器；初始无进行中的句子。"""
        self.node_id = str(node_id)
        self.params = params or UtteranceParams()
        params = self.params
        if params.sample_rate <= 0:
            raise ValueError("sample_rate 必须为正数")
        if params.frame_ms <= 0:
            raise ValueError("frame_ms 必须为正数")
        if params.silence_s <= 0:
            raise ValueError("silence_s 必须为正数")
        if params.max_s <= 0:
            raise ValueError("max_s 必须为正数")
        if params.min_s < 0:
            raise ValueError("min_s 不能为负")
        if params.max_s < params.pre_roll_s + params.frame_ms / 1000.0:
            raise ValueError("max_s 不能小于 pre_roll_s + 一帧")

        self._frame_samples = max(
            1, int(round(params.sample_rate * params.frame_ms / 1000.0))
        )
        release_frames = max(1, int(round(params.silence_s * 1000.0 / params.frame_ms)))
        # post_roll 只决定“触发后至少保留多久”，真正的句尾由 release_frames（连续安静）
        # 与 _trim 后的 tail_s 决定；这里给 0.5 s 避免短促触发被立即收尾。
        post_roll_s = min(0.5, max(params.frame_ms / 1000.0, params.max_s - params.pre_roll_s))
        self._trigger = EnergyTrigger(
            sample_rate=int(params.sample_rate),
            frame_ms=int(params.frame_ms),
            pre_roll_s=float(params.pre_roll_s),
            post_roll_s=float(post_roll_s),
            max_clip_s=float(params.max_s),
            noise_floor_percentile=float(params.noise_floor_percentile),
            floor_window_s=float(params.floor_window_s),
            open_db=float(params.open_db),
            close_db=float(params.close_db),
            trigger_frames=int(params.trigger_frames),
            release_frames=int(release_frames),
            initial_floor_db=float(params.initial_floor_db),
            start_min_db=(
                None if params.start_min_db is None else float(params.start_min_db)
            ),
            silence_abs_db=float(params.silence_abs_db),
        )
        self._highpass = (
            HighPassFilter(int(params.sample_rate), float(params.highpass_hz))
            if params.highpass_hz and float(params.highpass_hz) > 0
            else None
        )
        self._lock = threading.Lock()
        self._residual = np.zeros(0, dtype=np.float32)
        self._next_ts_ms: Optional[int] = None
        self._last_feed = time.monotonic()
        self._samples_since_flush = 0
        self.stats: Dict[str, int] = {
            "chunks": 0,        # 收到的 4 s 分片数
            "utterances": 0,    # 收尾并交出的整句数
            "short": 0,         # 因 < min_s 丢弃的碎片数
            "truncated": 0,     # 因 max_s 封顶的整句数
        }

    # ---------- 只读状态（HTTP 响应 / 看板 / 日志） ----------

    @property
    def active(self) -> bool:
        """当前是否有进行中的句子（触发已开始、尚未收尾）。"""
        return bool(self._trigger.active)

    @property
    def buffered_ms(self) -> int:
        """进行中句子已累计的音频时长（毫秒）；无进行中句子时为 0（供 action=buffering）。"""
        with self._lock:
            return int(round(self._samples_since_flush * 1000.0 / self.params.sample_rate))

    def idle_s(self, now: Optional[float] = None) -> float:
        """距上一次收到分片的秒数（断流清扫用）。"""
        with self._lock:
            return max(0.0, float(now if now is not None else time.monotonic()) - self._last_feed)

    # ---------- 主入口 ----------

    def feed(self, samples: np.ndarray, ts_ms: int) -> List[Segment]:
        """送入一片节点音频（4 s 或任意长度），返回本片内收尾的整句 Segment 列表。"""
        arr = np.asarray(samples, dtype=np.float32)
        if arr.ndim != 1:
            arr = arr.reshape(-1)
        if arr.size == 0:
            return []
        with self._lock:
            self.stats["chunks"] += 1
            if self._highpass is not None:
                arr = self._highpass.process(arr)
            self._last_feed = time.monotonic()
            self._samples_since_flush += int(arr.size)
            data = (
                np.concatenate([self._residual, arr]).astype(np.float32, copy=False)
                if self._residual.size
                else arr
            )
            frame_samples = self._frame_samples
            frame_count = int(data.size // frame_samples)
            finished: List[Segment] = []
            if frame_count <= 0:
                self._residual = np.ascontiguousarray(data, dtype=np.float32)
                return finished
            if self._next_ts_ms is None:
                # 时间轴锚点：本片结束时刻 ts 回推本片时长；之后按帧自增，
                # 节点上传抖动/HTTP 排队不会让句子时间戳来回跳。
                self._next_ts_ms = max(
                    0, int(ts_ms) - int(round(arr.size * 1000.0 / self.params.sample_rate))
                )
            for index in range(frame_count):
                start = index * frame_samples
                frame = data[start : start + frame_samples]
                segments = self._trigger.feed(frame, int(self._next_ts_ms))
                self._next_ts_ms += int(self.params.frame_ms)
                for segment in segments:
                    trimmed = self._finalize(segment)
                    if trimmed is not None:
                        finished.append(trimmed)
            consumed = frame_count * frame_samples
            self._residual = np.ascontiguousarray(data[consumed:], dtype=np.float32)
            if finished:
                self._samples_since_flush = int(self._residual.size)
            elif not self._trigger.active:
                # 没有进行中的句子时，“已缓存时长”没有意义（否则长时间安静会一直涨）
                self._samples_since_flush = 0
            return finished

    def flush(self) -> List[Segment]:
        """结束当前句子（节点断流/服务退出）：补齐末帧并交出进行中的 Segment。"""
        with self._lock:
            return self._flush_locked()

    def flush_if_idle(self, idle_s: float, now: Optional[float] = None) -> List[Segment]:
        """距上次分片超过 idle_s 时 flush；否则返回空列表（清扫线程调用）。"""
        moment = float(now if now is not None else time.monotonic())
        with self._lock:
            if moment - self._last_feed < float(idle_s):
                return []
            if not self._trigger.active and self._residual.size == 0:
                return []
            return self._flush_locked()

    def reset(self) -> None:
        """丢弃当前句子并重置时间轴/滤波器状态（节点缓冲区被回收时使用）。"""
        with self._lock:
            self._trigger.reset()
            self._residual = np.zeros(0, dtype=np.float32)
            self._next_ts_ms = None
            self._samples_since_flush = 0
            if self._highpass is not None:
                self._highpass.reset()

    # ---------- 内部实现 ----------

    def _flush_locked(self) -> List[Segment]:
        """调用方已持锁：把残留样本补零成整帧后收尾，并重置连续流时间轴。"""
        finished: List[Segment] = []
        residual = self._residual
        if residual.size:
            padded = np.zeros(self._frame_samples, dtype=np.float32)
            padded[: residual.size] = residual
            ts = (
                int(self._next_ts_ms)
                if self._next_ts_ms is not None
                else int(time.time() * 1000)
            )
            segments = self._trigger.feed(padded, ts)
            for segment in segments:
                trimmed = self._finalize(segment)
                if trimmed is not None:
                    finished.append(trimmed)
        segment = self._trigger.flush()
        if segment is not None:
            trimmed = self._finalize(segment)
            if trimmed is not None:
                finished.append(trimmed)
        self._residual = np.zeros(0, dtype=np.float32)
        self._next_ts_ms = None
        self._samples_since_flush = 0
        if finished:
            logger.info(
                "连续语音断流 flush：node=%s 片段=%d 时长=%s ms",
                self.node_id,
                len(finished),
                ",".join(str(item.duration_ms) for item in finished),
            )
        return finished

    def _finalize(self, segment: Segment) -> Optional[Segment]:
        """裁剪句尾多余静音；过短碎片丢弃并返回 None。"""
        trimmed = self._trim_tail(segment)
        if trimmed is None:
            self.stats["short"] += 1
            return None
        if trimmed.truncated:
            self.stats["truncated"] += 1
        self.stats["utterances"] += 1
        logger.info(
            "连续语音收尾：node=%s 时长=%.2fs energy=%.1f dBFS floor=%.1f dBFS "
            "truncated=%s（已合并成整句，送 KWS/AED/上报）",
            self.node_id,
            trimmed.duration_ms / 1000.0,
            trimmed.energy_db,
            trimmed.noise_floor_db,
            trimmed.truncated,
        )
        return trimmed

    def _trim_tail(self, segment: Segment) -> Optional[Segment]:
        """按释放门限找回最后一帧有声，尾部只保留 tail_s；不足 min_s 返回 None。"""
        frame_samples = self._frame_samples
        samples = np.asarray(segment.samples, dtype=np.float32)
        frame_count = int(samples.size // frame_samples)
        threshold = float(segment.noise_floor_db) + float(self.params.close_db)
        last_loud = -1
        if frame_count > 0:
            matrix = samples[: frame_count * frame_samples].reshape(frame_count, frame_samples)
            db = _frame_db(matrix)
            loud = np.nonzero(db > threshold)[0]
            if loud.size:
                last_loud = int(loud[-1])
        if last_loud < 0:
            # 全是低于释放门限的帧：只有抖动/噪声，不值得上报
            return None
        tail_frames = max(0, int(round(self.params.tail_s * 1000.0 / self.params.frame_ms)))
        end_frame = min(frame_count, last_loud + 1 + tail_frames)
        trimmed_samples = np.ascontiguousarray(
            samples[: end_frame * frame_samples], dtype=np.float32
        )
        duration_ms = int(round(trimmed_samples.size * 1000.0 / self.params.sample_rate))
        if duration_ms < max(1, int(round(self.params.min_s * 1000.0))):
            return None
        return Segment(
            samples=trimmed_samples,
            start_ms=int(segment.start_ms),
            trigger_ms=int(segment.trigger_ms),
            duration_ms=duration_ms,
            energy_db=float(segment.energy_db),
            noise_floor_db=float(segment.noise_floor_db),
            extended=bool(segment.extended),
            truncated=bool(segment.truncated),
            frame_db=float(segment.frame_db),
        )
