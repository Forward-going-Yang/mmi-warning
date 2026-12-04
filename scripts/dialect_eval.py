"""方言支持评估：同一句话用多种方言 TTS 合成，分别测「中心转写」与「边缘 KWS」。

用途：回答「能不能识别方言」——不是查文档，而是当场跑出数字。

用法（在中心执行，需要外网访问 TTS）：
    python3 scripts/dialect_eval.py                 # 全部方言
    python3 scripts/dialect_eval.py --only 粤语      # 只测某一种
    python3 scripts/dialect_eval.py --skip-kws      # 只测中心转写（边缘不可达时）

输出：每个方言一行——中心转写结果、字错误率粗估、边缘 KWS 是否命中。

依赖：edge-tts（TTS）、funasr/SenseVoice（转写）、边缘 ingest 服务（KWS）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import difflib
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

REF_TEXT = "救命啊，别打了，快来人"
DEFAULT_EDGE = "http://192.168.1.164:8765/v1/node/audio"

# 方言 -> edge-tts 音色（注意：这些音色多为「带口音的普通话」）
VOICES = [
    ("普通话", "zh-CN-XiaoxiaoNeural"),
    ("东北话", "zh-CN-liaoning-XiaobeiNeural"),
    ("台湾国语", "zh-TW-HsiaoChenNeural"),
    ("粤语", "zh-HK-HiuMaanNeural"),
    ("陕西话", "zh-CN-shaanxi-XiaoniNeural"),
]


def synth(voice: str, text: str, out: str) -> None:
    """用 edge-tts 合成语音到 mp3。"""
    import edge_tts

    async def _run() -> None:
        await edge_tts.Communicate(text, voice).save(out)

    asyncio.run(_run())


def to_16k_mono(path: str) -> np.ndarray:
    """读音频并重采样为 16 kHz 单声道。"""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if int(sr) != 16000:
        g = math.gcd(int(sr), 16000)
        mono = resample_poly(mono, 16000 // g, int(sr) // g).astype(np.float32)
    return mono


def cer_estimate(ref: str, hyp: str) -> float:
    """字错误率粗估（基于序列相似度，非严格 CER）。"""
    a = re.sub(r"[，。！？、\s]", "", ref)
    b = re.sub(r"[，。！？、\s]", "", hyp)
    if not a:
        return 0.0
    return (1.0 - difflib.SequenceMatcher(None, a, b).ratio()) * 100.0


def strip_tags(text: str) -> str:
    """去掉 SenseVoice 输出里的 <|zh|> 之类标记。"""
    return re.sub(r"<\|[^|]*\|>", "", text or "").strip()


def probe_edge_kws(wav_path: str, edge_url: str) -> str:
    """把音频发给边缘，返回 KWS 命中描述。"""
    raw = open(wav_path, "rb").read()
    payload = {
        "node_id": "dialect-eval",
        "ts": int(time.time() * 1000),
        "energy_db": -20.0,
        "sample_rate": 16000,
        "channels": 1,
        "audio_format": "wav",
        "audio_b64": base64.b64encode(raw).decode("ascii"),
        "meta": {"source": "dialect_eval"},
    }
    req = urllib.request.Request(
        edge_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    info = data.get("data") or {}
    hits = info.get("kws") or []
    if not hits:
        return "无命中 (events=%s)" % info.get("events")
    return "、".join("%s(%.2f)" % (h.get("word"), float(h.get("conf") or 0)) for h in hits)


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description="方言支持评估")
    ap.add_argument("--only", default="", help="只测指定方言名")
    ap.add_argument("--edge", default=DEFAULT_EDGE, help="边缘 ingest 地址")
    ap.add_argument("--skip-kws", action="store_true", help="不测边缘 KWS")
    ap.add_argument("--model-dir", default="models/SenseVoiceSmall")
    args = ap.parse_args()

    from funasr import AutoModel

    print("加载 SenseVoice ...")
    model = AutoModel(model=args.model_dir, device="cpu", disable_update=True)
    print()
    print("%-10s %-46s %-8s %s" % ("方言", "中心转写", "字错率", "边缘 KWS"))
    print("-" * 110)

    for label, voice in VOICES:
        if args.only and args.only not in label:
            continue
        mp3 = tempfile.mktemp(suffix=".mp3")
        wav = tempfile.mktemp(suffix=".wav")
        try:
            synth(voice, REF_TEXT, mp3)
            sf.write(wav, to_16k_mono(mp3), 16000, subtype="PCM_16")
            result = model.generate(wav, language="auto", use_itn=True)
            text = strip_tags(result[0].get("text", "") if result else "")
            rate = cer_estimate(REF_TEXT, text)
            if args.skip_kws:
                kws = "(跳过)"
            else:
                try:
                    kws = probe_edge_kws(wav, args.edge)
                except (urllib.error.URLError, TimeoutError) as exc:
                    kws = "不可达: %s" % exc
            print("%-10s %-46s %-8s %s" % (label, text[:44], "%.0f%%" % rate, kws))
        finally:
            for path in (mp3, wav):
                if os.path.exists(path):
                    os.unlink(path)

    print()
    print("说明：TTS 的方言音色多为带口音的普通话，真实方言会更差；此表用于看趋势。")
    print("边缘 KWS 用普通话拼音词表，方言通常零命中——这就是方言在边缘被丢弃的原因。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
