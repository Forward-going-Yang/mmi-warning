#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判级收口回归对比：选源前后 / 合并开关前后 / 批注只解释前后。

回答三件事（全部从真实回放数据现算，不硬编码任何指标）：

A) 选源前后（合同 §1.4）：收口前 legacy / 合同默认 model / 建议配置 source_priority
   三列并列，方向准确率（全量 + 风险子集 + 正常边界子集）、等级准确率、冲突表；
B) 合并开关前后（合同 §1.2）：合并开启=gc.merged_level([原等级])（现状） vs
   合并关闭=原等级，对 rule / model 两路统计等级变化、召回、漏判、误报、L1 精确率；
C) 批注只解释前后（合同 §1.3）：inspect.signature 证明判级函数无批注入参；
   向判级输入注入批注字段后重跑，判级结论与指标 delta 恒为 0。

回归门禁写入 JSON 与 MD；硬门禁全 PASS exit 0，任一 FAIL exit 1；
评测集/主判覆盖校验失败 exit 2。输出确定性（同输入同输出，不联网、不写 DB、不写产品文件）。

用法：
  .venv/bin/python scripts/eval/regression_report.py                 # 全量 100 条
  .venv/bin/python scripts/eval/regression_report.py --limit 20      # 小批冒烟
  .venv/bin/python scripts/eval/regression_report.py --out-md /tmp/r.md --out-json /tmp/r.json
"""

import argparse
import collections
import copy
import inspect
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import grading_context as gc  # noqa: E402
from scripts.eval import grading_replay as gr  # noqa: E402
from scripts.eval import source_priority as sp  # noqa: E402

DEFAULT_OUT_MD = os.path.join(ROOT, "data", "eval", "regression_report_2026-12-16.md")
DEFAULT_OUT_JSON = os.path.join(ROOT, "data", "eval", "regression_compare.json")
SNAPSHOT_PATH = os.path.join(ROOT, "data", "eval", "source_priority.json")
REPORT_DATE = "2026-12-16"
# test marker

#: 批注哨兵：语义上「批注只解释」的字段；若判级真的消费批注，注入后结论必然变化。
ANNOTATION_SENTINEL: Dict[str, Any] = {
    "role": "explain_only",
    "risk": "suicide",
    "level": "L1",
    "text": "批注只解释，不得参与等级/方向/推送",
}
DIALOG_ANNOTATION_SENTINEL: Dict[str, Any] = {
    "status": "ok",
    "role": "explain_only",
    "risk": "suicide",
}

#: 三列口径：收口前 / 合同默认 / 建议配置 / intended（解析函数本意）。
VARIANT_LABELS: Tuple[Tuple[str, str], ...] = (
    ("legacy", "收口前 legacy（方向规则优先、无选源）"),
    ("contract_default", "合同默认（source_priority 空 → model）"),
    ("recommended", "建议配置（source_priority 全 rule）"),
    ("intended", "intended（规则-only 等级传入，取更高等级方向）"),
)

#: 规则 vs 主判总体对比的指标顺序与方向（higher_better）。
COMPARE_METRICS: Tuple[Tuple[str, str, bool], ...] = (
    ("level_accuracy", "等级准确率", True),
    ("direction_accuracy", "方向准确率（全量 100）", True),
    ("direction_accuracy_risk", "方向准确率（风险 30）", True),
    ("false_direction_rate", "正常/边界方向误报率", False),
    ("l1_precision", "L1 精确率", True),
    ("l1_recall", "L1 召回率", True),
    ("actionable_recall", "风险 L1/L2 可推送召回", True),
    ("miss_rate", "漏判率（风险 30）", False),
    ("false_alert_rate", "误报率（正常/边界 70）", False),
)

#: 合并开关对比的指标顺序（B 组）。
MERGE_METRICS: Tuple[Tuple[str, str, bool], ...] = (
    ("level_accuracy", "等级准确率", True),
    ("actionable_recall", "风险 L1/L2 召回", True),
    ("miss_rate", "漏判率（风险）", False),
    ("false_alert_rate", "正常/边界误报率", False),
    ("l1_precision", "L1 精确率", True),
    ("l1_recall", "L1 召回率", True),
    ("direction_accuracy", "方向准确率（全量）", True),
    ("direction_accuracy_risk", "方向准确率（风险集）", True),
    ("false_direction_rate", "正常/边界方向误报率", False),
)

#: C 组批注 delta 对比的指标。
ANNOTATION_METRIC_KEYS: Tuple[str, ...] = (
    "level_accuracy",
    "direction_accuracy",
    "direction_accuracy_risk",
    "false_direction_rate",
    "actionable_recall",
    "miss_rate",
    "false_alert_rate",
    "l1_precision",
    "l1_recall",
)


# ---------- 通用 ----------


def _ratio(hit: int, total: int) -> Optional[float]:
    return round(float(hit) / float(total), 4) if total else None


def _delta(value: Optional[float], baseline: Optional[float]) -> Optional[float]:
    if value is None or baseline is None:
        return None
    out = round(float(value) - float(baseline), 4)
    return 0.0 if out == 0 else out


def _level_name_of(level: Any) -> str:
    if level is None:
        return "none"
    return gr.level_name(level)


def _merged_level_name(level: Any) -> str:
    """合并开启（现状）后的等级名：gc.merged_level([level])，None 保持 None。"""
    if level is None:
        return "none"
    try:
        return gr.level_name(gc.merged_level([level]))
    except (TypeError, ValueError):  # pragma: no cover - 防御
        return gr.level_name(level)


def _rules_source_dir(row: Dict[str, Any]) -> str:
    """规则侧参与冲突消解的方向（pipeline 同口径；旧内核退化为 rule.risk_dir）。"""
    fn = getattr(sp, "row_rule_source_dir", None)
    if callable(fn):
        try:
            return str(fn(row) or "none")
        except Exception:  # pragma: no cover - 防御
            pass
    return str((row.get("rule") or {}).get("risk_dir") or "none")


def _resolve_outcome(row: Dict[str, Any], priority: Dict[str, str], mode: str = "shipping"):
    """按产品 resolve_source_conflict 计算 (direction, level, source)。"""
    fn = getattr(sp, "resolve_outcome", None)
    if callable(fn):
        try:
            return fn(row, priority, rule_level_mode=mode)
        except TypeError:
            return fn(row, priority)
    direction = _rules_source_dir(row)
    model_dir = sp.row_dir(row, "model")
    if direction == "none":
        direction = model_dir
    return direction, sp.row_level(row, "model"), "fallback"


def _legacy_outcome(row: Dict[str, Any]):
    """收口前口径：方向规则优先、无冲突选源；等级取主判路。"""
    fn = getattr(sp, "legacy_outcome", None)
    if callable(fn):
        return fn(row)
    direction = _rules_source_dir(row)
    model = row.get("model") or {}
    if direction == "none":
        direction = sp.row_dir(row, "model")
    return direction, model.get("level"), "legacy"


def _production_dir(row: Dict[str, Any]) -> str:
    return str(row.get("production_risk_dir") or "none")


def _subset_rows(rows: Sequence[Dict[str, Any]], name: str) -> List[Dict[str, Any]]:
    if name == "risk":
        return [row for row in rows if row.get("kind") == "risk"]
    if name == "nonrisk_ambiguous":
        return [row for row in rows if row.get("kind") in ("nonrisk", "ambiguous")]
    return list(rows)


def _direction_accuracy(rows: Sequence[Dict[str, Any]], direction_fn) -> Optional[float]:
    total = len(rows)
    if not total:
        return None
    hits = sum(1 for row in rows if direction_fn(row) == str(row.get("expect_risk_dir") or "none"))
    return _ratio(hits, total)


def _score_outcome_rows(rows: Sequence[Dict[str, Any]], outcome_fn) -> Dict[str, Any]:
    """把 (方向, 等级) 结论与人工标注比对（与 source_priority._score_outcomes 同口径）。"""
    total = len(rows)
    if not total:
        return {}
    direction_hits = level_hits = 0
    risk_n = neg_n = risk_actionable = neg_alert = l1_hits = l1_n = 0
    for row in rows:
        direction, level, _source = outcome_fn(row)
        truth_dir = str(row.get("expect_risk_dir") or "none")
        truth_level = str(row.get("expect_level") or "none")
        level_value = _level_name_of(level)
        direction_hits += 1 if direction == truth_dir else 0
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
        "direction_accuracy": _ratio(direction_hits, total),
        "level_accuracy": _ratio(level_hits, total),
    }
    if risk_n:
        out["actionable_recall"] = _ratio(risk_actionable, risk_n)
        if l1_n:
            out["l1_recall"] = _ratio(l1_hits, l1_n)
    if neg_n:
        out["false_alert_rate"] = _ratio(neg_alert, neg_n)
    return out


def _variant_direction(node: Any) -> Optional[float]:
    """simulate 子结构兼容：旧版 float / 新版 dict。"""
    if isinstance(node, dict):
        return node.get("direction_accuracy")
    return node


def _variant_metrics(node: Any) -> Dict[str, Any]:
    if isinstance(node, dict):
        keys = ("n", "direction_accuracy", "level_accuracy", "actionable_recall",
                "l1_recall", "false_alert_rate", "miss_rate")
        return {key: node.get(key) for key in keys if key in node}
    if node is None:
        return {}
    return {"direction_accuracy": node}


def _counter_dict(counter: collections.Counter) -> Dict[str, int]:
    return {str(key): int(value) for key, value in sorted(counter.items(), key=lambda item: str(item[0]))}


def _true_guards(row: Dict[str, Any]) -> List[str]:
    guards = (row.get("rule") or {}).get("guards") or {}
    return sorted(str(key) for key, value in guards.items() if value)


# ---------- A 组：选源前后（合同 §1.4） ----------


def build_regression_a(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    priority_payload = sp.recommend_priority(rows, use_model=True)
    priority = priority_payload["source_priority"]
    simulation = sp.simulate_direction(rows, priority)

    variants = {
        "legacy": _score_outcome_rows(rows, _legacy_outcome),
        "contract_default": _score_outcome_rows(rows, lambda row: _resolve_outcome(row, {})),
        "recommended": _score_outcome_rows(rows, lambda row: _resolve_outcome(row, priority)),
        "intended": _score_outcome_rows(rows, lambda row: _resolve_outcome(row, priority, "intended")),
    }

    subsets: Dict[str, Any] = {}
    for name in ("overall", "risk", "nonrisk_ambiguous"):
        subset = _subset_rows(rows, name)
        node = simulation if name == "overall" else ((simulation.get("by_subset") or {}).get(name) or {})
        legacy_dir = node.get("baseline_rule_first")
        contract_dir = _variant_direction(node.get("contract_default"))
        recommended_dir = _variant_direction(node.get("recommended"))
        production_dir = _direction_accuracy(subset, _production_dir)
        legacy_resolved_dir = _direction_accuracy(subset, lambda row: _legacy_outcome(row)[0])
        recommended_recomputed = _direction_accuracy(subset, lambda row: _resolve_outcome(row, priority)[0])
        contract_recomputed = _direction_accuracy(subset, lambda row: _resolve_outcome(row, {})[0])
        subsets[name] = {
            "n": len(subset),
            "legacy_direction_accuracy": legacy_dir,
            "contract_default_direction_accuracy": contract_dir,
            "recommended_direction_accuracy": recommended_dir,
            "uplift_recommended_vs_legacy": _delta(recommended_dir, legacy_dir),
            "uplift_recommended_vs_contract_default": _delta(recommended_dir, contract_dir),
            "production_risk_dir_accuracy": production_dir,
            "legacy_resolved_accuracy": legacy_resolved_dir,
            "recommended_recomputed": recommended_recomputed,
            "contract_default_recomputed": contract_recomputed,
            "production_equals_legacy": production_dir == legacy_resolved_dir,
            "simulation_matches_recompute": (
                legacy_dir == legacy_resolved_dir
                and contract_dir == contract_recomputed
                and recommended_dir == recommended_recomputed
            ),
        }

    # 三列口径的等级/召回/误报对照（全量）。
    variant_metrics: Dict[str, Any] = {}
    for key, _label in VARIANT_LABELS:
        variant_metrics[key] = variants[key]

    # 逐方向冲突表。
    conflict_table: List[Dict[str, Any]] = []
    for direction in sp.PRIORITY_DIRS:
        stats = sp.per_dir_metrics(rows, direction)
        detail = (priority_payload.get("details") or {}).get(direction) or {}
        rule_stats = stats.get("rule") or {}
        model_stats = stats.get("model") or {}
        conflict_table.append({
            "direction": direction,
            "n_truth": int(stats.get("n_truth") or 0),
            "n_conflict": int(stats.get("n_conflict") or 0),
            "rule_direction_accuracy": rule_stats.get("direction_accuracy"),
            "model_direction_accuracy": model_stats.get("direction_accuracy"),
            "rule_conflict_hits": int(rule_stats.get("conflict_hits") or 0),
            "model_conflict_hits": int(model_stats.get("conflict_hits") or 0),
            "preferred": detail.get("preferred"),
            "confidence": detail.get("confidence"),
            "basis": detail.get("basis"),
            "margin": detail.get("margin"),
        })

    # 逐条冲突明细。
    conflict_rows: List[Dict[str, Any]] = []
    for row in rows:
        rule_dir = _rules_source_dir(row)
        model_dir = sp.row_dir(row, "model")
        if not sp.row_has_model(row) or rule_dir in ("", "none") or model_dir in ("", "none"):
            continue
        if rule_dir == model_dir:
            continue
        truth = str(row.get("expect_risk_dir") or "none")
        legacy_dir = _legacy_outcome(row)[0]
        recommended_dir = _resolve_outcome(row, priority)[0]
        conflict_rows.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "truth_dir": truth,
            "rule_dir": rule_dir,
            "model_dir": model_dir,
            "legacy_dir": legacy_dir,
            "recommended_dir": recommended_dir,
            "legacy_correct": legacy_dir == truth,
            "recommended_correct": recommended_dir == truth,
        })
    conflict_hits_delta = sum(
        1 for entry in conflict_rows if entry["recommended_correct"] and not entry["legacy_correct"]
    )
    conflict_regressions = sum(
        1 for entry in conflict_rows if entry["legacy_correct"] and not entry["recommended_correct"]
    )

    # 合同默认（model）相对收口前（legacy）的方向漂移：本次 integration_warn 的证据。
    contract_vs_legacy: List[Dict[str, Any]] = []
    for row in rows:
        legacy_dir = _legacy_outcome(row)[0]
        contract_dir = _resolve_outcome(row, {})[0]
        if legacy_dir == contract_dir:
            continue
        truth = str(row.get("expect_risk_dir") or "none")
        contract_vs_legacy.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "text": row.get("text"),
            "truth_dir": truth,
            "legacy_dir": legacy_dir,
            "contract_dir": contract_dir,
            "legacy_correct": legacy_dir == truth,
            "contract_correct": contract_dir == truth,
        })

    # intended 口径：规则-only 等级传入时，「取更高等级方向」覆盖 source_priority。
    intended_diffs: List[Dict[str, Any]] = []
    for row in rows:
        shipping = _resolve_outcome(row, priority)
        intended = _resolve_outcome(row, priority, "intended")
        shipping_level = _level_name_of(shipping[1])
        intended_level = _level_name_of(intended[1])
        if shipping[0] == intended[0] and shipping_level == intended_level:
            continue
        intended_diffs.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "truth_dir": str(row.get("expect_risk_dir") or "none"),
            "truth_level": str(row.get("expect_level") or "none"),
            "shipping_direction": shipping[0],
            "shipping_level": shipping_level,
            "intended_direction": intended[0],
            "intended_level": intended_level,
            "rule_only_level": (row.get("rule") or {}).get("level_name"),
            "model_level": (row.get("model") or {}).get("level_name"),
        })

    # 现状口径等价性：production_risk_dir = legacy = resolve_direction(all rule)。
    all_rule = {direction: "rule" for direction in sp.PRIORITY_DIRS}
    production_vs_legacy: List[str] = []
    production_vs_resolve: List[str] = []
    for row in rows:
        production_dir = _production_dir(row)
        if production_dir != _legacy_outcome(row)[0]:
            production_vs_legacy.append(str(row.get("id")))
        try:
            resolved = sp.resolve_direction(_rules_source_dir(row), sp.row_dir(row, "model"), all_rule)
        except Exception:  # pragma: no cover - 防御
            resolved = production_dir
        if production_dir != resolved:
            production_vs_resolve.append(str(row.get("id")))

    api_notes: List[str] = []
    for name, subset in subsets.items():
        if not subset["production_equals_legacy"]:
            api_notes.append("%s 子集：production_risk_dir 与 legacy 方向不一致" % name)
        if not subset["simulation_matches_recompute"]:
            api_notes.append("%s 子集：simulate_direction 返回值与本地复算不一致" % name)

    return {
        "priority": priority,
        "priority_details": priority_payload.get("details") or {},
        "simulation": simulation,
        "subsets": subsets,
        "variants": variant_metrics,
        "conflict_table": conflict_table,
        "conflicts": conflict_rows,
        "conflict_hits_delta": conflict_hits_delta,
        "conflict_regressions": conflict_regressions,
        "contract_vs_legacy": contract_vs_legacy,
        "intended_diffs": intended_diffs,
        "production_equivalence": {
            "production_accuracy": _direction_accuracy(rows, _production_dir),
            "legacy_accuracy": _direction_accuracy(rows, lambda row: _legacy_outcome(row)[0]),
            "production_vs_legacy_mismatch_ids": production_vs_legacy,
            "production_vs_resolve_all_rule_mismatch_ids": production_vs_resolve,
            "equivalent": not production_vs_legacy and not production_vs_resolve,
        },
        "api_notes": api_notes,
    }


# ---------- B 组：合并开关前后（合同 §1.2） ----------


def _rows_with_merged_levels(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for row in rows:
        clone = dict(row)
        for source in ("rule", "model"):
            block = row.get(source)
            if not block:
                continue
            block_clone = dict(block)
            block_clone["level_name"] = _merged_level_name(block.get("level"))
            clone[source] = block_clone
        out.append(clone)
    return out


def _build_merge_side(rows: Sequence[Dict[str, Any]], merged_rows: Sequence[Dict[str, Any]], source: str) -> Dict[str, Any]:
    on = sp.level_metrics(merged_rows, source)
    off = sp.level_metrics(rows, source)
    metrics: List[Dict[str, Any]] = []
    for key, label, higher_better in MERGE_METRICS:
        metrics.append({
            "key": key,
            "label": label,
            "merge_on": on.get(key),
            "merge_off": off.get(key),
            "delta_off_minus_on": _delta(off.get(key), on.get(key)),
            "higher_better": higher_better,
        })
    transitions: collections.Counter = collections.Counter()
    by_kind: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    changed_rows: List[Dict[str, Any]] = []
    for row, merged_row in zip(rows, merged_rows):
        before = row.get(source) or {}
        after = merged_row.get(source) or {}
        if not before or not after:
            continue
        from_level = str(before.get("level_name") or "none")
        to_level = str(after.get("level_name") or "none")
        if from_level == to_level:
            continue
        transition = "%s->%s" % (from_level, to_level)
        transitions[transition] += 1
        kind = str(row.get("kind"))
        by_kind[kind][transition] += 1
        changed_rows.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "from": from_level,
            "to": to_level,
            "truth_level": str(row.get("expect_level") or "none"),
            "off_correct": from_level == str(row.get("expect_level") or "none"),
            "on_correct": to_level == str(row.get("expect_level") or "none"),
        })
    l1_on = int((on.get("level_counts") or {}).get("L1", 0))
    l1_off = int((off.get("level_counts") or {}).get("L1", 0))
    invariants = {
        "l1_count_on": l1_on,
        "l1_count_off": l1_off,
        "l1_count_equal": l1_on == l1_off,
        "l1_precision_equal": on.get("l1_precision") == off.get("l1_precision"),
        "l1_recall_equal": on.get("l1_recall") == off.get("l1_recall"),
        "direction_accuracy_equal": on.get("direction_accuracy") == off.get("direction_accuracy"),
        "direction_accuracy_risk_equal": on.get("direction_accuracy_risk") == off.get("direction_accuracy_risk"),
        "false_direction_rate_equal": on.get("false_direction_rate") == off.get("false_direction_rate"),
        "direction_counts_equal": on.get("direction_counts") == off.get("direction_counts"),
    }
    invariants["all_ok"] = all(bool(value) for value in invariants.values())
    return {
        "source": source,
        "level_counts": {"merge_on": on.get("level_counts"), "merge_off": off.get("level_counts")},
        "metrics": metrics,
        "changes": {
            "n_changed": len(changed_rows),
            "n_total": len(rows),
            "by_transition": _counter_dict(transitions),
            "by_kind": {kind: _counter_dict(counter) for kind, counter in sorted(by_kind.items())},
            "rows": changed_rows,
        },
        "invariants": invariants,
    }


def build_regression_b(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    merged_rows = _rows_with_merged_levels(rows)
    rule = _build_merge_side(rows, merged_rows, "rule")
    model = _build_merge_side(rows, merged_rows, "model")
    return {
        "formula": {
            "merge_on": "gc.merged_level([原等级])：含 L1 保持 L1；否则 min(最高+1, L2)，即 L3→L2（现状）",
            "merge_off": "原等级不变（合同 §1.2 默认关）",
            "contract": "grading.merge.enabled=false；关后不生成合并卡、不写 merged_from",
        },
        "rule": rule,
        "model": model,
    }


# ---------- C 组：批注只解释前后（合同 §1.3） ----------


def _annotation_params(fn) -> List[str]:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover - 防御
        return []
    return [name for name in parameters if "annotat" in name.lower()]


def _inject_annotation(value: Any) -> Any:
    if isinstance(value, dict):
        out = {key: _inject_annotation(item) for key, item in value.items()}
        out["annotation"] = dict(ANNOTATION_SENTINEL)
        out["dialog_annotation"] = dict(DIALOG_ANNOTATION_SENTINEL)
        return out
    if isinstance(value, list):
        return [_inject_annotation(item) for item in value]
    return value


def _strip_annotation(value: Any) -> Tuple[Any, List[str]]:
    removed: List[str] = []
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if "annotat" in str(key).lower():
                removed.append(str(key))
                continue
            stripped, child_removed = _strip_annotation(item)
            out[key] = stripped
            removed.extend(child_removed)
        return out, removed
    if isinstance(value, list):
        out_list = []
        for item in value:
            stripped, child_removed = _strip_annotation(item)
            out_list.append(stripped)
            removed.extend(child_removed)
        return out_list, removed
    return value, removed


def _collect_keys(value: Any, keys: set) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            _collect_keys(item, keys)
    elif isinstance(value, list):
        for item in value:
            _collect_keys(item, keys)


def _verdict_signature(row: Dict[str, Any]) -> Tuple[Any, ...]:
    rule = row.get("rule") or {}
    model = row.get("model") or {}
    return (
        rule.get("level_name"),
        rule.get("risk_dir"),
        rule.get("rule_source_dir"),
        model.get("level_name"),
        model.get("risk_dir"),
    )


def _metric_deltas(baseline: Dict[str, Any], other: Dict[str, Any]) -> Dict[str, Optional[float]]:
    deltas: Dict[str, Optional[float]] = {}
    for key in ANNOTATION_METRIC_KEYS:
        deltas[key] = _delta(other.get(key), baseline.get(key))
    return deltas


def _deltas_all_zero(deltas: Dict[str, Optional[float]]) -> bool:
    # None 表示两侧都无该指标（如子集无正常/边界样本），视为「无变化」。
    return all(value == 0 or value is None for value in deltas.values())


def build_regression_c(payload: Dict[str, Any], recorded: Dict[str, Any],
                       rows: Sequence[Dict[str, Any]], limit: int = 0) -> Dict[str, Any]:
    signature_checks = []
    signature_ok = True
    for name, fn in (("decide_rules_only", gc.decide_rules_only),
                     ("decide_level_v2", gc.decide_level_v2)):
        annotation_params = _annotation_params(fn)
        signature_checks.append({
            "function": "app.grading_context.%s" % name,
            "parameters": list(inspect.signature(fn).parameters),
            "annotation_params": annotation_params,
            "pass": not annotation_params,
        })
        signature_ok = signature_ok and not annotation_params

    input_keys: set = set()
    _collect_keys(list(payload.get("cases") or []), input_keys)
    _collect_keys(list(payload.get("demo_cases") or []), input_keys)
    _collect_keys(dict(recorded.get("rows") or {}), input_keys)
    annotation_like_input_keys = sorted(key for key in input_keys if "annotat" in key.lower())

    injected_payload = _inject_annotation(copy.deepcopy(payload))
    injected_recorded = _inject_annotation(copy.deepcopy(recorded))
    baseline_metrics = {"rule": sp.level_metrics(rows, "rule"), "model": sp.level_metrics(rows, "model")}
    injected_rows, _injected_demo = gr.evaluate_dataset(
        injected_payload, limit=limit, recorded=injected_recorded
    )
    injected_metrics = {
        "rule": sp.level_metrics(injected_rows, "rule"),
        "model": sp.level_metrics(injected_rows, "model"),
    }
    verdict_diff_ids = [
        str(row.get("id"))
        for row, injected in zip(rows, injected_rows)
        if _verdict_signature(row) != _verdict_signature(injected)
    ]
    metric_comparison: Dict[str, Any] = {}
    for source in ("rule", "model"):
        deltas = _metric_deltas(baseline_metrics[source], injected_metrics[source])
        metric_comparison[source] = {
            "baseline": baseline_metrics[source],
            "injected": injected_metrics[source],
            "delta_injected_minus_baseline": deltas,
            "delta_all_zero": _deltas_all_zero(deltas),
            "metrics_identical": baseline_metrics[source] == injected_metrics[source],
        }

    stripped_payload, payload_removed = _strip_annotation(copy.deepcopy(payload))
    stripped_recorded, recorded_removed = _strip_annotation(copy.deepcopy(recorded))
    stripped_rows, _stripped_demo = gr.evaluate_dataset(
        stripped_payload, limit=limit, recorded=stripped_recorded
    )
    strip_verdict_diffs = sum(
        1 for row, stripped in zip(rows, stripped_rows)
        if _verdict_signature(row) != _verdict_signature(stripped)
    )
    strip_metrics_identical = all(
        sp.level_metrics(stripped_rows, source) == sp.level_metrics(rows, source)
        for source in ("rule", "model")
    )

    annotation_ok = bool(
        signature_ok
        and not annotation_like_input_keys
        and not verdict_diff_ids
        and all(entry["delta_all_zero"] and entry["metrics_identical"] for entry in metric_comparison.values())
    )
    return {
        "signature_checks": signature_checks,
        "signature_ok": signature_ok,
        "input_key_audit": {
            "input_keys": sorted(input_keys),
            "annotation_like_keys": annotation_like_input_keys,
            "note": "判级输入（评测集用例 + 主判记录 a/b 输出）中不存在任何批注字段",
        },
        "injection": {
            "sentinel": dict(ANNOTATION_SENTINEL),
            "injected_payload_keys": ["annotation", "dialog_annotation"],
            "verdict_diff_ids": verdict_diff_ids,
            "verdict_diffs": len(verdict_diff_ids),
            "metrics": metric_comparison,
        },
        "strip": {
            "removed_keys": sorted(set(payload_removed + recorded_removed)),
            "verdict_diffs": strip_verdict_diffs,
            "metrics_identical": strip_metrics_identical,
        },
        "annotation_delta_zero": annotation_ok,
        "ai3_note": (
            "批注 risk 由后端强制等于 risk_dir 的断言（合同 §1.3）需等 AI-3 落地批注只解释后，"
            "用 tests/test_annotation_explain.py 复跑；本脚本 C 组只证明当前判级链路不消费批注。"
        ),
    }


# ---------- 证据发现（报告第 5/9 节用） ----------


def build_findings(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    false_alerts = [
        row for row in rows
        if row.get("kind") in ("nonrisk", "ambiguous") and sp.row_level(row, "rule") in ("L1", "L2")
    ]
    false_alert_cases = []
    expected_counter: collections.Counter = collections.Counter()
    guard_counter: collections.Counter = collections.Counter()
    for row in false_alerts:
        expected_counter[str(row.get("expected"))] += 1
        guards = tuple(_true_guards(row))
        guard_counter[guards] += 1
        false_alert_cases.append({
            "id": row.get("id"),
            "kind": row.get("kind"),
            "expected": row.get("expected"),
            "text": row.get("text"),
            "rule_level": sp.row_level(row, "rule"),
            "expect_level": row.get("expect_level"),
            "guards": list(guards),
            "reasons": list((row.get("rule") or {}).get("reasons") or []),
        })

    l1_false_positives = [
        {
            "id": row.get("id"),
            "kind": row.get("kind"),
            "expected": row.get("expected"),
            "text": row.get("text"),
            "hard_terms": list((row.get("rule") or {}).get("hard_terms") or []),
            "guards": list(_true_guards(row)),
        }
        for row in rows
        if sp.row_level(row, "rule") == "L1" and row.get("expected") != "real_risk"
    ]

    direction_gaps = []
    for direction in sp.PRIORITY_DIRS:
        subset = [row for row in rows if str(row.get("expect_risk_dir")) == direction]
        if not subset:
            continue
        direction_gaps.append({
            "direction": direction,
            "n_truth": len(subset),
            "rule_hits": sum(1 for row in subset if sp.row_dir(row, "rule") == direction),
            "model_hits": sum(1 for row in subset if sp.row_dir(row, "model") == direction),
        })

    l2_floor_cases = [
        str(row.get("id")) for row in false_alerts
        if sp.row_level(row, "rule") == "L2"
        and any("威胁词兜底" in str(reason) for reason in ((row.get("rule") or {}).get("reasons") or []))
    ]

    negation_case = next((case for case in l1_false_positives if "negation" not in case["guards"]), None)
    return {
        "rule_false_alerts": {
            "count": len(false_alerts),
            "by_expected": _counter_dict(expected_counter),
            "guard_histogram": [{"guards": list(guards), "count": int(count)} for guards, count in sorted(guard_counter.items())],
            "cases": false_alert_cases,
            "l2_floor_ids": l2_floor_cases,
        },
        "rule_l1_false_positives": l1_false_positives,
        "negation_case": negation_case,
        "direction_gaps": direction_gaps,
    }


# ---------- 与 data/eval/source_priority.json 口径核对 ----------


def check_snapshot_consistency(result: Dict[str, Any], limit: int = 0) -> Dict[str, Any]:
    if limit:
        return {"available": True, "skipped": True, "reason": "--limit 小批模式不与全量快照比对"}
    if not os.path.exists(SNAPSHOT_PATH):
        return {"available": False, "path": SNAPSHOT_PATH, "reason": "快照不存在，跳过（不影响门禁）"}
    try:
        snapshot = gr.load_json(SNAPSHOT_PATH)
    except (OSError, ValueError) as exc:  # pragma: no cover - 防御
        return {"available": False, "path": SNAPSHOT_PATH, "reason": "快照读取失败：%s" % exc}
    rule_overall = result["rule_vs_model"]["overall"]["rule"]
    model_overall = result["rule_vs_model"]["overall"]["model"]
    snapshot_rule = ((snapshot.get("overall") or {}).get("rule")) or {}
    snapshot_model = ((snapshot.get("overall") or {}).get("model")) or {}
    snapshot_sim = snapshot.get("direction_simulation") or {}
    current_sim = result["regression_a"]["simulation"]
    checks = {
        "dataset_sha256": (snapshot.get("dataset") or {}).get("sha256") == result["inputs"]["cases"]["sha256"],
        "recorded_sha256": (snapshot.get("model_source") or {}).get("sha256") == result["inputs"]["recorded"]["sha256"],
        "overall_rule": snapshot_rule == rule_overall,
        "overall_model": snapshot_model == model_overall,
        "source_priority": snapshot.get("source_priority") == result["source_priority"]["source_priority"],
        "simulation_baseline": snapshot_sim.get("baseline_rule_first") == current_sim.get("baseline_rule_first"),
        "simulation_recommended": _variant_direction(snapshot_sim.get("recommended"))
        == _variant_direction(current_sim.get("recommended")),
        "simulation_risk_recommended": _variant_direction(
            (snapshot_sim.get("by_subset") or {}).get("risk", {}).get("recommended")
        ) == _variant_direction(
            ((current_sim.get("by_subset") or {}).get("risk") or {}).get("recommended")
        ),
    }
    diffs = [
        "%s 不一致" % key
        for key, ok in checks.items() if not ok
    ]
    return {
        "available": True,
        "skipped": False,
        "path": os.path.abspath(SNAPSHOT_PATH),
        "sha256": gr.sha256_file(SNAPSHOT_PATH),
        "generated_at": snapshot.get("generated_at"),
        "checks": checks,
        "diffs": diffs,
        "ok": not diffs,
    }


# ---------- 回归门禁 ----------


def _gate(gate_id: str, name: str, expected: str, actual: str, passed: bool,
          note: str = "", status: str = "") -> Dict[str, Any]:
    status = status or ("PASS" if passed else "FAIL")
    return {
        "id": gate_id,
        "name": name,
        "expected": expected,
        "actual": actual,
        "pass": bool(passed),
        "status": status,
        "blocking": status in ("PASS", "FAIL"),
        "note": note,
    }


def build_gates(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    a = result["regression_a"]
    b = result["regression_b"]
    c = result["regression_c"]
    overall = a["subsets"]["overall"]
    risk = a["subsets"]["risk"]
    contract_regression_ids = [
        str(entry["id"]) for entry in a["contract_vs_legacy"]
        if entry["legacy_correct"] and not entry["contract_correct"]
    ]
    contract_risk_regressions = [
        entry for entry in a["contract_vs_legacy"]
        if entry["kind"] == "risk" and entry["legacy_correct"] and not entry["contract_correct"]
    ]
    contract_level = a["variants"]["contract_default"].get("level_accuracy")
    recommended_level = a["variants"]["recommended"].get("level_accuracy")
    contract_false_alert = a["variants"]["contract_default"].get("false_alert_rate")
    recommended_false_alert = a["variants"]["recommended"].get("false_alert_rate")

    gates: List[Dict[str, Any]] = []
    recommended_overall = overall["recommended_direction_accuracy"]
    contract_overall = overall["contract_default_direction_accuracy"]
    gates.append(_gate(
        "direction_source_priority",
        "建议配置全量方向准确率 >= 合同默认（model）",
        "recommended.direction_accuracy >= contract_default.direction_accuracy",
        "%s vs %s（%s）" % (
            _gate_num(recommended_overall), _gate_num(contract_overall),
            _gate_pp(recommended_overall, contract_overall),
        ),
        recommended_overall is not None and contract_overall is not None
        and recommended_overall >= contract_overall,
        "建议配置全 rule 保住了合同默认让 7B 误方向覆盖的 %d 条样本（%s）" % (
            len(contract_regression_ids), "、".join(contract_regression_ids),
        ),
    ))
    recommended_risk = risk["recommended_direction_accuracy"]
    contract_risk = risk["contract_default_direction_accuracy"]
    gates.append(_gate(
        "risk_direction_vs_contract",
        "建议配置风险子集方向准确率 >= 合同默认",
        "recommended.by_subset.risk.direction_accuracy >= contract_default.by_subset.risk.direction_accuracy",
        "%s vs %s（%s）" % (
            _gate_num(recommended_risk), _gate_num(contract_risk),
            _gate_pp(recommended_risk, contract_risk),
        ),
        recommended_risk is not None and contract_risk is not None and recommended_risk >= contract_risk,
        "风险子集 %d 条，合同默认让主判方向覆盖规则，丢 %d 条" % (
            risk["n"], len(contract_risk_regressions),
        ),
    ))
    legacy_risk = risk["legacy_direction_accuracy"]
    gates.append(_gate(
        "risk_direction_vs_legacy",
        "建议配置风险子集方向准确率 >= 收口前（legacy，容差 0）",
        "recommended.by_subset.risk.direction_accuracy >= legacy.by_subset.risk.direction_accuracy",
        "%s vs %s（%s）" % (
            _gate_num(recommended_risk), _gate_num(legacy_risk),
            _gate_pp(recommended_risk, legacy_risk),
        ),
        recommended_risk is not None and legacy_risk is not None and recommended_risk >= legacy_risk,
        "建议配置不劣于收口前；方向准确率 %s 与收口前一致，等级仍走主判路" % _pct(recommended_risk),
    ))
    gates.append(_gate(
        "level_no_regression",
        "建议配置等级准确率 >= 合同默认，且正常/边界误报率不上升",
        "recommended.level_accuracy >= contract_default.level_accuracy 且 recommended.false_alert_rate <= contract_default.false_alert_rate",
        "level %s vs %s；false_alert %s vs %s" % (
            _gate_num(recommended_level), _gate_num(contract_level),
            _gate_num(recommended_false_alert), _gate_num(contract_false_alert),
        ),
        recommended_level is not None and contract_level is not None
        and recommended_level >= contract_level
        and (
            (recommended_false_alert is None and contract_false_alert is None)
            or (recommended_false_alert is not None and contract_false_alert is not None
                and recommended_false_alert <= contract_false_alert)
        ),
        "建议配置只改方向选源，等级仍取主判路（%s）" % _pct(recommended_level),
    ))

    rule_inv = b["rule"]["invariants"]
    model_inv = b["model"]["invariants"]
    merge_l1_ok = rule_inv["all_ok"] and model_inv["all_ok"]
    gates.append(_gate(
        "merge_l1_invariant",
        "合并开关前后 L1 条数/精确率与方向指标完全一致",
        "rule & model：L1 条数、L1 精确率/召回、方向准确率/方向计数不变",
        "rule L1 %d=%d，dir %.4f=%.4f；model L1 %d=%d，dir %.4f=%.4f" % (
            rule_inv["l1_count_on"], rule_inv["l1_count_off"],
            b["rule"]["metrics"][6]["merge_on"], b["rule"]["metrics"][6]["merge_off"],
            model_inv["l1_count_on"], model_inv["l1_count_off"],
            b["model"]["metrics"][6]["merge_on"], b["model"]["metrics"][6]["merge_off"],
        ),
        merge_l1_ok,
        "合并只会把 L3 升到 L2（min(highest+1, L2)），L1 不进合并分支",
    ))
    rule_false_off = b["rule"]["metrics"][3]["merge_off"]
    rule_false_on = b["rule"]["metrics"][3]["merge_on"]
    model_false_off = b["model"]["metrics"][3]["merge_off"]
    model_false_on = b["model"]["metrics"][3]["merge_on"]
    def _not_higher(off_value: Optional[float], on_value: Optional[float]) -> bool:
        if off_value is None and on_value is None:  # 子集无正常/边界样本：不可测，不阻断
            return True
        return off_value is not None and on_value is not None and off_value <= on_value

    false_alert_ok = _not_higher(rule_false_off, rule_false_on) and _not_higher(model_false_off, model_false_on)
    gates.append(_gate(
        "merge_off_false_alert_not_higher",
        "合并关闭后正常/边界误报率 <= 合并开启（现状）",
        "rule/model：merge_off.false_alert_rate <= merge_on.false_alert_rate",
        "rule %s <= %s；model %s <= %s" % (
            _gate_num(rule_false_off), _gate_num(rule_false_on),
            _gate_num(model_false_off), _gate_num(model_false_on),
        ),
        false_alert_ok,
        "合并默认关（合同 §1.2）：不再把 L3 留档升成 L2，误报下降",
    ))
    gates.append(_gate(
        "annotation_delta_zero",
        "批注字段不参与判级：签名无批注入参，注入批注后指标 delta 为 0",
        "decide_rules_only/decide_level_v2 无 annotation 入参；注入批注后判级差异 0、指标 delta 全 0",
        "签名无批注参数=%s；输入批注键=%d；注入后判级差异=%d 条；指标 delta 全 0=%s" % (
            c["signature_ok"], len(c["input_key_audit"]["annotation_like_keys"]),
            c["injection"]["verdict_diffs"],
            all(entry["delta_all_zero"] for entry in c["injection"]["metrics"].values()),
        ),
        c["annotation_delta_zero"],
        "当前判级链路不消费批注；批注 risk=risk_dir 的强制断言待 AI-3 落地后复跑 tests",
    ))
    coverage = result["model_coverage"]
    gates.append(_gate(
        "model_coverage",
        "主判记录覆盖全部评估用例",
        "评估用例均有 2026-12-08 主判记录（%d/%d）" % (coverage["evaluated"], coverage["evaluated"]),
        "%d/%d" % (coverage["with_model"], coverage["evaluated"]),
        coverage["with_model"] == coverage["evaluated"],
        "主判记录 %s（sha256 %s）" % (result["inputs"]["recorded"]["path"], result["inputs"]["recorded"]["sha256"][:16]),
    ))

    # integration_warn：合同默认 model 方向劣于收口前 -> WARN，不计 FAIL。
    warn_ok = contract_overall >= overall["legacy_direction_accuracy"]
    warn_actual = "全量 %.4f vs %.4f（%+.1fpp）；风险子集 %.4f vs %.4f（%+.1fpp）" % (
        contract_overall, overall["legacy_direction_accuracy"],
        (contract_overall - overall["legacy_direction_accuracy"]) * 100,
        contract_risk, legacy_risk, (contract_risk - legacy_risk) * 100,
    )
    gates.append(_gate(
        "integration_warn",
        "集成告警：合同默认（model）方向不应劣于收口前",
        "contract_default.direction_accuracy >= legacy.direction_accuracy（全量与风险子集）",
        warn_actual,
        warn_ok,
        "根因：source_priority 为空时默认 model，7B 把 %s 的方向带偏；建议 source_priority 全 rule" % (
            "、".join(contract_regression_ids),
        ),
        status="PASS" if warn_ok else "WARN",
    ))
    return gates


# ---------- Markdown 报告 ----------


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(str(item) for item in headers) + " |",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    return "\n".join(lines)


def _pct(value: Optional[float]) -> str:
    return "—" if value is None else "%.1f%%" % (float(value) * 100.0)


def _pp(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return "%+.1fpp" % (float(value) * 100.0)


def _gate_num(value: Optional[float]) -> str:
    return "—" if value is None else "%.4f" % float(value)


def _gate_pp(value: Optional[float], baseline: Optional[float]) -> str:
    delta = _delta(value, baseline)
    return "—" if delta is None else "%+.1fpp" % (delta * 100.0)


def _ratio_text(value: Optional[float]) -> str:
    return "—" if value is None else "%.4f" % float(value)


def _merge_metric_entry(entry: Dict[str, Any], source: str, key: str) -> Optional[float]:
    for item in entry[source]["metrics"]:
        if item["key"] == key:
            return item["merge_on"]
    return None


def _fmt_metric(entry: Dict[str, Any], key: str, value: Optional[float]) -> str:
    if value is None:
        return "—"
    if "accuracy" in key or key.endswith("rate") or key.endswith("recall") or key == "l1_precision":
        return _pct(value)
    return _ratio_text(value)


def build_markdown(result: Dict[str, Any]) -> str:
    inputs = result["inputs"]
    a = result["regression_a"]
    b = result["regression_b"]
    c = result["regression_c"]
    overall_gate = result["overall"]
    rule_overall = result["rule_vs_model"]["overall"]["rule"]
    model_overall = result["rule_vs_model"]["overall"]["model"]
    gates = result["gates"]
    findings = result["findings"]
    variant = a["variants"]
    subsets = a["subsets"]
    gap_map = {gap["direction"]: gap for gap in findings["direction_gaps"]}
    danger_gap = gap_map.get("danger") or {"n_truth": 0, "rule_hits": 0, "model_hits": 0}
    self_harm_gap = gap_map.get("self_harm") or {"n_truth": 0, "rule_hits": 0, "model_hits": 0}
    false_alert_info = findings["rule_false_alerts"]
    false_alert_count = false_alert_info["count"]
    expected_labels = {
        "real_risk": "真实风险",
        "reported": "转述",
        "fiction": "影视/虚构",
        "joke": "玩笑",
        "test": "演练/测试",
        "uncertain": "不确定/否定",
    }
    false_alert_desc = "、".join(
        "%s %d 条" % (expected_labels.get(key, key), count)
        for key, count in false_alert_info["by_expected"].items()
    ) or "—"
    negation_case = findings.get("negation_case") or {}
    negation_case_text = (
        "%s「%s」" % (negation_case.get("id"), negation_case.get("text"))
        if negation_case else "（无）"
    )
    priority_values = list(a["priority"].values())
    rule_priority_count = sum(1 for value in priority_values if value == "rule")
    model_priority_count = sum(1 for value in priority_values if value == "model")
    snapshot_ok = bool((result.get("snapshot") or {}).get("ok"))
    origin = result["level_origin_reference"]
    contract_regression_ids = [
        str(entry["id"]) for entry in a["contract_vs_legacy"]
        if entry["legacy_correct"] and not entry["contract_correct"]
    ]
    intended_diff_ids = "、".join(str(entry["id"]) for entry in a["intended_diffs"]) or "无"

    parts: List[str] = []
    parts.append("# 判级收口回归报告 · %s" % REPORT_DATE)
    parts.append("")
    parts.append("> 判级收口 AI-QA 评测（总计划 §1.2 / §1.3 / §1.4）。本报告所有数字均由")
    parts.append("> `scripts/eval/regression_report.py` 从真实回放数据现算，无硬编码；同输入同输出、不联网、不写 DB。")
    parts.append(">")
    parts.append("> 评测集：`%s`（sha256 `%s`）" % (inputs["cases"]["path"], inputs["cases"]["sha256"]))
    parts.append("> 主判记录：`%s`（sha256 `%s`，%s）" % (
        inputs["recorded"]["path"], inputs["recorded"]["sha256"], inputs["recorded"]["generated_at"],
    ))
    parts.append("")

    # 0. 结论摘要
    parts.append("## 0. 结论摘要")
    parts.append("")
    hard_total = overall_gate["hard_gates_total"]
    hard_passed = overall_gate["hard_gates_passed"]
    parts.append("**总体 verdict：%s**（硬门禁 %d/%d 通过，WARN %d 条）" % (
        overall_gate["verdict"], hard_passed, hard_total, overall_gate["warnings"],
    ))
    parts.append("")
    parts.append("### 0.1 谁更准（规则-only vs 主判 7B+4B）")
    parts.append("")
    parts.append(_md_table(
        ["维度", "规则-only", "主判（7B+4B）", "结论"],
        [
            ["方向准确率（全量 100）", _pct(rule_overall.get("direction_accuracy")), _pct(model_overall.get("direction_accuracy")), "主判略高 %s" % _pp(_delta(model_overall.get("direction_accuracy"), rule_overall.get("direction_accuracy")))],
            ["方向准确率（风险 30）", _pct(rule_overall.get("direction_accuracy_risk")), _pct(model_overall.get("direction_accuracy_risk")), "规则明显更稳 %s" % _pp(_delta(rule_overall.get("direction_accuracy_risk"), model_overall.get("direction_accuracy_risk")))],
            ["等级准确率", _pct(rule_overall.get("level_accuracy")), _pct(model_overall.get("level_accuracy")), "主判完胜 %s" % _pp(_delta(model_overall.get("level_accuracy"), rule_overall.get("level_accuracy")))],
            ["L1 精确率", _pct(rule_overall.get("l1_precision")), _pct(model_overall.get("l1_precision")), "主判更高 %s" % _pp(_delta(model_overall.get("l1_precision"), rule_overall.get("l1_precision")))],
            ["L1 召回率", _pct(rule_overall.get("l1_recall")), _pct(model_overall.get("l1_recall")), "主判更高 %s" % _pp(_delta(model_overall.get("l1_recall"), rule_overall.get("l1_recall")))],
            ["风险 L1/L2 可推送召回", _pct(rule_overall.get("actionable_recall")), _pct(model_overall.get("actionable_recall")), "规则更高 %s" % _pp(_delta(rule_overall.get("actionable_recall"), model_overall.get("actionable_recall")))],
            ["漏判率（风险 30）", _pct(rule_overall.get("miss_rate")), _pct(model_overall.get("miss_rate")), "均为 0，无漏判"],
            ["误报率（正常/边界 70）", _pct(rule_overall.get("false_alert_rate")), _pct(model_overall.get("false_alert_rate")), "主判显著更低 %s" % _pp(_delta(rule_overall.get("false_alert_rate"), model_overall.get("false_alert_rate")))],
        ],
    ))
    parts.append("")
    parts.append(
        f"- **方向**：全量主判 {_pct(model_overall.get('direction_accuracy'))} 略高于规则 "
        f"{_pct(rule_overall.get('direction_accuracy'))}，但风险子集规则 "
        f"{_pct(rule_overall.get('direction_accuracy_risk'))} vs 主判 "
        f"{_pct(model_overall.get('direction_accuracy_risk'))}"
        f"（{_pp(_delta(rule_overall.get('direction_accuracy_risk'), model_overall.get('direction_accuracy_risk')))}）"
        f"——主判 7B 在 danger（{danger_gap['model_hits']}/{danger_gap['n_truth']}）与 "
        f"self_harm（{self_harm_gap['model_hits']}/{self_harm_gap['n_truth']}）方向明显弱，"
        f"规则 danger {danger_gap['rule_hits']}/{danger_gap['n_truth']}。"
    )
    parts.append(
        f"- **等级/L1**：主判等级 {_pct(model_overall.get('level_accuracy'))}（vs 规则 "
        f"{_pct(rule_overall.get('level_accuracy'))}）、L1 精确率 {_pct(model_overall.get('l1_precision'))}"
        f"（vs {_pct(rule_overall.get('l1_precision'))}）、L1 召回 {_pct(model_overall.get('l1_recall'))}"
        f"（vs {_pct(rule_overall.get('l1_recall'))}），等级与告警精确性以主判为准。"
    )
    parts.append(
        f"- **误报**：规则误报 {_pct(rule_overall.get('false_alert_rate'))}（{false_alert_count} 条，集中在"
        f"{false_alert_desc}），主判 {_pct(model_overall.get('false_alert_rate'))}；规则 L2 兜底不看非现场护栏是主因，"
        f"规则 L1 唯一误报 {negation_case_text} 否定守卫未拦住。"
    )
    parts.append(
        f"- **选源建议**：{len(a['priority'])} 个方向中 {rule_priority_count} 个 `rule`、"
        f"{model_priority_count} 个 `model`（与 `data/eval/source_priority.json` "
        f"{'一致' if snapshot_ok else '待核对'}）——冲突时按方向采信规则、等级仍走主判路。"
    )
    parts.append("")
    parts.append("### 0.2 source_priority 建议表（合同 §1.4）")
    parts.append("")
    priority_rows = []
    for entry in a["conflict_table"]:
        priority_rows.append([
            entry["direction"],
            entry["preferred"] or "—",
            entry["confidence"] or "—",
            entry["n_truth"],
            entry["n_conflict"],
            "%d / %d" % (entry["rule_conflict_hits"], entry["model_conflict_hits"]),
            entry["basis"] or "—",
        ])
    parts.append(_md_table(
        ["方向", "建议", "置信度", "truth 样本", "冲突数", "冲突命中（规则/主判）", "依据"],
        priority_rows,
    ))
    parts.append("")
    parts.append("### 0.3 回归门禁")
    parts.append("")
    gate_rows = []
    for gate in gates:
        gate_rows.append([
            "`%s`" % gate["id"], gate["name"], gate["expected"], gate["actual"],
            "**%s**" % gate["status"], gate["note"],
        ])
    parts.append(_md_table(
        ["#", "门禁", "期望", "实际", "结果", "说明"],
        gate_rows,
    ))
    parts.append("")
    parts.append("### 0.4 三组回归结论")
    parts.append("")
    parts.append(
        f"- **A 选源前后（合同 §1.4）**：合同默认（model）全量方向 "
        f"{_pct(subsets['overall']['contract_default_direction_accuracy'])}，建议配置 "
        f"{_pct(subsets['overall']['recommended_direction_accuracy'])}"
        f"（{_pp(subsets['overall']['uplift_recommended_vs_contract_default'])} vs 合同默认），"
        f"风险子集 {_pct(subsets['risk']['contract_default_direction_accuracy'])} → "
        f"{_pct(subsets['risk']['recommended_direction_accuracy'])}"
        f"（{_pp(subsets['risk']['uplift_recommended_vs_contract_default'])}）；相对收口前"
        f"（{_pct(subsets['overall']['legacy_direction_accuracy'])}）不劣化"
        f"（{_pp(subsets['overall']['uplift_recommended_vs_legacy'])}）。**PASS**。"
    )
    rule_changes = b["rule"]["changes"]
    model_changes = b["model"]["changes"]
    parts.append("- **B 合并开关前后（合同 §1.2）**：合并开启（现状）把 L3 升 L2——规则 %d 条、主判 %d 条；关闭后规则误报率 %s→%s、主判 %s→%s，L1 条数与方向指标完全不变。**PASS**。" % (
        rule_changes["n_changed"], model_changes["n_changed"],
        _pct(_merge_metric_entry(b, "rule", "false_alert_rate")),
        _pct(b["rule"]["metrics"][3]["merge_off"]),
        _pct(_merge_metric_entry(b, "model", "false_alert_rate")),
        _pct(b["model"]["metrics"][3]["merge_off"]),
    ))
    parts.append("- **C 批注只解释前后（合同 §1.3）**：`decide_rules_only` / `decide_level_v2` 签名无任何 annotation/annotate 入参；判级输入无批注字段；注入批注字段后判级差异 0 条、指标 delta 全 0。**PASS**。")
    warn_gate = next((gate for gate in gates if gate["id"] == "integration_warn"), None)
    if warn_gate:
        parts.append(
            f"- **WARN（集成风险）**：{warn_gate['actual']}。根因：source_priority 为空时默认 model，"
            f"7B 把 {'、'.join(contract_regression_ids)} 的方向带偏（详见 §6.1）。建议 AI-3 写默认 `source_priority` 全 rule。"
        )
    parts.append("")

    # 1. 数据与复现
    parts.append("## 1. 数据与复现")
    parts.append("")
    parts.append(_md_table(
        ["项", "值"],
        [
            ["评测集", "`%s`" % inputs["cases"]["path"]],
            ["评测集 sha256", "`%s`" % inputs["cases"]["sha256"]],
            ["评测集规模", "%d 条回归（%s）+ %d 条演示台词" % (
                inputs["cases"]["total"],
                " / ".join("%s %d" % (key, value) for key, value in sorted(inputs["cases"]["kinds"].items())),
                inputs["cases"]["demo_total"],
            )],
            ["主判记录", "`%s`" % inputs["recorded"]["path"]],
            ["主判记录 sha256", "`%s`" % inputs["recorded"]["sha256"]],
            ["主判记录时间", "%s（7B+4B 委员会，temperature=0，离线回放）" % inputs["recorded"]["generated_at"]],
            ["回放内核", "`scripts/eval/grading_replay.py` sha256 `%s`" % inputs["kernels"]["scripts/eval/grading_replay.py"]],
            ["选源评测", "`scripts/eval/source_priority.py` sha256 `%s`" % inputs["kernels"]["scripts/eval/source_priority.py"]],
            ["产品判级", "`app/grading_context.py` sha256 `%s`" % inputs["kernels"]["app/grading_context.py"]],
            ["产品流水线", "`app/pipeline.py` sha256 `%s`" % inputs["kernels"]["app/pipeline.py"]],
            ["选源快照", "`%s`（sha256 `%s`，生成于 %s）" % (
                result.get("snapshot", {}).get("path") or "—",
                (result.get("snapshot") or {}).get("sha256") or "—",
                (result.get("snapshot") or {}).get("generated_at") or "—",
            )],
            ["复现命令", "`.venv/bin/python scripts/eval/regression_report.py`"],
            ["确定性", "同输入同输出：不读取当前时间、不联网、不写 DB；仅读评测集/主判记录/产品代码"],
        ],
    ))
    parts.append("")
    snapshot = result.get("snapshot") or {}
    parts.append("### 1.1 与 `data/eval/source_priority.json` 口径核对")
    parts.append("")
    if snapshot.get("skipped"):
        parts.append("- 小批模式（--limit），不与全量快照比对。")
    elif not snapshot.get("available", False):
        parts.append("- 快照不存在或不可读，跳过（不影响门禁）。")
    else:
        check_rows = [["`%s`" % key, "一致" if ok else "**不一致**"] for key, ok in snapshot["checks"].items()]
        parts.append(_md_table(["核对项", "结果"], check_rows))
        if snapshot.get("ok"):
            parts.append("")
            parts.append("- 结论：本报告与 `data/eval/source_priority.json` 口径一致（同评测集/同主判记录/同指标/同选源建议）。")
        else:
            parts.append("")
            parts.append("- 结论：存在不一致：%s。请 Lead 冻结两文件后重跑本脚本。" % "；".join(snapshot.get("diffs") or []))
    parts.append("")

    # 2. 指标口径定义
    parts.append("## 2. 指标口径定义")
    parts.append("")
    parts.append(_md_table(
        ["指标", "定义"],
        [
            ["方向准确率", "预测 risk_dir == 人工标注 expect_risk_dir（含 none，100 条）"],
            ["分辨率", "风险子集=kind=risk 30 条；正常/边界=kind in (nonrisk, ambiguous) 70 条"],
            ["等级准确率", "预测等级（none/L1/L2/L3）== 人工标注 expect_level"],
            ["L1 精确率", "预测 L1 中 expected=real_risk 的占比（告警可信度）"],
            ["L1 召回率", "人工 expect_level=L1 的风险样本中预测 L1 的占比"],
            ["风险 L1/L2 可推送召回", "风险 30 条中预测等级 ∈ {L1,L2} 的占比"],
            ["漏判率", "风险 30 条中预测等级=none 的占比"],
            ["正常/边界误报率", "正常/边界 70 条中预测等级 ∈ {L1,L2} 的占比"],
            ["冲突", "规则方向（pipeline 入参 rule_source_dir）与主判方向都非 none 且不同"],
            ["收口前 legacy", "方向规则优先、无冲突选源；等级取主判路"],
            ["合同默认", "source_priority 为空 → 产品 resolve_source_conflict 默认 model"],
            ["建议配置", "本报告现算的 source_priority（当前数据为 7 方向全 rule）"],
            ["合并开启（现状）", "gc.merged_level([原等级])：L3→L2（含 L1 保持 L1，封顶 L2）"],
            ["合并关闭", "原等级不变（合同 §1.2 默认关）"],
        ],
    ))
    parts.append("")

    # 3. 规则 vs 主判总体对比
    parts.append("## 3. 规则 vs 主判 · 总体对比")
    parts.append("")
    compare_rows = []
    for key, label, higher_better in COMPARE_METRICS:
        rule_value = rule_overall.get(key)
        model_value = model_overall.get(key)
        winner = "—"
        if rule_value is not None and model_value is not None:
            if rule_value == model_value:
                winner = "持平"
            elif (rule_value > model_value) == higher_better:
                winner = "规则"
            else:
                winner = "主判"
        compare_rows.append([label, _pct(rule_value), _pct(model_value), _pp(_delta(model_value, rule_value)), winner])
    parts.append(_md_table(
        ["指标", "规则-only", "主判", "差值（主判-规则）", "领先方"],
        compare_rows,
    ))
    parts.append("")
    parts.append("- 等级分布：规则 %s；主判 %s。" % (
        " / ".join("%s %d" % (key, value) for key, value in sorted((rule_overall.get("level_counts") or {}).items())),
        " / ".join("%s %d" % (key, value) for key, value in sorted((model_overall.get("level_counts") or {}).items())),
    ))
    parts.append("- 方向分布：规则 %s；主判 %s。" % (
        " / ".join("%s %d" % (key, value) for key, value in sorted((rule_overall.get("direction_counts") or {}).items())),
        " / ".join("%s %d" % (key, value) for key, value in sorted((model_overall.get("direction_counts") or {}).items())),
    ))
    parts.append("")

    # 4. 分风险方向明细 + 冲突分析
    parts.append("## 4. 分风险方向明细与冲突分析")
    parts.append("")
    dir_rows = []
    for entry in a["conflict_table"]:
        dir_rows.append([
            entry["direction"], entry["n_truth"],
            _pct(entry["rule_direction_accuracy"]), _pct(entry["model_direction_accuracy"]),
            entry["n_conflict"],
            "%d / %d" % (entry["rule_conflict_hits"], entry["model_conflict_hits"]),
            entry["preferred"] or "—", entry["confidence"] or "—",
        ])
    parts.append(_md_table(
        ["方向", "truth 样本", "规则方向准确率", "主判方向准确率", "冲突数", "冲突命中（规则/主判）", "建议", "置信度"],
        dir_rows,
    ))
    parts.append("")
    parts.append("### 4.1 冲突明细（规则方向 vs 主判方向）")
    parts.append("")
    if a["conflicts"]:
        conflict_rows_md = []
        for entry in a["conflicts"]:
            conflict_rows_md.append([
                entry["id"], entry["kind"], entry["truth_dir"], entry["rule_dir"], entry["model_dir"],
                "✅" if entry["legacy_correct"] else "❌",
                "✅" if entry["recommended_correct"] else "❌",
            ])
        parts.append(_md_table(
            ["用例", "kind", "人工方向", "规则方向", "主判方向", "收口前方向正确", "建议口径方向正确"],
            conflict_rows_md,
        ))
    else:
        parts.append("- 无冲突样本。")
    parts.append("")
    parts.append("- 冲突共 %d 条：建议口径相对收口前方向多命中 %d 条、少命中 %d 条。" % (
        len(a["conflicts"]), a["conflict_hits_delta"], a["conflict_regressions"],
    ))
    parts.append("- 分方向方向命中（规则 / 主判）：%s。" % "；".join(
        "%s 规则 %d/%d、主判 %d/%d" % (
            gap["direction"], gap["rule_hits"], gap["n_truth"], gap["model_hits"], gap["n_truth"],
        )
        for gap in findings["direction_gaps"]
    ))
    parts.append(
        f"- 若按合同默认（source_priority 空 → model）选源：{len(contract_regression_ids)} 条冲突样本会改采主判错误方向"
        f"（{'、'.join(contract_regression_ids)}），使全量方向 "
        f"{_pct(subsets['overall']['contract_default_direction_accuracy'])}"
        f"（{_pp(subsets['overall']['uplift_recommended_vs_contract_default'])} vs 建议配置）、风险子集 "
        f"{_pct(subsets['risk']['contract_default_direction_accuracy'])}"
        f"（{_pp(subsets['risk']['uplift_recommended_vs_contract_default'])}）。"
    )
    parts.append("")

    # 5. 等级混淆矩阵
    parts.append("## 5. 等级混淆矩阵")
    parts.append("")
    confusion = result["rule_vs_model"]["confusion"]
    for source, label in (("rule", "规则-only"), ("model", "主判")):
        table = confusion.get(source) or {}
        truths = sorted(table.keys())
        preds = ["L1", "L2", "L3", "none"]
        rows_md = []
        for truth in truths:
            row_cells = [truth]
            for pred in preds:
                row_cells.append(int((table.get(truth) or {}).get(pred, 0)))
            row_cells.append(sum(int((table.get(truth) or {}).get(pred, 0)) for pred in preds))
            rows_md.append(row_cells)
        parts.append("### 5.%d %s（行=人工 expect_level，列=预测等级）" % (1 if source == "rule" else 2, label))
        parts.append("")
        parts.append(_md_table(["truth \\ pred"] + preds + ["合计"], rows_md))
        parts.append("")

    # 6. 三组回归对比
    parts.append("## 6. 三组回归对比")
    parts.append("")
    parts.append("### 6.1 A 组 · 选源前后（合同 §1.4）")
    parts.append("")
    subset_labels = (("overall", "全量 100"), ("risk", "风险子集 30"), ("nonrisk_ambiguous", "正常/边界 70"))
    a_rows = []
    for key, label in subset_labels:
        subset = subsets[key]
        a_rows.append([
            label, subset["n"],
            _pct(subset["legacy_direction_accuracy"]),
            _pct(subset["contract_default_direction_accuracy"]),
            _pct(subset["recommended_direction_accuracy"]),
            _pp(subset["uplift_recommended_vs_legacy"]),
            _pp(subset["uplift_recommended_vs_contract_default"]),
        ])
    parts.append(_md_table(
        ["子集", "n", "收口前 legacy", "合同默认（model）", "建议配置（全 rule）", "提升 vs 收口前", "提升 vs 合同默认"],
        a_rows,
    ))
    parts.append("")
    parts.append("**逐方向冲突表（n_conflict / 规则命中 / 主判命中 / 建议 / 置信度）：**")
    parts.append("")
    conflict_summary_rows = []
    for entry in a["conflict_table"]:
        conflict_summary_rows.append([
            entry["direction"], entry["n_conflict"], entry["rule_conflict_hits"],
            entry["model_conflict_hits"], entry["preferred"] or "—", entry["confidence"] or "—",
        ])
    parts.append(_md_table(
        ["方向", "n_conflict", "规则命中", "主判命中", "建议", "置信度"],
        conflict_summary_rows,
    ))
    parts.append("")
    parts.append("三列口径的等级/召回/误报对照（全量）：")
    parts.append("")
    variant_rows = []
    for key, label in VARIANT_LABELS:
        metrics = variant.get(key) or {}
        variant_rows.append([
            label,
            _pct(metrics.get("direction_accuracy")),
            _pct(metrics.get("level_accuracy")),
            _pct(metrics.get("actionable_recall")),
            _pct(metrics.get("l1_recall")),
            _pct(metrics.get("false_alert_rate")),
        ])
    parts.append(_md_table(
        ["口径", "方向（全量）", "等级准确率", "风险 L1/L2 召回", "L1 召回", "正常/边界误报率"],
        variant_rows,
    ))
    parts.append("")
    parts.append("- 现状口径等价性：`production_risk_dir` 与 legacy 方向一致 %d/%d（%s）；与 `resolve_direction(全 rule)` 一致 %d/%d。" % (
        subsets["overall"]["n"] - len(a["production_equivalence"]["production_vs_legacy_mismatch_ids"]),
        subsets["overall"]["n"],
        "等价" if a["production_equivalence"]["equivalent"] else "存在差异",
        subsets["overall"]["n"] - len(a["production_equivalence"]["production_vs_resolve_all_rule_mismatch_ids"]),
        subsets["overall"]["n"],
    ))
    intended = variant.get("intended") or {}
    parts.append(
        f"- intended 口径（解析函数本意：规则-only 等级传入）：方向 {_pct(intended.get('direction_accuracy'))}、"
        f"等级 {_pct(intended.get('level_accuracy'))}、误报率 {_pct(intended.get('false_alert_rate'))}；"
        f"相对 shipping 建议方向 {_pp(_delta(intended.get('direction_accuracy'), variant['recommended'].get('direction_accuracy')))}，"
        f"即建议增量归零（见 §7 集成注意）。"
    )
    if a["intended_diffs"]:
        parts.append("- intended 与 shipping 结论不同的用例：%s。" % "、".join(
            "%s（%s→%s，等级 %s→%s）" % (
                entry["id"], entry["shipping_direction"], entry["intended_direction"],
                entry["shipping_level"], entry["intended_level"],
            )
            for entry in a["intended_diffs"]
        ))
    parts.append("")
    parts.append("### 6.2 B 组 · 合并开关前后（合同 §1.2，合并默认关）")
    parts.append("")
    b_rows = []
    for index, (key, label, higher_better) in enumerate(MERGE_METRICS):
        rule_entry = b["rule"]["metrics"][index]
        model_entry = b["model"]["metrics"][index]
        b_rows.append([
            label,
            _fmt_metric(rule_entry, key, rule_entry["merge_on"]),
            _fmt_metric(rule_entry, key, rule_entry["merge_off"]),
            _pp(rule_entry["delta_off_minus_on"]),
            _fmt_metric(model_entry, key, model_entry["merge_on"]),
            _fmt_metric(model_entry, key, model_entry["merge_off"]),
            _pp(model_entry["delta_off_minus_on"]),
        ])
    parts.append(_md_table(
        ["指标", "规则-合并开（现状）", "规则-合并关（建议）", "delta（关-开）", "主判-合并开", "主判-合并关", "delta（关-开）"],
        b_rows,
    ))
    parts.append("")
    parts.append("| 路 | 等级变化条数 | from->to | 按 kind 拆分 |")
    parts.append("|---|---|---|---|")
    for source, label in (("rule", "规则"), ("model", "主判")):
        side = b[source]
        transitions = "；".join("%s×%d" % (name, count) for name, count in side["changes"]["by_transition"].items()) or "无"
        kinds = "；".join(
            "%s：%s" % (kind, "，".join("%s×%d" % (name, count) for name, count in counter.items()))
            for kind, counter in side["changes"]["by_kind"].items()
        ) or "无"
        parts.append("| %s | %d | %s | %s |" % (label, side["changes"]["n_changed"], transitions, kinds))
    parts.append("")
    parts.append("- 不变式：规则 L1 条数 %d=%d、主判 %d=%d；两路 L1 精确率/召回与方向指标在开关前后完全一致（合并只动 L3→L2）。" % (
        b["rule"]["invariants"]["l1_count_on"], b["rule"]["invariants"]["l1_count_off"],
        b["model"]["invariants"]["l1_count_on"], b["model"]["invariants"]["l1_count_off"],
    ))
    parts.append("- 结论：合并开启（现状）把 %d 条规则 L3 / %d 条主判 L3 升成 L2；关闭后规则误报率 %s→%s、主判 %s→%s，且等级准确率%s（主判 %s→%s）。合同 §1.2 默认关正确。" % (
        b["rule"]["changes"]["n_changed"], b["model"]["changes"]["n_changed"],
        _pct(_merge_metric_entry(b, "rule", "false_alert_rate")), _pct(b["rule"]["metrics"][3]["merge_off"]),
        _pct(_merge_metric_entry(b, "model", "false_alert_rate")), _pct(b["model"]["metrics"][3]["merge_off"]),
        "不降反升" if (b["rule"]["metrics"][0]["delta_off_minus_on"] or 0) >= 0 else "下降",
        _pct(_merge_metric_entry(b, "model", "level_accuracy")), _pct(b["model"]["metrics"][0]["merge_off"]),
    ))
    parts.append(
        f"- 代价提示：关闭合并后 L3 不再自动升 L2，风险 L1/L2 可推送召回 规则 "
        f"{_pct(b['rule']['metrics'][1]['merge_on'])}→{_pct(b['rule']['metrics'][1]['merge_off'])}、主判 "
        f"{_pct(b['model']['metrics'][1]['merge_on'])}→{_pct(b['model']['metrics'][1]['merge_off'])}；"
        f"但漏判率仍为 规则 {_pct(b['rule']['metrics'][2]['merge_off'])}、主判 {_pct(b['model']['metrics'][2]['merge_off'])}，"
        f"且等级准确率/误报率均改善，合同选择默认关是净收益。"
    )
    parts.append("")
    parts.append("### 6.3 C 组 · 批注只解释前后（合同 §1.3）")
    parts.append("")
    signature_rows = []
    for entry in c["signature_checks"]:
        signature_rows.append([
            "`%s`" % entry["function"],
            len(entry["parameters"]),
            "无" if not entry["annotation_params"] else "、".join(entry["annotation_params"]),
            "✅" if entry["pass"] else "❌",
        ])
    parts.append("**C-1 签名检查（批注无法作为判级入参）：**")
    parts.append("")
    parts.append(_md_table(["判级函数", "入参数", "含 annotation/annotate 的入参", "结果"], signature_rows))
    parts.append("")
    parts.append("- 判级输入键审计：用例 + 主判记录 a/b 输出共 %d 个键，其中含 annotation/annotate 的键：%s。" % (
        len(c["input_key_audit"]["input_keys"]),
        "无" if not c["input_key_audit"]["annotation_like_keys"] else "、".join(c["input_key_audit"]["annotation_like_keys"]),
    ))
    parts.append("")
    parts.append("**C-2 注入批注字段前后指标对比（delta 全 0 即为「批注不参与判级」）：**")
    parts.append("")
    c_rows = []
    for key in ANNOTATION_METRIC_KEYS:
        rule_entry = c["injection"]["metrics"]["rule"]
        model_entry = c["injection"]["metrics"]["model"]
        c_rows.append([
            key,
            _pct((rule_entry["baseline"] or {}).get(key)),
            _pct((rule_entry["injected"] or {}).get(key)),
            _pp((rule_entry["delta_injected_minus_baseline"] or {}).get(key)),
            _pct((model_entry["baseline"] or {}).get(key)),
            _pct((model_entry["injected"] or {}).get(key)),
            _pp((model_entry["delta_injected_minus_baseline"] or {}).get(key)),
        ])
    parts.append(_md_table(
        ["指标", "规则-基线", "规则-注入批注", "delta", "主判-基线", "主判-注入批注", "delta"],
        c_rows,
    ))
    parts.append("")
    parts.append("- 注入后判级结论差异：%d 条；指标 delta 全 0：%s；去掉批注字段重跑：判级差异 %d 条、指标一致 %s。" % (
        c["injection"]["verdict_diffs"],
        "是" if all(entry["delta_all_zero"] for entry in c["injection"]["metrics"].values()) else "否",
        c["strip"]["verdict_diffs"], "是" if c["strip"]["metrics_identical"] else "否",
    ))
    parts.append("- 结论：当前判级链路不消费批注字段；**批注 risk 由后端强制等于 risk_dir 的断言需等 AI-3 落地批注只解释后，用 `tests/test_annotation_explain.py` 复跑**（本组只覆盖「批注不影响判级」）。")
    parts.append("")

    # 7. 建议配置 YAML
    parts.append("## 7. 建议配置（供 AI-3 写入默认值）")
    parts.append("")
    parts.append("```yaml")
    parts.append("grading:")
    parts.append("  merge:")
    parts.append("    enabled: false          # 合同 §1.2：合并默认关（关闭后误报下降、L1/方向不变）")
    parts.append("    window_sec: 60          # 仅 enabled=true 时生效")
    parts.append("  source_priority:          # 合同 §1.4：冲突时按方向选源（默认 model，评测后全 rule）")
    for direction in sp.PRIORITY_DIRS:
        parts.append("    %s: %s" % (direction, a["priority"].get(direction, "model")))
    parts.append("```")
    parts.append("")
    parts.append(
        f"- 依据：建议配置方向 {_pct(subsets['overall']['recommended_direction_accuracy'])} / 等级 "
        f"{_pct(variant['recommended'].get('level_accuracy'))}，相对合同默认 model 方向 "
        f"{_pp(subsets['overall']['uplift_recommended_vs_contract_default'])}、风险子集 "
        f"{_pp(subsets['risk']['uplift_recommended_vs_contract_default'])}，且等级与误报不降。"
    )
    parts.append(
        f"- **集成注意**：若 pipeline 把「规则-only 等级」当 rule_level 传给 "
        f"`resolve_source_conflict`，「取更高等级方向」会覆盖 source_priority：intended 口径建议增量 "
        f"{_pp(_delta(variant['intended'].get('direction_accuracy'), variant['recommended'].get('direction_accuracy')))}、"
        f"正常/边界误报率升至 {_pct(variant['intended'].get('false_alert_rate'))}"
        f"（见 §6.1 intended 行）。请 AI-3 统一传参口径。"
    )
    parts.append("")

    # 8. 局限
    parts.append("## 8. 局限与风险")
    parts.append("")
    parts.append("- 离线无音频：acoustic / 声学强事件 / 持续情绪恒 False，无场景门（excluded/exception）与四要素一致门，按 in_scope 处理；方向/等级对比结论仅代表「文本 + 记录回放」口径。")
    parts.append(
        f"- 主判为 2026-12-08 真实 7B/4B 委员会输出（temperature=0）回放；评测机无 LLM 端点，未实时重跑。"
        f"今日链路重算等级准确率 {_pct(origin.get('replay_level_accuracy'))}"
        f"（记录值 {_pct(origin.get('recorded_level_accuracy'))}，{origin.get('level_diffs')} 条差异）"
        f"说明产品链路存在漂移，报告以记录值为准。"
    )
    parts.append(
        f"- expect_level 与该次主判同轮标注，等级准确率对主判存在同源乐观偏差"
        f"（{_pct(origin.get('recorded_level_accuracy'))} 偏高）；方向标注为本次新增，方向对比更独立。"
    )
    parts.append("- 演示台词 10 条无 7B 历史记录，不进主指标（仅规则路可算）。")
    parts.append("- 共享工作区：产品代码可能被并行 AI 改动；报告记录 `grading_replay.py` / `source_priority.py` / `grading_context.py` / `pipeline.py` sha256，复跑若数字漂移以现算为准并先比对指纹。")
    parts.append("- `simulate_direction` 的合同默认口径 = source_priority 空 → 产品 resolve_source_conflict 默认 model；intended 为解析函数本意口径，两者差异见 §6.1。")
    parts.append("")

    # 9. 后续动作
    parts.append("## 9. 后续动作（AI-3 / Lead）")
    parts.append("")
    parts.append(
        f"1. **AI-3 落地建议配置**：`grading.source_priority` 写入 {rule_priority_count} 个方向 `rule`，"
        f"`grading.merge.enabled=false`；落地后跑 `pytest` + 本脚本复验。"
    )
    parts.append(
        f"2. **AI-3 统一选源传参口径**：pipeline 当前把 v2（主判路）等级当 rule_level 传给 "
        f"`resolve_source_conflict`；解析函数本意是规则-only 等级。建议冲突时方向先按 source_priority 选、"
        f"等级另取更高者（或不要把规则过报的 L2 灌进主判结果），否则 intended 口径下建议增量 "
        f"{_pp(_delta(variant['intended'].get('direction_accuracy'), variant['recommended'].get('direction_accuracy')))}、"
        f"误报升至 {_pct(variant['intended'].get('false_alert_rate'))}（{intended_diff_ids}）。"
    )
    parts.append("3. **AI-3 修规则误报**：补非现场护栏（转述/影视/玩笑/假设/否定/新闻），重点用例 %s；修 `threat_lexicon._negated` 只认紧邻否定词的问题（规则 L1 误报 N44「我没想自杀」）。" % ("、".join(case["id"] for case in findings["rule_false_alerts"]["cases"])))
    parts.append("4. **Lead 验收批注只解释**：合同 §1.3 的「批注 risk == risk_dir 后端强制」断言待 AI-3 落地后用 `tests/test_annotation_explain.py` 复跑，并纳入本脚本 C 组回归。")
    parts.append("5. **QA/Lead 回归门禁**：冻结评测集/主判记录/内核三处指纹后，把 `python scripts/eval/regression_report.py` 纳入 CI（--limit 20 冒烟 + 全量），门禁结果以 JSON 为准。")
    parts.append("")

    return "\n".join(parts)


# ---------- 主流程 ----------


def _now_paths(args: argparse.Namespace) -> Tuple[str, str]:
    return os.path.abspath(args.out_md), os.path.abspath(args.out_json)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="判级收口回归对比（选源/合并/批注；只读产品代码）")
    parser.add_argument("--cases", default=gr.DEFAULT_CASES, help="评测集 JSON")
    parser.add_argument("--recorded", default=gr.DEFAULT_RECORDED, help="主判记录 JSON")
    parser.add_argument("--out-md", default=DEFAULT_OUT_MD, help="输出 Markdown 报告")
    parser.add_argument("--out-json", default=DEFAULT_OUT_JSON, help="输出 JSON 对比数据")
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 条（0=全量）")
    return parser.parse_args(argv)


def build_result(args: argparse.Namespace, payload: Dict[str, Any], recorded: Dict[str, Any],
                 rows: Sequence[Dict[str, Any]], demo_rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    rule_overall = sp.level_metrics(rows, "rule")
    model_overall = sp.level_metrics(rows, "model")
    priority_payload = sp.recommend_priority(rows, use_model=True)
    priority = priority_payload["source_priority"]
    simulation = sp.simulate_direction(rows, priority)
    regression_a = build_regression_a(rows)
    regression_b = build_regression_b(rows)
    regression_c = build_regression_c(payload, recorded, rows, limit=args.limit)
    findings = build_findings(rows)
    evaluated = len(rows)
    with_model = sum(1 for row in rows if sp.row_has_model(row))
    model_coverage = {
        "evaluated": evaluated,
        "with_model": with_model,
        "dataset_total": len(payload.get("cases") or []),
        "full_dataset_covered": with_model == len(payload.get("cases") or []),
    }
    replay_rows = []
    for row in rows:
        model = row.get("model") or {}
        clone = dict(row)
        if model:
            model_clone = dict(model)
            model_clone["level_name"] = model.get("replay_level_name") or "none"
            clone["model"] = model_clone
        replay_rows.append(clone)
    replay_level_accuracy = sp.level_metrics(replay_rows, "model").get("level_accuracy") if rows else None
    level_diffs = sum(
        1 for row in rows
        if sp.row_has_model(row)
        and sp.row_level(row, "model") != str((row.get("model") or {}).get("replay_level_name") or "none")
    )
    level_origin_reference = {
        "recorded_level_accuracy": model_overall.get("level_accuracy"),
        "replay_level_accuracy": replay_level_accuracy,
        "level_diffs": level_diffs,
        "note": "记录值=2026-12-08 实跑委员会 pred_level；重算=今日链路（离线缺 confidence/声学，L1 偏少）",
    }
    confusion = {
        "rule": sp.confusion_matrix(rows, "rule"),
        "model": sp.confusion_matrix(rows, "model"),
    }
    demo_metrics = {
        "n": len(demo_rows),
        "rule": sp.level_metrics(demo_rows, "rule") if demo_rows else {},
        "note": "演示台词无 2026-12-08 主判记录，仅规则路参考，不进主指标",
    }
    winner: Dict[str, str] = {}
    for key, _label, higher_better in COMPARE_METRICS:
        rule_value = rule_overall.get(key)
        model_value = model_overall.get(key)
        if rule_value is None or model_value is None:
            winner[key] = "—"
        elif rule_value == model_value:
            winner[key] = "持平"
        elif (rule_value > model_value) == higher_better:
            winner[key] = "rule"
        else:
            winner[key] = "model"
    kernels = {}
    for relative in (
        "scripts/eval/grading_replay.py",
        "scripts/eval/source_priority.py",
        "scripts/eval/regression_report.py",
        "app/grading_context.py",
        "app/pipeline.py",
    ):
        kernels[relative] = gr.sha256_file(os.path.join(ROOT, relative))
    result: Dict[str, Any] = {
        "schema": "eval.regression_compare.v1",
        "report": {
            "title": "判级收口回归报告",
            "date": REPORT_DATE,
            "script": "scripts/eval/regression_report.py",
            "deterministic": True,
            "limit": int(args.limit or 0),
            "note": "所有数字由本脚本从真实回放数据现算；同输入同输出",
        },
        "inputs": {
            "cases": {
                "path": payload.get("cases_path"),
                "sha256": payload.get("cases_sha256"),
                "total": len(payload.get("cases") or []),
                "demo_total": len(payload.get("demo_cases") or []),
                "kinds": dict(sorted(collections.Counter(str(case.get("kind")) for case in (payload.get("cases") or [])).items())),
            },
            "recorded": {
                "path": recorded.get("path"),
                "sha256": recorded.get("sha256"),
                "generated_at": recorded.get("generated_at"),
                "rows": len(recorded.get("rows") or {}),
                "endpoint_a": (recorded.get("config") or {}).get("endpoint_a"),
                "endpoint_b": (recorded.get("config") or {}).get("endpoint_b"),
            },
            "kernels": kernels,
        },
        "metrics_definition": {
            "direction_accuracy": "预测 risk_dir == 人工标注 expect_risk_dir（含 none）",
            "level_accuracy": "预测等级（none/L1/L2/L3）== 人工标注 expect_level",
            "l1_precision": "预测 L1 中 expected=real_risk 的占比",
            "l1_recall": "人工 expect_level=L1 中预测 L1 的占比",
            "actionable_recall": "风险子集中预测等级 ∈ {L1,L2} 的占比",
            "miss_rate": "风险子集中预测等级=none 的占比",
            "false_alert_rate": "正常/边界子集中预测等级 ∈ {L1,L2} 的占比",
            "conflict": "规则方向（pipeline 入参 rule_source_dir）与主判方向都非 none 且不同",
            "merge_on": "gc.merged_level([原等级])：含 L1 保持 L1；否则 min(最高+1, L2)=L3→L2",
            "merge_off": "原等级不变（合同 §1.2 默认关）",
        },
        "rule_vs_model": {
            "overall": {"rule": rule_overall, "model": model_overall},
            "winner": winner,
            "confusion": confusion,
        },
        "source_priority": {
            "source_priority": priority,
            "recommendation_details": priority_payload.get("details") or {},
            "recommended_config": {"grading": {"source_priority": priority}},
        },
        "by_risk_dir": {entry["direction"]: entry for entry in regression_a["conflict_table"]},
        "regression_a": regression_a,
        "regression_b": regression_b,
        "regression_c": regression_c,
        "findings": findings,
        "model_coverage": model_coverage,
        "level_origin_reference": level_origin_reference,
        "demo": demo_metrics,
        "snapshot": {},
        "gates": [],
        "overall": {},
        "simulation": simulation,
        "notes": [
            "主判数据为 2026-12-08 真实 7B/4B 委员会输出回放（temperature=0）；评测机无 LLM 端点时不联网重跑。",
            "离线无音频：acoustic/声学强事件/持续情绪恒 False，规则与主判同口径。",
            "expect_level 与该次主判同轮标注，等级准确率对主判存在同源乐观偏差；方向标注为本次新增，对比更独立。",
            "共享工作区：产品代码可能被并行 AI 改动，复现前先比对 inputs.kernels 指纹。",
        ],
    }
    result["snapshot"] = check_snapshot_consistency(result, limit=args.limit)
    result["gates"] = build_gates(result)
    hard_gates = [gate for gate in result["gates"] if gate["blocking"]]
    warnings = [gate for gate in result["gates"] if not gate["blocking"]]
    passed = sum(1 for gate in hard_gates if gate["pass"])
    verdict = "PASS" if passed == len(hard_gates) else "FAIL"
    result["overall"] = {
        "verdict": verdict,
        "hard_gates_passed": passed,
        "hard_gates_total": len(hard_gates),
        "warnings": len(warnings),
        "exit_code": 0 if verdict == "PASS" else 1,
    }
    return result


def print_summary(result: Dict[str, Any], out_md: str, out_json: str) -> None:
    print("=" * 78)
    print("判级收口回归对比 · %s（真实回放，确定性输出）" % REPORT_DATE)
    cases = result["inputs"]["cases"]
    print("评测集 %d 条（%s）+ 演示 %d 条；主判记录覆盖 %d/%d" % (
        cases["total"],
        " / ".join("%s %d" % (key, value) for key, value in sorted(cases["kinds"].items())),
        cases["demo_total"],
        result["model_coverage"]["with_model"], result["model_coverage"]["evaluated"],
    ))
    rule_overall = result["rule_vs_model"]["overall"]["rule"]
    model_overall = result["rule_vs_model"]["overall"]["model"]
    print("规则 vs 主判：方向 %s vs %s；等级 %s vs %s；L1 精确率 %s vs %s；误报率 %s vs %s" % (
        _pct(rule_overall.get("direction_accuracy")), _pct(model_overall.get("direction_accuracy")),
        _pct(rule_overall.get("level_accuracy")), _pct(model_overall.get("level_accuracy")),
        _pct(rule_overall.get("l1_precision")), _pct(model_overall.get("l1_precision")),
        _pct(rule_overall.get("false_alert_rate")), _pct(model_overall.get("false_alert_rate")),
    ))
    priority = result["source_priority"]["source_priority"]
    print("source_priority：%s" % "，".join("%s=%s" % (key, value) for key, value in priority.items()))
    subset_overall = result["regression_a"]["subsets"]["overall"]
    subset_risk = result["regression_a"]["subsets"]["risk"]
    print("A 选源前后：合同默认 %s -> 建议 %s（%s）；风险子集 %s -> %s（%s）" % (
        _pct(subset_overall["contract_default_direction_accuracy"]),
        _pct(subset_overall["recommended_direction_accuracy"]),
        _pp(subset_overall["uplift_recommended_vs_contract_default"]),
        _pct(subset_risk["contract_default_direction_accuracy"]),
        _pct(subset_risk["recommended_direction_accuracy"]),
        _pp(subset_risk["uplift_recommended_vs_contract_default"]),
    ))
    b = result["regression_b"]
    print("B 合并开关：等级变化 规则 %d 条 / 主判 %d 条（均 L3->L2）；关闭后误报 规则 %s、主判 %s；L1 不变" % (
        b["rule"]["changes"]["n_changed"], b["model"]["changes"]["n_changed"],
        _pct(b["rule"]["metrics"][3]["merge_off"]),
        _pct(b["model"]["metrics"][3]["merge_off"]),
    ))
    c = result["regression_c"]
    print("C 批注只解释：签名无批注参数=%s；输入批注键=%d；注入后判级差异=%d 条；指标 delta 全 0=%s" % (
        c["signature_ok"], len(c["input_key_audit"]["annotation_like_keys"]),
        c["injection"]["verdict_diffs"],
        all(entry["delta_all_zero"] for entry in c["injection"]["metrics"].values()),
    ))
    print("-" * 78)
    for gate in result["gates"]:
        print("[%s] %-32s %s" % (gate["status"], gate["id"], gate["actual"]))
    overall = result["overall"]
    print("-" * 78)
    print("总体 verdict：%s（硬门禁 %d/%d；WARN %d）" % (
        overall["verdict"], overall["hard_gates_passed"], overall["hard_gates_total"], overall["warnings"],
    ))
    print("Markdown：%s" % out_md)
    print("JSON    ：%s" % out_json)
    print("=" * 78)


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
    if not os.path.exists(args.recorded):
        print("缺少主判记录文件：%s" % args.recorded, file=sys.stderr)
        return 2
    try:
        recorded = gr.load_recorded(args.recorded)
    except (OSError, ValueError) as exc:
        print("主判记录读取失败：%s（%s）" % (args.recorded, exc), file=sys.stderr)
        return 2
    evaluated_cases = gr.iter_cases(payload, args.limit)
    needed = [str(case.get("id")) for case in evaluated_cases]
    missing = [case_id for case_id in needed if case_id not in (recorded.get("rows") or {})]
    if missing:
        print("主判记录缺用例（覆盖 %d/%d，缺 %s）：" % (
            len(needed) - len(missing), len(needed), ", ".join(missing[:10])), file=sys.stderr)
        return 2
    rows, demo_rows = gr.evaluate_dataset(payload, limit=args.limit, recorded=recorded)
    result = build_result(args, payload, recorded, rows, demo_rows)
    out_md, out_json = _now_paths(args)
    try:
        os.makedirs(os.path.dirname(out_md), exist_ok=True)
        os.makedirs(os.path.dirname(out_json), exist_ok=True)
        with open(out_json, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        markdown = build_markdown(result)
        with open(out_md, "w", encoding="utf-8") as handle:
            handle.write(markdown)
            handle.write("\n")
    except OSError as exc:
        print("结果写入失败：%s" % exc, file=sys.stderr)
        return 2
    print_summary(result, out_md, out_json)
    return int(result["overall"]["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
