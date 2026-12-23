# -*- coding: utf-8 -*-
"""AED 声学事件边际测试：阈值扫描 + 召回/误报 + 每类建议阈值 + 混淆矩阵。

输入：record_acoustic_samples.py 采集的标定集（也兼容手工整理的目录）：
      <root>/<category>/<距离>m/<力度>/*.wav
  或者 <root>/manifest.csv（含 file/category/distance_m/level 列）。

做法：对每个样本只做一次低阈值推理（min_conf=0.05），拿到四类原始最高 conf，
      再在内存里按 T∈[0.05,0.8] 扫描，避免重复加载模型。

输出：
  - 文本报告（stdout）：阈值表、每类建议阈值、指定阈值下的混淆矩阵
  - 明细 JSON：<out>.json（每文件每类原始 conf）
  - CSV：<out>.csv（扫描表）
  - 图：<out>.png（若装了 matplotlib，可选）

用法（需模型 + edge.yaml，与 batch_edge_recognize 同一套环境）：
    python3 scripts/aed_margin_test.py --root acoustic_samples
    python3 scripts/aed_margin_test.py --root acoustic_samples --out result --threshold 0.35 --chart
    python3 scripts/aed_margin_test.py --root acoustic_samples --max-fp-frac 0.05
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from edge.config import load_config as load_edge_config  # noqa: E402
from edge.main import _build_aed  # noqa: E402

SAMPLE_RATE = 16000
SCAN_MIN = 0.05
SCAN_MAX = 0.85
SCAN_STEP = 0.05

# 与 aed.py CATEGORY_MAP 保持一致的展示名
CATEGORY_ZH = {"scream": "尖叫", "impact": "撞击", "glass_break": "玻璃破碎",
               "metal_scrape": "金属摩擦", "negative": "负样本"}


def load_audio(path: str) -> np.ndarray:
    """读音频并转 16 kHz 单声道（与采集/节点口径一致）。"""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if int(sr) != SAMPLE_RATE:
        n = int(round(len(mono) * SAMPLE_RATE / float(sr)))
        mono = np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono)
    return mono.astype(np.float32)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="AED 边际测试：阈值扫描与混淆矩阵")
    ap.add_argument("--root", required=True, help="标定集根目录（含 manifest.csv 或 分类子目录）")
    ap.add_argument("--config", default=os.path.expanduser("~/wscf/edge.yaml"),
                    help="edge.yaml 路径（用于加载 AED 模型/标签）")
    ap.add_argument("--out", default="aed_margin_test", help="输出文件前缀（.json/.csv/.png）")
    ap.add_argument("--threshold", type=float, default=None,
                    help="混淆矩阵使用的固定阈值（默认用自动建议阈值）")
    ap.add_argument("--max-fp-frac", type=float, default=0.02,
                    help="业务可接受的单文件误报上限（如 0.02=每 100 段错报 ≤2 次）")
    ap.add_argument("--chart", action="store_true", help="若可用则输出 matplotlib 曲线图")
    ap.add_argument("--category", default=None, help="只测单个类别（如 impact），默认全部")
    return ap.parse_args()


def collect_samples(root: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    """解析标定集：返回 [(path, category, dist, level)] 与全部类别。"""
    manifest = root / "manifest.csv"
    rows: List[Dict[str, Any]] = []
    if manifest.is_file():
        with manifest.open(encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                p = (root / r["file"])
                if p.is_file():
                    rows.append({
                        "path": str(p),
                        "category": r["category"].strip(),
                        "distance_m": r.get("distance_m", "").strip(),
                        "level": r.get("level", "").strip(),
                    })
    else:
        for cat_dir in root.iterdir():
            if not cat_dir.is_dir():
                continue
            for wav in sorted(cat_dir.rglob("*.wav")):
                # 从路径倒推距离/力度：<…>/<dist>m/<level>/xxx.wav
                parts = wav.parts
                dist = level = ""
                for i, part in enumerate(parts):
                    if part.endswith("m") and part[:-1].replace(".", "").isdigit():
                        dist = part[:-1]
                        if i + 1 < len(parts):
                            level = parts[i + 1]
                rows.append({"path": str(wav), "category": cat_dir.name,
                             "distance_m": dist, "level": level})
    categories = sorted({r["category"] for r in rows})
    if "negative" not in categories:
        print("[警告] 没有 negative 类别样本，误报率无法评估，建议补齐后再定阈值。")
    return rows, categories


def infer_low(aed, samples: np.ndarray) -> Dict[str, float]:
    """以低阈值(min_conf=SCAN_MIN)跑一次，返回四类各自的最高原始 conf。
    同时清空按类阈值，确保扫描联合覆盖全部类别。"""
    prev_conf = aed.min_conf
    prev_bc = aed.min_conf_by_category
    try:
        aed.min_conf = SCAN_MIN
        aed.min_conf_by_category = {}
        hits = aed.process(samples)
    finally:
        aed.min_conf = prev_conf
        aed.min_conf_by_category = prev_bc
    out: Dict[str, float] = {}
    for h in hits:
        out[h.event] = max(out.get(h.event, 0.0), float(h.conf))
    return out


def misclassify(cat: str) -> str:
    """负样本/多标签语义：仅以『该样本被识别为其真实类别』为正判。
    非真实类别命中一律计入该真实类别的误报。"""
    return cat


def build_table(rows: List[Dict[str, Any]], raw: List[Dict[str, float]],
                cats: List[str]) -> Dict[float, Dict[str, Any]]:
    """阈值扫描：对每个 T 统计 每类TP(该样本真实类别命中) / FN / FP数 与整体召回/误报率。"""
    table: Dict[float, Dict[str, Any]] = {}
    for T in np.arange(SCAN_MIN, SCAN_MAX + 1e-9, SCAN_STEP):
        T = round(float(T), 2)
        tp = defaultdict(int)
        fn = defaultdict(int)
        fp = defaultdict(int)
        total = len(rows)
        for row, conf in zip(rows, raw):
            cat = row["category"]
            hit = [c for c, v in conf.items() if v >= T]
            if cat == "negative":
                for c in hit:
                    fp[c] += 1
                continue
            if cat in hit:
                tp[cat] += 1
            else:
                fn[cat] += 1
            for c in hit:
                if c != cat:
                    fp[c] += 1
        tp_n = sum(tp.values()); fn_n = sum(fn.values()); fp_n = sum(fp.values())
        pos_n = tp_n + fn_n
        recall = tp_n / pos_n if pos_n else 0.0
        fp_frac = fp_n / total if total else 0.0
        table[T] = {"tp": dict(tp), "fn": dict(fn), "fp": dict(fp),
                    "recall": recall, "fp_frac": fp_frac,
                    "tp_total": tp_n, "fp_total": fp_n, "pos_total": pos_n}
    return table


def suggest_threshold(table: Dict[float, Dict[str, Any]], cats: List[str],
                      max_fp_frac: float) -> Dict[str, float]:
    """每类建议阈值：在整体误报率 ≤ max_fp_frac 前提下取召回最高的阈值点；
    若该类样本极少则回退 0.35。"""
    th: Dict[str, float] = {}
    for c in cats:
        if c == "negative":
            continue
        best: List[Tuple[float, float, float]] = []
        for T, s in table.items():
            tpx = s["tp"].get(c, 0); fnx = s["fn"].get(c, 0); fpx = s["fp"].get(c, 0)
            total = s["tp_total"] + s["fp_total"] + s["fn_total"] if "fn_total" in s else None
            rec = tpx / (tpx + fnx) if (tpx + fnx) else 0.0
            if s["fp_frac"] <= max_fp_frac:
                best.append((rec, -T, tpx))  # 召回高优先，其次阈值低（更灵敏）
        if best:
            best.sort(key=lambda x: (-x[0], -x[1], -x[2]))
            th[c] = -best[0][1]
        else:
            th[c] = 0.35
    return th


def confusion_matrix(rows, raw, cats, T: float) -> Dict[str, Dict[str, int]]:
    tcats = [c for c in cats if c != "negative"]
    mat = {a: {b: 0 for b in tcats + ["(无)"]} for a in tcats + ["negative"]}
    for row, conf in zip(rows, raw):
        acat = row["category"]
        hit = [c for c, v in conf.items() if v >= T and c != "negative"]
        if acat == "negative":
            pred = hit[0] if hit else "(无)"
            mat["negative"][pred] += 1
        else:
            pred = hit[0] if hit else "(无)"
            mat[acat][pred] += 1
    return mat


def print_report(table, th, mat, tcats) -> None:
    print("\n================= 阈值扫描表 =================")
    print("%-7s %8s %8s %10s" % ("阈值T", "召回率", "误报率", "误报总次数"))
    for T, s in table.items():
        print("%-7.2f %8.1f%% %8.1f%% %10d" % (
            T, s["recall"] * 100, s["fp_frac"] * 100, s["fp_total"]))
    print("\n================= 每类建议阈值 =================")
    for c in tcats:
        print("  %-12s → %.2f" % (CATEGORY_ZH.get(c, c), th.get(c, -1)))
    print("\n================= 混淆矩阵（T=%.2f） =================" % max(th.values()))
    tset = [CATEGORY_ZH.get(c, c) for c in tcats]
    header = ["真实\\预测"] + tset + ["(无)"]
    print("%-10s %s" % (header[0], "".join("%10s" % h for h in header[1:])))
    for a in list(tcats) + ["negative"]:
        row = mat[a]
        print("%-10s %s" % (CATEGORY_ZH.get(a, a),
                            "".join("%10d" % row.get(b, 0) for b in tcats + ["(无)"])))


def write_out(args, rows, raw, table, th, mat) -> None:
    out = Path(args.out)
    data = {
        "generated_at": int(__import__("time").time()),
        "category_zh": CATEGORY_ZH,
        "samples": rows,
        "raw_conf": [{"file": r["path"], "conf": c} for r, c in zip(rows, raw)],
        "scan": {str(T): s for T, s in table.items()},
        "suggest": th,
        "confusion_matrix(T=建议下约0.2档)": None,
    }
    out.with_suffix(".json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    with out.with_suffix(".csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["threshold", "recall", "fp_frac", "fp_total"])
        for T, s in sorted(table.items()):
            w.writerow([T, round(s["recall"], 4), round(s["fp_frac"], 4), s["fp_total"]])
    print("\n已输出: %s.json / %s.csv" % (out, out))
    if args.chart:
        _plot(out, table)


def _plot(out: Path, table) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        print("[图表] 未安装 matplotlib，跳过。")
        return
    ts = sorted(table)
    plt.plot([table[t]["fp_frac"] * 100 for t in ts], [table[t]["recall"] * 100 for t in ts],
             "-o", label="阈值扫描")
    for t in ts:
        plt.annotate("%.2f" % t, (table[t]["fp_frac"] * 100, table[t]["recall"] * 100))
    plt.xlabel("误报率 %% (每百段)")
    plt.ylabel("召回率 %%")
    plt.title("AED 阈值边际（误报-召回权衡）")
    plt.grid(True)
    plt.savefig(str(out) + ".png", dpi=130)
    print("[图表] 已输出: %s.png" % out)


def main() -> int:
    args = parse_args()
    root = Path(args.root).expanduser()
    rows, cats = collect_samples(root)
    if not rows:
        print("根目录没有找到样本（需要 manifest.csv 或 分类子目录 + *.wav）");
        return 1
    tcats = [c for c in cats if c != "negative"]
    if args.category:
        rows = [r for r in rows if r["category"] == args.category]
        tcats = [args.category]
        cats = [args.category]
        if rows and "negative" not in cats:
            print("[警告] 指定单类时建议 root 内仍保留 negative 目录以评估误报（本项目扫描按整体误报率约束）。")

    print("样本: %d 条 | 类别: %s" % (len(rows), ", ".join(cats)))

    cfg = load_edge_config(args.config)
    aed = _build_aed(cfg)
    aed.load()
    print("AED 模型已加载：%s" % aed.model_path)

    raw: List[Dict[str, float]] = []
    for i, row in enumerate(rows, 1):
        try:
            samples = load_audio(row["path"])
            conf = infer_low(aed, samples)
        except Exception as exc:
            conf = {}
            print("  [!] %s 推理失败: %s" % (row["path"], str(exc)[:120]))
        raw.append(conf)
        if i % 10 == 0 or i == len(rows):
            print("  [%3d/%3d] %s -> %s" % (
                i, len(rows), Path(row["path"]).name,
                ", ".join("%s=%.2f" % (CATEGORY_ZH.get(c, c), v) for c, v in conf.items()) or "（无命中）"))

    table = build_table(rows, raw, cats)
    th = suggest_threshold(table, cats, args.max_fp_frac)
    use_t = args.threshold if args.threshold is not None else (max(th.values()) if th else 0.35)
    mat = confusion_matrix(rows, raw, cats, use_t)
    print_report(table, th, mat, tcats)
    write_out(args, rows, raw, table, th, mat)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())