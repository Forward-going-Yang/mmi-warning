#!/usr/bin/env python3
"""emotion_profile / emotion_demo 的自测（不需要麦克风）。

运行：
    .venv-portal/bin/python scripts/test_emotion_profile.py

覆盖：
1. 四维合成与方向标签
2. 五种状态的规则判定（平静/高能/低能/焦虑）
3. 尾音趋势（上扬/下沉）
4. 降级路径：无基线 / 基线样本不足 / 质量门控不过
5. Demo 的 WAV 导入 -> 建基线 -> 打分 端到端
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from typing import Any, Dict, List

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import emotion_baseline as eb  # noqa: E402
from app import emotion_profile as ep  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from emotion_demo import synth_voice, write_wav  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (name, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, ("  ← " + detail) if detail else ""))


def make_baseline(temp: str) -> Dict[str, Any]:
    features = []
    for index in range(6):
        path = os.path.join(temp, "base_%d.wav" % index)
        write_wav(
            path,
            synth_voice(
                f0_hz=150 + index * 1.2,
                syllables_per_s=4.0 + index * 0.06,
                level_db=-24.0 + index * 0.25,
                f0_variation_hz=12,
                pause_ratio=0.1,
                seed=index + 10,
            ),
        )
        features.append(eb.extract_features(wav_path=path))
    return eb.build_baseline(features)


def start_fake_board(seconds: int = 2):
    """起一个只实现 /status 与 /record 的假板子，用来回归「档案切换后可继续采集」。"""
    import base64
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    raw = synth_voice(duration_s=float(seconds), f0_hz=150, syllables_per_s=4.0, level_db=-24, seed=42).tobytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/status"):
                body = json.dumps({"node_id": "fake", "ip": "127.0.0.1", "wifi": True, "rssi_dbm": -40}).encode()
            elif self.path.startswith("/record"):
                body = json.dumps({
                    "node_id": "fake", "sample_rate": 16000, "channels": 1,
                    "audio_format": "pcm_s16le", "seconds": seconds, "level_dbfs": -24.0,
                    "audio_b64": base64.b64encode(raw).decode("ascii"),
                }).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % server.server_address[1]


def main() -> int:
    temp = tempfile.mkdtemp(prefix="emo_profile_test_")
    try:
        baseline = make_baseline(temp)
        check("基线可用", baseline.get("quality") == "ok", "sample_count=%s" % baseline.get("sample_count"))

        # ---- 1. 平静：四维都接近基准 ----
        calm_path = os.path.join(temp, "calm.wav")
        write_wav(calm_path, synth_voice(f0_hz=151, syllables_per_s=4.0, level_db=-24.0, f0_variation_hz=12, seed=1))
        calm_profile = ep.build_profile(eb.extract_features(wav_path=calm_path), baseline)
        check("平静：可用", calm_profile.get("usable") is True, str(calm_profile.get("reason")))
        for key in ("pitch", "rate", "loudness", "intonation"):
            dim = calm_profile["dims"][key]
            check("平静：%s 接近基准" % key, dim["level"] == ep.LEVEL_NEAR, "z=%s" % dim["z"])
        calm_result = ep.classify_emotion(calm_profile)
        check("平静：判定为平静", calm_result["primary"] == "平静", str(calm_result["primary"]))
        check("平静：偏离分落在正常区", str(calm_profile.get("level")) == "normal", str(calm_profile.get("deviation")))

        # ---- 2. 高能：四维显著升高 ----
        high_path = os.path.join(temp, "high.wav")
        write_wav(
            high_path,
            synth_voice(f0_hz=215, syllables_per_s=6.4, level_db=-16.5, f0_variation_hz=34, tail_rise_hz=8, seed=2),
        )
        high_profile = ep.build_profile(eb.extract_features(wav_path=high_path), baseline)
        for key in ("pitch", "rate", "loudness", "intonation"):
            dim = high_profile["dims"][key]
            check("高能：%s 升高" % key, (dim["z"] or 0) > 1.0, "z=%s" % dim["z"])
        high_result = ep.classify_emotion(high_profile, tail_trend=ep.estimate_tail_trend(high_path))
        check("高能：判为愤怒/喜悦", high_result["primary"] in ("愤怒", "喜悦"), str(high_result["primary"]))
        check("高能：标记为需文本复核", high_result["needs_text"] is True or high_result["primary"] == "喜悦")
        check("高能：整体偏离分达 alarm", str(high_profile.get("level")) == "alarm", str(high_profile.get("deviation")))

        # ---- 3. 低能：四维显著降低 ----
        low_path = os.path.join(temp, "low.wav")
        write_wav(low_path, synth_voice(f0_hz=112, syllables_per_s=2.8, level_db=-31.0, f0_variation_hz=5, seed=3))
        low_profile = ep.build_profile(eb.extract_features(wav_path=low_path), baseline)
        for key in ("pitch", "rate", "loudness"):
            dim = low_profile["dims"][key]
            check("低能：%s 降低" % key, (dim["z"] or 0) < -1.0, "z=%s" % dim["z"])
        low_result = ep.classify_emotion(low_profile)
        check("低能：判定为悲伤", low_result["primary"] == "悲伤", str(low_result["primary"]))

        # ---- 4. 焦虑：快 + 长停顿 + 抖动 ----
        anx_path = os.path.join(temp, "anx.wav")
        write_wav(
            anx_path,
            synth_voice(
                f0_hz=176,
                syllables_per_s=7.2,
                level_db=-22.0,
                f0_variation_hz=40,
                pause_ratio=0.25,
                long_pause_every=3,
                seed=4,
            ),
        )
        anx_profile = ep.build_profile(eb.extract_features(wav_path=anx_path), baseline)
        anx_result = ep.classify_emotion(anx_profile)
        check("焦虑：判定为焦虑", anx_result["primary"] == "焦虑", str(anx_result["primary"]))
        check(
            "焦虑：证据含停顿增多",
            "停顿增多" in (anx_result.get("evidence", {}).get("焦虑") or []),
            str(anx_result.get("evidence", {}).get("焦虑")),
        )

        # ---- 5. 尾音趋势 ----
        rise_path = os.path.join(temp, "rise.wav")
        write_wav(rise_path, synth_voice(f0_hz=200, syllables_per_s=5.0, level_db=-20, tail_rise_hz=40, seed=5))
        trend = ep.estimate_tail_trend(rise_path)
        check("尾音趋势：上扬为正", trend is not None and (trend["tail_rise_hz"] or 0) > 3.0, json.dumps(trend, ensure_ascii=False))

        # ---- 6. 降级路径 ----
        no_base = ep.build_profile(eb.extract_features(wav_path=calm_path), {"feature_stats": {}, "quality": "insufficient", "sample_count": 0})
        check("降级：无基线 -> 不可用", no_base["usable"] is False and "基线" in str(no_base.get("reason")), str(no_base.get("reason")))
        check("降级：无基线 -> 倾向为空", ep.classify_emotion(no_base)["primary"] is None)

        short_path = os.path.join(temp, "short.wav")
        write_wav(short_path, synth_voice(duration_s=0.4, f0_hz=150, seed=6))
        short_features = eb.extract_features(wav_path=short_path)
        check("降级：<0.8s 被门控", short_features["usable"] is False, str(short_features.get("reason")))
        check("降级：门控不过 -> 不可评分", ep.build_profile(short_features, baseline)["usable"] is False)

        # ---- 7. Demo 端到端：--wav-dir 建基线 + --test-wav ----
        demo_dir = os.path.join(temp, "demo_data")
        wav_dir = os.path.join(temp, "import_wavs")
        os.makedirs(wav_dir, exist_ok=True)
        for index in range(6):
            write_wav(
                os.path.join(wav_dir, "b%d.wav" % index),
                synth_voice(f0_hz=150 + index, syllables_per_s=4.0, level_db=-24.0, seed=index + 30),
            )
        env = dict(os.environ)
        py = sys.executable
        script = os.path.join(ROOT, "scripts", "emotion_demo.py")
        result = subprocess.run(
            [py, script, "--dir", demo_dir, "--wav-dir", wav_dir],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=env,
            timeout=120,
        )
        baseline_path = os.path.join(demo_dir, "profiles", "default", "baseline.json")
        check("Demo：导入建基线成功", result.returncode == 0 and os.path.exists(baseline_path), result.stdout.strip()[-200:])
        score = subprocess.run(
            [py, script, "--dir", demo_dir, "--test-wav", low_path],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=env,
            timeout=120,
        )
        check("Demo：--test-wav 打分成功", score.returncode == 0 and "情绪倾向" in score.stdout, score.stdout.strip()[-200:])

        # ---- 8. 档案：导出 / 导入 / 列表 ----
        export_path = os.path.join(temp, "profile_export.json")
        exported = subprocess.run(
            [py, script, "--dir", demo_dir, "--profile", "default", "--export", export_path, "--export-audio"],
            capture_output=True, text=True, cwd=ROOT, env=env, timeout=120,
        )
        check("档案：导出成功", exported.returncode == 0 and os.path.exists(export_path), exported.stdout.strip()[-160:])
        imported = subprocess.run(
            [py, script, "--dir", demo_dir, "--import", export_path],
            capture_output=True, text=True, cwd=ROOT, env=env, timeout=120,
        )
        check("档案：导入成功（不覆盖同名）", imported.returncode == 0 and "default_2" in imported.stdout, imported.stdout.strip()[-160:])
        listed = subprocess.run(
            [py, script, "--dir", demo_dir, "--list-profiles"],
            capture_output=True, text=True, cwd=ROOT, env=env, timeout=120,
        )
        check("档案：列表含两个档案", listed.returncode == 0 and "default" in listed.stdout and "default_2" in listed.stdout, listed.stdout.strip()[-160:])

        # ---- 9. 回归：在测试模式里 pn 新档案后，f 必须"入库"而不是"打分" ----
        server, board_url = start_fake_board(seconds=2)
        try:
            switch_dir = os.path.join(temp, "switch_data")
            import_run = subprocess.run(
                [py, script, "--dir", switch_dir, "--profile", "demo", "--wav-dir", wav_dir],
                capture_output=True, text=True, cwd=ROOT, env=env, timeout=120,
            )
            check("回归：预置档案 demo 有基线", import_run.returncode == 0, import_run.stdout.strip()[-160:])
            session = subprocess.run(
                [py, script, "--dir", switch_dir, "--profile", "demo",
                 "--board", board_url, "--board-seconds", "2"],
                input="pn ycy\nf\nl\nq\n",
                capture_output=True, text=True, cwd=ROOT, env=env, timeout=180,
            )
            ycy_jsonl = os.path.join(switch_dir, "profiles", "ycy", "samples.jsonl")
            ycy_rows = 0
            if os.path.exists(ycy_jsonl):
                with open(ycy_jsonl, "r", encoding="utf-8") as handle:
                    ycy_rows = sum(1 for line in handle if line.strip())
            check("回归：切换空档案后回到采集模式", "回到采集阶段" in session.stdout, session.stdout.strip()[-200:])
            check("回归：f 在新档案里入库 1 段", ycy_rows == 1, "ycy samples=%d" % ycy_rows)
        finally:
            server.shutdown()
        return 0 if FAIL == 0 else 1
    finally:
        shutil.rmtree(temp, ignore_errors=True)
        print("\n结果：%d 通过 / %d 失败" % (PASS, FAIL))


if __name__ == "__main__":
    raise SystemExit(main())
