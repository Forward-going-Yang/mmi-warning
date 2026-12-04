#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""噪声 + 多人声混合: 把"危险语句/情绪片段"与噪声、其它人声叠加,
制造"多说话人 + 噪声"演示素材, 用于验证 ASR 分离 / PANNs 声学事件 / 抗噪。

依赖:  pip install numpy
输入建议统一为 16000Hz 单声道 16bit WAV(可用 ffmpeg 转换)。

用法:
    python mix_noise.py --speech a.wav b.wav --noise crowd.wav --snr 10 --out mixed.wav
    python mix_noise.py --speech a.wav --noise crash.wav --snr 6 --offset 0.5,1.2 --out mixed.wav
"""
import argparse, math, pathlib, wave
import numpy as np


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        nch, sw, sr, nf = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        data = w.readframes(nf)
    sig = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if nch > 1:
        sig = sig.reshape(-1, nch).mean(axis=1)
    return sig, sr


def write_wav(path, sig, sr):
    pcm = (np.clip(sig, -1.0, 1.0) * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def rms(x):
    return float(np.sqrt((np.mean(x ** 2) + 1e-12)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--speech", nargs="+", required=True, help="说话人音频(1..n)")
    ap.add_argument("--noise", required=True, help="噪声/声学事件音频")
    ap.add_argument("--snr", type=float, default=10, help="信噪比 dB")
    ap.add_argument("--offset", default="", help="每条 speech 起始秒, 逗号分隔")
    ap.add_argument("--out", default="mixed.wav")
    args = ap.parse_args()

    tracks, offsets = [], []
    offs = [float(x) for x in args.offset.split(",") if x] if args.offset else None
    sr = 16000
    for i, p in enumerate(args.speech):
        sig, sr = read_wav(p)
        off = offs[i] if (offs and i < len(offs)) else (0.0 if i == 0 else round(i * 1.2, 2))
        tracks.append(sig)
        offsets.append(off)

    noise, nsr = read_wav(args.noise)
    if nsr != sr:
        print("警告: 采样率不一致 %d vs %d, 请先用 ffmpeg 统一到 16000" % (nsr, sr))

    total = max(int(round(off * sr)) + len(t) for off, t in zip(offsets, tracks))
    mix = np.zeros(total, dtype=np.float32)
    for off, t in zip(offsets, tracks):
        s = int(round(off * sr))
        mix[s:s + len(t)] += t
    if len(tracks) > 1:
        peak = float(np.max(np.abs(mix)))
        if peak > 1.0:
            mix = mix / peak

    if len(noise) < total:
        noise = np.tile(noise, int(math.ceil(total / len(noise))))
    noise = noise[:total]
    target = rms(mix) / (10 ** (args.snr / 20.0))
    noise = noise * (target / max(rms(noise), 1e-9))
    out = mix + noise
    peak = float(np.max(np.abs(out)))
    if peak > 1.0:
        out = out / peak

    write_wav(args.out, out, sr)
    print("完成 -> %s (时长 %.1fs, snr %.1f dB)" % (args.out, total / sr, args.snr))


if __name__ == "__main__":
    main()
