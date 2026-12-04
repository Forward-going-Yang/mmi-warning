#!/usr/bin/env python3
"""情绪基线 M1 自测 + 离线冒烟。

运行：
    cd /home/Nain_an/Games/WSCF
    .venv-portal/bin/python scripts/test_emotion_baseline.py

覆盖：
1. WAV 读取（16bit 单/立体声、8k 重采样、损坏/8bit/空文件）
2. 质量门控（正常/静音/削波/白噪声/过短）
3. 特征语义（F0、音节率、停顿、char_rate、duration_ms）
4. 基线构建（median + 1.4826*MAD、<5 样本 insufficient、剔除不可用样本）
5. 评分（正常 vs 更响/更高/更快/更轻、方向、阈值、门控、可复现）
6. SQLite 存储（save/load/list/覆盖/不创建缺失库/不破坏其它表）
7. CLI（四子命令 --help + enroll/score/eval/list 端到端）
8. demo 冒烟（demo-inputs/audio：normal 切窗建基线，anomaly 打分）
9. 真实音频冒烟（.dev-data/emotion-sample：前 40 normal 建基线，20 段留存 +
   4 段 anomaly；未标注数据，只输出分布，不作验收结论）

退出码：0 = 无 FAIL；1 = 存在 FAIL。
仅依赖 numpy + 标准库；所有临时文件都在 tempfile 目录内并自动清理。
"""
from __future__ import annotations

import hashlib
import math
import sqlite3
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.emotion_baseline import (  # noqa: E402
    DEFAULT_ALARM_THRESHOLD,
    DEFAULT_WARN_THRESHOLD,
    FEATURE_NAMES,
    MIN_BASELINE_SAMPLES,
    MIN_ROBUST_SCALE,
    SCORED_FEATURES,
    build_baseline,
    extract_features,
    list_baselines,
    load_baseline,
    save_baseline,
    score_features,
)

SR = 16000
DEMO_NORMAL = ROOT / "demo-inputs" / "audio" / "demo-normal.wav"
DEMO_ANOMALY = ROOT / "demo-inputs" / "audio" / "demo-anomaly.wav"
REAL_DIR = ROOT / ".dev-data" / "emotion-sample"

_COUNTS = {"PASS": 0, "FAIL": 0, "SKIP": 0, "REPORT": 0}
_FAILED: List[str] = []


# ---------------------------------------------------------------------------
# 结果记录
# ---------------------------------------------------------------------------


def check(name: str, condition: bool, detail: str = "") -> bool:
    if condition:
        _COUNTS["PASS"] += 1
        print("  [PASS] %s" % name)
        return True
    _COUNTS["FAIL"] += 1
    _FAILED.append(name)
    print("  [FAIL] %s%s" % (name, ("  ::  " + detail) if detail else ""))
    return False


def check_raises_value_error(name: str, func: Callable[[], Any]) -> None:
    try:
        func()
    except ValueError:
        check(name, True)
    except Exception as exc:  # noqa: BLE001 - 测试里需要区分异常类型
        check(name, False, "抛出了 %s 而不是 ValueError: %s" % (type(exc).__name__, exc))
    else:
        check(name, False, "没有抛出 ValueError")


def skip(name: str, detail: str = "") -> None:
    _COUNTS["SKIP"] += 1
    print("  [SKIP] %s%s" % (name, ("  ::  " + detail) if detail else ""))


def report(name: str, detail: str = "") -> None:
    _COUNTS["REPORT"] += 1
    print("  [REPORT] %s%s" % (name, ("  ::  " + detail) if detail else ""))


def section(title: str) -> None:
    print("\n=== %s ===" % title)


def run_group(title: str, func: Callable[[], None]) -> None:
    section(title)
    try:
        func()
    except Exception as exc:  # noqa: BLE001 - 单个分组异常不应中断全部自测
        check("%s 分组未抛异常" % title, False, "%s: %s" % (type(exc).__name__, exc))


# ---------------------------------------------------------------------------
# 合成音频工具
# ---------------------------------------------------------------------------


def write_wav(path: Path, samples: np.ndarray, sr: int = SR, channels: int = 1) -> None:
    """写 16bit PCM WAV；样本超界时按 [-1,1] 削波（削波变体故意利用这一点）。"""
    data = np.asarray(samples, dtype=np.float64)
    if channels > 1:
        data = np.repeat(data[:, None], channels, axis=1).reshape(-1)
    pcm = np.round(np.clip(data, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(pcm.tobytes())


def read_wav_samples(path: Path) -> Tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        sr = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples, sr


def synthesize_voice(
    duration_s: float = 2.0,
    f0: float = 220.0,
    level_dbfs: float = -26.0,
    am_hz: float = 4.0,
    sr: int = SR,
    lead_s: float = 0.22,
    tail_s: float = 0.22,
    gap_s: float = 0.10,
    segments: int = 3,
) -> np.ndarray:
    """确定性合成“人声样”信号：谐波 + AM 包络 + 段间短停顿。

    无随机噪声（便于断言），首尾静音提供噪声底/停顿，段间 100ms < 200ms
    不会被计为长停顿。
    """
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    speech_span = max(0.1, duration_s - lead_s - tail_s)
    seg_len = max(0.05, (speech_span - (segments - 1) * gap_s) / segments)
    phases = (0.0, 0.7, 1.9, 3.1)
    tone = np.zeros(n, dtype=np.float64)
    mask = np.zeros(n, dtype=bool)
    for index in range(segments):
        start = lead_s + index * (seg_len + gap_s)
        end = start + seg_len
        i0 = int(round(start * sr))
        i1 = min(n, int(round(end * sr)))
        if i1 <= i0:
            continue
        local_t = t[i0:i1] - start
        base = sum(
            amplitude * np.sin(2.0 * math.pi * harmonic * f0 * local_t + phases[harmonic - 1])
            for harmonic, amplitude in ((1, 1.0), (2, 0.5), (3, 0.3), (4, 0.2))
        )
        envelope = 1.0 + 0.6 * np.sin(2.0 * math.pi * am_hz * local_t + 0.3)
        tone[i0:i1] = base * envelope
        mask[i0:i1] = True
    if not bool(mask.any()):
        return tone
    rms = float(np.sqrt(np.mean(tone[mask] ** 2)))
    tone *= (10.0 ** (level_dbfs / 20.0)) / max(rms, 1e-12)
    return tone


# ---------------------------------------------------------------------------
# 数据集
# ---------------------------------------------------------------------------


class DataSet:
    """一次自测用到的合成文件、特征与基线。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.synth_dir = root / "synth"
        self.synth_dir.mkdir(parents=True, exist_ok=True)
        self.normal_paths: List[Path] = []
        self.variant_paths: Dict[str, Path] = {}
        self.special_paths: Dict[str, Path] = {}
        self.normal_features: List[Dict[str, Any]] = []
        self.base: Dict[str, Any] = {}
        self._build()

    def _build(self) -> None:
        # 基线：6 段正常音，基频 218~223Hz（中心 ~220），电平 -26±0.3dBFS，4Hz AM
        for index in range(6):
            path = self.synth_dir / ("normal_%d.wav" % index)
            write_wav(
                path,
                synthesize_voice(
                    duration_s=2.0,
                    f0=218.0 + index,
                    level_dbfs=-26.0 + (-0.3 if index % 3 == 0 else (0.3 if index % 3 == 2 else 0.0)),
                    am_hz=4.0,
                ),
            )
            self.normal_paths.append(path)
        self.normal_features = [extract_features(wav_path=str(path)) for path in self.normal_paths]
        self.base = build_baseline(self.normal_features)

        variants = {
            "loud": dict(level_dbfs=-16.0),
            "high_f0": dict(f0=260.0),
            "fast": dict(am_hz=7.0),
            "quiet": dict(level_dbfs=-36.0),
        }
        for name, overrides in variants.items():
            path = self.synth_dir / (name + ".wav")
            kwargs: Dict[str, Any] = dict(duration_s=2.0, f0=221.0, level_dbfs=-26.0, am_hz=4.0)
            kwargs.update(overrides)
            write_wav(path, synthesize_voice(**kwargs))
            self.variant_paths[name] = path

        # 特殊样本：静音 / 削波 / 白噪声 / 过短 / 立体声 8k / 损坏 / 空 / 8bit
        silence = self.synth_dir / "silence.wav"
        write_wav(silence, np.zeros(int(2.0 * SR)))
        self.special_paths["silence"] = silence

        clipped = self.synth_dir / "clipped.wav"
        write_wav(clipped, synthesize_voice(duration_s=2.0, level_dbfs=6.0))
        self.special_paths["clipped"] = clipped

        rng = np.random.default_rng(20261202)
        noise = self.synth_dir / "noise.wav"
        write_wav(noise, rng.normal(0.0, 0.1, int(2.0 * SR)))
        self.special_paths["noise"] = noise

        short = self.synth_dir / "short.wav"
        short_t = np.arange(int(0.3 * SR), dtype=np.float64) / SR
        write_wav(short, 0.05 * np.sin(2.0 * math.pi * 220.0 * short_t))
        self.special_paths["short"] = short

        stereo8k = self.synth_dir / "stereo_8k.wav"
        write_wav(stereo8k, synthesize_voice(duration_s=2.0, f0=220.0, sr=8000), sr=8000, channels=2)
        self.special_paths["stereo_8k"] = stereo8k

        corrupt = self.synth_dir / "corrupt.wav"
        corrupt.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
        self.special_paths["corrupt"] = corrupt

        empty = self.synth_dir / "empty.wav"
        with wave.open(str(empty), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SR)
            handle.writeframes(b"")
        self.special_paths["empty"] = empty

        eight_bit = self.synth_dir / "eight_bit.wav"
        with wave.open(str(eight_bit), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(1)
            handle.setframerate(SR)
            handle.writeframes(bytes([128]) * 1600)
        self.special_paths["eight_bit"] = eight_bit


# ---------------------------------------------------------------------------
# 1) WAV 读取与重采样
# ---------------------------------------------------------------------------


def test_wav_reading(ctx: DataSet) -> None:
    features = extract_features(wav_path=str(ctx.normal_paths[0]))
    check("正常 WAV 可读且可用", bool(features["usable"]), str(features.get("reason")))
    check(
        "duration_s 与文件时长一致",
        abs(float(features["duration_s"]) - 2.0) < 0.02,
        "duration_s=%r" % features["duration_s"],
    )
    check(
        "合成音 F0 检测准确（220Hz±10）",
        features["f0_median"] is not None and abs(float(features["f0_median"]) - 218.0) < 10.0,
        "f0_median=%r" % features["f0_median"],
    )

    bytes_features = extract_features(wav_bytes=ctx.normal_paths[0].read_bytes())
    check(
        "wav_bytes 与 wav_path 结果一致",
        bytes_features["duration_s"] == features["duration_s"]
        and bytes_features["f0_median"] == features["f0_median"],
    )
    check_raises_value_error(
        "同时给 wav_path 与 wav_bytes 抛 ValueError",
        lambda: extract_features(wav_path=str(ctx.normal_paths[0]), wav_bytes=b"x"),
    )
    check_raises_value_error("两个输入都不给抛 ValueError", lambda: extract_features())

    stereo = extract_features(wav_path=str(ctx.special_paths["stereo_8k"]))
    check("8k 立体声可读且可用（线性重采样到 16k）", bool(stereo["usable"]), str(stereo.get("reason")))
    check(
        "8k 立体声时长保持 2.0s",
        abs(float(stereo["duration_s"]) - 2.0) < 0.03,
        "duration_s=%r" % stereo["duration_s"],
    )
    check(
        "8k 立体声 F0 仍约 220Hz",
        stereo["f0_median"] is not None and abs(float(stereo["f0_median"]) - 220.0) < 12.0,
        "f0_median=%r" % stereo["f0_median"],
    )

    check_raises_value_error(
        "损坏 WAV 抛 ValueError", lambda: extract_features(wav_path=str(ctx.special_paths["corrupt"]))
    )
    check_raises_value_error(
        "空 WAV 抛 ValueError", lambda: extract_features(wav_path=str(ctx.special_paths["empty"]))
    )
    check_raises_value_error(
        "8bit WAV 抛 ValueError", lambda: extract_features(wav_path=str(ctx.special_paths["eight_bit"]))
    )


# ---------------------------------------------------------------------------
# 2) 质量门控
# ---------------------------------------------------------------------------


def test_quality_gate(ctx: DataSet) -> None:
    normal = ctx.normal_features[0]
    check("正常样本 gate 全通过", all(bool(v) for v in normal["gate"].values()), str(normal["gate"]))
    check("正常样本 reason 为空", normal["reason"] is None)

    silence = extract_features(wav_path=str(ctx.special_paths["silence"]))
    check("静音样本 usable=False", silence["usable"] is False)
    check("静音样本 reason 含 voiced_ratio/snr", "voiced_ratio" in (silence["reason"] or ""))
    check("静音样本仍返回特征（duration_s）", silence["duration_s"] is not None)
    check("静音样本 f0 为 None", silence["f0_median"] is None)

    clipped = extract_features(wav_path=str(ctx.special_paths["clipped"]))
    check("削波样本 usable=False", clipped["usable"] is False)
    check("削波样本 reason 含 clipping", "clipping" in (clipped["reason"] or ""))
    check(
        "削波样本 clipping_ratio >= 1%",
        float(clipped["clipping_ratio"]) >= 0.01,
        "clipping_ratio=%r" % clipped["clipping_ratio"],
    )

    noise = extract_features(wav_path=str(ctx.special_paths["noise"]))
    check("白噪声样本 usable=False", noise["usable"] is False)

    short = extract_features(wav_path=str(ctx.special_paths["short"]))
    check("过短样本 usable=False", short["usable"] is False)
    check("过短样本 reason 含 duration", "duration" in (short["reason"] or ""))


# ---------------------------------------------------------------------------
# 3) 特征语义
# ---------------------------------------------------------------------------


def test_feature_semantics(ctx: DataSet) -> None:
    normal = ctx.normal_features[0]
    missing = [name for name in FEATURE_NAMES if name not in normal]
    check("返回全部 12 项特征", not missing, "缺少 %s" % missing)
    check(
        "段间 100ms 停顿不计入 pause_ratio",
        float(normal["pause_ratio"]) <= 0.05,
        "pause_ratio=%r" % normal["pause_ratio"],
    )
    check(
        "4Hz AM 的音节率落在 3~7/s",
        3.0 <= float(normal["syllable_rate"]) <= 7.0,
        "syllable_rate=%r" % normal["syllable_rate"],
    )
    check("f0_iqr/f0_std 为有限值", normal["f0_iqr"] is not None and normal["f0_std"] is not None)
    check("谱质心 > 0", float(normal["spectral_centroid_mean"]) > 0.0)
    check("正常样本无削波", float(normal["clipping_ratio"]) == 0.0)
    check("snr_proxy_db >= 8dB", float(normal["snr_proxy_db"]) >= 8.0)

    text = "我不想活了别过来"  # 8 个非空白字符
    with_text = extract_features(wav_path=str(ctx.normal_paths[0]), text=text, duration_ms=2000)
    expected = len(text) / float(with_text["voiced_s"])
    check(
        "char_rate = 字符数 / 有声秒数",
        abs(float(with_text["char_rate"]) - expected) < 1e-4,
        "char_rate=%r expected=%.6f" % (with_text["char_rate"], expected),
    )
    check("duration_ms 透传为 input_duration_ms", with_text.get("input_duration_ms") == 2000)
    check("无 text 时不返回 char_rate", "char_rate" not in normal)
    check_raises_value_error(
        "duration_ms 非整数抛 ValueError",
        lambda: extract_features(wav_path=str(ctx.normal_paths[0]), duration_ms="abc"),
    )


# ---------------------------------------------------------------------------
# 4) 基线构建
# ---------------------------------------------------------------------------


def test_baseline(ctx: DataSet) -> None:
    baseline = ctx.base
    check("6 样本基线 quality=ok", baseline["quality"] == "ok", str(baseline["quality"]))
    check("sample_count=6", baseline["sample_count"] == 6, str(baseline["sample_count"]))
    check("version=1", baseline["version"] == 1)
    check("created_at 为整数时间戳", isinstance(baseline["created_at"], int) and baseline["created_at"] > 0)
    missing = [name for name in FEATURE_NAMES if name not in baseline["feature_stats"]]
    check("每个特征都有 median/mad", not missing, "缺少 %s" % missing)
    bad_stats = [
        name
        for name, stat in baseline["feature_stats"].items()
        if not isinstance(stat.get("median"), (int, float)) or not isinstance(stat.get("mad"), (int, float))
    ]
    check("feature_stats 结构为 {median, mad}", not bad_stats, "异常 %s" % bad_stats)
    too_small = [
        name
        for name, stat in baseline["feature_stats"].items()
        if float(stat["mad"]) < MIN_ROBUST_SCALE - 1e-12
    ]
    check("mad 兜底下限 >= %.0e" % MIN_ROBUST_SCALE, not too_small, "异常 %s" % too_small)
    check(
        "f0_median 基线中位数约 220Hz",
        abs(float(baseline["feature_stats"]["f0_median"]["median"]) - 220.0) < 5.0,
        str(baseline["feature_stats"]["f0_median"]),
    )

    small = build_baseline(ctx.normal_features[:3])
    check("<5 样本基线 quality=insufficient", small["quality"] == "insufficient", str(small["quality"]))
    check("<5 样本 sample_count=3", small["sample_count"] == 3)

    silence_features = extract_features(wav_path=str(ctx.special_paths["silence"]))
    with_unusable = build_baseline(ctx.normal_features + [silence_features])
    check("不可用样本不参与基线", with_unusable["sample_count"] == 6, str(with_unusable["sample_count"]))

    raw = [{"f0_median": 220.0, "rms_db_mean": -26.0}, {"f0_median": 222.0, "rms_db_mean": -27.0}]
    raw_baseline = build_baseline(raw)
    check("缺少 usable 字段的历史特征视为可用", raw_baseline["sample_count"] == 2)

    empty = build_baseline([])
    check("空列表返回 sample_count=0 / insufficient", empty["sample_count"] == 0 and empty["quality"] == "insufficient")


# ---------------------------------------------------------------------------
# 5) 评分
# ---------------------------------------------------------------------------


def test_scoring(ctx: DataSet) -> None:
    baseline = ctx.base
    normal_scores = [score_features(features, baseline) for features in ctx.normal_features]
    check("正常样本全部可评分", all(result["usable"] for result in normal_scores))
    normal_mean = float(np.mean([result["deviation"] for result in normal_scores]))
    check("正常样本 deviation 均值 < 1.5", normal_mean < 1.5, "mean=%.3f" % normal_mean)
    check("正常样本 level 全为 normal", all(result["level"] == "normal" for result in normal_scores))

    variant_scores: Dict[str, Dict[str, Any]] = {}
    for name, path in ctx.variant_paths.items():
        variant_scores[name] = score_features(extract_features(wav_path=str(path)), baseline)
    requirement_threshold = normal_mean + 1.0
    for name in ("loud", "high_f0", "fast"):
        result = variant_scores[name]
        check(
            "%s 变体 deviation > 正常均值+1 (%.3f)" % (name, requirement_threshold),
            result["deviation"] is not None and float(result["deviation"]) > requirement_threshold,
            "deviation=%r" % result["deviation"],
        )
        check(
            "%s 变体 direction > 0（激活偏高）" % name,
            result["direction"] is not None and float(result["direction"]) > 0.0,
            "direction=%r" % result["direction"],
        )
    check(
        "quiet 变体 deviation > 正常均值+1 且 direction < 0",
        float(variant_scores["quiet"]["deviation"]) > requirement_threshold
        and float(variant_scores["quiet"]["direction"]) < 0.0,
        "dev=%r dir=%r" % (variant_scores["quiet"]["deviation"], variant_scores["quiet"]["direction"]),
    )

    loud = variant_scores["loud"]
    check("top_features 恰好 3 项", len(loud["top_features"]) == 3, str(loud["top_features"]))
    names = [entry["name"] for entry in loud["top_features"]]
    check("top_features 只含参与评分的特征", all(name in SCORED_FEATURES for name in names), str(names))
    check(
        "top_features 按 |z| 降序",
        [abs(entry["z"]) for entry in loud["top_features"]]
        == sorted((abs(entry["z"]) for entry in loud["top_features"]), reverse=True),
    )
    check("top_features 方向为 up/down", all(entry["direction"] in ("up", "down") for entry in loud["top_features"]))
    check(
        "feature_z 与 top_features 一致",
        all(loud["feature_z"].get(entry["name"]) == entry["z"] for entry in loud["top_features"]),
    )
    check("duration_s 不参与评分", "duration_s" not in loud["feature_z"])
    check(
        "评分输出含 baseline_quality / thresholds",
        loud["baseline_quality"] == "ok" and loud["thresholds"]["warn"] == DEFAULT_WARN_THRESHOLD,
    )

    # 阈值可配：同一结果按不同阈值映射
    loud_features = extract_features(wav_path=str(ctx.variant_paths["loud"]))
    alarm_result = score_features(loud_features, baseline, warn_threshold=0.01, alarm_threshold=0.02)
    warn_result = score_features(loud_features, baseline, warn_threshold=0.01, alarm_threshold=1000.0)
    normal_result = score_features(loud_features, baseline, warn_threshold=1000.0, alarm_threshold=2000.0)
    check("自定义阈值 -> alarm", alarm_result["level"] == "alarm", alarm_result["level"])
    check("自定义阈值 -> warn", warn_result["level"] == "warn", warn_result["level"])
    check("自定义阈值 -> normal", normal_result["level"] == "normal", normal_result["level"])
    check(
        "thresholds 回显",
        alarm_result["thresholds"] == {"warn": 0.01, "alarm": 0.02},
        str(alarm_result["thresholds"]),
    )
    check_raises_value_error(
        "warn > alarm 抛 ValueError",
        lambda: score_features(loud_features, baseline, warn_threshold=5.0, alarm_threshold=1.0),
    )

    silence_score = score_features(extract_features(wav_path=str(ctx.special_paths["silence"])), baseline)
    check("门控不过时 usable=False / level=invalid", silence_score["usable"] is False and silence_score["level"] == "invalid")
    check("门控不过时 deviation 为 None", silence_score["deviation"] is None)
    check("门控不过时 reason 非空", bool(silence_score["reason"]))

    insufficient = build_baseline(ctx.normal_features[:3])
    insufficient_score = score_features(ctx.normal_features[0], insufficient)
    check("基线样本不足时 level=invalid", insufficient_score["level"] == "invalid")
    check("基线样本不足时 usable=False", insufficient_score["usable"] is False)
    check("基线样本不足原因含“样本不足”", "样本不足" in (insufficient_score["reason"] or ""))

    again = extract_features(wav_path=str(ctx.variant_paths["loud"]))
    repeated = score_features(again, baseline)
    check(
        "同文件重复打分一致",
        repeated["deviation"] == loud["deviation"] and repeated["feature_z"] == loud["feature_z"],
    )
    check("同文件重复提取一致", again == loud_features)


# ---------------------------------------------------------------------------
# 6) SQLite 存储
# ---------------------------------------------------------------------------


def test_storage(ctx: DataSet, temp_root: Path) -> None:
    baseline = ctx.base
    db_path = temp_root / "storage.db"

    saved = save_baseline(str(db_path), "N001", "P001", baseline)
    check("save_baseline 返回节点信息", saved["node_id"] == "N001" and saved["sample_count"] == 6)
    loaded = load_baseline(str(db_path), "N001")
    check("load_baseline 可读回基线", loaded is not None)
    if loaded is not None:
        check("读回 sample_count/quality 一致", loaded["sample_count"] == 6 and loaded["quality"] == "ok")
        check("读回 inmate_id 一致", loaded["inmate_id"] == "P001")
        check("读回 feature_stats 一致", loaded["feature_stats"] == baseline["feature_stats"])
    check("load 不存在的节点返回 None", load_baseline(str(db_path), "NOT_EXIST") is None)
    listed = list_baselines(str(db_path))
    check("list_baselines 返回 1 条", len(listed) == 1 and listed[0]["node_id"] == "N001")

    created_at = saved["created_at"]
    updated = dict(baseline)
    updated["sample_count"] = 7
    updated["quality"] = "ok"
    save_baseline(str(db_path), "N001", "P001", updated)
    loaded2 = load_baseline(str(db_path), "N001")
    check("重复 enroll 覆盖同节点", loaded2 is not None and loaded2["sample_count"] == 7)
    check(
        "重复 enroll 保留 created_at、刷新 updated_at",
        loaded2 is not None and loaded2["created_at"] == created_at and loaded2["updated_at"] >= saved["updated_at"],
    )
    check("覆盖后 list 仍只有 1 条", len(list_baselines(str(db_path))) == 1)

    missing_db = temp_root / "missing.db"
    check("缺失库 list 返回空且不创建文件", list_baselines(str(missing_db)) == [] and not missing_db.exists())
    check("缺失库 load 返回 None 且不创建文件", load_baseline(str(missing_db), "N001") is None and not missing_db.exists())

    other_db = temp_root / "with_other_table.db"
    connection = sqlite3.connect(str(other_db))
    try:
        connection.execute("CREATE TABLE unrelated (key TEXT PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO unrelated VALUES ('k', 'v')")
        connection.commit()
    finally:
        connection.close()
    save_baseline(str(other_db), "N002", None, baseline)
    connection = sqlite3.connect(str(other_db))
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        other_value = connection.execute("SELECT value FROM unrelated WHERE key='k'").fetchone()
    finally:
        connection.close()
    check("只新增 emotion_baseline 表", "emotion_baseline" in tables and "unrelated" in tables)
    check("未破坏库内既有表数据", other_value is not None and other_value[0] == "v")

    check_raises_value_error("node_id 为空抛 ValueError", lambda: save_baseline(str(db_path), "", None, baseline))


# ---------------------------------------------------------------------------
# 7) CLI
# ---------------------------------------------------------------------------


def _run_cli(args: Sequence[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.emotion_baseline", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_cli(ctx: DataSet, temp_root: Path) -> None:
    for command in ("enroll", "score", "eval", "list"):
        result = _run_cli([command, "--help"])
        check(
            "CLI %s --help 可用" % command,
            result.returncode == 0 and "usage" in (result.stdout + result.stderr).lower(),
            "rc=%s stderr=%s" % (result.returncode, result.stderr[-200:]),
        )

    db_path = temp_root / "cli.db"
    enroll = _run_cli(
        ["enroll", "--node", "NCLI", "--inmate", "PCLI", "--dir", str(ctx.synth_dir),
         "--pattern", "normal_*.wav", "--db", str(db_path)]
    )
    check("CLI enroll 成功", enroll.returncode == 0, "rc=%s stderr=%s" % (enroll.returncode, enroll.stderr[-300:]))
    check("CLI enroll 创建数据库", db_path.exists())
    check("CLI enroll 输出可用样本", "可用样本: 6/6" in enroll.stdout, enroll.stdout[-300:])

    score = _run_cli(["score", "--node", "NCLI", "--wav", str(ctx.variant_paths["loud"]), "--db", str(db_path)])
    check("CLI score 成功且输出 deviation", score.returncode == 0 and "deviation:" in score.stdout,
          "rc=%s stderr=%s" % (score.returncode, score.stderr[-300:]))

    listing = _run_cli(["list", "--db", str(db_path)])
    check("CLI list 显示节点", listing.returncode == 0 and "NCLI" in listing.stdout)

    manifest = temp_root / "manifest.tsv"
    manifest.write_text(
        "%s\tnormal\n%s\tloud\n" % (ctx.normal_paths[0], ctx.variant_paths["loud"]),
        encoding="utf-8",
    )
    evaluate = _run_cli(["eval", "--db", str(db_path), "--node", "NCLI", "--manifest", str(manifest)])
    check(
        "CLI eval 输出分标签统计",
        evaluate.returncode == 0 and "normal" in evaluate.stdout and "loud" in evaluate.stdout,
        "rc=%s stderr=%s" % (evaluate.returncode, evaluate.stderr[-300:]),
    )

    missing = _run_cli(["list", "--db", str(temp_root / "not_exist.db")], timeout=60)
    check("CLI 对不存在的显式库返回非 0", missing.returncode != 0)


# ---------------------------------------------------------------------------
# 8) demo 冒烟（report，文件不存在则 SKIP）
# ---------------------------------------------------------------------------


def _demo_window_features(demo_path: Path, out_dir: Path) -> List[Dict[str, Any]]:
    """按能量/VAD 把 demo 音频切成重叠窗口，返回可用窗口特征（凑 >=5 个）。"""
    samples, sr = read_wav_samples(demo_path)
    frame_len = max(1, int(round(0.025 * sr)))
    hop = max(1, int(round(0.010 * sr)))
    if samples.size < frame_len:
        return []
    frames = np.lib.stride_tricks.sliding_window_view(samples, frame_len)[::hop]
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    frame_db = np.maximum(20.0 * np.log10(np.maximum(rms, 1e-10)), -120.0)
    noise_floor = max(float(np.percentile(frame_db, 10)), -70.0)
    voiced = frame_db >= noise_floor + 10.0
    indices = np.flatnonzero(voiced)
    if indices.size == 0:
        return []
    start_s = max(0.0, float(indices[0]) * hop / sr - 0.02)
    end_s = min(samples.size / float(sr), (float(indices[-1]) * hop + frame_len) / sr + 0.02)

    out_dir.mkdir(parents=True, exist_ok=True)
    fallback: List[Dict[str, Any]] = []
    for window_s, step_s in ((1.2, 0.25), (1.2, 0.15), (1.0, 0.15), (0.9, 0.10)):
        paths: List[Path] = []
        t = start_s
        while t + window_s <= end_s + 1e-6 and len(paths) < 12:
            segment = samples[int(round(t * sr)):int(round((t + window_s) * sr))]
            path = out_dir / ("w%03d_%03d.wav" % (int(window_s * 100), len(paths)))
            write_wav(path, segment, sr=sr)
            paths.append(path)
            t += step_s
        features = [extract_features(wav_path=str(path)) for path in paths]
        usable = [item for item in features if item.get("usable")]
        fallback = usable
        if len(usable) >= 5:
            return usable
    return fallback


def test_demo_smoke(temp_root: Path) -> None:
    if not DEMO_NORMAL.is_file() or not DEMO_ANOMALY.is_file():
        skip("demo 冒烟", "demo-normal.wav / demo-anomaly.wav 不存在")
        return
    windows = _demo_window_features(DEMO_NORMAL, temp_root / "demo_windows")
    check("demo normal 切出 >=5 个可用窗口", len(windows) >= 5, "usable=%d" % len(windows))
    if len(windows) < 5:
        return
    baseline = build_baseline(windows)
    check("demo normal 基线 quality=ok", baseline["quality"] == "ok", str(baseline["quality"]))
    anomaly_features = extract_features(wav_path=str(DEMO_ANOMALY))
    check("demo anomaly 可用", bool(anomaly_features["usable"]), str(anomaly_features.get("reason")))
    result = score_features(anomaly_features, baseline)

    print("  demo 冒烟（%s 切 %d 窗建基线 -> %s 打分）:" % (DEMO_NORMAL.name, len(windows), DEMO_ANOMALY.name))
    print(
        "    deviation=%.3f direction=%+.3f(%s) level=%s baseline_quality=%s"
        % (
            result["deviation"],
            result["direction"],
            result["direction_label"],
            result["level"],
            result["baseline_quality"],
        )
    )
    print("    top_features: " + ", ".join(
        "%s z=%+.2f %s" % (entry["name"], entry["z"], entry["direction"])
        for entry in result["top_features"]
    ))
    report(
        "demo 冒烟结果",
        "baseline_samples=%d anomaly_deviation=%.3f level=%s" % (len(windows), result["deviation"], result["level"]),
    )


# ---------------------------------------------------------------------------
# 9) 真实音频冒烟（report，未标注，只观察分布）
# ---------------------------------------------------------------------------


def _level_counts(results: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    counts = {"normal": 0, "warn": 0, "alarm": 0, "invalid": 0}
    for result in results:
        counts[str(result.get("level") or "invalid")] = counts.get(str(result.get("level") or "invalid"), 0) + 1
    return counts


def _deviation_stats(results: Iterable[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    values = [float(result["deviation"]) for result in results if result.get("deviation") is not None]
    if not values:
        return None, None, None
    return float(np.mean(values)), float(np.median(values)), float(np.max(values))


def test_real_smoke(temp_root: Path) -> None:
    if not REAL_DIR.is_dir():
        skip("真实音频冒烟", "%s 不存在" % REAL_DIR)
        return
    normals = sorted(REAL_DIR.glob("normal_*.wav"))
    anomalies = sorted(REAL_DIR.glob("anomaly_*.wav"))
    if len(normals) < 45 or not anomalies:
        skip("真实音频冒烟", "样本不足 normal=%d anomaly=%d" % (len(normals), len(anomalies)))
        return

    enroll_files = normals[:40]
    heldout_files = normals[40:]
    enroll_features = [extract_features(wav_path=str(path)) for path in enroll_files]
    usable_enroll = [features for features in enroll_features if features.get("usable")]
    check("真实样本 enroll 可用 >=5", len(usable_enroll) >= 5, "usable=%d/40" % len(usable_enroll))
    if len(usable_enroll) < 5:
        return
    baseline = build_baseline(enroll_features)
    check("真实样本基线 quality=ok", baseline["quality"] == "ok", str(baseline["quality"]))

    heldout_scores: List[Dict[str, Any]] = []
    for path in heldout_files:
        features = extract_features(wav_path=str(path))
        heldout_scores.append(score_features(features, baseline))
    anomaly_features: List[Dict[str, Any]] = []
    anomaly_scores: List[Dict[str, Any]] = []
    for path in anomalies:
        features = extract_features(wav_path=str(path))
        anomaly_features.append(features)
        anomaly_scores.append(score_features(features, baseline))

    heldout_usable = sum(1 for result in heldout_scores if result["usable"])
    anomaly_usable = sum(1 for result in anomaly_scores if result["usable"])
    heldout_dev = _deviation_stats(heldout_scores)
    anomaly_dev = _deviation_stats(anomaly_scores)
    heldout_levels = _level_counts(heldout_scores)
    anomaly_levels = _level_counts(anomaly_scores)
    false_alarms = heldout_levels.get("warn", 0) + heldout_levels.get("alarm", 0)
    false_alarm_rate = false_alarms / heldout_usable if heldout_usable else 0.0

    # 域差异证据：真实片段噪声底 vs anomaly（TTS 数字静音）
    enroll_noise = [
        float(features["noise_floor_raw_db"])
        for features in enroll_features
        if features.get("noise_floor_raw_db") is not None
    ]
    anomaly_hashes = {hashlib.md5(path.read_bytes()).hexdigest() for path in anomalies}
    demo_anomaly_same = DEMO_ANOMALY.is_file() and any(
        hashlib.md5(path.read_bytes()).hexdigest() == hashlib.md5(DEMO_ANOMALY.read_bytes()).hexdigest()
        for path in anomalies[:1]
    )

    print("  真实音频冒烟（.dev-data/emotion-sample，未人工标注，仅分布观察，不作验收结论）")
    print(
        "    基线: 前 40 段 normal，可用 %d/40，quality=%s，特征项=%d"
        % (len(usable_enroll), baseline["quality"], len(baseline["feature_stats"]))
    )
    print(
        "    留存: 后 %d 段 normal，可用 %d/%d（门控通过率 %.1f%%）"
        % (len(heldout_files), heldout_usable, len(heldout_files), 100.0 * heldout_usable / len(heldout_files))
    )
    print(
        "          deviation mean/median/max = %s"
        % ("/".join("-" if value is None else "%.3f" % value for value in heldout_dev))
    )
    print(
        "          level normal/warn/alarm/invalid = %d/%d/%d/%d，误报率(warn+alarm) = %.1f%%"
        % (
            heldout_levels.get("normal", 0),
            heldout_levels.get("warn", 0),
            heldout_levels.get("alarm", 0),
            heldout_levels.get("invalid", 0),
            100.0 * false_alarm_rate,
        )
    )
    print(
        "    anomaly: %d 段（内容唯一 %d 个），可用 %d/%d"
        % (len(anomalies), len(anomaly_hashes), anomaly_usable, len(anomalies))
    )
    print(
        "             deviation mean/median/max = %s"
        % ("/".join("-" if value is None else "%.3f" % value for value in anomaly_dev))
    )
    usable_anomaly_scores = [result for result in anomaly_scores if result["usable"]]
    if usable_anomaly_scores:
        first = usable_anomaly_scores[0]
        direction_mean = float(np.mean([result["direction"] for result in usable_anomaly_scores]))
        print(
            "             direction mean=%+.3f(%s)，level normal/warn/alarm/invalid = %d/%d/%d/%d"
            % (
                direction_mean,
                first["direction_label"],
                anomaly_levels.get("normal", 0),
                anomaly_levels.get("warn", 0),
                anomaly_levels.get("alarm", 0),
                anomaly_levels.get("invalid", 0),
            )
        )
        print(
            "             top_features: "
            + ", ".join(
                "%s z=%+.2f %s" % (entry["name"], entry["z"], entry["direction"])
                for entry in first["top_features"]
            )
        )
    if heldout_dev[0] is not None and anomaly_dev[0] is not None:
        print(
            "    对照: anomaly deviation 均值 / 留存 normal 均值 = %.2f"
            % (anomaly_dev[0] / max(heldout_dev[0], 1e-9))
        )
    if enroll_noise:
        anomaly_noise_values = [
            float(features["noise_floor_raw_db"])
            for features in anomaly_features
            if features.get("noise_floor_raw_db") is not None
        ]
        print(
            "    声学域提示: normal 噪声底中位 %.1fdB，anomaly 噪声底中位 %s"
            % (
                float(np.median(enroll_noise)),
                "%.1fdB" % float(np.median(anomaly_noise_values)) if anomaly_noise_values else "-",
            )
        )
        if demo_anomaly_same:
            print("    说明: anomaly_*.wav 与 demo-inputs/audio/demo-anomaly.wav 内容相同（TTS），不是监室实录。")
    report(
        "真实音频冒烟统计",
        "enroll_usable=%d heldout_usable=%d/%d false_alarm=%.1f%% anomaly_dev=%s"
        % (
            len(usable_enroll),
            heldout_usable,
            len(heldout_files),
            100.0 * false_alarm_rate,
            "-" if anomaly_dev[0] is None else "%.2f" % anomaly_dev[0],
        ),
    )
    # 只作软性校验：真实音频至少能完成提取/建基线/打分；阈值判定留给现场标定
    check(
        "真实音频冒烟完成（提取/建基线/打分均未抛错）",
        len(heldout_scores) == len(heldout_files) and len(anomaly_scores) == len(anomalies),
    )


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> int:
    started = time.time()
    print("情绪基线 M1 自测（numpy %s，Python %s）" % (np.__version__, sys.version.split()[0]))
    print("仓库: %s" % ROOT)
    with tempfile.TemporaryDirectory(prefix="emotion_baseline_test_") as temp_dir:
        temp_root = Path(temp_dir)
        dataset = DataSet(temp_root / "dataset")
        run_group("1) WAV 读取与重采样", lambda: test_wav_reading(dataset))
        run_group("2) 质量门控", lambda: test_quality_gate(dataset))
        run_group("3) 特征语义", lambda: test_feature_semantics(dataset))
        run_group("4) 基线构建", lambda: test_baseline(dataset))
        run_group("5) 评分", lambda: test_scoring(dataset))
        run_group("6) SQLite 存储", lambda: test_storage(dataset, temp_root))
        run_group("7) CLI", lambda: test_cli(dataset, temp_root))
        run_group("8) demo 冒烟", lambda: test_demo_smoke(temp_root))
        run_group("9) 真实音频冒烟", lambda: test_real_smoke(temp_root))
        # 显式提示临时目录（离开 with 后自动删除）
        print("\n临时文件目录: %s（随进程结束自动清理）" % temp_root)

    elapsed = time.time() - started
    print("\n" + "=" * 72)
    print(
        "自测摘要: PASS=%d  FAIL=%d  SKIP=%d  REPORT=%d  用时 %.2fs"
        % (_COUNTS["PASS"], _COUNTS["FAIL"], _COUNTS["SKIP"], _COUNTS["REPORT"], elapsed)
    )
    if _FAILED:
        print("失败项:")
        for name in _FAILED:
            print("  - %s" % name)
    print("=" * 72)
    return 0 if _COUNTS["FAIL"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
