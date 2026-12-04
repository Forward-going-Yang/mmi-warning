"""批量跑边缘识别（KWS + PANNs AED），输出 JSON 供中心研判与统计使用。

用法（边缘机，需模型与 edge.yaml）：
    python3 scripts/batch_edge_recognize.py --root ~/batch/录音 --out ~/batch/edge_results.json

只依赖边缘现有环境（numpy/soundfile/sherpa/onnxruntime），不联网、不写库。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from edge.config import load_config as load_edge_config  # noqa: E402
from edge.main import _build_aed, _build_kws  # noqa: E402

SAMPLE_RATE = 16000


def load_audio(path: str) -> np.ndarray:
    """读音频并转 16 kHz 单声道（与节点采集口径一致）。"""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if int(sr) != SAMPLE_RATE:
        n = int(round(len(mono) * SAMPLE_RATE / float(sr)))
        mono = np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono)
    return mono.astype(np.float32)


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="批量边缘识别")
    parser.add_argument("--root", required=True, help="录音根目录")
    parser.add_argument("--out", required=True, help="输出 JSON")
    parser.add_argument("--config", default=os.path.expanduser("~/wscf/edge.yaml"))
    args = parser.parse_args()

    cfg = load_edge_config(args.config)
    kws = _build_kws(cfg)
    kws.load()
    aed = _build_aed(cfg)
    aed.load()
    print("KWS 词表 %d 条；AED 模型已加载" % len(kws.keywords))

    root = Path(args.root).expanduser()
    files = sorted(p for p in root.rglob("*.wav") if p.is_file())
    print("待测文件: %d" % len(files))

    results: List[Dict[str, Any]] = []
    for index, path in enumerate(files, 1):
        rel = str(path.relative_to(root))
        started = time.monotonic()
        record: Dict[str, Any] = {"index": index, "rel_path": rel, "file": str(path)}
        try:
            samples = load_audio(str(path))
            duration_s = len(samples) / float(SAMPLE_RATE)
            record["duration_s"] = round(duration_s, 2)

            t0 = time.monotonic()
            hits = kws.process(samples)
            record["kws_ms"] = int((time.monotonic() - t0) * 1000)
            record["kws"] = [
                {"word": h.word, "conf": round(float(h.conf), 3), "offset_ms": int(h.offset_ms)}
                for h in hits
            ]

            previous = aed.max_audio_s
            aed.max_audio_s = max(previous, min(duration_s, 30.0))
            try:
                t1 = time.monotonic()
                aed_hits = aed.process(samples)
                record["aed_ms"] = int((time.monotonic() - t1) * 1000)
            finally:
                aed.max_audio_s = previous
            record["aed"] = [
                {"event": h.event, "conf": round(float(h.conf), 3), "offset_ms": int(h.offset_ms)}
                for h in aed_hits
            ]
        except Exception as exc:  # 单文件失败不影响整批
            record["error"] = str(exc)[:300]
        record["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        results.append(record)
        print("  [%2d/%2d] %-40s kws=%d aed=%d %.0fms" % (
            index, len(files), rel[:40], len(record.get("kws") or []),
            len(record.get("aed") or []), record["elapsed_ms"],
        ))

    Path(args.out).expanduser().write_text(
        json.dumps({"engine": "edge", "generated_at": int(time.time()), "items": results},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("已写入: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
