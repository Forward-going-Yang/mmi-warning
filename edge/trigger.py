"""能量阈值触发：2 s 环形预录 + RMS 自适应双门限，输出 4 s 片段，默认最长 15 s。

算法要点（与 docs/architecture.md §5 快通道一致）：
1. 以固定帧长（默认 30 ms）计算 RMS 能量 dBFS；
2. 噪声地板取最近 floor_window_s 内 RMS dB 的 P20，触发门限 = 地板 + open_db
   （EnergyTrigger 默认 10 dB，TriggerConfig 默认 12 dB，要求 6~12 dB），
   释放门限 = 地板 + close_db（默认 6 dB），释放门限低于触发门限构成迟滞，
   避免门限附近抖动反复触发；可选 start_min_db 作为“绝对起始门限”，防止极安静
   环境下远处/低能量音源触发新片段；
3. 连续 trigger_frames（3~5）帧超过触发门限才判定触发，抑制短促脉冲；
4. 触发后输出“预录 2 s + 触发后 2 s”共 4 s；若声音持续高于释放门限则续传，
   相邻低于释放门限 release_frames 帧后收尾。绝对静音门限 silence_abs_db
   （默认 -40 dBFS）：片段进行中只要一帧 RMS 低于它，无论噪声地板多高都计入
   连续安静帧，避免房间低位持续噪声（如 -45 dBFS）让片段永不自然收尾；
5. 片段总长 max_clip_s（默认 15 s）封顶；启动前 initial_floor_db 作为初始地板，
   避免开场即有声时噪声地板被抬高。

本模块不做任何识别或语义判断，只决定“哪一段音频值得送识别”。
"""
from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

DB_FLOOR = -120.0
EPS = 1e-8


def rms_db(samples: np.ndarray) -> float:
    """计算 RMS 能量（dBFS）；全零返回 -120 dB，保证可 JSON 序列化。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return DB_FLOOR
    power = float(np.mean(np.square(arr, dtype=np.float64)))
    if power <= EPS:
        return DB_FLOOR
    return max(DB_FLOOR, 20.0 * math.log10(math.sqrt(power)))


@dataclass
class Segment:
    """一次触发的音频片段，直接送 KWS/AED 与加密缓存。"""

    samples: np.ndarray  # float32 单声道 16 kHz
    start_ms: int  # 片段起点（Unix ms，按帧起点回推）
    trigger_ms: int  # 触发帧起点（Unix ms），事件 ts 与切片命名使用
    duration_ms: int
    energy_db: float  # 触发窗口内峰值 RMS 能量
    noise_floor_db: float  # 触发时刻的噪声地板
    extended: bool  # 是否因持续超释放门限而超过标准 4 s
    truncated: bool  # 是否因 max_clip_s 封顶或流结束而强制收尾
    frame_db: float  # 触发帧的 RMS 能量


class EnergyTrigger:
    """流式能量触发器；feed() 送入定长帧，返回已完成的片段列表。"""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_ms: int = 30,
        pre_roll_s: float = 2.0,
        post_roll_s: float = 2.0,
        max_clip_s: float = 15.0,
        noise_floor_percentile: float = 20.0,
        floor_window_s: float = 5.0,
        open_db: float = 10.0,
        close_db: float = 6.0,
        trigger_frames: int = 4,
        release_frames: int = 15,
        initial_floor_db: float = -55.0,
        start_min_db: Optional[float] = None,
        silence_abs_db: float = -40.0,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate 必须为正数")
        if frame_ms <= 0:
            raise ValueError("frame_ms 必须为正数")
        if not (0.0 <= pre_roll_s) or not (0.0 <= post_roll_s):
            raise ValueError("pre_roll_s / post_roll_s 不能为负")
        if max_clip_s < pre_roll_s + post_roll_s:
            raise ValueError("max_clip_s 不能小于 pre_roll_s + post_roll_s")
        if not (0.0 < noise_floor_percentile < 100.0):
            raise ValueError("noise_floor_percentile 需在 (0, 100) 内")
        if floor_window_s <= 0:
            raise ValueError("floor_window_s 必须为正数")
        if close_db >= open_db:
            raise ValueError("双门限要求 close_db < open_db")
        if not (3 <= int(trigger_frames) <= 5):
            raise ValueError("trigger_frames 需在 3~5 之间")
        if int(release_frames) < 1:
            raise ValueError("release_frames 必须 >= 1")
        if not (DB_FLOOR <= initial_floor_db <= -6.0):
            raise ValueError("initial_floor_db 需在 -120 ~ -6 dBFS 之间")
        if start_min_db is not None and not (DB_FLOOR <= float(start_min_db) <= -6.0):
            raise ValueError("start_min_db 需在 -120 ~ -6 dBFS 之间，或为 None（不设绝对门限）")
        if not (DB_FLOOR <= float(silence_abs_db) <= -6.0):
            raise ValueError("silence_abs_db 需在 -120 ~ -6 dBFS 之间")

        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.frame_samples = max(1, int(round(self.sample_rate * self.frame_ms / 1000.0)))
        self.pre_roll_s = float(pre_roll_s)
        self.post_roll_s = float(post_roll_s)
        self.max_clip_s = float(max_clip_s)
        self.noise_floor_percentile = float(noise_floor_percentile)
        self.floor_window_s = float(floor_window_s)
        self.open_db = float(open_db)
        self.close_db = float(close_db)
        self.trigger_frames = int(trigger_frames)
        self.release_frames = int(release_frames)
        self.initial_floor_db = float(initial_floor_db)
        # 可选绝对起始门限：只约束“开始新片段”，已有片段仍按释放门限延续。
        # 用于“远处/低能量音源不触发”，不改变原有调用方（默认 None = 不启用）。
        self.start_min_db = None if start_min_db is None else float(start_min_db)
        # 绝对静音门限：片段进行中一帧 RMS 低于它即计入连续安静帧（见 feed()），
        # 只影响“是否算安静/是否收尾”，不参与触发（开始）判定。
        self.silence_abs_db = float(silence_abs_db)

        frame_s = self.frame_ms / 1000.0
        self.pre_frames = max(1, int(round(self.pre_roll_s / frame_s)))
        self.post_frames = max(1, int(round(self.post_roll_s / frame_s)))
        self.max_frames = max(self.pre_frames + self.post_frames, int(round(self.max_clip_s / frame_s)))
        self.floor_frames = max(self.trigger_frames, int(round(self.floor_window_s / frame_s)))
        self.min_floor_frames = max(6, min(self.floor_frames, int(round(0.5 / frame_s))))

        self._ring: Deque[np.ndarray] = deque(maxlen=self.pre_frames)
        self._floor_history: Deque[float] = deque(maxlen=self.floor_frames)
        self._active = False
        self._frames: List[np.ndarray] = []
        self._streak = 0
        self._streak_db: Deque[float] = deque(maxlen=self.trigger_frames)
        self._below = 0
        self._trigger_ms = 0
        self._start_ms = 0
        self._floor_at_trigger = self.initial_floor_db
        self._energy_db = DB_FLOOR
        self._target_frames = self.pre_frames + self.post_frames
        self._last_floor = self.initial_floor_db
        self._frame_db = DB_FLOOR
        # max_clip_s 封顶后抑制重触发，直到声音回落到释放门限以下再重新武装，
        # 避免同一段持续噪声被切成“封顶长度 + 剩余时长”的重复事件。
        self._suppressed = False
        self._suppression_floor = self.initial_floor_db

    # ---------- 只读状态（自检/日志用） ----------

    @property
    def active(self) -> bool:
        return self._active

    @property
    def noise_floor_db(self) -> float:
        return round(float(self._last_floor), 2)

    @property
    def open_threshold_db(self) -> float:
        return round(float(self._last_floor + self.open_db), 2)

    @property
    def close_threshold_db(self) -> float:
        return round(float(self._last_floor + self.close_db), 2)

    # ---------- 主入口 ----------

    def feed(self, block: np.ndarray, ts_ms: int) -> List[Segment]:
        """送入一帧音频（长度必须等于 frame_samples），返回本帧完成的片段。"""
        frame = np.asarray(block, dtype=np.float32)
        if frame.ndim != 1 or frame.size != self.frame_samples:
            raise ValueError(
                "trigger 帧长不匹配：期望 %d 采样，收到 shape=%s"
                % (self.frame_samples, (frame.shape,))
            )
        db = rms_db(frame)

        if not self._active:
            if self._suppressed:
                if db > self._suppression_floor + self.close_db:
                    self._streak = 0
                    self._streak_db.clear()
                    return []
                self._suppressed = False
                logger.info("声音已回落到释放门限以下，重新允许触发")
            self._update_floor(db)
            open_threshold = self._last_floor + self.open_db
            if self.start_min_db is not None:
                # 绝对起始门限：自适应地板再低，也不会被远处/低能量音源触发
                open_threshold = max(open_threshold, self.start_min_db)
            if db > open_threshold:
                self._streak += 1
                self._streak_db.append(db)
            else:
                self._streak = 0
                self._streak_db.clear()

            if self._streak >= self.trigger_frames:
                self._begin(frame, int(ts_ms), db)
            else:
                self._ring.append(np.array(frame, dtype=np.float32, copy=True))
            return []

        # 片段进行中：追加帧并判断收尾条件
        self._frames.append(np.array(frame, dtype=np.float32, copy=True))
        # 计时安静帧：低于释放门限，或低于绝对静音门限（无论噪声地板多高）都算安静。
        # 后者针对房间持续低位噪声（如 -45 dBFS > 地板 -60 + close_db 6）导致片段
        # 永远收不了尾、只能等 max_clip_s 封顶的问题。
        if db <= self._last_floor + self.close_db or db < self.silence_abs_db:
            self._below += 1
        else:
            self._below = 0
        self._frame_db = db

        if len(self._frames) >= self.max_frames:
            logger.info("片段达到 %.0f s 封顶，强制收尾", self.max_clip_s)
            return [self._finish(truncated=True, suppress_after=True)]
        if len(self._frames) >= self._target_frames and self._below >= self.release_frames:
            return [self._finish(truncated=False)]
        return []

    def flush(self, ts_ms: Optional[int] = None) -> Optional[Segment]:
        """流结束（文件读完/服务退出）时把进行中的片段收尾。"""
        del ts_ms  # 片段结束时间由帧数与帧长推出，签名保留便于调用方传时间戳
        if not self._active:
            return None
        return self._finish(truncated=True)

    def reset(self) -> None:
        self._ring.clear()
        self._floor_history.clear()
        self._frames = []
        self._streak = 0
        self._streak_db.clear()
        self._below = 0
        self._active = False
        self._last_floor = self.initial_floor_db
        self._suppressed = False
        self._suppression_floor = self.initial_floor_db

    # ---------- 内部实现 ----------

    def _update_floor(self, db: float) -> None:
        self._floor_history.append(float(db))
        if len(self._floor_history) >= self.min_floor_frames:
            self._last_floor = float(
                np.percentile(np.fromiter(self._floor_history, dtype=np.float64), self.noise_floor_percentile)
            )
        else:
            self._last_floor = self.initial_floor_db

    def _begin(self, frame: np.ndarray, ts_ms: int, db: float) -> None:
        pre = list(self._ring)
        frames = pre + [np.array(frame, dtype=np.float32, copy=True)]
        if len(frames) > self.pre_frames:
            frames = frames[-self.pre_frames :]
        self._active = True
        self._frames = frames
        self._target_frames = len(frames) + self.post_frames
        self._trigger_ms = ts_ms
        self._start_ms = int(ts_ms - (len(frames) - 1) * self.frame_ms)
        self._floor_at_trigger = float(self._last_floor)
        self._energy_db = float(max(self._streak_db)) if self._streak_db else float(db)
        self._frame_db = float(db)
        self._below = 0
        self._streak = 0
        self._streak_db.clear()
        self._ring.clear()  # 片段期间不再往预录环里塞有声帧
        logger.info(
            "触发：ts=%d floor=%.1f dBFS open=%.1f dBFS energy=%.1f dBFS pre=%d 帧",
            ts_ms,
            self._floor_at_trigger,
            self._floor_at_trigger + self.open_db,
            self._energy_db,
            len(frames),
        )

    def _finish(self, truncated: bool, suppress_after: bool = False) -> Segment:
        samples = (
            np.concatenate(self._frames).astype(np.float32, copy=False)
            if self._frames
            else np.zeros(0, dtype=np.float32)
        )
        duration_ms = int(round(len(samples) * 1000.0 / self.sample_rate))
        segment = Segment(
            samples=samples,
            start_ms=self._start_ms,
            trigger_ms=self._trigger_ms,
            duration_ms=duration_ms,
            energy_db=round(self._energy_db, 2),
            noise_floor_db=round(self._floor_at_trigger, 2),
            extended=len(self._frames) > self._target_frames,
            truncated=bool(truncated),
            frame_db=round(self._frame_db, 2),
        )
        logger.info(
            "片段完成：trigger=%d 时长=%d ms 帧数=%d extended=%s truncated=%s",
            segment.trigger_ms,
            segment.duration_ms,
            len(self._frames),
            segment.extended,
            segment.truncated,
        )
        self._active = False
        self._frames = []
        self._below = 0
        self._trigger_ms = 0
        self._start_ms = 0
        if suppress_after:
            self._suppressed = True
            self._suppression_floor = float(segment.noise_floor_db)
            logger.info("封顶后抑制重触发，等待声音回落到 %.1f dBFS 以下", self._suppression_floor + self.close_db)
        return segment
