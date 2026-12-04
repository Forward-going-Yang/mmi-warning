"""音频诊断：用**生产同款引擎**跑一条录音，看 KWS 与声学事件各自输出了什么。

用途：当节点上报 0 命中时，区分三种情况：
  A. 音频里根本没有关键词        -> KWS 无命中是正确的
  B. 有关键词但 KWS 没听出来      -> 词表/发音/音量问题
  C. 声学事件没被识别            -> PANNs 模型问题（打印四类分数与阈值）

为什么直接复用 edge 的引擎：保证诊断口径与线上一致（窗口、阈值、重采样、类别映射），
避免「诊断脚本用旧模型、结果对不上现网」这一类误导。

用法（在边缘机执行，模型与 edge.yaml 都在本机）：
    python3 scripts/audio_diagnose.py --file ~/recordings/a.wav
    python3 scripts/audio_diagnose.py --file a.wav b.wav --config ~/wscf/edge.yaml
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from edge.aed import CHINK_MIN_CONF, CATEGORY_LABELS_ZH, MODEL_SAMPLE_RATE, AudioTaggingEngine  # noqa: E402
from edge.config import load_config as load_edge_config  # noqa: E402
from edge.main import _build_aed, _build_kws  # noqa: E402

SAMPLE_RATE = 16000


def load_audio(path: str) -> np.ndarray:
    """读取任意采样率音频，转 16 kHz 单声道（与生产采集一致）。"""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if int(sr) != SAMPLE_RATE:
        n = int(round(len(mono) * SAMPLE_RATE / float(sr)))
        mono = np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono)
    return mono.astype(np.float32)


def diagnose(path: str, kws: Any, aed: AudioTaggingEngine, min_conf: float) -> None:
    """对单个文件输出诊断结论。"""
    samples = load_audio(path)
    duration = len(samples) / SAMPLE_RATE
    print("=" * 78)
    print("文件：%s  时长 %.1f s" % (os.path.basename(path), duration))

    hits = kws.process(samples)
    print("\n[关键词识别 KWS]  %s" % ("、".join(h.word for h in hits) if hits else "无命中"))
    if not hits:
        print("  说明：录音里可能没有词表内的词，或发音/音量不匹配。")
        words = kws.keywords
        print("  当前词表 %d 条，例如：%s" % (len(words), "、".join(words[:12])))

    # 诊断时扫描完整音频（生产快通道只扫前 4 秒）
    previous = aed.max_audio_s
    aed.max_audio_s = max(previous, min(duration, 30.0))
    try:
        aed_hits = aed.process(samples)
    finally:
        aed.max_audio_s = previous

    if aed_hits:
        described = "、".join(
            "%s(%.3f)" % (CATEGORY_LABELS_ZH.get(h.event, h.event), h.conf) for h in aed_hits
        )
    else:
        described = "无命中"
    print("\n[声学事件 AED]  %s" % described)
    print("  判定阈值：撞击/玻璃 %.2f，叮当类 %.2f" % (min_conf, CHINK_MIN_CONF))
    print("  模型：PANNs CNN14，输入 %.0f kHz，窗 0.96 s / 步 %d ms" % (MODEL_SAMPLE_RATE / 1000.0, aed.hop_ms))

    if not hits and not aed_hits:
        print("\n结论：两路都没命中。若录音里确实有关键词/破碎声，说明是模型能力或音频质量问题。")
    else:
        print("\n结论：至少一路命中，识别链路正常。")


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="音频诊断（复用生产引擎口径）")
    parser.add_argument("--file", nargs="+", required=True, help="一个或多个 wav 文件")
    parser.add_argument("--config", default=os.path.expanduser("~/wscf/edge.yaml"), help="edge.yaml 路径")
    args = parser.parse_args()

    cfg = load_edge_config(args.config)
    print("加载生产引擎（config=%s）..." % args.config)
    kws = _build_kws(cfg)
    kws.load()
    aed = _build_aed(cfg)
    aed.load()
    print("KWS 词表 %d 条；AED 模型 %s" % (len(kws.keywords), aed.describe().get("model")))

    for pattern in args.file:
        path = os.path.expanduser(pattern)
        if not os.path.isfile(path):
            print("跳过（文件不存在）: %s" % path)
            continue
        diagnose(path, kws, aed, float(aed.min_conf))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
