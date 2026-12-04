#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""现场用麦克风/手机录音, 转 16000Hz 单声道 16bit WAV 备用。
Linux 优先 arecord(ALSA), 其次 ffmpeg(alsa 输入)。
手机录音可先用自带录音, 再用 ffmpeg 转:
    ffmpeg -i 录音.m4a -ar 16000 -ac 1 -sample_fmt s16 out.wav

用法:
    python record.py --secs 5 --out live_01.wav
    python record.py --secs 5 --device plughw:1,0 --out live_01.wav
"""
import argparse, pathlib, shutil, subprocess, sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--secs", type=int, default=5)
    ap.add_argument("--out", default="live_01.wav")
    ap.add_argument("--device", default="default", help="ALSA 设备名")
    ap.add_argument("--sr", type=int, default=16000)
    args = ap.parse_args()
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    if shutil.which("arecord"):
        cmd = ["arecord", "-d", str(args.secs), "-D", args.device,
               "-r", str(args.sr), "-f", "S16_LE", "-c", "1", str(out)]
    elif shutil.which("ffmpeg"):
        cmd = ["ffmpeg", "-y", "-f", "alsa", "-i", args.device,
               "-t", str(args.secs), "-ar", str(args.sr), "-ac", "1",
               "-sample_fmt", "s16", str(out)]
    else:
        print("未找到 arecord/ffmpeg，请先安装其一")
        sys.exit(1)

    print("开始录音 %d 秒...(Ctrl+C 提前结束)" % args.secs)
    subprocess.run(cmd, check=True)
    print("完成 -> %s" % out)


if __name__ == "__main__":
    main()
