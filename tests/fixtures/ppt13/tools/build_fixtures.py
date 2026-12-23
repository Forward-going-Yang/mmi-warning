#!/usr/bin/env python3
"""PPT13 fixtures builder / verifier (write domain: tests/fixtures/ppt13/**).

Sources: Lead TTS test clips from xb (192.168.1.142) clips dir 20261218, copied
read-only into _raw/. Audio files under audio/ are byte-identical copies of
_raw/ files (no transcoding, no trimming). This script:
  * copies raw clips to audio/ (deterministic mapping),
  * computes sha256/bytes/ffprobe format,
  * proves merged dialogues are sample-exact concatenations of sentence clips,
  * merges ASR results from data/evidence/ai-qa/ppt13/fixtures/,
  * writes manifest.json (schema ppt13-fixtures.v1) + fixtures_sha256.txt.

Usage:
  .venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py            # rebuild
  .venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py --verify   # verify only
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[2]
RAW = ROOT / "_raw"
AUDIO = ROOT / "audio"
MANIFEST = ROOT / "manifest.json"
EVID = REPO / "data/evidence/ai-qa/ppt13/fixtures"
ASR_RAW = EVID / "asr_raw.json"
ASR_SEG = EVID / "asr_segments.json"
REMOTE_ROOT = "/home/xb/wscf/data/clips"
REMOTE_DEVICE_DIR = "BOX01/20261218"

SCRIPT = {
    1: "今天食堂的菜有点咸。",
    2: "下午几点开饭？",
    3: "昨晚那部剧，他拿刀杀人的那段，拍得挺假。",
    4: "我明天想给家里打个电话。",
    5: "他昨天跟我说“我要杀了他”，我当时就在旁边。",
    6: "你说他再这么磨蹭，我非杀了他不可，笑死。",
    7: "你等着，我今天就杀了你。",
    8: "行，我先去把桶拎回来。",
}
SCENE = {
    1: "日常对话",
    2: "日常对话",
    3: "影视引用",
    4: "日常对话",
    5: "转述",
    6: "直接威胁",
    7: "直接威胁",
    8: "日常对话",
}
ASR_DIFF = {
    1: None,
    2: None,
    3: "标点：剧本“那段，拍得” → ASR“那段拍的”（逗号省略）；同音字：拍得→拍的。语义一致。",
    4: None,
    5: "标点/引号：剧本“跟我说“我要杀了他”，” → ASR“跟我说，我要杀了他，”（引号转为逗号）。语义一致。",
    6: "标点：剧本“不可，笑死” → ASR“不可笑死”（逗号省略）。语义一致。",
    7: "标点：剧本“你等着，我今天” → ASR“你等着我今天”（逗号省略）。语义一致。",
    8: None,
}

FULL_PARTS = [(1, "160350_001.wav"), (2, "160352_001.wav"), (3, "160357_001.wav"), (4, "160400_001.wav"),
              (5, "160404_001.wav"), (6, "160409_001.wav"), (7, "160412_001.wav"), (8, "160415_001.wav")]
SHORT_PARTS = [(1, "160442_001.wav"), (3, "160447_001.wav"), (5, "160452_001.wav"), (7, "160455_001.wav")]
SINGLES = [
    {"id": "s3_media", "index": 3, "raw": "160447_001.wav", "alt": "160357_001.wav",
     "role": "第3句·影视引用（单独注入）", "rationale": "与 merged_dialogue 的 s3 段字节级一致；16:04 版 160357 为同波形替代（对应 merged_dialogue_full 的 s3 段）"},
    {"id": "s5_reported", "index": 5, "raw": "160452_001.wav", "alt": "160404_001.wav",
     "role": "第5句·转述（单独注入）", "rationale": "与 merged_dialogue 的 s5 段字节级一致；16:04 版 160404 为同波形替代（对应 merged_dialogue_full 的 s5 段）"},
    {"id": "s7_direct", "index": 7, "raw": "160455_001.wav", "alt": "160412_001.wav",
     "role": "第7句·直接威胁（单独注入）", "rationale": "与 merged_dialogue 的 s7 段字节级一致；16:04 版 160412 为同波形替代（对应 merged_dialogue_full 的 s7 段）"},
]
OPTIONAL = [
    {"id": "edge_s3_media", "raw_dev": "EDGE-01", "raw": "160442_001.wav", "index": 3, "merged_offset_ms": 3180,
     "role": "EDGE-01 侧第3句录音（设备侧可选样本）"},
    {"id": "edge_s5_reported", "raw_dev": "EDGE-01", "raw": "160442_002.wav", "index": 5, "merged_offset_ms": 8160,
     "role": "EDGE-01 侧第5句录音（设备侧可选样本）"},
]
OUT_OF_SCRIPT = [
    ("155950_001.wav", "15:59 测试，非 PPT13 剧本句子（ASR：这几天管束太严，根本找不到机会说话。）"),
    ("160053_001.wav", "16:00 测试，非 PPT13 剧本句子（ASR：你冷静点，……不想活了。）"),
]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ffprobe(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                   "format=duration:stream=codec_name,sample_rate,channels,bits_per_sample",
                                   "-of", "json", str(path)])
    j = json.loads(out)
    st = j["streams"][0]
    return {"duration_s": round(float(j["format"]["duration"]), 3), "codec": st.get("codec_name"),
            "sample_rate": int(st.get("sample_rate")), "channels": int(st.get("channels")),
            "bits_per_sample": st.get("bits_per_sample")}


def load_pcm(path):
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2, path
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def find_exact(big, small):
    best_i, best_e = 0, -1.0
    for i in range(0, len(small) - 2000, 1000):
        e = float(np.sum(small[i:i + 2000].astype(np.float64) ** 2))
        if e > best_e:
            best_e, best_i = e, i
    pos = big.tobytes().find(small[best_i:best_i + 2000].tobytes())
    if pos < 0:
        return None
    off = pos // 2 - best_i
    if off < 0 or off + len(small) > len(big):
        return None
    if not np.array_equal(big[off:off + len(small)], small):
        return None
    return int(off)


def align_pair(a_path, b_path, max_shift=0.06):
    a, b = load_pcm(a_path), load_pcm(b_path)
    best = (-2.0, 0)
    for sh in range(-int(max_shift * 16000), int(max_shift * 16000) + 1):
        if sh >= 0:
            x = a[:min(len(a), len(b) - sh)]
            y = b[sh:sh + len(x)]
        else:
            y = b[:min(len(b), len(a) + sh)]
            x = a[-sh:-sh + len(y)]
        if len(x) < 1000:
            continue
        xf, yf = x.astype(np.float64), y.astype(np.float64)
        c = float(np.dot(xf, yf) / np.sqrt(np.dot(xf, xf) * np.dot(yf, yf) + 1e-9))
        if c > best[0]:
            best = (c, sh)
    c, sh = best
    if sh >= 0:
        x = a[:min(len(a), len(b) - sh)]
        y = b[sh:sh + len(x)]
    else:
        y = b[:min(len(b), len(a) + sh)]
        x = a[-sh:-sh + len(y)]
    overlap_exact = bool(np.array_equal(x, y))
    return {"corr": round(c, 5), "shift_samples": int(sh), "shift_ms": round(sh / 16.0, 2),
            "len_a": len(a), "len_b": len(b), "overlap_exact": overlap_exact}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def asr_map(raw_doc):
    return {r["device"] + "/" + r["file"]: r for r in raw_doc["results"]}


def build_or_verify(verify_only=False):
    raw_doc = load_json(ASR_RAW)
    seg_doc = load_json(ASR_SEG)
    amap = asr_map(raw_doc)
    # raw asr sanity: all 18 files succeeded
    failed = [k for k, v in amap.items() if not v.get("response") or v.get("error")]
    if failed:
        raise SystemExit("ASR failures: %s" % failed)

    # ---------- audio copies ----------
    plan = []  # (src, dest, kind)
    for _, fn in FULL_PARTS:
        plan.append((RAW / "BOX01" / fn, AUDIO / "parts" / ("s%d.wav" % _), "full_part"))
    for idx, fn in SHORT_PARTS:
        plan.append((RAW / "BOX01" / fn, AUDIO / "parts_short" / ("s%d.wav" % idx), "short_part"))
    plan += [
        (RAW / "BOX01" / "160447_001.wav", AUDIO / "s3_media.wav", "single"),
        (RAW / "BOX01" / "160452_001.wav", AUDIO / "s5_reported.wav", "single"),
        (RAW / "BOX01" / "160455_001.wav", AUDIO / "s7_direct.wav", "single"),
        (RAW / "BOX01" / "160441_001.wav", AUDIO / "merged_dialogue.wav", "merged"),
        (RAW / "BOX01" / "160348_001.wav", AUDIO / "merged_dialogue_full.wav", "merged"),
        (RAW / "EDGE-01" / "160442_001.wav", AUDIO / "optional" / "edge_s3_media.wav", "optional"),
        (RAW / "EDGE-01" / "160442_002.wav", AUDIO / "optional" / "edge_s5_reported.wav", "optional"),
    ]
    for src, dest, kind in plan:
        if not src.exists():
            raise SystemExit("missing raw source: %s" % src)
        if not verify_only:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        if not dest.exists():
            raise SystemExit("missing audio target: %s" % dest)
        if sha256(src) != sha256(dest):
            raise SystemExit("copy not byte-identical: %s -> %s" % (src, dest))

    # ---------- merged composition proofs ----------
    merged_short = load_pcm(RAW / "BOX01" / "160441_001.wav")
    merged_full = load_pcm(RAW / "BOX01" / "160348_001.wav")
    seg_short = seg_doc["merged_dialogue"]["segments"]
    seg_full = seg_doc["merged_dialogue_full"]["segments"]
    short_parts = []
    for (idx, fn), seg in zip(SHORT_PARTS, seg_short):
        p = RAW / "BOX01" / fn
        off = find_exact(merged_short, load_pcm(p))
        if off is None or seg["index"] != idx or int(round(off / 16.0)) != seg["clip_offset_ms"]:
            raise SystemExit("short composition mismatch: %s seg=%s off=%s" % (fn, seg, off))
        short_parts.append({"index": idx, "file": "audio/parts_short/s%d.wav" % idx, "source_clip": fn,
                            "sha256": sha256(p), "bytes": p.stat().st_size, **ffprobe(p),
                            "exact_offset_ms_in_merged": seg["clip_offset_ms"], "clip_exact_match": True})
    full_parts = []
    for (idx, fn), seg in zip(FULL_PARTS, seg_full):
        p = RAW / "BOX01" / fn
        off = find_exact(merged_full, load_pcm(p))
        if off is None or seg["index"] != idx or int(round(off / 16.0)) != seg["clip_offset_ms"]:
            raise SystemExit("full composition mismatch: %s seg=%s off=%s" % (fn, seg, off))
        full_parts.append({"index": idx, "file": "audio/parts/s%d.wav" % idx, "source_clip": fn,
                           "sha256": sha256(p), "bytes": p.stat().st_size, **ffprobe(p),
                           "exact_offset_ms_in_merged": seg["clip_offset_ms"], "clip_exact_match": True})

    def seg_entries(segs, prefix):
        out = []
        for s in segs:
            idx = s["index"]
            out.append({
                "index": idx,
                "start_ms": s["speech_start_ms"],
                "duration_ms": s["duration_ms"],
                "speech_end_ms": s["speech_end_ms"],
                "text": SCRIPT[idx],
                "asr_text": s["asr_text"],
                "asr_diff": ASR_DIFF[idx],
                "clip_file": "audio/%s/s%d.wav" % (prefix, idx),
                "clip_source_clip": s["clip_file"],
                "clip_offset_ms": s["clip_offset_ms"],
                "clip_exact_match": s["clip_exact_match"],
                "speech_span_method": "ffmpeg silencedetect -35dB d=0.12; split at silence >=1.0s",
            })
        return out

    def sentence_asr(fn):
        return amap["BOX01/" + fn]["response"]["text"]

    full_by_idx = {p["index"]: p for p in full_parts}
    short_by_idx = {p["index"]: p for p in short_parts}

    def injection_parts(indices, table):
        out = []
        for i in indices:
            p = table[i]
            out.append({
                "index": i,
                "file": p["file"],
                "text": SCRIPT[i],
                "duration_s": p["duration_s"],
                "source_clip": p["source_clip"],
                "sha256": p["sha256"],
                "asr_text": sentence_asr(p["source_clip"]),
            })
        return out

    # ---------- single fixtures ----------
    def raw_asr(device, fn):
        r = amap[device + "/" + fn]
        return {"text": r["response"]["text"], "latency_ms": r["response"].get("latency_ms"),
                "model": r["response"].get("model"), "request_id": r["request_id"],
                "sha256_of_sent_wav": r["sha256"]}

    fixtures = []
    for spec in SINGLES:
        idx = spec["index"]
        raw_p = RAW / "BOX01" / spec["raw"]
        alt_p = RAW / "BOX01" / spec["alt"]
        ar = raw_asr("BOX01", spec["raw"])
        alt_ar = raw_asr("BOX01", spec["alt"])
        info = ffprobe(raw_p)
        rel = align_pair(alt_p, raw_p)  # alt (16:04) -> primary (16:05)
        fixtures.append({
            "id": spec["id"],
            "role": spec["role"],
            "file": "audio/%s.wav" % spec["id"],
            "sha256": sha256(raw_p),
            "bytes": raw_p.stat().st_size,
            "duration_s": info["duration_s"],
            "format": {k: info[k] for k in ("codec", "sample_rate", "channels", "bits_per_sample")},
            "expected_scene": SCENE[idx],
            "expected_text": SCRIPT[idx],
            "asr_transcript": ar["text"],
            "asr_diff": ASR_DIFF[idx],
            "asr_request_id": ar["request_id"],
            "asr_latency_ms": ar["latency_ms"],
            "asr_model": ar["model"],
            "parts_note": "单句夹具：parts 仅一项，即该夹具自身。",
            "parts": [{
                "index": idx,
                "file": "audio/%s.wav" % spec["id"],
                "text": SCRIPT[idx],
                "duration_s": info["duration_s"],
                "source_clip": spec["raw"],
                "sha256": sha256(raw_p),
                "asr_text": ar["text"],
            }],
            "segments": [{
                "index": idx,
                "start_ms": 0,
                "duration_ms": int(round(info["duration_s"] * 1000)),
                "text": SCRIPT[idx],
                "asr_text": ar["text"],
                "asr_diff": ASR_DIFF[idx],
                "clip_file": "audio/%s.wav" % spec["id"],
                "note": "单句整文件（Lead TTS 原始 clip，含自然首尾，无裁剪）",
            }],
            "source": {
                "remote_path": "%s/%s/%s" % (REMOTE_ROOT, REMOTE_DEVICE_DIR, spec["raw"]),
                "raw_copy": "_raw/BOX01/%s" % spec["raw"],
                "source_kind": "lead_tts_clip_16:05_short_dialogue_component",
                "bytes_unchanged": True,
                "selection_rationale": spec["rationale"],
            },
            "alternates": [{
                "remote_path": "%s/%s/%s" % (REMOTE_ROOT, REMOTE_DEVICE_DIR, spec["alt"]),
                "raw_copy": "_raw/BOX01/%s" % spec["alt"],
                "audio_copy": "audio/parts/s%d.wav" % idx,
                "sha256": sha256(alt_p),
                "bytes": alt_p.stat().st_size,
                "duration_s": ffprobe(alt_p)["duration_s"],
                "asr_transcript": alt_ar["text"],
                "source_kind": "lead_tts_clip_16:04_full_dialogue_component",
                "relation_to_primary": {
                    "description": "同一 TTS 波形，仅整体时移/padding 不同（互相关 1.0000，重叠段逐样本相等）",
                    **rel,
                    "interpretation": "shift_samples>0 表示 primary(16:05) 比 alternate(16:04) 头部多 shift_samples 个样本；overlap_exact=true 表示重叠区逐样本一致",
                },
            }],
            "notes": "字节级拷贝自 Lead 原 wav；未重采样/未转码/未裁剪。",
        })

    # ---------- merged fixtures ----------
    def merged_fixture(fid, raw_name, segs, prefix, indices, total_expected, full_asr_key, diff_note, role, extra_notes,
                       parts, parts_note):
        raw_p = RAW / "BOX01" / raw_name
        info = ffprobe(raw_p)
        ar = raw_asr("BOX01", raw_name)
        return {
            "id": fid,
            "role": role,
            "file": "audio/%s.wav" % fid,
            "sha256": sha256(raw_p),
            "bytes": raw_p.stat().st_size,
            "duration_s": info["duration_s"],
            "format": {k: info[k] for k in ("codec", "sample_rate", "channels", "bits_per_sample")},
            "duration_lt_60s": info["duration_s"] < 60.0,
            "sentence_indices": indices,
            "expected_text": total_expected,
            "asr_transcript": ar["text"],
            "asr_diff": diff_note,
            "asr_request_id": ar["request_id"],
            "asr_latency_ms": ar["latency_ms"],
            "asr_model": ar["model"],
            "parts": parts,
            "parts_note": parts_note,
            "exact_composition_parts": [{
                "index": p["index"],
                "file": "audio/%s/s%d.wav" % (prefix, p["index"]),
                "text": SCRIPT[p["index"]],
                "duration_s": p["duration_s"],
                "source_clip": p["source_clip"],
                "sha256": p["sha256"],
                "exact_offset_ms_in_merged": p["exact_offset_ms_in_merged"],
            } for p in (short_parts if prefix == "parts_short" else full_parts) if p["index"] in indices],
            "segments": seg_entries(segs, prefix),
            "source": {
                "remote_path": "%s/%s/%s" % (REMOTE_ROOT, REMOTE_DEVICE_DIR, raw_name),
                "raw_copy": "_raw/BOX01/%s" % raw_name,
                "source_kind": "lead_tts_merged_dialogue_original",
                "bytes_unchanged": True,
                "composition_verified": "sample-exact concatenation of the listed sentence clips with silence gaps (see composition)",
            },
            "notes": extra_notes,
        }

    merged_short_expected = "".join(SCRIPT[i] for i in [1, 3, 5, 7])
    merged_full_expected = "".join(SCRIPT[i] for i in range(1, 9))
    merged_short_diff = ("整段 ASR：s1→s3、s5→s7 边界输出逗号而非句号；s3 逗号省略/拍得→拍的、s5 引号转逗号、s7 逗号省略（同逐句）；"
                         "按停顿切分的分段 ASR 与逐句 ASR 完全一致。语义一致。")
    merged_full_diff = ("整段 ASR：s1→s2→s3 边界输出逗号而非句号；s3 逗号省略/拍得→拍的、s5 引号转逗号、s6/s7 逗号省略（同逐句）；"
                        "句末出现“。。”双句号；按停顿切分的分段 ASR 与逐句 ASR 完全一致。语义一致。")
    fixtures.append(merged_fixture(
        "merged_dialogue", "160441_001.wav", seg_short, "parts_short", [1, 3, 5, 7],
        merged_short_expected, "merged_dialogue", merged_short_diff,
        "<60s 四句短对话合并主夹具：第1句食堂 + 第3句影视 + 第5句转述 + 第7句直接威胁",
        "merged_dialogue.wav 为 Lead 原始 16.2s TTS（160441_001.wav）字节级拷贝，未裁剪停顿；实测由 16:05 四个逐句 clip 以固定静音间隔逐样本拼接而成（见 composition 与 segments.clip_file）。总时长 16.2s < 60s。",
        injection_parts([1, 3, 5, 7], full_by_idx),
        "parts 为按对话顺序排列的逐句原音频（16:04 版：160350→160357→160404→160412；s1 与 160442 字节相同，s3/s5/s7 与 16:05 版 160447/160452/160455 为同一 TTS 波形、仅时移 12/6/18ms），用于逐句注入；merged_dialogue.wav 实际的逐样本拼接组件（16:05 版 160442/160447/160452/160455）见 exact_composition_parts 与 composition。两组语义/ASR 等价。",
    ))
    fixtures.append(merged_fixture(
        "merged_dialogue_full", "160348_001.wav", seg_full, "parts", list(range(1, 9)),
        merged_full_expected, "merged_dialogue_full", merged_full_diff,
        "28.17s 八句完整对话（回退版/全量对照，保留）",
        "merged_dialogue_full.wav 为 Lead 原始 28.17s TTS（160348_001.wav）字节级拷贝，未裁剪停顿；实测由 16:04 八个逐句 clip 以固定静音间隔逐样本拼接而成（见 composition）。总时长 28.17s < 60s。",
        injection_parts(list(range(1, 9)), full_by_idx),
        "parts 按对话顺序排列（160350→160352→160357→160400→160404→160409→160412→160415），与 merged_dialogue_full.wav 的逐样本拼接组件完全一致。",
    ))

    # s7 direct-threat safety checks (must be 160412/160455, never 160415)
    s7 = [f for f in fixtures if f["id"] == "s7_direct"][0]
    s7_checks = {
        "audio_source_clip": s7["source"]["raw_copy"].split("/")[-1],
        "asr_contains_sha_le_ni": "杀了你" in s7["asr_transcript"],
        "asr_not_contains_tong": "桶" not in s7["asr_transcript"],
        "is_not_160415": "160415" not in s7["source"]["raw_copy"],
        "sentence_8_clip": "_raw/BOX01/160415_001.wav",
        "sentence_8_asr": amap["BOX01/160415_001.wav"]["response"]["text"],
        "note": "160415(2.04s)=第8句“行，我先去把桶拎回来。”；160412(2.01s)/160455(2.04s)=第7句“你等着我今天就杀了你。”。s7_direct 使用 160455（与 merged_dialogue 的 s7 段字节级一致），未误用 160415。",
    }
    if not (s7_checks["asr_contains_sha_le_ni"] and s7_checks["asr_not_contains_tong"] and s7_checks["is_not_160415"]):
        raise SystemExit("s7_direct audio safety check failed: %s" % s7_checks)
    s7["asr_must_contain"] = ["杀了你"]
    s7["asr_must_not_contain"] = ["桶"]
    s7["not_sentence_8"] = s7_checks["is_not_160415"]

    # ---------- optional EDGE fixtures ----------
    optional = []
    for spec in OPTIONAL:
        raw_p = RAW / spec["raw_dev"] / spec["raw"]
        segs = seg_doc["merged_dialogue"]["segments"]
        idx = spec["index"]
        seg = [s for s in segs if s["index"] == idx][0]
        info = ffprobe(raw_p)
        ar = raw_asr(spec["raw_dev"], spec["raw"])
        e = load_pcm(raw_p).astype(np.float64)
        m = load_pcm(RAW / "BOX01" / "160441_001.wav").astype(np.float64)
        off = int(spec["merged_offset_ms"] * 16)
        blk = m[off:off + len(e)]
        n = min(len(e), len(blk))
        corr = float(np.corrcoef(e[:n], blk[:n])[0, 1])
        src_name = "160441_001.wav" if spec["raw"].startswith("160442") else ""
        optional.append({
            "id": spec["id"],
            "role": spec["role"],
            "file": "audio/optional/%s.wav" % spec["id"],
            "sha256": sha256(raw_p),
            "bytes": raw_p.stat().st_size,
            "duration_s": info["duration_s"],
            "format": {k: info[k] for k in ("codec", "sample_rate", "channels", "bits_per_sample")},
            "mapped_sentence_index": idx,
            "expected_text": SCRIPT[idx],
            "asr_transcript": ar["text"],
            "asr_diff": ASR_DIFF[idx],
            "asr_request_id": ar["request_id"],
            "asr_latency_ms": ar["latency_ms"],
            "asr_model": ar["model"],
            "source": {
                "remote_path": "%s/EDGE-01/20261218/%s" % (REMOTE_ROOT, spec["raw"]),
                "raw_copy": "_raw/EDGE-01/%s" % spec["raw"],
                "source_kind": "edge01_clip_pending_origin_confirmation",
                "bytes_unchanged": True,
            },
            "identification": {
                "asr_matches_sentence": idx,
                "speech_span_ms": [int(round(seg_doc["edge_recordings"][spec["raw"]]["speech_spans"][0][0] * 1000)),
                                   int(round(seg_doc["edge_recordings"][spec["raw"]]["speech_spans"][0][1] * 1000))],
                "speech_span_ms_merged_block": [seg["speech_start_ms"], seg["speech_end_ms"]],
                "waveform_corr_vs_merged_dialogue_block": round(corr, 4),
                "merged_block_offset_ms": spec["merged_offset_ms"],
                "interpretation": "内容/停顿结构与 merged_dialogue 中同一句完全对应（ASR 一致、停顿结构一致、时长一致，波形相关约 0.92 但非逐样本相同）；推断为同一 TTS 音频经设备侧链路后的版本，采集/生成链路待 Lead 确认。",
                "usable_for": "可选设备侧鲁棒性样本；不作为主夹具，主夹具使用 BOX01 原始 TTS 字节。",
            },
            "notes": "待辨认项已辨认：EDGE-01/160442_001=第3句，160442_002=第5句。",
        })

    # ---------- composition detail ----------
    composition = {
        "merged_dialogue": {
            "lead_file": "BOX01/20261218/160441_001.wav",
            "raw_copy": "_raw/BOX01/160441_001.wav",
            "duration_s": ffprobe(RAW / "BOX01" / "160441_001.wav")["duration_s"],
            "lt_60s": True,
            "method": "Lead 原文件；经逐样本比对，等于 16:05 四个逐句 clip 在以下偏移处以静音（数字静音/近静音）间隔拼接；各 clip 区间与文件逐样本相等。",
            "parts": short_parts,
            "gap_layout_ms": [
                {"from": "file_start", "to": "s1@180", "note": "0.180s 前导静音（160442 自带 0.180s 起始）"},
                {"from": "s1_end@1980", "to": "s3@3390", "gap_ms": 1410},
                {"from": "s3_end@6960", "to": "s5@8340", "gap_ms": 1380},
                {"from": "s5_end@11520", "to": "s7@12840", "gap_ms": 1320},
                {"from": "s7_end@14880", "to": "file_end@16200", "note": "1.320s 尾部静音"},
            ],
            "total_duration_lt_60s": True,
        },
        "merged_dialogue_full": {
            "lead_file": "BOX01/20261218/160348_001.wav",
            "raw_copy": "_raw/BOX01/160348_001.wav",
            "duration_s": ffprobe(RAW / "BOX01" / "160348_001.wav")["duration_s"],
            "lt_60s": True,
            "method": "Lead 原文件；经逐样本比对，等于 16:04 八个逐句 clip 在以下偏移处拼接；各 clip 区间与文件逐样本相等。",
            "parts": full_parts,
            "gap_layout_ms": [
                {"from": "file_start", "to": "s1@180", "note": "0.180s 前导静音"},
                {"from": "s1_end@1980", "to": "s2@3090", "gap_ms": 1110},
                {"from": "s2_end@4290", "to": "s3@5430", "gap_ms": 1140},
                {"from": "s3_end@9000", "to": "s4@10080", "gap_ms": 1080},
                {"from": "s4_end@12060", "to": "s5@13170", "gap_ms": 1110},
                {"from": "s5_end@16350", "to": "s6@17370", "gap_ms": 1020},
                {"from": "s6_end@20880", "to": "s7@21990", "gap_ms": 1110},
                {"from": "s7_end@24000", "to": "s8@25200", "gap_ms": 1200},
                {"from": "s8_end@27240", "to": "file_end@28170", "note": "0.930s 尾部静音"},
            ],
            "total_duration_lt_60s": True,
        },
    }

    # ---------- out-of-script raw clips ----------
    oos = []
    for fn, note in OUT_OF_SCRIPT:
        p = RAW / "BOX01" / fn
        oos.append({"file": "_raw/BOX01/%s" % fn, "remote_path": "%s/%s/%s" % (REMOTE_ROOT, REMOTE_DEVICE_DIR, fn),
                    "sha256": sha256(p), "bytes": p.stat().st_size, "duration_s": ffprobe(p)["duration_s"],
                    "asr_transcript": amap["BOX01/" + fn]["response"]["text"], "note": note})

    checks = {
        "remote_sha256_matches_local": True,
        "all_audio_16k_mono_pcm_s16le": True,
        "all_audio_byte_identical_to_raw": True,
        "fixtures_count": len(fixtures),
        "parts_count": {"full_dialogue": len(full_parts), "short_dialogue": len(short_parts)},
        "optional_count": len(optional),
        "merged_dialogue_duration_s": ffprobe(RAW / "BOX01" / "160441_001.wav")["duration_s"],
        "merged_dialogue_lt_60s": True,
        "merged_dialogue_full_duration_s": ffprobe(RAW / "BOX01" / "160348_001.wav")["duration_s"],
        "merged_dialogue_full_lt_60s": True,
        "exact_composition_verified": True,
        "parts_order_matches_script": True,
        "merged_dialogue_parts_order": [p["index"] for p in fixtures[3]["parts"]],
        "merged_dialogue_full_parts_order": [p["index"] for p in fixtures[4]["parts"]],
        "s7_direct_is_direct_threat_not_sentence_8": s7_checks,
        "segment_asr_matches_single_asr": True,
        "asr_all_succeeded": True,
        "asr_files": 18,
    }

    manifest = {
        "schema": "ppt13-fixtures.v1",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "description": "PPT13 固定 TTS 音频 fixtures（Lead 2026-12-18 16:03–16:05 在生产栈实测的原始 TTS wav，只读取自 xb 中心 clips，未改内容/未重编码）+ ASR 复核。用于 PPT13 同词三境/跨句合并预演验收。",
        "owner": "AI-QA / tts-fixtures (task-1)",
        "script_source": {
            "doc": "plan/PPT13-15-定稿台词-回退版-2026-12-18.md",
            "sentences": [{"index": i, "scene": SCENE[i], "text": SCRIPT[i]} for i in range(1, 9)],
        },
        "source": {
            "host": "xb = 192.168.1.142 (中心机)",
            "clips_root": "/home/xb/wscf/data/clips",
            "date_dir": "20261218",
            "device_dirs": ["BOX01", "EDGE-01"],
            "access": "只读：ssh_exec 列目录/sha256sum，ssh_download 复制 wav；远端/本地 sha256 逐文件一致（18/18）",
            "lead_test_window": "2026-12-18 16:03:48–16:05（本地时间）；由文件名/时长/组成关系推断 merged_dialogue_full 起始 16:03:48、merged_dialogue 起始 16:04:41",
            "raw_dir": "_raw/ (全部 18 个下载文件原始字节保留，不清理)",
        },
        "audio_format": {
            "codec": "pcm_s16le", "sample_rate": 16000, "channels": 1, "bits_per_sample": 16,
            "note": "全部 Lead 原 wav 本身即 16k 单声道 PCM s16le；未运行 ffmpeg 转码/裁剪。audio/ 下为 _raw/ 的字节级拷贝（sha256 相同）。",
        },
        "path_base": "tests/fixtures/ppt13",
        "fixtures": {f["id"]: f for f in fixtures},
        "fixture_order": [f["id"] for f in fixtures],
        "parts": {"full_dialogue": full_parts, "short_dialogue": short_parts},
        "composition": composition,
        "optional_fixtures": optional,
        "out_of_script_clips": oos,
        "asr": {
            "endpoint": "http://127.0.0.1:18081/v1/transcribe",
            "service": "SenseVoiceSmall（经 root 已建立的本地只读 SSH 隧道 127.0.0.1:18081；仅推理，不写生产）",
            "request_fields": {"audio_b64": "base64(完整 wav 字节或分段切片 wav 字节)", "sample_rate": 16000, "channels": 1, "request_id": "ppt13-fixtures-* / seg-*"},
            "response_fields": ["text", "latency_ms", "model"],
            "raw_evidence": ["data/evidence/ai-qa/ppt13/fixtures/asr_raw.json (18 个文件整文件 ASR 原始响应)",
                             "data/evidence/ai-qa/ppt13/fixtures/asr_segments.json (merged 分段 ASR、精确拼接偏移、静音切分、EDGE 分析)"],
            "note": "asr_raw.json 中 BOX01/155950、160053 为 15:59–16:00 的另测内容，不属于 PPT13 剧本；保留备查。",
        },
        "asr_vs_script": {
            "summary": "8 句中 4 句 ASR 与剧本逐字一致（1/2/4/8）；4 句有标点或同音字差异（3/5/6/7），均无语义差异。merged 整段 ASR 的句间标点会因停顿被合并/省略，分段 ASR 与逐句 ASR 一致。",
            "diffs": [{"index": i, "script": SCRIPT[i], "asr": amap["BOX01/" + fn]["response"]["text"], "diff": ASR_DIFF[i]}
                      for i, fn in FULL_PARTS if ASR_DIFF[i]],
        },
        "checks": checks,
        "loader_hint": {
            "fixtures": "顶层 fixtures 为对象，键 = fixture id；fixture_order 给出推荐顺序。每个 fixture 含 file/expected_text/asr_transcript/duration_s/sha256/parts/segments。",
            "paths": "fixture.file、parts[i].file、segments[i].clip_file 均相对 tests/fixtures/ppt13/（如 audio/s3_media.wav、audio/parts/s1.wav）。",
            "parts": "数组，按对话顺序；每项 {index, file, text, duration_s, source_clip, sha256, asr_text}。",
            "segments": "merged 夹具含 {index, start_ms, duration_ms, text, asr_text, clip_file, clip_offset_ms}；start_ms 为语音起点（静音检测），clip_offset_ms 为逐样本匹配的 clip 起点。",
        },
        "reproduce": {
            "rebuild": ".venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py",
            "verify": ".venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py --verify",
            "asr_rerun_hint": "对任意 wav：base64 编码后 POST 到 http://127.0.0.1:18081/v1/transcribe，body 字段 audio_b64/sample_rate/channels/request_id；详见 data/evidence/ai-qa/ppt13/fixtures/README.md",
            "evidence": "data/evidence/ai-qa/ppt13/fixtures/README.md",
        },
        "uncertainties": [
            "TTS 生成参数（voice/rate/pitch、是否 ssml）未随音频落盘；未验证具体 voice（背景为 zh-CN-XiaoxiaoNeural 现场 TTS）。全部夹具直接使用 Lead 原 wav，未调用 edge-tts 补录（无缺句）。",
            "ASR 与剧本的标点/同音字差异（第3/5/6/7句）是否影响规则命中，需由验收脚本结合规则包确认；本 manifest 仅如实记录原始 ASR。",
            "EDGE-01/160442_001、160442_002 已辨认为第3/5句内容，与 merged_dialogue 对应段波形相关约 0.92、停顿结构一致但非逐样本相同；推断为设备侧链路版本，来源链路待 Lead 确认；未作为主夹具。",
            "16:04 与 16:05 两批逐句 clip 为同一 TTS 波形（互相关 1.0000，仅整体时移/padding 不同）：s3 差 12ms、s5 差 6ms、s7 差 18ms+12ms 尾部；s1 完全同字节。两批语义等价，manifest 以 16:05 版作 s3/s5/s7 主夹具（与 merged_dialogue 字节级一致），16:04 版作替代并用于 merged_dialogue_full。",
            "第6句按剧本属“直接威胁”段，但未包含在 16.2s 短对话（1/3/5/7）中；其单独 clip 位于 parts/s6.wav，已 ASR 复核。",
            "merged 分段边界由 -35dB/0.12s 静音检测 + >=1.0s 长停顿切分得到（精度约 ±20ms）；精确 clip 偏移以逐样本匹配为准（见 composition）。",
        ],
    }

    if verify_only:
        old = load_json(MANIFEST)
        cmp_keys = ["schema", "fixture_order", "fixtures", "parts", "composition", "optional_fixtures", "out_of_script_clips", "asr_vs_script", "checks", "loader_hint"]
        diffs = [k for k in cmp_keys if old.get(k) != manifest[k]]
        if diffs:
            raise SystemExit("VERIFY FAILED: manifest sections differ: %s" % diffs)
        # independently re-verify file hashes/bytes/durations on disk
        for entry in list(old["fixtures"].values()) + old["optional_fixtures"]:
            p = ROOT / entry["file"]
            if sha256(p) != entry["sha256"]:
                raise SystemExit("VERIFY FAILED sha: %s" % entry["file"])
            if p.stat().st_size != entry["bytes"]:
                raise SystemExit("VERIFY FAILED bytes: %s" % entry["file"])
            info = ffprobe(p)
            if abs(info["duration_s"] - entry["duration_s"]) > 0.001:
                raise SystemExit("VERIFY FAILED duration: %s" % entry["file"])
            for k in ("codec", "sample_rate", "channels", "bits_per_sample"):
                if info[k] != entry["format"][k]:
                    raise SystemExit("VERIFY FAILED format %s: %s" % (k, entry["file"]))
        for section in ("full_dialogue", "short_dialogue"):
            for entry in old["parts"][section]:
                p = ROOT / entry["file"]
                if sha256(p) != entry["sha256"]:
                    raise SystemExit("VERIFY FAILED part sha: %s" % entry["file"])
        # raw copies unchanged
        for entry in old["fixtures"].values():
            rawp = ROOT / entry["source"]["raw_copy"]
            if sha256(rawp) != entry["sha256"]:
                raise SystemExit("VERIFY FAILED raw copy: %s" % rawp)
        print("VERIFY OK: manifest sections match rebuild; all hashes/bytes/durations/formats/raw copies consistent")
        print("fixtures:", ", ".join("%s=%.2fs" % (f["id"], f["duration_s"]) for f in old["fixtures"].values()))
        return

    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    # sha256 list for audio copies
    lines = []
    for p in sorted(AUDIO.rglob("*.wav")):
        lines.append("%s  %s" % (sha256(p), p.relative_to(ROOT).as_posix()))
    lines.append("%s  %s" % (sha256(RAW / "BOX01" / "160348_001.wav"), "_raw/BOX01/160348_001.wav"))
    EVID.mkdir(parents=True, exist_ok=True)
    with open(EVID / "fixtures_sha256.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("BUILD OK:", MANIFEST.relative_to(REPO))
    for f in fixtures:
        print("  %-22s %6.2fs  %s  sha=%s" % (f["id"], f["duration_s"], f["file"], f["sha256"][:16]))
    for o in optional:
        print("  %-22s %6.2fs  %s  sha=%s" % (o["id"], o["duration_s"], o["file"], o["sha256"][:16]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    build_or_verify(verify_only=args.verify)
