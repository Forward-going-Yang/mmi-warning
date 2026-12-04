#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 edge-tts 批量预合成样例语句(最快、免费、无需本地 GPU/模型)。
首次合成需联网一次; 产物 mp3 可离线播放。可选 ffmpeg 转 16000Hz 单声道 16bit WAV。

依赖:  pip install edge-tts
可选:  系统装有 ffmpeg(转 wav 时使用)

用法:
    python gen_tts.py                          # 合成 samples.json 全部样例
    python gen_tts.py --id SUI-01              # 只合成指定 id
    python gen_tts.py --text "我不想活了" --voice zh-CN-YunxiNeural --out out.mp3
"""
import argparse, asyncio, json, pathlib, shutil, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples" / "samples.json"
AUDIO = ROOT / "audio"

# 音色: 男/女; 语速/音高按情绪微调(edge-tts 中文音色无 style, 用 rate 近似)
VOICE = {"男": "zh-CN-YunxiNeural", "女": "zh-CN-XiaoxiaoNeural"}
RATE = {"sad": "-18%", "angry": "+18%", "fear": "+22%", "neutral": "+0%", "": "+0%"}


def load_samples():
    return json.loads(SAMPLES.read_text(encoding="utf-8"))["samples"]


async def synth(text, voice, rate, out_mp3):
    import edge_tts
    com = edge_tts.Communicate(text, voice, rate=rate)
    await com.save(str(out_mp3))
    return out_mp3


def to_wav(mp3_path, wav_path):
    if shutil.which("ffmpeg") is None:
        return None
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(mp3_path), "-ar", "16000", "-ac", "1",
         "-sample_fmt", "s16", str(wav_path)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return wav_path


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", help="只合成指定样例 id")
    ap.add_argument("--text", help="直接合成一句话(忽略 samples.json)")
    ap.add_argument("--voice", default="zh-CN-YunxiNeural")
    ap.add_argument("--out", default="tmp.mp3")
    ap.add_argument("--rate", default=None)
    ap.add_argument("--no-wav", action="store_true", help="不转 wav")
    args = ap.parse_args()
    AUDIO.mkdir(parents=True, exist_ok=True)

    if args.text:
        rate = args.rate or "+0%"
        out = AUDIO / args.out
        await synth(args.text, args.voice, rate, out)
        wav = None if args.no_wav else to_wav(out, out.with_suffix(".wav"))
        print("OK mp3=%s wav=%s" % (out, wav))
        return

    samples = load_samples()
    todo = [s for s in samples if not args.id or s["id"] == args.id]
    for s in todo:
        out_mp3 = AUDIO / (s["id"].lower() + ".mp3")
        voice = VOICE.get(s.get("speaker"), VOICE["男"])
        rate = args.rate or RATE.get(s.get("emotion", ""), "+0%")
        await synth(s["text"], voice, rate, out_mp3)
        wav = None if args.no_wav else to_wav(out_mp3, out_mp3.with_suffix(".wav"))
        print("%s -> %s%s" % (s["id"], out_mp3.name, (" (+" + wav.name + ")") if wav else ""))
    print("完成 %d 条" % len(todo))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ImportError:
        print("缺少 edge-tts，请先执行: pip install edge-tts")
        sys.exit(1)
