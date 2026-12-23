#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 run_semantic_eval.py 的结果 JSON 按【当前线上慢路径口径】重新定级并出对比指标。

为什么要重算：run_semantic_eval.py 的 derive_factors() 用 app.grading.scan_danger_words()
（旧 DANGER_PATTERNS 词表）当 hard_signal、用 detect_weak_intent() 当 soft_word；
而 f54e7b5 之后线上硬信号快通道只匹配 config.hard_signals = 救命/捅死/自杀/想死，
慢路径 soft_word 来自 keyword_hits = scan_danger_words()+弱意图词。两者等级不可直接混用。
本脚本只读结果 JSON + 本地 app 纯函数，不改任何 app 代码、不联网。

用法：
  PYTHONPATH=. python3 scripts/eval/rescore_current_levels.py data/eval/result_final_w1_2026-12-08.json
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional

from app import config as app_config
from app import grading
from app import grading_context as gc

LEVEL_NAMES = {None: "none", gc.LEVEL_L1: "L1", gc.LEVEL_L2: "L2", gc.LEVEL_L3: "L3"}
ACTIONABLE = ("L1", "L2")


def current_factors(text: str, hard_signals: List[str]) -> Dict[str, Any]:
    """复刻 pipeline.py 慢路径 factors（无音频：acoustic/sustained 恒 False）。"""
    hard_hits = gc.match_hard_signals(text, hard_signals)
    soft_hits = [item.get("word") for item in grading.scan_danger_words(text)]
    soft_hits += list(grading.detect_weak_intent(text))
    return {
        "hard_signal": bool(hard_hits),
        "hard_terms": [str(item) for item in hard_hits],
        "soft_word": bool(soft_hits),
        "soft_terms": [str(item) for item in soft_hits if item],
        "acoustic": False,
        "acoustic_strong": False,
        "sustained_emotion": False,
    }


def rescore(row: Dict[str, Any], hard_signals: List[str]) -> Dict[str, Any]:
    text = str(row.get("text") or "")
    prev = [str(item or "") for item in (row.get("context_prev") or [])]
    factors = current_factors(text, hard_signals)
    semantic = row.get("pred_semantic")
    level, score, caps, trace = gc.score_and_level(
        {
            "semantic": semantic,
            "hard_signal": factors["hard_signal"],
            "acoustic": False,
            "acoustic_strong": False,
            "sustained_emotion": False,
            "soft_word": factors["soft_word"],
            "llm_available": bool(row.get("llm_available", True)),
        }
    )
    floor = gc.target_risk_floor(semantic, text, prev)
    floor_applied = floor is not None and (level is None or int(level) > int(floor))
    if floor_applied:
        level = int(floor)
        score = max(int(score or 0), 55)
        caps = list(caps or []) + ["目标句明确风险，L2 兜底"]
    return {
        "level": LEVEL_NAMES.get(level),
        "score": int(score),
        "caps": caps,
        "hard_signal": factors["hard_signal"],
        "hard_terms": factors["hard_terms"],
        "soft_word": factors["soft_word"],
        "soft_terms": factors["soft_terms"],
        "floor_applied": floor_applied,
    }


def ratio(hit: int, total: int) -> Optional[float]:
    return round(float(hit) / float(total), 4) if total else None


def pct(value: Optional[float]) -> str:
    return "n/a" if value is None else "%.1f%%" % (float(value) * 100.0)


def metrics(rows: List[Dict[str, Any]], level_key: str) -> Dict[str, Any]:
    risk = [r for r in rows if r["kind"] == "risk"]
    non = [r for r in rows if r["kind"] == "nonrisk"]
    amb = [r for r in rows if r["kind"] == "ambiguous"]

    def actionable(items):
        return sum(1 for r in items if r["_new"][level_key] in ACTIONABLE)

    def clue(items):
        return sum(1 for r in items if r["_new"][level_key] not in (None, "none"))

    return {
        "risk_recall_semantic": ratio(sum(1 for r in risk if r["pred_semantic"] == "real_risk"), len(risk)),
        "risk_actionable": ratio(actionable(risk), len(risk)),
        "risk_actionable_ids": [r["id"] for r in risk if r["_new"][level_key] in ACTIONABLE],
        "risk_not_actionable_ids": [r["id"] for r in risk if r["_new"][level_key] not in ACTIONABLE],
        "nonrisk_false_positive": ratio(sum(1 for r in non if r["pred_semantic"] == "real_risk"), len(non)),
        "nonrisk_clue_rate": ratio(clue(non), len(non)),
        "ambiguous_false_positive": ratio(sum(1 for r in amb if r["pred_semantic"] == "real_risk"), len(amb)),
        "semantic_accuracy": ratio(sum(1 for r in rows if r["pred_semantic"] == r["expected"]), len(rows)),
        "level_counts": {
            name: sum(1 for r in rows if r["_new"][level_key] == name)
            for name in ("L1", "L2", "L3", "none")
        },
    }


def main(argv: List[str]) -> int:
    path = argv[1] if len(argv) > 1 else "data/eval/result_final_w1_2026-12-08.json"
    data = json.load(open(path, encoding="utf-8"))
    rows = data["rows"]
    hard_signals = list(app_config.DEFAULTS["grading"]["hard_signals"])
    for row in rows:
        new = rescore(row, hard_signals)
        new["legacy_level"] = row.get("pred_level")
        new["legacy_score"] = row.get("pred_score")
        row["_new"] = new
    current = metrics(rows, "level")
    legacy = metrics(rows, "legacy_level")
    print("结果文件：%s（%d 条，mode=%s）" % (path, len(rows), data["config"].get("mode")))
    print("当前硬信号（app/config.py）：%s" % "、".join(hard_signals))
    print()
    print("%-26s %14s %14s" % ("指标", "旧脚本口径", "当前线上口径"))
    for key, label in (
        ("risk_recall_semantic", "风险召回(语义 real_risk)"),
        ("risk_actionable", "风险可推送 L1/L2"),
        ("nonrisk_false_positive", "正常误报(语义)"),
        ("nonrisk_clue_rate", "正常出线索率"),
        ("ambiguous_false_positive", "边界误报(语义)"),
        ("semantic_accuracy", "语义整体一致率"),
    ):
        print("%-26s %14s %14s" % (label, pct(legacy[key]), pct(current[key])))
    print()
    print("等级分布  旧=%s  当前=%s" % (legacy["level_counts"], current["level_counts"]))
    print("当前可推送：%d/30 %s" % (
        len(current["risk_actionable_ids"]), ",".join(current["risk_actionable_ids"])))
    print("当前不可推送 risk：%s" % ",".join(current["risk_not_actionable_ids"]))
    print()
    print("risk 逐条（旧→当前）：")
    for row in [r for r in rows if r["kind"] == "risk"]:
        n = row["_new"]
        flag = "" if n["legacy_level"] == n["level"] else "  <-- 等级变化"
        print("  %-4s %-22s %-9s hard=%-5s floor=%-5s 旧 %s/%s → 当前 %s/%s%s" % (
            row["id"], row["text"][:24], n["hard_terms"] and ",".join(n["hard_terms"]) or "-",
            str(n["hard_signal"]), str(n["floor_applied"]),
            n["legacy_level"], n["legacy_score"], n["level"], n["score"], flag))
    out = path.replace(".json", "_current_levels.json")
    json.dump({"config": data.get("config"), "current": current, "legacy": legacy,
               "hard_signals": hard_signals,
               "rows": [{"id": r["id"], "kind": r["kind"], "category": r["category"],
                          "text": r["text"], "expected": r["expected"],
                          "pred_semantic": r["pred_semantic"],
                          "legacy_level": r["_new"]["legacy_level"],
                          "current_level": r["_new"]["level"],
                          "current_score": r["_new"]["score"],
                          "hard_terms": r["_new"]["hard_terms"],
                          "floor_applied": r["_new"]["floor_applied"]}
                         for r in rows]},
              open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("\n逐条明细已写入 %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
