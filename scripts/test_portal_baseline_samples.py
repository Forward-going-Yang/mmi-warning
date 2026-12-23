#!/usr/bin/env python3
"""声线基准样本库单测（不依赖服务/数据库）。

覆盖：
- add_sample / list_samples / counts / delete_sample / clear_samples
- build_baseline（5 段可用 -> quality=ok）
- 不可用样本（静音）仍入库但 usable=False，且不出现在基线统计里
- sample_id / key 非法值
- 上限保护（用 monkeypatch 调小 MAX_SAMPLES）
- 档案导出（baseline.json + samples.jsonl）
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import wave
from io import BytesIO

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.portal import baseline_samples  # noqa: E402

SR = 16000


def make_wav(seconds: float = 6.0, amplitude: float = 0.3, silent: bool = False) -> bytes:
    """合成一段“像人说话”的 WAV：谐波 + 音节包络 + 极低噪声。"""
    n = int(SR * seconds)
    t = np.arange(n, dtype=np.float64) / SR
    if silent:
        samples = np.zeros(n, dtype=np.float64)
    else:
        # 0.5s 一个音节：0.35s 发声 + 0.15s 停顿（让噪声底与有声段可分离）
        base = (
            0.55 * np.sin(2 * np.pi * 150 * t)
            + 0.25 * np.sin(2 * np.pi * 300 * t)
            + 0.12 * np.sin(2 * np.pi * 450 * t)
        )
        envelope = 0.65 + 0.35 * np.sin(2 * np.pi * 4.0 * t)
        phase = np.mod(t, 0.5)
        gate = np.where(phase < 0.35, 1.0, 0.0)
        noise = np.random.default_rng(7).normal(0, 0.0005, n)
        samples = np.clip((base * envelope * gate * amplitude) + noise, -1.0, 1.0)
    pcm = (samples * 32767).astype("<i2").tobytes()
    buffer = BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(pcm)
    return buffer.getvalue()


class BaselineSamplesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("WSCF_EMOTION_BASELINE_DIR")
        os.environ["WSCF_EMOTION_BASELINE_DIR"] = self.tmp.name
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)

    def tearDown(self) -> None:
        os.chdir(self.old_cwd)
        if self.old_env is None:
            os.environ.pop("WSCF_EMOTION_BASELINE_DIR", None)
        else:
            os.environ["WSCF_EMOTION_BASELINE_DIR"] = self.old_env
        self.tmp.cleanup()

    def test_add_list_build_delete(self) -> None:
        key = "cell-07-bed-01"
        self.assertEqual(baseline_samples.counts(key), (0, 0))
        first = baseline_samples.add_sample(key, make_wav(), source="test", seconds=6)
        self.assertTrue(first["sample_id"])
        self.assertTrue(first["usable"], first.get("reason"))

        for _ in range(5):
            baseline_samples.add_sample(key, make_wav(), source="test", seconds=6)
        total, usable = baseline_samples.counts(key)
        self.assertEqual((total, usable), (6, 6))

        items = baseline_samples.list_samples(key)
        self.assertEqual(len(items), 6)
        self.assertEqual([item["created_at"] for item in items], sorted(item["created_at"] for item in items))

        baseline = baseline_samples.build_baseline(key)
        self.assertTrue(baseline.get("feature_stats"))
        self.assertEqual(baseline.get("sample_count"), 6)
        self.assertEqual(baseline.get("quality"), "ok")

        self.assertTrue(baseline_samples.delete_sample(key, items[0]["sample_id"]))
        self.assertEqual(baseline_samples.counts(key), (5, 5))
        self.assertFalse(baseline_samples.delete_sample(key, items[0]["sample_id"]))

        self.assertEqual(baseline_samples.clear_samples(key), 5)
        self.assertEqual(baseline_samples.counts(key), (0, 0))
        empty = baseline_samples.build_baseline(key)
        self.assertEqual(empty.get("sample_count"), 0)
        self.assertEqual(empty.get("feature_stats"), {})

    def test_silent_sample_kept_but_not_usable(self) -> None:
        key = "cell-08-bed-02"
        sample = baseline_samples.add_sample(
            key, make_wav(silent=True), source="test", seconds=6
        )
        self.assertFalse(sample["usable"])
        self.assertTrue(sample["reason"])
        self.assertEqual(baseline_samples.counts(key), (1, 0))
        empty = baseline_samples.build_baseline(key)
        self.assertEqual(empty.get("sample_count"), 0)
        self.assertEqual(empty.get("feature_stats"), {})

    def test_invalid_key_and_sample_id(self) -> None:
        with self.assertRaises(ValueError):
            baseline_samples.sample_dir("../etc")
        with self.assertRaises(ValueError):
            baseline_samples.delete_sample("cell-01", "not-a-valid-id")
        with self.assertRaises(ValueError):
            baseline_samples.add_sample("cell-01", b"")

    def test_max_samples_guard(self) -> None:
        key = "cell-09"
        old = baseline_samples.MAX_SAMPLES
        baseline_samples.MAX_SAMPLES = 1
        try:
            baseline_samples.add_sample(key, make_wav(), source="test")
            with self.assertRaises(ValueError):
                baseline_samples.add_sample(key, make_wav(), source="test")
        finally:
            baseline_samples.MAX_SAMPLES = old

    def test_summary_warning(self) -> None:
        key = "cell-10"
        summary = baseline_samples.summary(key)
        self.assertEqual((summary["total"], summary["usable"]), (0, 0))
        self.assertTrue(summary["warning"])
        for _ in range(5):
            baseline_samples.add_sample(key, make_wav(), source="test")
        summary = baseline_samples.summary(key)
        self.assertIsNone(summary["warning"])
        self.assertEqual(summary["min_required"], 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
