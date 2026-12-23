#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判级选源评测：规则-only vs 主判（7B 主 + 4B 次 + 规则证据）。

回答「规则 vs 主判，谁准确率高」，并按风险类型给出 `grading.source_priority`
（rule|model）建议，输出 `data/eval/source_priority.json`。

数据来源（均为真实数据，不伪造）：
  * 评测集：scripts/eval/source_priority_cases.json（100 条回归 + 10 条演示台词）；
  * 主判输出：data/eval/result_final_w1_2026-12-08.json 中 100 条真实 7B/4B 委员会结论
    （temperature=0）。评测机无 LLM 端点时默认回放该记录；有端点可用 --live 重跑。

用法：
  python3 scripts/eval/source_priority.py --limit 20        # 小批验收
  python3 scripts/eval/source_priority.py                   # 全量 100 条
  python3 scripts/eval/source_priority.py --dry-run         # 只跑规则路，不出模型建议
  python3 scripts/eval/source_priority.py --live            # 实时调用 7B/4B（需端点）
  python3 scripts/eval/source_priority.py --model-level replay   # 用今天代码重算主判等级

只读产品代码（app.grading / app.grading_context / app.threat_lexicon），
不写数据库、不联网（--live 除外）、不改产品文件。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sys
from typing import Any, Dict, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import grading_context as gc  # noqa: E402
from scripts.eval import grading_replay as gr  # noqa: E402

DEFAULT_OUT = os.path.join(ROOT, "data", "eval", "source_priority.json")
#: 风险方向全集（source_priority 的键）；none 不配置。
PRIORITY_DIRS: Tuple[str, ...] = ("suicide", "self_harm", "assault", "danger", "escape", "contraband", "collusion")
#: 冲突样本低于该数时降级为「方向准确率兜底 / 合同默认」。
MIN_CONFLICT = 3
#: 合同 §1.4 默认值（无样本 / 未评测方向）。
CONTRACT_DEFAULT = "model"


# ---------- 行访问 ----------


def row_level(row: Dict[str, Any], source: str) -> str:
    """取某一路的等级名（none/L1/L2/L3）；模型缺失按 none。"""
    if source == "rule":
        return str((row.get("rule") or {}).get("level_name") or "none")
    model = row.get("model") or {}
    if not model:
        return "none"
    return str(model.get("level_name") or "none")


def row_dir(row: Dict[str, Any], source: str) -> str:
    """取某一路的风险方向；模型缺失按 none。"""
    if source == "rule":
        return str((row.get("rule") or {}).get("risk_dir") or "none")
    model = row.get("model") or {}
    if not model:
        return "none"
    return str(model.get("risk_dir") or "none")


def row_rule_source_dir(row: Dict[str, Any]) -> str:
    """规则侧参与冲突消解的方向（pipeline 同口径：risk_dir_for_text → strong_rule）。"""
    rule = row.get("rule") or {}
    return str(rule.get("rule_source_dir") or rule.get("risk_dir") or "none")


def row_has_model(row: Dict[str, Any]) -> bool:
    return bool(row.get("model"))


def _ratio(hit: int, total: int) -> Optional[float]:
    return round(float(hit) / float(total), 4) if total else None


# ---------- 指标 ----------


def level_metrics(rows: Sequence[Dict[str, Any]], source: str) -> Dict[str, Any]:
    """等级/方向/报点指标（单一路）。"""
    total = len(rows)
    if not total:
        return {}
    levels = [row_level(row, source) for row in rows]
    dirs = [row_dir(row, source) for row in rows]
    level_hit = sum(1 for row, level in zip(rows, levels) if level == row.get("expect_level"))
    dir_hit = sum(1 for row, direction in zip(rows, dirs) if direction == row.get("expect_risk_dir"))
    risk_rows = [row for row in rows if row.get("kind") == "risk"]
    neg_rows = [row for row in rows if row.get("kind") in ("nonrisk", "ambiguous")]
    risk_dirs = [row_dir(row, source) for row in risk_rows]
    risk_levels = [row_level(row, source) for row in risk_rows]
    neg_levels = [row_level(row, source) for row in neg_rows]
    out: Dict[str, Any] = {
        "n": total,
        "level_accuracy": _ratio(level_hit, total),
        "direction_accuracy": _ratio(dir_hit, total),
    }
    if risk_rows:
        out["direction_accuracy_risk"] = _ratio(
            sum(1 for row, direction in zip(risk_rows, risk_dirs) if direction == row.get("expect_risk_dir")),
            len(risk_rows),
        )
        out["actionable_recall"] = _ratio(
            sum(1 for level in risk_levels if level in ("L1", "L2")), len(risk_rows)
        )
        out["miss_rate"] = _ratio(sum(1 for level in risk_levels if level == "none"), len(risk_rows))
        truth_l1 = [row for row in risk_rows if row.get("expect_level") == "L1"]
        if truth_l1:
            out["l1_recall"] = _ratio(
                sum(1 for row in truth_l1 if row_level(row, source) == "L1"), len(truth_l1)
            )
    if neg_rows:
        out["false_alert_rate"] = _ratio(
            sum(1 for level in neg_levels if level in ("L1", "L2")), len(neg_rows)
        )
        out["false_direction_rate"] = _ratio(
            sum(1 for row in neg_rows if row_dir(row, source) != "none"), len(neg_rows)
        )
    predicted_l1 = sum(1 for level in levels if level == "L1")
    if predicted_l1:
        truth_positive = sum(
            1 for row, level in zip(rows, levels)
            if level == "L1" and row.get("expected") == "real_risk"
        )
        out["l1_precision"] = _ratio(truth_positive, predicted_l1)
    else:
        out["l1_precision"] = None
    out["level_counts"] = dict(sorted(collections.Counter(levels).items()))
    out["direction_counts"] = dict(sorted(collections.Counter(dirs).items()))
    return out


def confusion_matrix(rows: Sequence[Dict[str, Any]], source: str) -> Dict[str, Dict[str, int]]:
    """等级混淆：truth level -> pred level -> count。"""
    matrix: Dict[str, Dict[str, int]] = {}
    for row in rows:
        truth = str(row.get("expect_level") or "none")
        pred = row_level(row, source)
        matrix.setdefault(truth, {})
        matrix[truth][pred] = matrix[truth].get(pred, 0) + 1
    return {truth: dict(sorted(preds.items())) for truth, preds in sorted(matrix.items())}


def per_dir_metrics(rows: Sequence[Dict[str, Any]], direction: str) -> Dict[str, Any]:
    """按人工标注方向分组的两路指标 + 冲突胜负。"""
    group = [row for row in rows if str(row.get("expect_risk_dir")) == direction]
    # 冲突分组只统计「产品 resolve_source_conflict 真正会触发」的用例：
    # 规则方向与主判方向都非 none 且不同、主判等级存在（与 pipeline 慢路径同条件）。
    # 只在一侧有方向（如规则给出方向、主判 none）不属于冲突，不参与选源。
    conflicts = [
        row for row in rows
        if row_has_model(row)
        and direction in (row_rule_source_dir(row), row_dir(row, "model"))
        and row_rule_source_dir(row) not in ("", "none")
        and row_dir(row, "model") not in ("", "none")
        and row_rule_source_dir(row) != row_dir(row, "model")
        and (row.get("model") or {}).get("level") is not None
    ]
    out: Dict[str, Any] = {"n_truth": len(group), "n_conflict": len(conflicts)}
    for source in ("rule", "model"):
        stats: Dict[str, Any] = {}
        if group:
            stats.update({
                "direction_accuracy": _ratio(
                    sum(1 for row in group if row_dir(row, source) == direction), len(group)
                ),
                "level_accuracy": _ratio(
                    sum(1 for row in group if row_level(row, source) == row.get("expect_level")),
                    len(group),
                ),
                "actionable_rate": _ratio(
                    sum(1 for row in group if row_level(row, source) in ("L1", "L2")), len(group)
                ),
            })
        if conflicts:
            if source == "rule":
                stats["conflict_hits"] = sum(
                    1 for row in conflicts
                    if row_rule_source_dir(row) == row.get("expect_risk_dir")
                )
            else:
                stats["conflict_hits"] = sum(
                    1 for row in conflicts
                    if row_dir(row, "model") == row.get("expect_risk_dir")
                )
        out[source] = stats
    return out


# ---------- 选源建议 ----------


def recommend_priority(rows: Sequence[Dict[str, Any]], use_model: bool = True) -> Dict[str, Any]:
    """逐方向给出 rule/model 建议 + 依据（冲突胜负优先，样本不足降级）。"""
    recommendations: Dict[str, str] = {}
    details: Dict[str, Dict[str, Any]] = {}
    for direction in PRIORITY_DIRS:
        stats = per_dir_metrics(rows, direction)
        n_conflict = int(stats.get("n_conflict") or 0)
        n_truth = int(stats.get("n_truth") or 0)
        rule_conf = int((stats.get("rule") or {}).get("conflict_hits") or 0)
        model_conf = int((stats.get("model") or {}).get("conflict_hits") or 0)
        rule_acc = ((stats.get("rule") or {}).get("direction_accuracy"))
        model_acc = ((stats.get("model") or {}).get("direction_accuracy"))
        preferred = "rule"
        confidence = "insufficient"
        basis = "无冲突/无样本，维持现状规则优先（合同默认 model 作字段缺省，待补样本再定）"
        if not use_model:
            preferred = "rule"
            confidence = "insufficient"
            basis = "dry-run：未加载主判，维持现状规则优先（不盲改配置）"
        elif n_conflict >= MIN_CONFLICT:
            preferred = "model" if model_conf > rule_conf else "rule"
            margin = abs(model_conf - rule_conf)
            confidence = "strong" if margin >= 2 else "weak"
            basis = "冲突样本 %d 条：规则命中 %d / 主判命中 %d" % (n_conflict, rule_conf, model_conf)
        elif n_truth >= MIN_CONFLICT and rule_acc is not None and model_acc is not None:
            if model_acc > rule_acc:
                preferred = "model"
                confidence = "weak"
            elif rule_acc > model_acc:
                preferred = "rule"
                confidence = "weak"
            basis = "冲突样本不足（%d）：按该方向总体准确率 规则 %.2f / 主判 %.2f" % (
                n_conflict, rule_acc, model_acc,
            )
        elif n_truth > 0:
            basis = "样本过少（truth=%d, conflict=%d），维持现状规则优先" % (n_truth, n_conflict)
            preferred = "rule"
            confidence = "insufficient"
        recommendations[direction] = preferred
        details[direction] = {
            "preferred": preferred,
            "confidence": confidence,
            "basis": basis,
            "margin": (model_conf - rule_conf) if n_conflict >= MIN_CONFLICT else None,
        }
    return {"source_priority": recommendations, "details": details}


def resolve_direction(rule_dir: str, model_dir: str, priority: Dict[str, str]) -> str:
    """冲突消解口径（评测用）：规则侧有方向时，按该方向的 source_priority 采信。

    - 两路一致：直接采用；
    - 规则无方向：沿用现状，交主判（不因 source_priority 压成 none）；
    - 冲突且规则侧有方向：source_priority[rule_dir]=="rule" 取规则，否则取主判。
    """
    if rule_dir == model_dir:
        return rule_dir
    if rule_dir == "none":
        return model_dir
    return rule_dir if priority.get(rule_dir, CONTRACT_DEFAULT) == "rule" else model_dir


def _level_name_of(level: Any) -> str:
    return "none" if level is None else gr.level_name(level)


def resolve_outcome(
    row: Dict[str, Any],
    priority: Dict[str, str],
    rule_level_mode: str = "shipping",
) -> Tuple[str, Any, str]:
    """按产品 resolve_source_conflict 计算冲突消解后的 (方向, 等级, 来源)。

    与 pipeline 慢路径同口径：只有「规则方向与主判方向都非 none 且不同、主判等级存在」
    才进入选源；否则方向取非 none 一方、等级取主判路。产品函数缺失时退化为
    source_priority[规则方向] 选源（与合同默认 model 一致）。

    rule_level_mode（pipeline 现状 vs 解析函数本意）：
    - shipping：pipeline 当前把 v2（主判路）等级作为 rule_level 传入，故两边等级相同，
      选源完全由 source_priority 决定（默认 model）；
    - intended：按 resolver 文档本意传「规则-only 等级」，则「取更高等级方向」可能覆盖
      source_priority —— 报告里给出两套数字，供 AI-3 统一传参口径。
    """
    rule = row.get("rule") or {}
    model = row.get("model") or {}
    rule_src = row_rule_source_dir(row)
    rule_level = rule.get("level")
    if not model:
        return str(rule.get("risk_dir") or "none"), rule_level, "rule_only"
    model_dir = row_dir(row, "model")
    model_level = model.get("level")
    resolver = getattr(gc, "resolve_source_conflict", None)
    if (
        callable(resolver)
        and rule_src not in ("", "none")
        and model_dir not in ("", "none")
        and rule_src != model_dir
        and model_level is not None
    ):
        effective_rule_level = model_level if rule_level_mode == "shipping" else rule_level
        try:
            resolution = resolver(
                rule_dir=rule_src,
                rule_level=effective_rule_level,
                model_dir=model_dir,
                model_level=model_level,
                priority=priority,
            )
        except Exception:  # 产品函数异常时不阻断评测，退化为简单选源
            resolution = None
        if isinstance(resolution, dict):
            level = resolution.get("level")
            return (
                str(resolution.get("risk_dir") or model_dir),
                model_level if level is None else level,
                "conflict_resolver",
            )
    if model_dir != "none":
        return model_dir, model_level, "model"
    if rule_src != "none":
        # 非冲突（主判无方向）时 pipeline 不进入冲突消解，等级仍走主判路（可能为 None）。
        return rule_src, model_level, "rule"
    return "none", model_level, "none"


def legacy_outcome(row: Dict[str, Any]) -> Tuple[str, Any, str]:
    """收口前口径：方向规则优先、等级取主判路（无冲突选源/无取高等级方向）。"""
    rule = row.get("rule") or {}
    model = row.get("model") or {}
    rule_src = row_rule_source_dir(row)
    direction = rule_src if rule_src != "none" else row_dir(row, "model")
    level = model.get("level") if model else rule.get("level")
    return direction, level, "legacy"


def _score_outcomes(
    rows: Sequence[Dict[str, Any]],
    outcome_fn: Any,
) -> Dict[str, Any]:
    """把 (方向, 等级) 结论与人工标注比对，返回方向/等级/报点指标。"""
    total = len(rows)
    if not total:
        return {}
    dir_hits = level_hits = 0
    risk_n = neg_n = risk_actionable = neg_alert = l1_hits = l1_n = 0
    for row in rows:
        direction, level, _source = outcome_fn(row)
        truth_dir = str(row.get("expect_risk_dir") or "none")
        truth_level = str(row.get("expect_level") or "none")
        level_value = _level_name_of(level)
        dir_hits += 1 if direction == truth_dir else 0
        level_hits += 1 if level_value == truth_level else 0
        kind = row.get("kind")
        if kind == "risk":
            risk_n += 1
            risk_actionable += 1 if level_value in ("L1", "L2") else 0
            if truth_level == "L1":
                l1_n += 1
                l1_hits += 1 if level_value == "L1" else 0
        elif kind in ("nonrisk", "ambiguous"):
            neg_n += 1
            neg_alert += 1 if level_value in ("L1", "L2") else 0
    out: Dict[str, Any] = {
        "n": total,
        "direction_accuracy": _ratio(dir_hits, total),
        "level_accuracy": _ratio(level_hits, total),
    }
    if risk_n:
        out["actionable_recall"] = _ratio(risk_actionable, risk_n)
        if l1_n:
            out["l1_recall"] = _ratio(l1_hits, l1_n)
    if neg_n:
        out["false_alert_rate"] = _ratio(neg_alert, neg_n)
    return out


def _delta(recommended: Optional[float], baseline: Optional[float]) -> Optional[float]:
    if recommended is None or baseline is None:
        return None
    return round(float(recommended) - float(baseline), 4)


def _simulate_variants(
    rows: Sequence[Dict[str, Any]],
    priority: Dict[str, str],
    rule_level_mode: str = "shipping",
) -> Dict[str, Any]:
    """同一子集上三种口径的对比：收口前 / 合同默认 / 建议配置。"""
    legacy = _score_outcomes(rows, legacy_outcome)
    contract = _score_outcomes(
        rows, lambda row: resolve_outcome(row, {}, rule_level_mode=rule_level_mode)
    )
    recommended = _score_outcomes(
        rows, lambda row: resolve_outcome(row, priority, rule_level_mode=rule_level_mode)
    )
    return {
        "n": len(rows),
        "baseline_rule_first": legacy.get("direction_accuracy"),
        "contract_default": contract,
        "recommended": recommended,
        "uplift": _delta(recommended.get("direction_accuracy"), legacy.get("direction_accuracy")),
        "uplift_vs_contract": _delta(
            recommended.get("direction_accuracy"), contract.get("direction_accuracy")
        ),
    }


def simulate_direction(rows: Sequence[Dict[str, Any]], priority: Dict[str, str]) -> Dict[str, Any]:
    """模拟 source_priority 冲突消解（方向+等级），对比收口前/合同默认/建议配置。"""
    if not rows:
        return {}
    risk_rows = [row for row in rows if row.get("kind") == "risk"]
    neg_rows = [row for row in rows if row.get("kind") in ("nonrisk", "ambiguous")]
    overall = _simulate_variants(rows, priority)
    overall["by_subset"] = {
        "risk": _simulate_variants(risk_rows, priority),
        "nonrisk_ambiguous": _simulate_variants(neg_rows, priority),
    }
    overall["intended"] = _simulate_variants(rows, priority, rule_level_mode="intended")
    overall["intended"]["note"] = (
        "若 resolver 按文档本意传规则-only 等级（而非 pipeline 现状的 v2 等级），"
        "「取更高等级方向」会覆盖 source_priority：建议增量归零且误报上升。"
    )
    overall["resolver"] = (
        "product.resolve_source_conflict"
        if callable(getattr(gc, "resolve_source_conflict", None))
        else "builtin_fallback"
    )
    overall["note"] = (
        "方向/等级均按产品冲突消解实测；合同默认=source_priority 为空（默认 model），"
        "收口前=方向规则优先且无选源；主表为 pipeline 现状传参（shipping），"
        "intended 为解析函数本意口径；by_subset 为风险/正常边界子集。"
    )
    return overall


# ---------- 实时模型（可选） ----------


def live_model_outputs(cases: Sequence[Dict[str, Any]], workers: int = 1) -> Dict[str, Dict[str, Any]]:
    """实时调用 7B/4B（复用 run_semantic_eval 的 LLM 链路）；无端点会抛异常。"""
    import concurrent.futures
    from scripts.eval import run_semantic_eval as rse

    cfg_a = rse.parse_endpoint(rse.DEFAULT_A, rse.DEFAULT_A_MODEL, os.environ.get("WSCF_LLM_A_MODEL"))
    cfg_b = rse.parse_endpoint(rse.DEFAULT_B, rse.DEFAULT_B_MODEL, os.environ.get("WSCF_LLM_B_MODEL"))
    outputs: Dict[str, Dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as exec_a, \
            concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as exec_b:
        for case in cases:
            row = rse.run_case(case, cfg_a, cfg_b, exec_a, exec_b, prompt_timeout=30.0)
            outputs[str(case.get("id"))] = {
                "a": row.get("a") or {},
                "b": row.get("b") or {},
                "recorded_pred_level": row.get("pred_level"),
                "recorded_pred_semantic": row.get("pred_semantic"),
            }
    return outputs


# ---------- 输出 ----------


def pct(value: Optional[float]) -> str:
    return "—" if value is None else "%.1f%%" % (float(value) * 100.0)


def print_console(result: Dict[str, Any]) -> None:
    """终端表格：总体对比 + 分方向 + 建议。"""
    overall = result.get("overall") or {}
    rule = overall.get("rule") or {}
    model = overall.get("model") or {}
    print("=" * 74)
    print("判级选源评测：规则-only vs 主判（%s）" % result.get("mode", {}).get("model_source", "-"))
    if result.get("mode", {}).get("limit"):
        print("!! 小批模式 limit=%s：指标仅作冒烟，source_priority 请以全量为准" % result["mode"]["limit"])
    print("评测集 %d 条（risk %d / nonrisk %d / ambiguous %d）+ 演示台词 %d 条" % (
        result["dataset"]["evaluated"],
        result["dataset"]["kinds"].get("risk", 0),
        result["dataset"]["kinds"].get("nonrisk", 0),
        result["dataset"]["kinds"].get("ambiguous", 0),
        result["dataset"].get("demo_total", 0),
    ))
    print("-" * 74)
    print("%-22s %12s %12s %10s" % ("指标", "规则", "主判", "领先方"))
    for key, label in (
        ("level_accuracy", "等级准确率"),
        ("direction_accuracy", "方向准确率(全量)"),
        ("direction_accuracy_risk", "方向准确率(风险集)"),
        ("l1_precision", "L1 精确率"),
        ("l1_recall", "L1 召回率"),
        ("actionable_recall", "L1/L2 召回(风险集)"),
        ("miss_rate", "漏判率(风险集)"),
        ("false_alert_rate", "误报率(正常/边界)"),
    ):
        rv, mv = rule.get(key), model.get(key)
        winner = "—"
        if rv is not None and mv is not None and key not in ("miss_rate", "false_alert_rate"):
            winner = "规则" if rv > mv else ("主判" if mv > rv else "持平")
        if rv is not None and mv is not None and key in ("miss_rate", "false_alert_rate"):
            winner = "规则" if rv < mv else ("主判" if mv < rv else "持平")
        print("%-22s %12s %12s %10s" % (label, pct(rv), pct(mv), winner))
    print("-" * 74)
    print("%-10s %6s %14s %14s %20s" % ("方向", "n", "规则方向准确率", "主判方向准确率", "冲突 规则/主判命中"))
    for direction, stats in (result.get("by_risk_dir") or {}).items():
        rule_stats = stats.get("rule") or {}
        model_stats = stats.get("model") or {}
        print("%-10s %6d %14s %14s %16s" % (
            direction,
            int(stats.get("n_truth") or 0),
            pct(rule_stats.get("direction_accuracy")),
            pct(model_stats.get("direction_accuracy")),
            "%s/%s" % (
                rule_stats.get("conflict_hits", 0), model_stats.get("conflict_hits", 0),
            ),
        ))
    print("-" * 74)
    print("source_priority 建议（合同 §1.4）：")
    for direction, choice in (result.get("source_priority") or {}).items():
        detail = (result.get("recommendation_details") or {}).get(direction) or {}
        print("  %-11s -> %-5s [%s] %s" % (
            direction, choice, detail.get("confidence", "-"), detail.get("basis", ""),
        ))
    sim = result.get("direction_simulation") or {}
    if sim:
        print("-" * 74)
        print("冲突消解模拟（产品 resolve_source_conflict 实测，方向/等级）：")
        blocks = [("全量", sim)]
        for key, label in (("risk", "风险样本"), ("nonrisk_ambiguous", "正常/边界")):
            subset = (sim.get("by_subset") or {}).get(key) or {}
            if subset:
                blocks.append((label, subset))
        for label, block in blocks:
            legacy = pct(block.get("baseline_rule_first"))
            contract = block.get("contract_default") or {}
            recommended = block.get("recommended") or {}
            print("  %-8s 方向：收口前 %s | 合同默认 %s | 建议 %s（对默认 %s）" % (
                label, legacy, pct(contract.get("direction_accuracy")),
                pct(recommended.get("direction_accuracy")),
                pct(block.get("uplift_vs_contract")),
            ))
            print("  %-8s 等级：合同默认 %s | 建议 %s" % (
                "", pct(contract.get("level_accuracy")), pct(recommended.get("level_accuracy")),
            ))
        intended = sim.get("intended") or {}
        if intended:
            print("  [对照] 若按解析函数本意传规则等级：合同默认方向 %s / 建议方向 %s（建议增量 %s）" % (
                pct((intended.get("contract_default") or {}).get("direction_accuracy")),
                pct((intended.get("recommended") or {}).get("direction_accuracy")),
                pct(intended.get("uplift_vs_contract")),
            ))
    ref = result.get("level_origin_reference") or {}
    if ref:
        print("主判等级来源：%s；记录值等级准确率 %s，今日链路重算 %s（漂移 %d 条）" % (
            result.get("mode", {}).get("level_origin"),
            pct(ref.get("recorded_level_accuracy")),
            pct(ref.get("replay_level_accuracy")),
            int(ref.get("level_diffs") or 0),
        ))
    demo = result.get("demo") or {}
    if demo:
        print("-" * 74)
        print("演示台词（规则路，演示口径，仅参考）：等级准确率 %s，方向准确率 %s" % (
            pct((demo.get("rule") or {}).get("level_accuracy")),
            pct((demo.get("rule") or {}).get("direction_accuracy")),
        ))
    print("=" * 74)
    print("JSON 已写入：%s" % result.get("out_path", ""))


def build_result(
    payload: Dict[str, Any],
    rows: Sequence[Dict[str, Any]],
    demo_rows: Sequence[Dict[str, Any]],
    mode: Dict[str, Any],
    recorded_meta: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """组装 source_priority.json（含逐条明细，便于审计复现）。"""
    rule_overall = level_metrics(rows, "rule")
    has_model = any(row_has_model(row) for row in rows)
    model_overall = level_metrics(rows, "model") if has_model else None
    use_model = bool(model_overall) and not mode.get("dry_run")
    recommendation = recommend_priority(rows, use_model=use_model)
    by_dir: Dict[str, Any] = {}
    for direction in PRIORITY_DIRS:
        stats = per_dir_metrics(rows, direction)
        stats.update(recommendation["details"].get(direction) or {})
        by_dir[direction] = stats
    simulation = simulate_direction(rows, recommendation["source_priority"]) if use_model else {}
    records = []
    for row in rows:
        model = row.get("model") or {}
        records.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "text": row.get("text"),
            "expect_level": row.get("expect_level"),
            "expect_risk_dir": row.get("expect_risk_dir"),
            "rule": {"level": row_level(row, "rule"), "risk_dir": row_dir(row, "rule")},
            "model": {
                "level": row_level(row, "model"),
                "risk_dir": row_dir(row, "model"),
                "semantic": model.get("semantic"),
                "level_origin": model.get("level_origin"),
            } if model else None,
            "production_risk_dir": row.get("production_risk_dir"),
            "conflict": bool(
                model and row_dir(row, "rule") != row_dir(row, "model")
            ),
        })
    level_reference: Dict[str, Any] = {}
    if has_model:
        recorded_acc = level_metrics(rows, "model").get("level_accuracy")
        replay_rows = []
        for row in rows:
            model = row.get("model") or {}
            clone = dict(row)
            clone["model"] = dict(model) if model else None
            if clone["model"]:
                clone["model"]["level_name"] = model.get("replay_level_name") or "none"
            replay_rows.append(clone)
        replay_acc = level_metrics(replay_rows, "model").get("level_accuracy")
        diffs = sum(1 for row in rows if row_has_model(row) and row_level(row, "model") != str((row.get("model") or {}).get("replay_level_name") or "none"))
        level_reference = {
            "recorded_level_accuracy": recorded_acc,
            "replay_level_accuracy": replay_acc,
            "level_diffs": diffs,
            "note": "记录值=2026-12-08 实跑委员会 pred_level；重算=今日链路（离线缺 confidence/声学，L1 偏少）",
        }
    demo_metrics: Dict[str, Any] = {}
    if demo_rows:
        demo_metrics = {"rule": level_metrics(demo_rows, "rule"), "n": len(demo_rows)}
        if any(row_has_model(row) for row in demo_rows):
            demo_metrics["model"] = level_metrics(demo_rows, "model")
        demo_metrics["note"] = "演示台词无 7B 历史记录；默认仅规则路（--live 才有主判）"
    kinds = collections.Counter(str(row.get("kind")) for row in rows)
    result: Dict[str, Any] = {
        "schema": "eval.source_priority.v1",
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": mode,
        "dataset": {
            "path": payload.get("cases_path"),
            "sha256": payload.get("cases_sha256"),
            "total": len(payload.get("cases") or []),
            "evaluated": len(rows),
            "kinds": dict(sorted(kinds.items())),
            "demo_total": len(payload.get("demo_cases") or []),
        },
        "model_source": None if not has_model else {
            "kind": mode.get("model_source"),
            "path": (recorded_meta or {}).get("path") if recorded_meta else None,
            "sha256": (recorded_meta or {}).get("sha256") if recorded_meta else None,
            "generated_at": (recorded_meta or {}).get("generated_at") if recorded_meta else None,
            "endpoint_a": ((recorded_meta or {}).get("config") or {}).get("endpoint_a"),
            "endpoint_b": ((recorded_meta or {}).get("config") or {}).get("endpoint_b"),
        },
        "provenance": {
            "product_code_sha256": {
                relative: gr.sha256_file(os.path.join(gr.ROOT, relative))
                for relative in (
                    "app/grading.py",
                    "app/grading_context.py",
                    "app/threat_lexicon.py",
                    "app/pipeline.py",
                )
            },
            "replay_kernel_sha256": gr.sha256_file(
                os.path.join(gr.ROOT, "scripts", "eval", "grading_replay.py")
            ),
            "note": "评测机为共享工作区：产品代码可能被并行 AI 改动，复现前先比对指纹",
        },
        "metrics_definition": {
            "direction_accuracy": "预测 risk_dir == 人工标注 expect_risk_dir（含 none）",
            "level_accuracy": "预测等级 == 人工标注 expect_level（none/L1/L2/L3）",
            "l1_precision": "预测 L1 中真实风险（expected=real_risk）占比",
            "miss_rate": "风险 30 条中预测无线索占比",
            "actionable_recall": "风险 30 条中预测 L1/L2 占比",
            "false_alert_rate": "正常/边界 70 条中预测 L1/L2 占比",
            "conflict": "规则方向(rule_source_dir) != 主判方向 的用例；按方向统计各自命中人工标注数",
            "conflict_resolution_simulation": "用产品 grading_context.resolve_source_conflict 对三种口径实测（收口前/合同默认/建议配置），方向与等级同时统计",
        },
        "overall": {"rule": rule_overall, "model": model_overall},
        "by_risk_dir": by_dir,
        "source_priority": recommendation["source_priority"],
        "recommendation_details": recommendation["details"],
        "recommended_config": {"grading": {"source_priority": recommendation["source_priority"]}},
        "direction_simulation": simulation,
        "confusion": {"rule": confusion_matrix(rows, "rule")},
        "level_origin_reference": level_reference,
        "demo": demo_metrics,
        "cases": records,
        "notes": [
            "主判数据为 2026-12-08 真实 7B/4B 委员会输出回放（temperature=0）；评测机无 LLM 端点时不联网重跑。",
            "离线无音频：acoustic/声学强事件/持续情绪恒 False，规则与主判同口径；不改变方向对比结论。",
            "expect_level 与该次主判同轮标注，等级准确率对主判存在同源乐观偏差；方向标注为本次新增，对比更独立。",
            "规则-only 的 L2 兜底不看转述/影视护栏（decide_rules_only 保召回），是本轮误报主因。",
            "规则方向取产品 decide_rules_only.risk_dir（合同 §1.5 七方向打分，歧义 danger）；冲突模拟用 pipeline 同口径 rule_source_dir（risk_dir_for_text→strong_rule）。",
        ],
    }
    if has_model:
        result["confusion"]["model"] = confusion_matrix(rows, "model")
    return result


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="规则 vs 主判选源评测（只读产品代码）")
    parser.add_argument("--cases", default=gr.DEFAULT_CASES, help="评测集 JSON")
    parser.add_argument("--recorded", default=gr.DEFAULT_RECORDED, help="历史真实模型输出 JSON")
    parser.add_argument("--out", default=DEFAULT_OUT, help="输出 JSON")
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 条（0=全量）")
    parser.add_argument("--dry-run", action="store_true", help="只跑规则路，不加载主判")
    parser.add_argument("--live", action="store_true", help="实时调用 7B/4B（需端点）")
    parser.add_argument("--model-level", choices=("recorded", "replay"), default="recorded",
                        help="主判等级取记录值(recorded)或今日链路重算(replay)")
    parser.add_argument("--workers", type=int, default=1, help="--live 并发数")
    parser.add_argument("--json", action="store_true", help="仅打印 JSON（不打印表格）")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        payload = gr.load_dataset(args.cases)
    except (OSError, ValueError) as exc:
        print("评测集读取失败：%s（%s）" % (args.cases, exc), file=sys.stderr)
        return 2
    problems = gr.validate_dataset(payload)
    if problems:
        print("评测集校验失败：", file=sys.stderr)
        for item in problems:
            print("  - %s" % item, file=sys.stderr)
        return 2
    recorded_meta: Optional[Dict[str, Any]] = None
    outputs: Dict[str, Dict[str, Any]] = {}
    if args.live:
        cases = list(gr.iter_cases(payload, args.limit)) + list(gr.iter_demo_cases(payload, args.limit))
        try:
            outputs = live_model_outputs(cases, workers=args.workers)
        except Exception as exc:  # 端点不可用：明确失败，不静默降级
            print("实时模型调用失败（可去掉 --live 回放 2026-12-08 记录）：%s" % exc, file=sys.stderr)
            return 3
        responded = [
            item for item in outputs.values()
            if (item.get("a") or {}).get("ok") or (item.get("b") or {}).get("ok")
        ]
        if not responded:
            print(
                "实时模型全部调用失败（7B/4B 端点不可用）：请检查 WSCF_LLM_A/WSCF_LLM_B，"
                "或去掉 --live 回放 2026-12-08 记录。",
                file=sys.stderr,
            )
            return 3
        model_source = "live"
    elif args.dry_run:
        model_source = "none"
    else:
        if not os.path.exists(args.recorded):
            print("缺少主判记录文件：%s" % args.recorded, file=sys.stderr)
            return 2
        try:
            recorded_meta = gr.load_recorded(args.recorded)
        except (OSError, ValueError) as exc:
            print("主判记录读取失败：%s（%s）" % (args.recorded, exc), file=sys.stderr)
            return 2
        model_source = "recorded"
        if args.limit:
            need = {str(case.get("id")) for case in gr.iter_cases(payload, args.limit)}
            missing = sorted(need - set(recorded_meta["rows"]))
            if missing:
                print("主判记录缺用例：%s" % ", ".join(missing[:10]), file=sys.stderr)
                return 2
    rows, demo_rows = gr.evaluate_dataset(
        payload,
        limit=args.limit,
        recorded=recorded_meta,
        model_outputs_by_id=outputs,
        model_source=model_source,
        use_recorded_level=(args.model_level == "recorded"),
    )
    mode = {
        "model_source": model_source,
        "level_origin": args.model_level if model_source in ("recorded", "live") else None,
        "dry_run": bool(args.dry_run),
        "limit": int(args.limit or 0),
        "live": bool(args.live),
    }
    result = build_result(payload, rows, demo_rows, mode, recorded_meta)
    result["out_path"] = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_console(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
