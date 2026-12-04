"""个人语音基线偏离（emotion baseline，M1 离线验证）。

定位
----
现网 emotion2vec+ 在本场景没有判别力（见 docs/emotion-policy.md：TTS 高危/正常
分布一样、倒放仍判 happy、生产库负性情绪为 0）。本模块改为“个人基线偏离”：
对同一节点/犯人建立稳定的声学与韵律基线，用稳健 z 分数衡量新片段相对自身的
偏离程度，而不是把声音硬映射成“开心/愤怒”等类别标签。

设计要点
--------
- 纯 DSP + 统计：仅依赖 numpy 与标准库（wave/sqlite3/json/...），不引入
  librosa/scipy，中心 CPU 可直接运行。
- 帧级能量 → 噪声底（10 分位）→ 语音门限（噪声底 + 10 dB）；
  自相关 F0、能量包络音节率、谱质心等 12 项特征。
- 质量门控：时长/有声比/削波/信噪比不达标时 usable=False（特征仍返回）。
- 基线：只用可用样本，逐特征 median + 1.4826*MAD；样本 < 5 记 insufficient。
- 评分：逐特征稳健 z，取 |z| 最大的 3 项均值作为 deviation；
  方向由响度/F0/音节率加权得到（正=激活偏高，负=抑制/低沉）；
  duration_s 只作门控元数据不参与评分，且各特征 scale 有最小分辨率下限。
- 存储：SQLite 新表 emotion_baseline（不改动现有表结构），按 node_id 一人一基线。

主要接口
--------
extract_features(wav_path=None, wav_bytes=None, text=None, duration_ms=None) -> dict
build_baseline(feature_list) -> dict
score_features(features, baseline, warn_threshold=5.0, alarm_threshold=7.0) -> dict
save_baseline(db_path, node_id, inmate_id, baseline) / load_baseline / list_baselines

CLI
---
python -m app.emotion_baseline enroll --node N [--inmate P] --dir DIR [--db PATH]
python -m app.emotion_baseline score  --node N --wav FILE [--db PATH]
python -m app.emotion_baseline eval   --db PATH --node N --manifest TSV
python -m app.emotion_baseline list   --db PATH

详细说明见 docs/emotion-baseline.md。
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import pathlib
import sqlite3
import sys
import time
import wave
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

logger = logging.getLogger(__name__)

__all__ = [
    "FEATURE_NAMES",
    "SCORED_FEATURES",
    "SCORING_EXCLUDED_FEATURES",
    "MIN_BASELINE_SAMPLES",
    "DEFAULT_WARN_THRESHOLD",
    "DEFAULT_ALARM_THRESHOLD",
    "DEFAULT_DB_PATH",
    "extract_features",
    "build_baseline",
    "score_features",
    "save_baseline",
    "load_baseline",
    "list_baselines",
    "main",
]

# ---------------------------------------------------------------------------
# 常量（阈值与帧参数集中在此，便于 M2 标定）
# ---------------------------------------------------------------------------

BASELINE_VERSION = 1
ANALYSIS_SAMPLE_RATE = 16000  # 统一重采样到 16 kHz（中心/边缘音频均为 16k）

FRAME_MS = 25.0
HOP_MS = 10.0
CLIPPING_LEVEL = 0.99
MIN_DB = -120.0
ENERGY_EPS = 1e-10
MAD_SCALE = 1.4826

NOISE_FLOOR_PERCENTILE = 10.0
SPEECH_GATE_DB = 10.0  # 语音门限 = 噪声底 + 10 dB
MIN_NOISE_FLOOR_DB = -70.0  # 数字静音(-120dB)下限保护：否则门限被拉到 -110dB，衰减尾巴会被当成语音

F0_MIN_HZ = 50.0
F0_MAX_HZ = 500.0
F0_PEAK_MIN = 0.30  # 归一化自相关峰值低于 0.3 视为清音/噪声
F0_WINDOW_MS = 50.0  # 自相关分析窗（25 ms 帧长在 50 Hz 下不足 2 个周期）

PAUSE_MIN_MS = 200.0
SYLLABLE_MIN_GAP_MS = 120.0

MIN_DURATION_S = 0.8
MIN_VOICED_RATIO = 0.25
MAX_CLIPPING_RATIO = 0.01
MIN_SNR_DB = 8.0

MIN_BASELINE_SAMPLES = 5
MIN_ROBUST_SCALE = 1e-3  # MAD/std 均为 0 时的兜底尺度，防止除零爆炸

#: 各特征的最小稳健尺度（约等于测量分辨率/可感知差异）。
#: 基线在理想条件下（如合成音、固定切片）逐特征 MAD 可能接近 0，此时把
#: 0.1 dB 的抖动当成 10 sigma 会制造假报警；评分时对 scale 取下限。
FEATURE_SCALE_FLOORS: Dict[str, float] = {
    "duration_s": 0.05,
    "voiced_ratio": 0.02,
    "pause_ratio": 0.02,
    "rms_db_mean": 0.5,
    "rms_db_std": 0.3,
    "peak_db": 0.5,
    "clipping_ratio": 0.001,
    "f0_median": 5.0,
    "f0_iqr": 3.0,
    "f0_std": 3.0,
    "syllable_rate": 0.25,
    "spectral_centroid_mean": 20.0,
    "char_rate": 0.1,
}

#: 2026-12-03 口径（用户要求「只有很明显时才检出，平常算普通」）：
#: 15 句基线实测——留出正常话 deviation 1.35~4.30、方向 |dir|≤1.76；
#: high 兴奋 4.8~6.16（明显者 dir 3.2~5.0），low 低落 4.08~6.87（明显者 dir -1.9~-2.3）。
#: 2026-12-03 再按「宁可少报不误报」收紧为 warn=5.0 / alarm=7.0，配合方向阈值 ±2.0：
#: 正常话 0 误报，只有非常明显的兴奋/低落（幅度大且方向明确）才检出。
DEFAULT_WARN_THRESHOLD = 5.0
DEFAULT_ALARM_THRESHOLD = 7.0
DIRECTION_FLAT_THRESHOLD = 0.5

DEFAULT_DB_PATH = "~/wscf/data/wscf.db"

#: 所有落盘/统计的特征（duration_s 只作门控与元数据，见 SCORING_EXCLUDED_FEATURES）
FEATURE_NAMES: Tuple[str, ...] = (
    "duration_s",
    "voiced_ratio",
    "pause_ratio",
    "rms_db_mean",
    "rms_db_std",
    "peak_db",
    "clipping_ratio",
    "f0_median",
    "f0_iqr",
    "f0_std",
    "syllable_rate",
    "spectral_centroid_mean",
)

#: 文本可用时额外纳入统计/评分的特征
OPTIONAL_FEATURES: Tuple[str, ...] = ("char_rate",)

#: duration_s 不参与偏离评分：片段长度由采集/切片参数决定，不是说话人状态。
#: 若 M2 的切片长度固定，它会在基线里退化为零方差特征，容易产生假报警。
SCORING_EXCLUDED_FEATURES: Tuple[str, ...] = ("duration_s",)

#: 实际参与评分的声学/韵律特征
SCORED_FEATURES: Tuple[str, ...] = tuple(
    name for name in FEATURE_NAMES if name not in SCORING_EXCLUDED_FEATURES
) + OPTIONAL_FEATURES

#: 方向加权：响度为主，F0 次之，音节率再次（激活度综合指标）
DIRECTION_WEIGHTS: Dict[str, float] = {
    "rms_db_mean": 0.40,
    "f0_median": 0.35,
    "syllable_rate": 0.25,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS emotion_baseline (
  node_id      TEXT PRIMARY KEY,
  inmate_id    TEXT,
  version      INTEGER,
  sample_count INTEGER,
  features     TEXT,
  quality      TEXT,
  created_at   INTEGER,
  updated_at   INTEGER
);
"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _expand_path(path: Any) -> str:
    return os.path.abspath(os.path.expanduser(str(path)))


def _finite_float(value: Any) -> Optional[float]:
    """转成有限 float；None/bool/NaN/inf 一律返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _r6(value: Any) -> Optional[float]:
    """保留 6 位小数的 float（None 原样返回），保证 JSON 干净。"""
    number = _finite_float(value)
    if number is None:
        return None
    return round(number, 6)


def _db_from_rms(value: float) -> float:
    return max(20.0 * math.log10(max(float(value), ENERGY_EPS)), MIN_DB)


# ---------------------------------------------------------------------------
# WAV 读取（标准库 wave + numpy；16bit PCM、单/立体声、线性重采样到 16k）
# ---------------------------------------------------------------------------


def _resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """线性插值重采样（仅用于特征分析，不做高质量音频重采样）。"""
    if src_rate == dst_rate or samples.size == 0:
        return samples
    ratio = float(dst_rate) / float(src_rate)
    out_len = max(1, int(round(samples.size * ratio)))
    positions = np.arange(out_len, dtype=np.float64) / ratio
    positions = np.clip(positions, 0.0, float(samples.size - 1))
    source_positions = np.arange(samples.size, dtype=np.float64)
    return np.interp(positions, source_positions, samples)


def _read_wav(
    wav_path: Optional[str] = None,
    wav_bytes: Optional[bytes] = None,
) -> Tuple[np.ndarray, int]:
    """读取 WAV，返回 (float64 mono [-1,1], 采样率=16000)。

    仅支持 16bit PCM、单声道或立体声；立体声按通道平均；任意采样率线性重采样
    到 16 kHz。损坏/空/不支持的 WAV 一律抛 ValueError。
    """
    if (wav_path is None) == (wav_bytes is None):
        raise ValueError("wav_path 与 wav_bytes 必须且只能提供一个")

    handle = None
    try:
        if wav_bytes is not None:
            if not wav_bytes:
                raise ValueError("WAV 字节流为空")
            source: Any = io.BytesIO(wav_bytes)
        else:
            source = str(wav_path)
        handle = wave.open(source, "rb")
        if handle.getcomptype() != "NONE":
            raise ValueError("仅支持未压缩 PCM WAV（comptype=%s）" % handle.getcomptype())
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        sample_rate = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    except ValueError:
        raise
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError("WAV 解析失败: %s" % exc) from exc
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:  # pragma: no cover - 关闭失败不影响读取结果
                pass

    if sample_width != 2:
        raise ValueError("仅支持 16bit PCM（当前 %d bit）" % (sample_width * 8))
    if channels not in (1, 2):
        raise ValueError("仅支持单声道/立体声（当前 %d 声道）" % channels)
    if sample_rate <= 0:
        raise ValueError("非法采样率: %r" % sample_rate)
    if not raw:
        raise ValueError("音频为空")

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    if samples.size == 0:
        raise ValueError("音频为空")
    if channels == 2:
        usable = samples.size - samples.size % 2
        samples = samples[:usable].reshape(-1, 2).mean(axis=1)
    if samples.size == 0:
        raise ValueError("音频为空")
    if sample_rate != ANALYSIS_SAMPLE_RATE:
        samples = _resample_linear(samples, sample_rate, ANALYSIS_SAMPLE_RATE)
        sample_rate = ANALYSIS_SAMPLE_RATE
    return samples, sample_rate


# ---------------------------------------------------------------------------
# 帧级 DSP
# ---------------------------------------------------------------------------


def _frame_matrix(samples: np.ndarray, frame_len: int, hop_len: int) -> np.ndarray:
    """按帧切分；音频短于一帧时补零到一帧（后续会被门控判不可用）。"""
    if samples.size < frame_len:
        samples = np.concatenate([samples, np.zeros(frame_len - samples.size, dtype=np.float64)])
    windows = np.lib.stride_tricks.sliding_window_view(samples, frame_len)
    return windows[::hop_len]


def _long_pause_seconds(voiced: np.ndarray, hop_s: float) -> float:
    """首末语音帧之间的长停顿（>200ms）总秒数；不计首尾采集补零。"""
    indices = np.flatnonzero(voiced)
    if indices.size < 2:
        return 0.0
    first = int(indices[0])
    last = int(indices[-1])
    total = 0.0
    run = 0
    for i in range(first, last + 1):
        if voiced[i]:
            if run:
                if run * hop_s * 1000.0 > PAUSE_MIN_MS:
                    total += run * hop_s
                run = 0
        else:
            run += 1
    return total


def _syllable_rate(frame_db: np.ndarray, voiced: np.ndarray, hop_s: float) -> Tuple[float, int]:
    """能量包络峰个数 / 有声秒数；峰间最小 120ms（贪心去重）。"""
    if frame_db.size == 0 or not bool(voiced.any()):
        return 0.0, 0
    voiced_seconds = float(np.count_nonzero(voiced)) * hop_s
    if voiced_seconds <= 0:
        return 0.0, 0
    kernel = np.ones(3, dtype=np.float64) / 3.0
    smooth = np.convolve(frame_db, kernel, mode="same")
    peaks: List[int] = []
    for i in range(1, frame_db.size - 1):
        if not voiced[i]:
            continue
        if smooth[i] >= smooth[i - 1] and smooth[i] > smooth[i + 1]:
            peaks.append(i)
    if not peaks:
        return 0.0, 0
    min_gap = max(1, int(round(SYLLABLE_MIN_GAP_MS / 1000.0 / hop_s)))
    selected: List[int] = []
    for index in sorted(peaks, key=lambda item: smooth[item], reverse=True):
        if all(abs(index - kept) >= min_gap for kept in selected):
            selected.append(index)
    return len(selected) / voiced_seconds, len(selected)


def _autocorr_f0(
    segment: np.ndarray,
    sample_rate: int,
    min_lag: int,
    max_lag: int,
) -> Optional[float]:
    """单帧归一化自相关 F0；峰值强度 < 0.3 或超出 50~500 Hz 返回 None。"""
    if segment.size < 32:
        return None
    centered = segment - float(np.mean(segment))
    windowed = centered * np.hanning(centered.size)
    total = float(np.dot(windowed, windowed))
    if total <= ENERGY_EPS:
        return None
    n = windowed.size
    nfft = 1
    while nfft < 2 * n:
        nfft <<= 1
    spectrum = np.fft.rfft(windowed, nfft)
    autocorr = np.fft.irfft(spectrum * np.conj(spectrum), nfft)[:n]
    cumulative = np.cumsum(windowed * windowed)
    lags = np.arange(min_lag, max_lag + 1, dtype=np.int64)
    if lags.size == 0:
        return None
    left = cumulative[n - lags - 1]
    right = total - np.where(lags > 0, cumulative[lags - 1], 0.0)
    denominator = np.sqrt(np.maximum(left, 0.0) * np.maximum(right, 0.0))
    correlation = np.full(lags.shape, -1.0, dtype=np.float64)
    valid = denominator > ENERGY_EPS
    if not bool(valid.any()):
        return None
    correlation[valid] = autocorr[lags[valid]] / denominator[valid]
    peak = float(np.max(correlation))
    if peak < F0_PEAK_MIN:
        return None

    # 取“第一个足够强的局部极大”，避免把 2T/3T 的次谐波当成基频
    threshold = max(F0_PEAK_MIN, 0.85 * peak)
    chosen = -1
    for j in range(1, correlation.size - 1):
        if (
            correlation[j] >= threshold
            and correlation[j] >= correlation[j - 1]
            and correlation[j] >= correlation[j + 1]
        ):
            chosen = j
            break
    if chosen < 0:
        chosen = int(np.argmax(correlation))
    lag = float(lags[chosen])
    if 0 < chosen < correlation.size - 1:
        y0 = float(correlation[chosen - 1])
        y1 = float(correlation[chosen])
        y2 = float(correlation[chosen + 1])
        curvature = y0 - 2.0 * y1 + y2
        if abs(curvature) > 1e-12:
            offset = 0.5 * (y0 - y2) / curvature
            if -0.5 <= offset <= 0.5:
                lag += offset
    if lag <= 0:
        return None
    f0 = float(sample_rate) / lag
    if not (F0_MIN_HZ <= f0 <= F0_MAX_HZ):
        return None
    return f0


def _frame_f0_values(
    samples: np.ndarray,
    sample_rate: int,
    voiced: np.ndarray,
    hop_len: int,
    frame_len: int,
) -> List[float]:
    values: List[float] = []
    if samples.size == 0 or not bool(voiced.any()):
        return values
    window_len = int(round(F0_WINDOW_MS / 1000.0 * sample_rate))
    window_len = max(window_len, 2 * frame_len)
    window_len = min(window_len, samples.size)
    if window_len < 64:
        return values
    min_lag = max(1, int(math.floor(sample_rate / F0_MAX_HZ)))
    max_lag = min(int(math.ceil(sample_rate / F0_MIN_HZ)), window_len - 2)
    if max_lag <= min_lag:
        return values
    half = window_len // 2
    for index in np.flatnonzero(voiced):
        center = int(index) * hop_len + frame_len // 2
        start = max(0, center - half)
        end = min(samples.size, start + window_len)
        start = max(0, end - window_len)
        segment = samples[start:end]
        if segment.size < max(64, window_len // 2):
            continue
        f0 = _autocorr_f0(segment, sample_rate, min_lag, max_lag)
        if f0 is not None:
            values.append(f0)
    return values


def _spectral_centroid_mean(frames: np.ndarray, voiced: np.ndarray, sample_rate: int) -> Optional[float]:
    if not bool(voiced.any()):
        return None
    frame_len = frames.shape[1]
    window = np.hanning(frame_len)
    spectrum = np.abs(np.fft.rfft(frames[voiced] * window, axis=1))
    freqs = np.fft.rfftfreq(frame_len, d=1.0 / float(sample_rate))
    magnitudes = spectrum.sum(axis=1)
    valid = magnitudes > ENERGY_EPS
    if not bool(valid.any()):
        return None
    centroids = (spectrum[valid] * freqs).sum(axis=1) / magnitudes[valid]
    return float(np.mean(centroids))


# ---------------------------------------------------------------------------
# 质量门控
# ---------------------------------------------------------------------------


def _quality_gate(features: Dict[str, Any]) -> Tuple[bool, Optional[str], Dict[str, bool]]:
    duration_s = _finite_float(features.get("duration_s")) or 0.0
    voiced_ratio = _finite_float(features.get("voiced_ratio")) or 0.0
    clipping_ratio = _finite_float(features.get("clipping_ratio")) or 0.0
    snr_proxy_db = _finite_float(features.get("snr_proxy_db")) or 0.0

    checks = {
        "duration_s": duration_s >= MIN_DURATION_S,
        "voiced_ratio": voiced_ratio >= MIN_VOICED_RATIO,
        "clipping_ratio": clipping_ratio < MAX_CLIPPING_RATIO,
        "snr_proxy_db": snr_proxy_db >= MIN_SNR_DB,
    }
    failures: List[str] = []
    if not checks["duration_s"]:
        failures.append("duration_s=%.2fs<%.2fs" % (duration_s, MIN_DURATION_S))
    if not checks["voiced_ratio"]:
        failures.append("voiced_ratio=%.3f<%.2f" % (voiced_ratio, MIN_VOICED_RATIO))
    if not checks["clipping_ratio"]:
        failures.append("clipping_ratio=%.4f>=%.2f" % (clipping_ratio, MAX_CLIPPING_RATIO))
    if not checks["snr_proxy_db"]:
        failures.append("snr_proxy_db=%.1fdB<%.1fdB" % (snr_proxy_db, MIN_SNR_DB))
    usable = not failures
    reason = "质量门控未通过: " + "; ".join(failures) if failures else None
    return usable, reason, checks


# ---------------------------------------------------------------------------
# 特征提取
# ---------------------------------------------------------------------------


def extract_features(
    wav_path: Optional[str] = None,
    wav_bytes: Optional[bytes] = None,
    text: Optional[str] = None,
    duration_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """从一段 WAV 提取基线特征，并做质量门控。

    参数
    ----
    wav_path / wav_bytes: 二选一。16bit PCM、单/立体声、任意采样率（内部重采样 16k）。
    text: 可选转写文本；提供时额外计算 char_rate = 非空白字符数 / 有声秒数。
    duration_ms: 可选事件时长元数据（M2 从事件透传），不参与门控与评分。

    返回
    ----
    dict：12 项特征 + 可选 char_rate + 诊断字段（snr_proxy_db / noise_floor_db /
    speech_level_db / n_frames / n_voiced_frames / voiced_s / input_duration_ms）
    + usable(bool) + reason(str|None) + gate(dict)。

    质量门控不过时 usable=False 且 reason 说明原因，但特征照常返回；
    不可用样本不应参与基线构建（build_baseline 会自动忽略）。
    """
    if duration_ms is not None:
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError) as exc:
            raise ValueError("duration_ms 必须为整数") from exc
        if duration_ms < 0:
            raise ValueError("duration_ms 不能为负数")

    samples, sample_rate = _read_wav(wav_path=wav_path, wav_bytes=wav_bytes)
    duration_s = float(samples.size) / float(sample_rate)
    frame_len = max(1, int(round(FRAME_MS / 1000.0 * sample_rate)))
    hop_len = max(1, int(round(HOP_MS / 1000.0 * sample_rate)))
    hop_s = float(hop_len) / float(sample_rate)

    frames = _frame_matrix(samples, frame_len, hop_len)
    n_frames = int(frames.shape[0])
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    frame_db = np.maximum(20.0 * np.log10(np.maximum(frame_rms, ENERGY_EPS)), MIN_DB)

    noise_floor_raw_db = float(np.percentile(frame_db, NOISE_FLOOR_PERCENTILE))
    noise_floor_db = max(noise_floor_raw_db, MIN_NOISE_FLOOR_DB)
    speech_gate_db = noise_floor_db + SPEECH_GATE_DB
    voiced = frame_db >= speech_gate_db
    n_voiced = int(np.count_nonzero(voiced))
    voiced_db = frame_db[voiced]
    voiced_ratio = float(n_voiced) / float(n_frames) if n_frames else 0.0
    voiced_s = float(n_voiced) * hop_s

    if n_voiced:
        speech_level_db = float(np.median(voiced_db))
        rms_db_mean = float(np.mean(voiced_db))
        rms_db_std = float(np.std(voiced_db))
    else:  # 全静音等不可用样本：仍给出数值，便于排查
        speech_level_db = float(np.mean(frame_db))
        rms_db_mean = float(np.mean(frame_db))
        rms_db_std = float(np.std(frame_db))
    snr_proxy_db = speech_level_db - noise_floor_db

    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    peak_db = _db_from_rms(peak)
    clipping_ratio = float(np.mean(np.abs(samples) >= CLIPPING_LEVEL)) if samples.size else 1.0

    pause_seconds = _long_pause_seconds(voiced, hop_s)
    pause_ratio = pause_seconds / voiced_s if voiced_s > 0 else 0.0

    f0_values = _frame_f0_values(samples, sample_rate, voiced, hop_len, frame_len)
    if f0_values:
        f0_array = np.asarray(f0_values, dtype=np.float64)
        f0_median = float(np.median(f0_array))
        f0_iqr = float(np.percentile(f0_array, 75) - np.percentile(f0_array, 25))
        f0_std = float(np.std(f0_array))
    else:
        f0_median = f0_iqr = f0_std = None

    syllable_rate, syllable_peaks = _syllable_rate(frame_db, voiced, hop_s)
    spectral_centroid_mean = _spectral_centroid_mean(frames, voiced, sample_rate)

    result: Dict[str, Any] = {
        "duration_s": _r6(duration_s),
        "voiced_ratio": _r6(voiced_ratio),
        "pause_ratio": _r6(pause_ratio),
        "rms_db_mean": _r6(rms_db_mean),
        "rms_db_std": _r6(rms_db_std),
        "peak_db": _r6(peak_db),
        "clipping_ratio": _r6(clipping_ratio),
        "f0_median": _r6(f0_median),
        "f0_iqr": _r6(f0_iqr),
        "f0_std": _r6(f0_std),
        "syllable_rate": _r6(syllable_rate),
        "spectral_centroid_mean": _r6(spectral_centroid_mean),
        # 诊断字段（不参与基线统计/评分）
        "snr_proxy_db": _r6(snr_proxy_db),
        "noise_floor_db": _r6(noise_floor_db),
        "noise_floor_raw_db": _r6(noise_floor_raw_db),
        "speech_level_db": _r6(speech_level_db),
        "n_frames": int(n_frames),
        "n_voiced_frames": int(n_voiced),
        "voiced_s": _r6(voiced_s),
        "syllable_peaks": int(syllable_peaks),
    }

    if text is not None:
        char_count = len("".join(str(text).split()))
        char_rate = None
        if char_count > 0 and voiced_s > 0:
            char_rate = char_count / voiced_s
        result["char_rate"] = _r6(char_rate)
        result["char_count"] = int(char_count)

    if duration_ms is not None:
        result["input_duration_ms"] = int(duration_ms)

    usable, reason, checks = _quality_gate(result)
    result["usable"] = bool(usable)
    result["reason"] = reason
    result["gate"] = checks
    return result


# ---------------------------------------------------------------------------
# 个人基线
# ---------------------------------------------------------------------------


def _robust_scale(values: np.ndarray) -> Tuple[float, float]:
    """返回 (median, scale)，scale = 1.4826*MAD；MAD=0 回退 std，再兜底极小值。"""
    median = float(np.median(values))
    mad_raw = float(np.median(np.abs(values - median)))
    scale = MAD_SCALE * mad_raw
    if not math.isfinite(scale) or scale <= 0:
        std = float(np.std(values))
        scale = std
    if not math.isfinite(scale) or scale <= 0:
        scale = MIN_ROBUST_SCALE
    return median, max(scale, MIN_ROBUST_SCALE)


def build_baseline(feature_list: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """用一组特征样本建立个人基线。

    - 只使用 usable 样本（缺少 usable 字段的历史数据视为可用）；
    - 每个特征：median 与 1.4826*MAD（MAD=0 回退 std，再兜底 1e-3）；
    - quality：样本数 >= 5 为 ok，否则 insufficient（仍会落盘，便于小样本调试）。
    """
    samples: List[Dict[str, Any]] = []
    for item in feature_list:
        if not isinstance(item, dict):
            continue
        if "usable" in item and not bool(item.get("usable")):
            continue
        samples.append(item)

    feature_stats: Dict[str, Dict[str, float]] = {}
    all_names = FEATURE_NAMES + OPTIONAL_FEATURES
    for name in all_names:
        values = np.asarray(
            [value for value in (_finite_float(item.get(name)) for item in samples) if value is not None],
            dtype=np.float64,
        )
        if values.size == 0:
            continue
        median, scale = _robust_scale(values)
        feature_stats[name] = {
            "median": round(median, 6),
            "mad": round(scale, 6),
        }

    sample_count = len(samples)
    quality = "ok" if sample_count >= MIN_BASELINE_SAMPLES else "insufficient"
    return {
        "version": BASELINE_VERSION,
        "sample_count": int(sample_count),
        "quality": quality,
        "feature_stats": feature_stats,
        "created_at": int(time.time()),
    }


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------


def _invalid_result(
    base: Dict[str, Any],
    reason: str,
    deviation: Optional[float] = None,
    direction: Optional[float] = None,
    top_features: Optional[List[Dict[str, Any]]] = None,
    feature_z: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    result: Dict[str, Any] = dict(base)
    result.update(
        {
            "usable": False,
            "reason": reason,
            "deviation": deviation,
            "direction": direction,
            "direction_label": None,
            "level": "invalid",
            "top_features": top_features or [],
            "feature_z": feature_z or {},
        }
    )
    return result


def score_features(
    features: Dict[str, Any],
    baseline: Dict[str, Any],
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    alarm_threshold: float = DEFAULT_ALARM_THRESHOLD,
    exclude_features: Sequence[str] = SCORING_EXCLUDED_FEATURES,
) -> Dict[str, Any]:
    """把一段特征与个人基线比较，返回偏离分。

    评分
    ----
    - 每特征 robust z = (x - median) / scale，scale 为基线里已乘过 1.4826 的 MAD，
      并取下限 FEATURE_SCALE_FLOORS[name]（防止零方差特征被 0.1dB 抖动放大成 10 sigma）；
    - deviation = |z| 最大的 3 项均值；
    - direction = 0.40*z(rms_db_mean) + 0.35*z(f0_median) + 0.25*z(syllable_rate)，
      按可用项归一化；正=激活偏高（更响/更高/更快），负=抑制/低沉；
    - level：deviation >= alarm 为 alarm，>= warn 为 warn，否则 normal；
      质量门控不过或基线样本不足（<5）时为 invalid。

    输出字段：usable、reason、deviation、direction、direction_label、level、
    top_features（前 3 项 name/z/direction）、feature_z、baseline_quality、
    baseline_sample_count、thresholds。

    exclude_features 默认排除 duration_s（片段长度是采集参数，不是声音状态）。
    """
    if not isinstance(features, dict):
        raise ValueError("features 必须是 dict（extract_features 的返回值）")
    if not isinstance(baseline, dict):
        raise ValueError("baseline 必须是 dict（build_baseline 的返回值）")
    warn = _finite_float(warn_threshold)
    alarm = _finite_float(alarm_threshold)
    if warn is None or alarm is None or warn < 0 or alarm < warn:
        raise ValueError("阈值需满足 0 <= warn_threshold <= alarm_threshold")

    stats = baseline.get("feature_stats") or {}
    if not isinstance(stats, dict):
        raise ValueError("baseline.feature_stats 必须是 dict")
    quality = str(baseline.get("quality") or "insufficient")
    sample_count = int(_finite_float(baseline.get("sample_count")) or 0)
    base: Dict[str, Any] = {
        "baseline_quality": quality,
        "baseline_sample_count": sample_count,
        "thresholds": {"warn": warn, "alarm": alarm},
    }

    gate_ok = bool(features.get("usable", True))
    gate_reason = str(features.get("reason") or "").strip()
    if not gate_ok:
        return _invalid_result(base, gate_reason or "质量门控未通过")
    if not stats:
        return _invalid_result(base, "基线缺少 feature_stats，请先 enroll")

    excluded = set(str(name) for name in exclude_features)
    feature_z: Dict[str, float] = {}
    for name, stat in stats.items():
        if name in excluded or not isinstance(stat, dict):
            continue
        if name not in features:
            continue
        value = _finite_float(features.get(name))
        median = _finite_float(stat.get("median"))
        if value is None or median is None:
            continue
        scale = _finite_float(stat.get("mad"))
        floor = FEATURE_SCALE_FLOORS.get(name, MIN_ROBUST_SCALE)
        scale = max(abs(scale), floor) if scale is not None else floor
        z = (value - median) / scale
        if not math.isfinite(z):
            continue
        feature_z[name] = round(float(z), 3)

    if not feature_z:
        return _invalid_result(base, "没有可与基线比较的特征（基线/特征字段不重叠）")

    top_pairs = sorted(feature_z.items(), key=lambda pair: abs(pair[1]), reverse=True)[:3]
    top_features = [
        {"name": name, "z": float(z), "direction": "up" if z >= 0 else "down"}
        for name, z in top_pairs
    ]
    deviation = round(float(np.mean([abs(z) for _, z in top_pairs])), 3)

    weighted_sum = 0.0
    weight_total = 0.0
    for name, weight in DIRECTION_WEIGHTS.items():
        if name in feature_z:
            weighted_sum += weight * feature_z[name]
            weight_total += weight
    direction = round(weighted_sum / weight_total, 3) if weight_total > 0 else 0.0
    if direction >= DIRECTION_FLAT_THRESHOLD:
        direction_label = "high"
    elif direction <= -DIRECTION_FLAT_THRESHOLD:
        direction_label = "low"
    else:
        direction_label = "flat"

    if quality != "ok":
        reason = "基线样本不足（quality=%s, sample_count=%d < %d），结果不可用于判级" % (
            quality,
            sample_count,
            MIN_BASELINE_SAMPLES,
        )
        return _invalid_result(
            base, reason, deviation=deviation, direction=direction,
            top_features=top_features, feature_z=feature_z,
        )

    if deviation >= alarm:
        level = "alarm"
    elif deviation >= warn:
        level = "warn"
    else:
        level = "normal"

    return {
        **base,
        "usable": True,
        "reason": None,
        "deviation": deviation,
        "direction": direction,
        "direction_label": direction_label,
        "level": level,
        "top_features": top_features,
        "feature_z": feature_z,
    }


# ---------------------------------------------------------------------------
# SQLite 存储（只新增 emotion_baseline 表，不改动现有表）
# ---------------------------------------------------------------------------


def _connect(db_path: str) -> sqlite3.Connection:
    path = _expand_path(db_path)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10.0)
    connection.row_factory = sqlite3.Row
    return connection


def _table_exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='emotion_baseline'"
    ).fetchone()
    return row is not None


def _row_to_baseline(row: sqlite3.Row) -> Dict[str, Any]:
    feature_stats: Dict[str, Any] = {}
    raw_features = row["features"]
    if raw_features:
        try:
            parsed = json.loads(raw_features)
            if isinstance(parsed, dict):
                feature_stats = parsed
        except (TypeError, ValueError) as exc:
            logger.warning("基线 features JSON 解析失败: %s", exc)
    return {
        "node_id": row["node_id"],
        "inmate_id": row["inmate_id"],
        "version": int(row["version"] or BASELINE_VERSION),
        "sample_count": int(row["sample_count"] or 0),
        "feature_stats": feature_stats,
        "quality": str(row["quality"] or "insufficient"),
        "created_at": int(row["created_at"] or 0),
        "updated_at": int(row["updated_at"] or 0),
    }


def save_baseline(
    db_path: str,
    node_id: str,
    inmate_id: Optional[str],
    baseline: Dict[str, Any],
) -> Dict[str, Any]:
    """保存/更新某节点的个人基线（node_id 主键，重复 enroll 覆盖）。

    created_at 保留首次建立时间，updated_at 刷新为本次写入时间。
    """
    node = str(node_id or "").strip()
    if not node:
        raise ValueError("node_id 不能为空")
    if not isinstance(baseline, dict):
        raise ValueError("baseline 必须是 dict")
    feature_stats = baseline.get("feature_stats") or {}
    if not isinstance(feature_stats, dict):
        raise ValueError("baseline.feature_stats 必须是 dict")

    now = int(time.time())
    created_at = int(_finite_float(baseline.get("created_at")) or now)
    sample_count = int(_finite_float(baseline.get("sample_count")) or 0)
    version = int(_finite_float(baseline.get("version")) or BASELINE_VERSION)
    quality = str(baseline.get("quality") or "insufficient")
    payload = json.dumps(feature_stats, ensure_ascii=False, sort_keys=True)

    connection = _connect(db_path)
    try:
        with connection:
            connection.execute(SCHEMA_SQL)
            existing = connection.execute(
                "SELECT created_at FROM emotion_baseline WHERE node_id=?", (node,)
            ).fetchone()
            if existing is not None:
                created_at = int(existing["created_at"] or created_at)
            connection.execute(
                """
                INSERT INTO emotion_baseline
                    (node_id, inmate_id, version, sample_count, features, quality, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    inmate_id=excluded.inmate_id,
                    version=excluded.version,
                    sample_count=excluded.sample_count,
                    features=excluded.features,
                    quality=excluded.quality,
                    updated_at=excluded.updated_at
                """,
                (
                    node,
                    str(inmate_id) if inmate_id is not None else None,
                    version,
                    sample_count,
                    payload,
                    quality,
                    created_at,
                    now,
                ),
            )
    finally:
        connection.close()

    return {
        "node_id": node,
        "inmate_id": str(inmate_id) if inmate_id is not None else None,
        "version": version,
        "sample_count": sample_count,
        "quality": quality,
        "created_at": created_at,
        "updated_at": now,
    }


def load_baseline(db_path: str, node_id: str) -> Optional[Dict[str, Any]]:
    """读取某节点的基线；库/表/记录不存在时返回 None，不创建任何文件。"""
    path = _expand_path(db_path)
    if not os.path.isfile(path):
        return None
    node = str(node_id or "").strip()
    if not node:
        return None
    connection = sqlite3.connect(path, timeout=10.0)
    connection.row_factory = sqlite3.Row
    try:
        if not _table_exists(connection):
            return None
        row = connection.execute(
            "SELECT * FROM emotion_baseline WHERE node_id=?", (node,)
        ).fetchone()
    except sqlite3.DatabaseError as exc:
        raise ValueError("读取基线数据库失败: %s" % exc) from exc
    finally:
        connection.close()
    if row is None:
        return None
    return _row_to_baseline(row)


def list_baselines(db_path: str) -> List[Dict[str, Any]]:
    """列出全部节点基线（按 updated_at 倒序）；库/表不存在时返回空列表。"""
    path = _expand_path(db_path)
    if not os.path.isfile(path):
        return []
    connection = sqlite3.connect(path, timeout=10.0)
    connection.row_factory = sqlite3.Row
    try:
        if not _table_exists(connection):
            return []
        rows = connection.execute(
            "SELECT * FROM emotion_baseline ORDER BY updated_at DESC, node_id ASC"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise ValueError("读取基线数据库失败: %s" % exc) from exc
    finally:
        connection.close()
    return [_row_to_baseline(row) for row in rows]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _format_ts(ts: int) -> str:
    if not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except (OverflowError, OSError, ValueError):
        return str(ts)


def _error(message: str) -> None:
    print("错误: %s" % message, file=sys.stderr)


def _db_path_for_cli(db_arg: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """解析 --db；未显式指定且默认库不存在时返回错误信息（避免误建中心库）。"""
    if db_arg:
        return _expand_path(db_arg), None
    default = _expand_path(DEFAULT_DB_PATH)
    if os.path.isfile(default):
        return default, None
    return None, "默认数据库不存在: %s；请用 --db 显式指定数据库路径" % default


def _extract_safe(wav_path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        return extract_features(wav_path=wav_path), None
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, str(exc)


def _cmd_enroll(args: argparse.Namespace) -> int:
    db_path, db_error = _db_path_for_cli(args.db)
    if db_error or db_path is None:
        _error(db_error or "数据库路径无效")
        return 2
    directory = os.path.abspath(os.path.expanduser(str(args.dir)))
    if not os.path.isdir(directory):
        _error("目录不存在: %s" % directory)
        return 2
    pattern = str(args.pattern or "*.wav")
    files = sorted(path for path in pathlib.Path(directory).glob(pattern) if path.is_file())
    if not files:
        _error("目录内没有匹配 %s 的文件: %s" % (pattern, directory))
        return 2

    features: List[Dict[str, Any]] = []
    skipped: List[Tuple[str, str]] = []
    for file_path in files:
        item, failure = _extract_safe(str(file_path))
        if item is None:
            skipped.append((file_path.name, failure or "读取失败"))
            continue
        features.append(item)

    usable = [item for item in features if item.get("usable")]
    if not usable:
        _error("没有可用样本（共 %d 个文件，全部未通过质量门控/读取失败）" % len(files))
        return 1

    baseline = build_baseline(features)
    saved = save_baseline(db_path, args.node, args.inmate, baseline)

    print("节点: %s  犯人: %s" % (saved["node_id"], saved["inmate_id"] or "-"))
    print("目录: %s  匹配文件: %d (%s)" % (directory, len(files), pattern))
    print(
        "可用样本: %d/%d  quality=%s  特征项: %d  version=%d"
        % (len(usable), len(features), saved["quality"], len(baseline["feature_stats"]), saved["version"])
    )
    if skipped:
        for name, failure in skipped[:5]:
            print("  跳过 %s: %s" % (name, failure))
        if len(skipped) > 5:
            print("  ... 其余 %d 个跳过" % (len(skipped) - 5))
    unusable = len(features) - len(usable)
    if unusable:
        print("  门控未通过: %d 条（已从基线剔除）" % unusable)
    print("数据库: %s" % db_path)
    if saved["quality"] != "ok":
        print("WARN: 可用样本 < %d，基线 quality=insufficient，仅可用于调试" % MIN_BASELINE_SAMPLES)
    return 0


def _cmd_score(args: argparse.Namespace) -> int:
    db_path, db_error = _db_path_for_cli(args.db)
    if db_error or db_path is None:
        _error(db_error or "数据库路径无效")
        return 2
    wav_path = os.path.abspath(os.path.expanduser(str(args.wav)))
    if not os.path.isfile(wav_path):
        _error("WAV 文件不存在: %s" % wav_path)
        return 2
    baseline = load_baseline(db_path, args.node)
    if baseline is None:
        _error("未找到节点 %s 的基线，请先 enroll" % args.node)
        return 2
    item, failure = _extract_safe(wav_path)
    if item is None:
        _error("特征提取失败: %s" % (failure or "未知原因"))
        return 1
    result = score_features(
        item,
        baseline,
        warn_threshold=args.warn,
        alarm_threshold=args.alarm,
    )

    print("节点: %s  文件: %s" % (args.node, wav_path))
    print("usable: %s  level: %s" % (result["usable"], result["level"]))
    if result["reason"]:
        print("reason: %s" % result["reason"])
    print(
        "deviation: %s  direction: %s (%s)"
        % (
            "-" if result["deviation"] is None else "%.3f" % result["deviation"],
            "-" if result["direction"] is None else "%+.3f" % result["direction"],
            result["direction_label"] or "-",
        )
    )
    print(
        "baseline: quality=%s samples=%d  thresholds: warn=%.2f alarm=%.2f"
        % (
            result["baseline_quality"],
            result["baseline_sample_count"],
            result["thresholds"]["warn"],
            result["thresholds"]["alarm"],
        )
    )
    if result["top_features"]:
        print("top_features:")
        for entry in result["top_features"]:
            print(
                "  %-22s z=%+.3f  %s"
                % (entry["name"], entry["z"], "偏高" if entry["direction"] == "up" else "偏低")
            )
    return 0


def _resolve_manifest_path(raw: str, manifest_dir: str) -> str:
    path = os.path.expanduser(str(raw))
    if os.path.isabs(path):
        return path
    candidate = os.path.join(manifest_dir, path)
    if os.path.exists(candidate):
        return candidate
    if os.path.exists(path):
        return os.path.abspath(path)
    return candidate


def _read_manifest(manifest_path: str) -> Tuple[List[Tuple[str, str]], int]:
    """读取 TSV（文件路径<TAB>标签），跳过空行与 # 注释；返回 (rows, 坏行数)。"""
    rows: List[Tuple[str, str]] = []
    bad = 0
    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))
    with io.open(manifest_path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split("\t")
            if len(parts) < 2:
                bad += 1
                continue
            raw_path = parts[0].strip()
            label = parts[1].strip()
            if not raw_path or not label:
                bad += 1
                continue
            rows.append((_resolve_manifest_path(raw_path, manifest_dir), label))
    return rows, bad


def _cmd_eval(args: argparse.Namespace) -> int:
    db_path, db_error = _db_path_for_cli(args.db)
    if db_error or db_path is None:
        _error(db_error or "数据库路径无效")
        return 2
    manifest_path = os.path.abspath(os.path.expanduser(str(args.manifest)))
    if not os.path.isfile(manifest_path):
        _error("manifest 不存在: %s" % manifest_path)
        return 2
    baseline = load_baseline(db_path, args.node)
    if baseline is None:
        _error("未找到节点 %s 的基线，请先 enroll" % args.node)
        return 2
    rows, bad_lines = _read_manifest(manifest_path)
    if bad_lines:
        print("WARN: manifest 有 %d 行格式不正确（需 TAB 分隔的文件路径<TAB>标签）" % bad_lines, file=sys.stderr)
    if not rows:
        _error("manifest 为空: %s" % manifest_path)
        return 2

    groups: Dict[str, Dict[str, Any]] = {}
    for wav_path, label in rows:
        group = groups.setdefault(
            label,
            {"n": 0, "usable": 0, "deviations": [], "levels": {"normal": 0, "warn": 0, "alarm": 0, "invalid": 0}},
        )
        group["n"] += 1
        item, failure = _extract_safe(wav_path)
        if item is None:
            group["levels"]["invalid"] += 1
            logger.warning("评测文件读取失败 %s: %s", wav_path, failure)
            continue
        result = score_features(
            item,
            baseline,
            warn_threshold=args.warn,
            alarm_threshold=args.alarm,
        )
        if result["deviation"] is not None:
            group["deviations"].append(float(result["deviation"]))
        if result["usable"]:
            group["usable"] += 1
        group["levels"][result["level"]] += 1

    header = "%-18s %5s %7s %10s %10s %11s  %s" % (
        "label", "n", "usable", "dev_mean", "dev_max", "warn_ratio", "level(normal/warn/alarm/invalid)"
    )
    print(header)
    print("-" * len(header))
    for label, group in groups.items():
        deviations = group["deviations"]
        dev_mean = sum(deviations) / len(deviations) if deviations else None
        dev_max = max(deviations) if deviations else None
        usable = group["usable"]
        warn_ratio = (group["levels"]["warn"] + group["levels"]["alarm"]) / usable if usable else 0.0
        levels = group["levels"]
        print(
            "%-18s %5d %7d %10s %10s %11s  %d/%d/%d/%d"
            % (
                label,
                group["n"],
                usable,
                "-" if dev_mean is None else "%.3f" % dev_mean,
                "-" if dev_max is None else "%.3f" % dev_max,
                "%.3f" % warn_ratio,
                levels["normal"],
                levels["warn"],
                levels["alarm"],
                levels["invalid"],
            )
        )
    print("-" * len(header))
    print("节点: %s  基线: quality=%s samples=%d  阈值: warn=%.2f alarm=%.2f"
          % (args.node, baseline["quality"], baseline["sample_count"], args.warn, args.alarm))
    print("说明: warn_ratio = (warn+alarm) / usable；invalid 含质量门控未通过/读取失败。")
    total_usable = sum(group["usable"] for group in groups.values())
    return 0 if total_usable > 0 else 1


def _cmd_list(args: argparse.Namespace) -> int:
    db_path, db_error = _db_path_for_cli(args.db)
    if db_error or db_path is None:
        _error(db_error or "数据库路径无效")
        return 2
    if not os.path.isfile(db_path):
        _error("数据库不存在: %s" % db_path)
        return 2
    try:
        baselines = list_baselines(db_path)
    except ValueError as exc:
        _error(str(exc))
        return 2
    if not baselines:
        print("（暂无基线） 数据库: %s" % db_path)
        return 0
    header = "%-20s %-16s %7s %6s %12s  %-19s  %-19s" % (
        "node_id", "inmate_id", "samples", "feats", "quality", "created_at", "updated_at"
    )
    print(header)
    print("-" * len(header))
    for baseline in baselines:
        print(
            "%-20s %-16s %7d %6d %12s  %-19s  %-19s"
            % (
                baseline["node_id"],
                baseline["inmate_id"] or "-",
                baseline["sample_count"],
                len(baseline["feature_stats"]),
                baseline["quality"],
                _format_ts(baseline["created_at"]),
                _format_ts(baseline["updated_at"]),
            )
        )
    print("-" * len(header))
    print("共 %d 个节点基线  数据库: %s" % (len(baselines), db_path))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.emotion_baseline",
        description="个人语音基线偏离（M1 离线验证）：建基线 / 打分 / 离线评测 / 列表",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python -m app.emotion_baseline enroll --node N001 --inmate P001 --dir /data/clips/n001 --db ./wscf.db\n"
            "  python -m app.emotion_baseline score --node N001 --wav clip.wav --db ./wscf.db\n"
            "  python -m app.emotion_baseline eval --db ./wscf.db --node N001 --manifest manifest.tsv\n"
            "  python -m app.emotion_baseline list --db ./wscf.db\n"
            "默认数据库: %s（本地不存在时请显式 --db）" % DEFAULT_DB_PATH
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    enroll = subparsers.add_parser("enroll", help="用一个目录内的 WAV 建立个人基线")
    enroll.add_argument("--node", required=True, help="节点 ID（设备/岗位，1:1 绑定）")
    enroll.add_argument("--inmate", default=None, help="犯人 ID（可选）")
    enroll.add_argument("--dir", required=True, help="样本目录")
    enroll.add_argument("--db", default=None, help="SQLite 数据库路径（默认 %s）" % DEFAULT_DB_PATH)
    enroll.add_argument("--pattern", default="*.wav", help="文件匹配模式（默认 *.wav）")
    enroll.set_defaults(func=_cmd_enroll)

    score = subparsers.add_parser("score", help="对单个 WAV 相对个人基线打分")
    score.add_argument("--node", required=True, help="节点 ID")
    score.add_argument("--wav", required=True, help="待打分 WAV")
    score.add_argument("--db", default=None, help="SQLite 数据库路径（默认 %s）" % DEFAULT_DB_PATH)
    score.add_argument("--warn", type=float, default=DEFAULT_WARN_THRESHOLD, help="warn 阈值（默认 5.0）")
    score.add_argument("--alarm", type=float, default=DEFAULT_ALARM_THRESHOLD, help="alarm 阈值（默认 7.0）")
    score.set_defaults(func=_cmd_score)

    evaluate = subparsers.add_parser("eval", help="按 manifest（文件<TAB>标签）离线评测")
    evaluate.add_argument("--db", required=True, help="SQLite 数据库路径")
    evaluate.add_argument("--node", required=True, help="节点 ID")
    evaluate.add_argument("--manifest", required=True, help="TSV：文件路径<TAB>标签")
    evaluate.add_argument("--warn", type=float, default=DEFAULT_WARN_THRESHOLD, help="warn 阈值（默认 5.0）")
    evaluate.add_argument("--alarm", type=float, default=DEFAULT_ALARM_THRESHOLD, help="alarm 阈值（默认 7.0）")
    evaluate.set_defaults(func=_cmd_eval)

    list_parser = subparsers.add_parser("list", help="列出全部节点基线")
    list_parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    list_parser.set_defaults(func=_cmd_list)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ValueError as exc:
        _error(str(exc))
        return 2
    except sqlite3.DatabaseError as exc:
        _error("数据库错误: %s" % exc)
        return 2
    except KeyboardInterrupt:  # pragma: no cover
        print("已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
