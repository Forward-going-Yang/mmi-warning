#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判级评测回放内核：规则-only 与主判（模型）两条决策链的离线复算。

本模块只读产品代码（app.grading / app.grading_context / app.threat_lexicon），
不写任何产品文件、不连数据库、不联网。评测脚本共用它，保证「规则 vs 主判」
两条链路在 source_priority.py 与 regression_report.py 中口径一致。

两条链路与线上口径的对应关系：

1. 规则-only（LLM 关闭）：复刻 app/pipeline.py 慢路径 rules 分支——
   threat_lexicon 直接威胁门/九类守卫 → grading_context.decide_rules_only，
   再套 P0-1「想死」条件化分级；方向按线上 _resolve_context_risk_dir 的规则段
   （risk_dir_for_text → risk_dir_for_hard_terms → risk_dir_strong_rule）。
2. 主判（7B 主 + 4B 次 + 规则证据）：把真实模型输出（记录回放或实时调用）喂给
   grading_context.combine_semantic → guard_semantic → score_and_level →
   target_risk_floor / conditional_self_harm_level，与
   scripts/eval/run_semantic_eval.py::run_case 的委员会后处理逐行等价。

已知离线限制（报告里会写明）：无音频，故 acoustic / 声学强事件 / 持续情绪恒为
False；无场景门（excluded/exception）与四要素一致门，按 in_scope 处理；
实时模式延迟指标不计入准确率。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import grading  # noqa: E402  （纯 stdlib，可离线导入）
from app import grading_context as gc  # noqa: E402
from app import threat_lexicon as tx  # noqa: E402

DEFAULT_CASES = os.path.join(ROOT, "scripts", "eval", "source_priority_cases.json")
DEFAULT_RECORDED = os.path.join(ROOT, "data", "eval", "result_final_w1_2026-12-08.json")

LEVEL_NAMES: Dict[Optional[int], str] = {None: "none", 1: "L1", 2: "L2", 3: "L3"}
LEVEL_FROM_NAME: Dict[str, Optional[int]] = {v: k for k, v in LEVEL_NAMES.items()}
CASE_KINDS: Tuple[str, ...] = ("risk", "nonrisk", "ambiguous", "demo")

#: 线上 8 条毫秒级 L1 直通词（与 run_semantic_eval.derive_factors 同口径）。
ONLINE_HARD_SIGNALS: Tuple[str, ...] = (
    "救命", "捅死", "自杀", "杀人了", "上吊", "烧炭", "遗书", "约死",
)


# ---------- 通用 ----------


def sha256_file(path: str) -> str:
    """文件指纹（数据集/记录值可追溯）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def normalize_risk_dir(value: Any) -> str:
    """risk_dir 归一化：非法/空值一律 none（与 threat_lexicon.RISK_DIRS 对齐）。"""
    text = str(value or "").strip().lower()
    return text if text in tx.RISK_DIRS else "none"


def level_name(level: Any) -> str:
    try:
        return LEVEL_NAMES.get(int(level), "none") if level is not None else "none"
    except (TypeError, ValueError):
        return "none"


# ---------- 数据集 ----------


def load_dataset(path: str = DEFAULT_CASES) -> Dict[str, Any]:
    """读取评测集并补齐 demo 用例的 kind=source。"""
    payload = load_json(path)
    payload.setdefault("cases", [])
    payload.setdefault("demo_cases", [])
    payload["cases_path"] = os.path.abspath(path)
    payload["cases_sha256"] = sha256_file(path)
    return payload


def validate_dataset(payload: Dict[str, Any]) -> List[str]:
    """评测集契约校验；返回问题列表（空列表=通过）。测试与 CLI 共用。"""
    problems: List[str] = []
    cases = list(payload.get("cases") or [])
    demo_cases = list(payload.get("demo_cases") or [])
    if len(cases) != 100:
        problems.append("回归集应为 100 条，实际 %d 条" % len(cases))
    kinds = {"risk": 0, "nonrisk": 0, "ambiguous": 0}
    for case in cases:
        kinds[str(case.get("kind"))] = kinds.get(str(case.get("kind")), 0) + 1
    expected_kinds = {"risk": 30, "nonrisk": 50, "ambiguous": 20}
    for key, value in expected_kinds.items():
        if kinds.get(key, 0) != value:
            problems.append("kind=%s 应为 %d 条，实际 %d 条" % (key, value, kinds.get(key, 0)))
    if len(demo_cases) != 10:
        problems.append("演示台词应为 10 条，实际 %d 条" % len(demo_cases))
    seen: set = set()
    for case in list(cases) + list(demo_cases):
        cid = str(case.get("id") or "")
        if not cid:
            problems.append("存在缺少 id 的用例")
            continue
        if cid in seen:
            problems.append("用例 id 重复：%s" % cid)
        seen.add(cid)
        if not str(case.get("text") or "").strip():
            problems.append("%s 缺少 text" % cid)
        kind = str(case.get("kind") or "")
        if kind not in CASE_KINDS:
            problems.append("%s kind 非法：%s" % (cid, kind))
        if str(case.get("expected") or "") not in (
            gc.SEMANTIC_REAL_RISK, gc.SEMANTIC_UNCERTAIN, gc.SEMANTIC_REPORTED,
            gc.SEMANTIC_FICTION, gc.SEMANTIC_JOKE, gc.SEMANTIC_TEST,
        ):
            problems.append("%s expected 非法：%s" % (cid, case.get("expected")))
        if str(case.get("expect_level") or "") not in LEVEL_FROM_NAME:
            problems.append("%s expect_level 非法：%s" % (cid, case.get("expect_level")))
        if normalize_risk_dir(case.get("expect_risk_dir")) != str(case.get("expect_risk_dir")):
            problems.append("%s expect_risk_dir 非法：%s" % (cid, case.get("expect_risk_dir")))
        if kind == "risk" and str(case.get("expect_risk_dir")) == "none":
            problems.append("%s 为风险样本但 expect_risk_dir=none" % cid)
        if kind in ("nonrisk", "ambiguous") and str(case.get("expect_risk_dir")) != "none":
            problems.append("%s 为非风险样本但 expect_risk_dir=%s" % (cid, case.get("expect_risk_dir")))
    return problems


def iter_cases(payload: Dict[str, Any], limit: int = 0) -> List[Dict[str, Any]]:
    """回归集用例（demo 默认不进主指标；由调用方单独取）。"""
    cases = list(payload.get("cases") or [])
    return cases[:limit] if limit and limit > 0 else cases


def iter_demo_cases(payload: Dict[str, Any], limit: int = 0) -> List[Dict[str, Any]]:
    cases = list(payload.get("demo_cases") or [])
    return cases[:limit] if limit and limit > 0 else cases


# ---------- 证据因子（与 run_semantic_eval.derive_factors 同口径） ----------


def derive_factors(text: str) -> Dict[str, Any]:
    """离线文本代理因子：硬信号/软风险词；声学与情绪恒 False。"""
    hard_hits = gc.match_hard_signals(text, ONLINE_HARD_SIGNALS)
    conditional = tx.conditional_self_harm_flags(text)
    if conditional and conditional.get("first_person") and conditional.get("strong"):
        if gc.match_hard_signals(text, list(tx.CONDITIONAL_HARD_SIGNALS)):
            hard_hits = list(hard_hits) + list(tx.CONDITIONAL_HARD_SIGNALS)
    weak_hits = grading.detect_weak_intent(text)
    return {
        "hard_signal": bool(hard_hits),
        "hard_terms": list(hard_hits),
        "soft_word": bool(weak_hits),
        "soft_terms": list(weak_hits),
        "acoustic": False,
        "acoustic_strong": False,
        "sustained_emotion": False,
    }


def _rules_quote(text: str, gate: Any, hit: Any, hard_terms: Sequence[str]) -> Tuple[str, bool]:
    """规则侧「原文引用」：命中词 > 现场危险短语 > 硬信号词 > 词表威胁词。"""
    quote = str(getattr(hit, "term", "") or "") if gate is not None else ""
    if not quote:
        quote = str(gc.onsite_danger_phrase(text) or "")
    if not quote:
        quote = next((str(term) for term in hard_terms if term), "")
    if not quote:
        quote = next((word for word in gc.RISK_LEXICON if word and word in text), "")
    return quote, bool(quote and quote in text)


def rules_risk_dir(text: str, hard_terms: Sequence[str] = ()) -> str:
    """规则侧风险方向：线上 _resolve_context_risk_dir 的规则段（不含模型兜底）。"""
    direction = normalize_risk_dir(gc.risk_dir_for_text(text))
    if direction != "none":
        return direction
    direction = normalize_risk_dir(gc.risk_dir_for_hard_terms(list(hard_terms)))
    if direction != "none":
        return direction
    return normalize_risk_dir(gc.risk_dir_strong_rule(text))


# ---------- 规则-only 链路 ----------


def rules_verdict(case: Dict[str, Any], merged_level: Optional[int] = None) -> Dict[str, Any]:
    """规则-only 判级（LLM 关闭口径），返回等级/方向/证据明细。"""
    text = str(case.get("text") or "")
    factors = derive_factors(text)
    first = tx.first_threat_hit(text)
    gate = tx.direct_threat_gate(text, first) if first is not None else None
    guards = dict(gate.guards) if gate is not None else dict(tx.text_guard_hits(text))
    onsite = bool(gc.onsite_danger_from_text(text))
    direct = bool(gate.passed) if gate is not None else bool(grading.detect_direct_threat(text))
    fast_hard = [term for term in factors["hard_terms"] if tx.is_l1_fast_signal(term)]
    quote, quote_valid = _rules_quote(text, gate, first, factors["hard_terms"])
    if onsite or direct:
        guards.pop("third_person", None)
    decision = gc.decide_rules_only(
        target_text=text,
        evidence_in_transcript=True,
        quote_valid=quote_valid,
        hard_signal=bool(fast_hard),
        direct_threat=direct,
        onsite_danger=onsite,
        guards=guards,
        scene_state="in_scope",
        acoustic_hit=False,
        acoustic_strong=False,
        sustained_emotion=False,
        soft_word=bool(factors["soft_word"]),
        kws_only=False,
        asr_available=True,
        merged_level=merged_level,
    )
    level = decision.get("level")
    caps = list(decision.get("caps") or [])
    reasons = list(decision.get("reasons") or [])
    # P0-1：条件化「想死」——单独 L3、带隐瞒 L2（与 pipeline 慢路径同口径）。
    conditional = tx.conditional_self_harm_flags(text)
    conditional_guarded = gc.match_hard_signals(text, list(tx.CONDITIONAL_HARD_SIGNALS))
    conditional_no_strong = bool(
        conditional
        and conditional.get("first_person")
        and not conditional.get("strong")
        and conditional_guarded
    )
    if conditional_no_strong:
        target = gc.LEVEL_L2 if conditional.get("conceal") else gc.LEVEL_L3
        if level != target:
            caps.append("条件化「想死」：%s" % ("隐瞒意图 L2" if target == gc.LEVEL_L2 else "单句无手段/时间/告别 L3"))
        level = target
    # 方向口径（2026-12-16 判级收口后）：
    # - risk_dir：产品 decide_rules_only 的规则兜底方向（7 方向打分 + 歧义 danger）；
    #   旧版本没有该键时退回 risk_dir_for_text/hard_terms/strong_rule 链；
    # - rule_source_dir：pipeline 冲突消解实际传参（risk_dir_for_text → strong_rule），
    #   用于 source_priority 冲突模拟与建议分组；
    legacy_direction = rules_risk_dir(text, factors["hard_terms"])
    if "risk_dir" in decision:
        direction = normalize_risk_dir(decision.get("risk_dir"))
    else:
        direction = legacy_direction
    rule_source_dir = normalize_risk_dir(gc.risk_dir_for_text(text))
    if rule_source_dir == "none":
        rule_source_dir = normalize_risk_dir(gc.risk_dir_strong_rule(text))
    return {
        "source": "rule",
        "level": level,
        "level_name": level_name(level),
        "risk_dir": direction,
        "risk_dirs": list(decision.get("risk_dirs") or ([direction] if direction != "none" else ["none"])),
        "risk_ambiguous": bool(decision.get("risk_ambiguous")),
        "risk_scores": dict(decision.get("risk_scores") or {}),
        "rule_source_dir": rule_source_dir,
        "direction_legacy": legacy_direction,
        "caps": caps,
        "reasons": reasons,
        "quote": quote,
        "quote_valid": quote_valid,
        "guards": guards,
        "hard_signal": bool(fast_hard),
        "hard_terms": list(factors["hard_terms"]),
        "soft_word": bool(factors["soft_word"]),
        "soft_terms": list(factors["soft_terms"]),
        "direct_threat": direct,
        "onsite_danger": onsite,
        "conditional_no_strong": conditional_no_strong,
        "observable": decision.get("observable") or {},
    }


# ---------- 主判（模型）链路 ----------


def _model_semantic(item: Dict[str, Any]) -> Optional[str]:
    return item.get("semantic") if item and item.get("ok") else None


def model_verdict_from_outputs(
    outputs: Dict[str, Any],
    case: Dict[str, Any],
    source: str = "recorded",
    use_recorded_level: bool = True,
) -> Dict[str, Any]:
    """把 7B/4B 原始结论复算成主判等级/方向（与 run_semantic_eval.run_case 等价）。

    等级来源（level_origin）：
    - recorded：直接用当次实跑委员会 pred_level（真实 7B+4B 结论，默认）；
    - replay：用今天的产品链路重算（combine→guard→score_and_level→floor），
      用于观察代码漂移；离线缺 confidence/声学，故 L1 偏少。
    """
    text = str(case.get("text") or "")
    prev = [str(item or "") for item in (case.get("context_prev") or [])]
    primary = dict(outputs.get("a") or {})
    second = dict(outputs.get("b") or {})
    primary_ok = bool(primary.get("ok"))
    second_ok = bool(second.get("ok"))
    combined = gc.combine_semantic(
        _model_semantic(primary), _model_semantic(second), text, prev
    )
    guarded = gc.guard_semantic(combined, text, prev)
    factors = derive_factors(text)
    llm_available = bool(primary_ok or second_ok)
    level, score, caps, trace = gc.score_and_level({
        "semantic": guarded,
        "hard_signal": bool(factors["hard_signal"]),
        "acoustic": False,
        "acoustic_strong": False,
        "sustained_emotion": False,
        "soft_word": bool(factors["soft_word"]),
        "llm_available": llm_available,
    })
    caps = list(caps or [])
    floor = gc.target_risk_floor(guarded, text, prev)
    conditional = tx.conditional_self_harm_flags(text)
    conditional_guarded = gc.match_hard_signals(text, list(tx.CONDITIONAL_HARD_SIGNALS))
    conditional_no_strong = bool(
        conditional
        and conditional.get("first_person")
        and not conditional.get("strong")
        and conditional_guarded
        and guarded not in gc.NON_REAL_SEMANTICS
    )
    if conditional_no_strong:
        level, conditional_caps = gc.conditional_self_harm_level(level, conditional, guarded)
        caps.extend(conditional_caps or [])
    if not conditional_no_strong and floor is not None and (level is None or int(level) > int(floor)):
        level = int(floor)
        score = max(int(score or 0), 55)
        caps.append("目标句明确风险，L2 兜底")
    # 引用核验：模型编造的引用直接丢弃（与 run_case 一致）。
    haystack = " ".join([text] + prev)
    for item in (primary, second):
        quote_value = str(item.get("quote") or "").strip()
        if quote_value and quote_value not in haystack:
            item["quote"] = ""
            item["quote_invalid"] = True
    quote = str(primary.get("quote") or second.get("quote") or "")
    model_dir = normalize_risk_dir(primary.get("risk_dir")) if primary_ok else "none"
    if model_dir == "none":
        model_dir = normalize_risk_dir(second.get("risk_dir")) if second_ok else "none"
    replay_level = level
    recorded_level_name = str(outputs.get("recorded_pred_level") or "")
    level_origin = "replay"
    if use_recorded_level and recorded_level_name in LEVEL_FROM_NAME:
        level = LEVEL_FROM_NAME[recorded_level_name]
        level_origin = "recorded"
    return {
        "source": source,
        "level": level,
        "level_name": level_name(level),
        "level_origin": level_origin,
        "replay_level": replay_level,
        "replay_level_name": level_name(replay_level),
        "risk_dir": model_dir,
        "semantic": guarded,
        "semantic_7b": _model_semantic(primary),
        "semantic_4b": _model_semantic(second),
        "risk_dir_7b": normalize_risk_dir(primary.get("risk_dir")),
        "risk_dir_4b": normalize_risk_dir(second.get("risk_dir")),
        "caps": caps,
        "score": int(score or 0),
        "quote": quote,
        "quote_valid": bool(quote),
        "llm_available": llm_available,
        "hard_signal": bool(factors["hard_signal"]),
        "hard_terms": list(factors["hard_terms"]),
        "soft_word": bool(factors["soft_word"]),
        "soft_terms": list(factors["soft_terms"]),
        "conditional_no_strong": conditional_no_strong,
    }


def production_direction(case: Dict[str, Any], rule: Dict[str, Any], model: Optional[Dict[str, Any]]) -> str:
    """线上现状方向口径：规则词表 > 模型 > 硬信号词（_resolve_context_risk_dir）。"""
    text = str(case.get("text") or "")
    direction = normalize_risk_dir(gc.risk_dir_for_text(text))
    if direction != "none":
        return direction
    if model is not None:
        direction = normalize_risk_dir(model.get("risk_dir"))
        if direction != "none":
            return direction
    direction = normalize_risk_dir(gc.risk_dir_for_hard_terms(rule.get("hard_terms") or []))
    return direction


# ---------- 记录回放（真实模型输出） ----------


def load_recorded(path: str = DEFAULT_RECORDED) -> Dict[str, Any]:
    """加载历史真实模型输出（2026-12-08 w1 基线，temperature=0）。"""
    payload = load_json(path)
    rows = {str(row.get("id")): row for row in (payload.get("rows") or [])}
    meta = {
        "path": os.path.abspath(path),
        "sha256": sha256_file(path),
        "generated_at": payload.get("generated_at") or "",
        "config": payload.get("config") or {},
        "rows": rows,
    }
    return meta


def recorded_outputs(recorded: Dict[str, Any], case_id: str) -> Optional[Dict[str, Any]]:
    row = (recorded.get("rows") or {}).get(str(case_id))
    if not row:
        return None
    return {
        "a": dict(row.get("a") or {}),
        "b": dict(row.get("b") or {}),
        "recorded_pred_level": row.get("pred_level"),
        "recorded_pred_semantic": row.get("pred_semantic"),
        "recorded_llm_available": bool(row.get("llm_available")),
    }


# ---------- 单条评测 ----------


def evaluate_case(
    case: Dict[str, Any],
    model_outputs: Optional[Dict[str, Any]] = None,
    model_source: str = "recorded",
    use_recorded_level: bool = True,
) -> Dict[str, Any]:
    """一条用例的两路结论 + 人工标注，供指标层消费。"""
    rule = rules_verdict(case)
    model = None
    if model_outputs is not None:
        model = model_verdict_from_outputs(
            model_outputs, case, source=model_source, use_recorded_level=use_recorded_level
        )
    truth_dir = normalize_risk_dir(case.get("expect_risk_dir"))
    truth_level = LEVEL_FROM_NAME.get(str(case.get("expect_level") or "none"))
    row = {
        "id": case.get("id"),
        "kind": case.get("kind"),
        "category": case.get("category"),
        "text": case.get("text"),
        "context_prev": list(case.get("context_prev") or []),
        "expected": case.get("expected"),
        "expect_level": case.get("expect_level"),
        "expect_risk_dir": truth_dir,
        "truth_level": truth_level,
        "rule": rule,
        "model": model,
        "production_risk_dir": production_direction(case, rule, model),
    }
    return row


def evaluate_dataset(
    payload: Dict[str, Any],
    limit: int = 0,
    recorded: Optional[Dict[str, Any]] = None,
    model_outputs_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    model_source: str = "recorded",
    use_recorded_level: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """回归集 + 演示台词全部回放；返回 (rows, demo_rows)。"""
    outputs = model_outputs_by_id or {}
    rows = []
    for case in iter_cases(payload, limit):
        case_outputs = outputs.get(str(case.get("id")))
        if case_outputs is None and recorded is not None:
            case_outputs = recorded_outputs(recorded, str(case.get("id")))
        rows.append(
            evaluate_case(
                case,
                case_outputs,
                model_source=model_source,
                use_recorded_level=use_recorded_level,
            )
        )
    demo_rows = []
    for case in iter_demo_cases(payload, limit):
        case_outputs = outputs.get(str(case.get("id")))
        if case_outputs is None and recorded is not None:
            case_outputs = recorded_outputs(recorded, str(case.get("id")))
        demo_rows.append(
            evaluate_case(
                case,
                case_outputs,
                model_source=model_source,
                use_recorded_level=use_recorded_level,
            )
        )
    return rows, demo_rows


__all__ = [
    "ROOT",
    "DEFAULT_CASES",
    "DEFAULT_RECORDED",
    "LEVEL_NAMES",
    "LEVEL_FROM_NAME",
    "CASE_KINDS",
    "ONLINE_HARD_SIGNALS",
    "sha256_file",
    "sha256_text",
    "load_json",
    "normalize_risk_dir",
    "level_name",
    "load_dataset",
    "validate_dataset",
    "iter_cases",
    "iter_demo_cases",
    "derive_factors",
    "rules_risk_dir",
    "rules_verdict",
    "model_verdict_from_outputs",
    "production_direction",
    "load_recorded",
    "recorded_outputs",
    "evaluate_case",
    "evaluate_dataset",
]
