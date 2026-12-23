# -*- coding: utf-8 -*-
"""声学事件标定集采集脚本（真实音频）。

用途：为 AED 边际测试与阈值标定录制真实正/负样本。
   - 正样本：尖叫 / 撞击 / 玻璃破碎 / 金属摩擦（覆盖 0.5m/2m/5m 距离、轻/中/重力度）
   - 负样本：拍手、关门、跺脚、咳嗽、钥匙串、饭盆等"像但不对"的日常噪声

输出约定：
   - 统一 16 kHz 单声道 int16 WAV（与边缘采集契约 / PANNs 模型输入一致）
   - 目录结构：<out>/<类别>/<距离><力度>/<编号>.wav
   - 全局采样清单：<out>/manifest.csv（供 aed_margin_test 直接消费）

交互式用法（边提示边录，推荐）：
    python scripts/record_acoustic_samples.py

批量用法（同一设置连录 N 条，适合一次录满一类）：
    python scripts/record_acoustic_samples.py --category impact --distance 2 \
        --level mid --count 10 --duration 3 --out acoustic_samples

其他：
    python scripts/record_acoustic_samples.py --list-devices   # 查看/选择声卡
    python scripts/record_acoustic_samples.py --device 2       # 指定输入设备

录制贴士：
   - 手机录音/普通麦即可，尽量安静环境，声源正对麦克风；
   - 每按一次 Enter 后用约 3 秒倒计时，期间制造一次声音（撞击/尖叫可多重几次连击）；
   - 结束后会打印峰值电平，过低(< -30 dBFS)说明声音太小，请重录。
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
import traceback
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

# 目标采样率（与边缘契约、AED 模型对齐）
TARGET_SR = 16000

# 类别 -> 中文名（目录名用英文键，与 CATEGORY_MAP 保持一致）
CATEGORIES: List[str] = ["scream", "impact", "glass_break", "metal_scrape", "negative"]

# 采集变量枚举
DISTANCES: List[str] = ["0.5", "2", "5"]          # 米
LEVELS: List[str] = ["low", "mid", "high"]         # 轻 / 中 / 重

CATEGORY_ZH = {
    "scream": "尖叫（喊叫/嚎叫/啜泣均可）",
    "impact": "撞击（敲桌/跺脚/拍门/撞击墙面）",
    "glass_break": "玻璃破碎（摔碗/砸玻璃/金属器皿跌落）",
    "metal_scrape": "金属摩擦（钥匙串/餐具/刮擦金属）",
    "negative": "负样本（拍手/关门/咳嗽/翻书/说话等日常噪声）",
}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="录制 AED 标定集真实音频（16k 单声道）")
    ap.add_argument("--device", type=int, default=None, help="声卡输入设备 id（默认系统默认输入）")
    ap.add_argument("--list-devices", action="store_true", help="列出可用声卡并退出")
    ap.add_argument("--duration", type=int, default=4, help="每次录音秒数（默认 4）")
    ap.add_argument("--out", default="acoustic_samples", help="输出根目录")
    ap.add_argument("--category", choices=CATEGORIES, help="批量模式类别（不传则交互式）")
    ap.add_argument("--distance", choices=DISTANCES, help="批量模式距离(m)，默认 2")
    ap.add_argument("--level", choices=LEVELS, help="批量模式力度，默认 mid")
    ap.add_argument("--count", type=int, default=1, help="批量模式连续录制条数")
    return ap.parse_args()


# ---------------- 录音基础 ----------------

def load_sounddevice():
    try:
        import sounddevice as sd
        return sd
    except ImportError:
        sys.exit("缺少 sounddevice：pip install --user sounddevice")


def list_devices() -> None:
    sd = load_sounddevice()
    for i, dev in enumerate(sd.query_devices()):
        if dev.get("max_input_channels", 0):
            print("%2d | %s | in=%d out=%d sr=%.0f" % (
                i, dev["name"], dev["max_input_channels"], dev["max_output_channels"],
                dev.get("default_samplerate", 0)))
    sys.exit(0)


def record_once(sd, duration: int, device: Optional[int], out_path: Path,
                expected_clip_s: Optional[float] = None) -> Tuple[Path, float]:
    """录一段 duration 秒音频，重采样到 16k 单声道，写 int16 WAV。

    expected_clip_s：若给定（如撞击应在录音中途发生），则先静录 1 秒再提示。
    """
    sr = TARGET_SR
    # 倒计时提示，保证操作者有时间准备声源
    print("  倒计时 3 秒后开始录入…", end="", flush=True)
    time.sleep(1.0)
    wait = 2
    while wait > 0:
        print(" %d" % wait, end="", flush=True)
        time.sleep(1.0)
        wait -= 1
    print(" 录入中(%ds)…" % duration, flush=True)

    if expected_clip_s is not None:
        # 分段：前 expected_clip_s 秒静音，然后提示发声
        lead = max(0.2, expected_clip_s)
        rec = sd.rec(int((lead + duration) * sr), samplerate=sr, channels=1,
                     dtype="float32", device=device, blocking=False)
        sd.wait()
    else:
        rec = sd.rec(int(duration * sr), samplerate=sr, channels=1,
                     dtype="float32", device=device)
        sd.wait()
    audio = rec[:, 0] if rec.ndim > 1 else rec
    return _save_wav(audio, sr, out_path)


def _save_wav(audio: np.ndarray, sr: int, out_path: Path) -> Tuple[Path, float]:
    """尊重设备实际采样率：若非 16k 先线性重采样，再以 int16 写出。"""
    audio = np.nan_to_num(audio, nan=0.0)
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    db = 20.0 * np.log10(peak + 1e-12)
    if out_path.suffix.lower() != ".wav":
        out_path = out_path.with_suffix(".wav")
    if sr != TARGET_SR:
        n_src = audio.size
        n_dst = int(round(n_src * TARGET_SR / sr))
        if n_dst > 0 and n_src > 1:
            xs = np.arange(n_dst) * (n_src / n_dst)
            audio = np.interp(xs, np.arange(n_src), audio).astype(np.float32)
        sr = TARGET_SR
    pcm = np.clip(np.rint(audio * 32767.0), -32768, 32767).astype(np.int16)
    try:
        import soundfile as sf
        sf.write(str(out_path), pcm, sr, subtype="PCM_16")
    except Exception:
        # 无 soundfile 时兜底为 raw 元数据（正常环境不会走到这里）
        out_path.with_suffix(".raw").write_bytes(pcm.tobytes())
    return out_path, db


# ---------------- 交互式 ----------------

def ask(prompt: str, options: List[str], default: str = "") -> str:
    choice = ", ".join("%d)%s" % (i + 1, o) for i, o in enumerate(options))
    hint = "（默认 %s）" % default if default else ""
    val = input("  %s [%s]%s > " % (prompt, choice, hint)).strip()
    if not val and default:
        return default
    try:
        return options[int(val) - 1]
    except (ValueError, IndexError):
        print("  输入无效，重来。")
        return ask(prompt, options, default)


def interactive(args: argparse.Namespace) -> None:
    sd = load_sounddevice()
    root = Path(args.out)
    rows: List[Tuple[Path, str, str, str, float]] = []

    print("开始交互式采集。Ctrl+C 结束。")
    while True:
        try:
            cat = ask("选择类别", CATEGORIES)
            dist = ask("麦克风距声源距离(m)", DISTANCES, "2")
            lvl = ask("力度", LEVELS, "mid")
        except (KeyboardInterrupt, EOFError):
            print("\n采集结束。")
            break
        seq = len(list((root / cat / (dist + "m") / lvl).glob("*.wav"))) if (root / cat / (dist + "m") / lvl).exists() else 0
        seq += 1
        out_dir = root / cat / (dist + "m") / lvl
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / ("%s_%sm_%s_%03d.wav" % (cat, dist, lvl, seq))
        hint = "发出声音：%s" % CATEGORY_ZH.get(cat, cat)
        print("\n>> %s（距离 %s m，力度 %s）" % (hint, dist, lvl))
        try:
            path, db = record_once(sd, args.duration, args.device, out_path)
        except KeyboardInterrupt:
            print("  已放弃本条。")
            continue
        warn = "  [警告] 峰值电平过低(%.1f dBFS)，可能触发不了模型，建议重录" % db if db < -30 else ""
        print("  已保存 %s | 峰值 %.1f dBFS%s" % (path, db, warn))
        rows.append((path, cat, dist, lvl, db))

    _write_manifest(root, rows)


def batch(args: argparse.Namespace) -> None:
    """同一设置连续录制 count 条（适合一次录满一类/一键/距离组合）。"""
    sd = load_sounddevice()
    assert args.category
    dist = args.distance or "2"
    lvl = args.level or "mid"
    root = Path(args.out)
    out_dir = root / args.category / (dist + "m") / lvl
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Tuple[Path, str, str, str, float]] = []
    start_seq = len(list(out_dir.glob("*.wav"))) + 1
    print("批量录制：%s | 距离 %sm | 力度 %s | 共 %d 条" % (
        CATEGORY_ZH.get(args.category, args.category), dist, lvl, args.count))
    for i in range(args.count):
        seq = start_seq + i
        out_path = out_dir / ("%s_%sm_%s_%03d.wav" % (args.category, dist, lvl, seq))
        print("\n[%d/%d] 第 %d 条" % (i + 1, args.count, seq))
        path, db = record_once(sd, args.duration, args.device, out_path)
        warn = "  [警告] 峰值过低(%.1f dBFS)，建议重录" % db if db < -30 else ""
        print("  已保存 %s | 峰值 %.1f dBFS%s" % (path, db, warn))
        rows.append((path, args.category, dist, lvl, db))
        if i + 1 < args.count:
            print("  休息 1.5s 准备下一条…", flush=True)
            time.sleep(1.5)
    _write_manifest(root, rows)


def _write_manifest(root: Path, rows: List[Tuple[Path, str, str, str, float]]) -> None:
    if not rows:
        return
    manifest = root / "manifest.csv"
    new = not manifest.exists()
    with manifest.open("a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["file", "category", "distance_m", "level", "peak_dbfs"])
        for path, cat, dist, lvl, db in rows:
            w.writerow([os.path.relpath(str(path), str(root)), cat, dist, lvl, "%.1f" % db])
    print("清单已追加: %s（当前条数 %d）" % (manifest, sum(1 for _ in manifest.open() if not _.startswith("file"))))
    # 提示下一步
    print("采集完成后，把输出目录路径给 aed_margin_test.py 即可做阈值扫描。")


def main() -> int:
    args = parse_args()
    if args.list_devices:
        list_devices()
    try:
        if args.category:
            batch(args)
        else:
            interactive(args)
    except KeyboardInterrupt:
        print("\n用户中断退出。")
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())