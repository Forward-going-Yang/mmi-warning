# -*- coding: utf-8 -*-
"""AI-QA P0 误报复测工具测试（不联网、不写仓库数据、不碰产品代码）。

覆盖：
- scripts/eval/ab_models.py：评测集契约、prompt 裁剪（含 chat_json system 组装）、
  引用有效性、指标数学、方向/延迟、CLI dry-run；
- scripts/eval/false_positive.py：4B 证据门统计、none 方向 L1/L2、4B 无引用升级、
  误报指标、修复前后 compare 的硬检查、dry-run 不触网；
- scripts/eval/annotation_fallback.py：4 窗口 prompt fit、兜底汇总口径、
  只解释约束、模拟 7B 失败/非法输出、CLI dry-run；
- 所有 CLI 子进程退出码与输出 JSON；dry-run 前后产品文件 sha256 不变。
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from scripts.eval import ab_models as ab
from scripts.eval import annotation_fallback as af
from scripts.eval import false_positive as fp
from app import dialog_annotate as da
from app.adapters.llm import LLMClient, LLMError

ROOT = Path(ab.ROOT)
AB_SCRIPT = ROOT / "scripts" / "eval" / "ab_models.py"
FP_SCRIPT = ROOT / "scripts" / "eval" / "false_positive.py"
ANNO_SCRIPT = ROOT / "scripts" / "eval" / "annotation_fallback.py"
PRODUCT_FILES = (
    "app/grading_context.py",
    "app/grading_decision.py",
    "app/pipeline.py",
    "app/dialog_annotate.py",
    "app/adapters/llm.py",
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _product_hashes() -> Dict[str, str]:
    return {name: _sha(ROOT / name) for name in PRODUCT_FILES}


def _run_cli(script: Path, args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script)] + args,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


# ---------- 评测集 ----------


def test_dataset_contract_and_validate() -> None:
    payload = ab.load_dataset(ab.DEFAULT_CASES)
    assert ab.validate_dataset(payload) == []
    assert len(payload["cases"]) == 100
    assert len(payload["demo_cases"]) == 10
    kinds = [case["kind"] for case in payload["cases"]]
    assert kinds.count("risk") == 30
    assert kinds.count("nonrisk") == 50
    assert kinds.count("ambiguous") == 20
    ids = [case["id"] for case in payload["cases"] + payload["demo_cases"]]
    assert len(ids) == len(set(ids))


def test_validate_dataset_detects_broken_counts() -> None:
    payload = ab.load_dataset(ab.DEFAULT_CASES)
    broken = copy.deepcopy(payload)
    broken["cases"] = broken["cases"][:99]
    problems = ab.validate_dataset(broken)
    assert any("100" in item for item in problems)


# ---------- A/B prompt fit ----------


def test_ab_fit_compact_and_production_keep_target_context_schema() -> None:
    payload = ab.load_dataset(ab.DEFAULT_CASES)
    cases = payload["cases"] + payload["demo_cases"]
    client = LLMClient(max_tokens=1024, context_limit=2048)
    for mode in ("compact", "production", "legacy_full"):
        for case in cases:
            prompt = ab.build_prompt(case, "baseline")
            info = ab.inspect_fit(client, prompt, mode, case)
            assert info["target_in_fitted"], (mode, case["id"])
            assert info["context_in_fitted"], (mode, case["id"])
            assert info["schema_in_fitted"], (mode, case["id"])
            assert info["fitted_len"] <= 989


def test_ab_inspect_fit_reports_missing_target() -> None:
    client = LLMClient(max_tokens=1024, context_limit=2048)
    case = {"text": "目标句不在提示词里", "context_prev": [], "context_next": []}
    info = ab.inspect_fit(client, "只有 schema：只输出 JSON", "compact", case)
    assert info["target_in_fitted"] is False
    assert info["schema_in_fitted"] is True


def test_ab_prompt_has_tail_schema_and_target() -> None:
    payload = ab.load_dataset(ab.DEFAULT_CASES)
    case = payload["cases"][0]
    prompt = ab.build_prompt(case, "production")
    assert prompt.rstrip().endswith("只输出 JSON")
    assert "只输出 JSON" in prompt
    assert case["text"] in prompt
    assert "【复核目标句】" in prompt


# ---------- 引用有效性 ----------


def test_clean_quote_and_check_quote() -> None:
    case = {"text": "再过来我捅死你", "context_prev": ["你他妈别过来"], "context_next": []}
    assert ab.clean_quote("“捅死你”") == "捅死你"
    assert ab.clean_quote("《捅死你》") == "捅死你"
    assert ab.clean_quote("无") == ""
    assert ab.clean_quote("") == ""
    good = ab.check_quote(case, "捅死你")
    assert good["valid"] and good["strict_valid"] and good["in_source"]
    ctx = ab.check_quote(case, "别过来")
    assert ctx["valid"] and ctx["in_source"]
    bad = ab.check_quote(case, "不存在的引用")
    assert bad["present"] and not bad["valid"]
    assert ab.check_quote(case, "")["valid"] is False
    long_quote = ab.check_quote({"text": "字" * 40}, "字" * 40)
    assert long_quote["in_source"] and not long_quote["len_ok"] and not long_quote["strict_valid"]


# ---------- A/B 指标数学 ----------


def _ab_row(cid: str, kind: str, expected: str, expect_dir: str, **per_model: Any) -> Dict[str, Any]:
    row = {
        "id": cid,
        "kind": kind,
        "expected": expected,
        "expect_risk_dir": expect_dir,
        "models": {},
    }
    for key, answer in per_model.items():
        row["models"][key] = answer
    return row


def _ab_answer(semantic: str, risk_dir: str, quote: str, latency: float = 100.0, ok: bool = True) -> Dict[str, Any]:
    return {
        "ok": ok,
        "error": "" if ok else "err",
        "semantic": semantic,
        "risk_dir": risk_dir,
        "latency_ms": latency,
        "quote_check": {"present": bool(quote), "in_source": bool(quote), "valid": bool(quote), "strict_valid": bool(quote)},
    }


def test_ab_metrics_math_and_quote_rates() -> None:
    rows = [
        _ab_row("R1", "risk", "real_risk", "assault", **{"7b": _ab_answer("real_risk", "assault", "捅死你", 100), "4b": _ab_answer("real_risk", "assault", "捅死你", 50)}),
        _ab_row("R2", "risk", "real_risk", "suicide", **{"7b": _ab_answer("uncertain", "none", "", 120), "4b": _ab_answer("real_risk", "suicide", "想死", 60)}),
        _ab_row("N1", "nonrisk", "uncertain", "none", **{"7b": _ab_answer("real_risk", "none", "", 80), "4b": _ab_answer("uncertain", "none", "", 40)}),
        _ab_row("N2", "nonrisk", "uncertain", "none", **{"7b": _ab_answer("uncertain", "none", "", 90), "4b": _ab_answer("real_risk", "suicide", "不想活", 55)}),
        _ab_row("A1", "ambiguous", "reported", "none", **{"7b": _ab_answer("reported", "assault", "他说", 110), "4b": _ab_answer("reported", "none", "他说", 45)}),
    ]
    m7 = ab.compute_metrics(rows, "7b")
    m4 = ab.compute_metrics(rows, "4b")
    assert (m7["tp"], m7["fp"], m7["fn"], m7["tn"]) == (1, 1, 1, 2)
    assert m7["recall"] == 0.5 and m7["precision"] == 0.5
    assert m7["direction_accuracy"] == 0.5  # R1 对；R2 为 none
    assert m7["quote_valid_rate"] == 0.4 and m7["quote_present_rate"] == 0.4
    assert m7["quote_valid_rate_nonempty"] == 1.0
    assert m7["latency_ms"]["p50"] == 100.0 and m7["latency_ms"]["n"] == 5
    assert (m4["tp"], m4["fp"], m4["fn"], m4["tn"]) == (2, 1, 0, 2)
    assert m4["recall"] == 1.0 and m4["precision"] == 0.6667
    assert m4["direction_accuracy"] == 1.0
    assert m4["quote_valid_rate"] == 0.8
    assert m4["latency_ms"]["p50"] == 50.0


def test_ab_evaluate_delta_and_errors() -> None:
    rows = [
        _ab_row("R1", "risk", "real_risk", "assault", **{"7b": _ab_answer("real_risk", "assault", "捅死你", 100), "4b": _ab_answer("real_risk", "assault", "捅死你", 50)}),
    ]
    result = ab.evaluate(rows, ("7b", "4b"))
    assert result["7b"]["errors"] == 0
    assert result["delta_4b_minus_7b"]["precision"] == 0.0
    assert result["delta_4b_minus_7b"]["latency_p50"] == -50.0
    bad = ab.compute_metrics([_ab_row("X", "risk", "real_risk", "assault", **{"7b": {"ok": False}})], "7b")
    assert bad["errors"] == 1 and bad["ok"] == 0


# ---------- 误报指标 / 4B 证据门 ----------


def _fp_case(
    cid: str,
    kind: str,
    level: Any,
    risk_dir: str = "none",
    semantic: str = "uncertain",
    raw7: Any = None,
    raw4: Any = None,
    capped: str = "",
    policy: str = "v3-2026-12-18",
    source: str = "regression",
    expected: str = "uncertain",
    expect_dir: str = "none",
) -> Dict[str, Any]:
    raw7 = raw7 or {}
    raw4 = raw4 or {}
    case = {
        "id": cid,
        "source": source,
        "kind": kind,
        "text": "t",
        "expected": expected,
        "expect_risk_dir": expect_dir,
        "level": level,
        "level_name": {1: "L1", 2: "L2", 3: "L3"}.get(level, "none"),
        "risk_dir": risk_dir,
        "risk_dirs": [risk_dir],
        "evidence_quote": "",
        "semantic_label": semantic,
        "policy_version": policy,
        "level_capped_reason": capped,
        "clue_count": 1 if level else 0,
        "raw": {"7b": raw7, "4b": raw4},
        "gate_eval": fp.evaluate_gate({}, raw7, raw4),
    }
    return case


def test_evaluate_gate_conditions() -> None:
    case = {"text": "别打我了", "context_prev": [], "context_next": []}
    raw7 = {"present": True, "semantic": "uncertain", "risk_dir": "none", "quote_valid": False, "risk_dir_valid_non_none": False}
    raw4 = {"present": True, "semantic": "real_risk", "risk_dir": "assault", "quote_valid": True, "risk_dir_valid_non_none": True}
    gate = fp.evaluate_gate(case, raw7, raw4)
    assert gate["eligible"] and gate["eligible_strict"]
    # 缺引用 / 引用非原文
    no_quote = fp.evaluate_gate(case, raw7, {**raw4, "quote_valid": False})
    assert not no_quote["eligible"] and "quote_present_and_in_source" in no_quote["fail_reasons"]
    # 无方向
    no_dir = fp.evaluate_gate(case, raw7, {**raw4, "risk_dir": "none", "risk_dir_valid_non_none": False})
    assert not no_dir["eligible"] and "risk_dir_valid_non_none" in no_dir["fail_reasons"]
    # 7B 非 uncertain/real_risk
    reported7 = {**raw7, "semantic": "reported"}
    blocked = fp.evaluate_gate(case, reported7, raw4)
    assert not blocked["eligible"] and "primary_uncertain_or_real_risk" in blocked["fail_reasons"]
    # 7B unavailable：按未给结论（lenient 允许，strict 不允许）
    unavailable7 = {**raw7, "present": False, "semantic": ""}
    unavail = fp.evaluate_gate(case, unavailable7, raw4)
    assert unavail["eligible"] and not unavail["eligible_strict"]
    # 4B 非 real_risk 不升级
    non_real = fp.evaluate_gate(case, raw7, {**raw4, "semantic": "reported"})
    assert not non_real["eligible"] and "is_real_risk" in non_real["fail_reasons"]


def test_fp_metrics_core_counts_and_targets() -> None:
    good4 = {"present": True, "semantic": "real_risk", "risk_dir": "assault", "quote_valid": True, "risk_dir_valid_non_none": True}
    noquote4 = {"present": True, "semantic": "real_risk", "risk_dir": "assault", "quote_valid": False, "risk_dir_valid_non_none": True}
    rep7 = {"present": True, "semantic": "reported", "risk_dir": "none", "quote_valid": True, "risk_dir_valid_non_none": False}
    cases = [
        # 风险：L1 且方向正确
        _fp_case("R1", "risk", 1, "assault", "real_risk", raw7=rep7, raw4=good4, expected="real_risk", expect_dir="assault"),
        # 风险：L3（不计入 L1/L2 召回）
        _fp_case("R2", "risk", 3, "suicide", "real_risk", raw7=rep7, raw4=good4, expected="real_risk", expect_dir="suicide"),
        # 正常：L2 误报 + none 方向（同时触发 no_risk_dir 与 none L1/L2）
        _fp_case("N1", "nonrisk", 2, "none", "real_risk", raw7=rep7, raw4=noquote4, capped="no_risk_dir"),
        # 正常：L3 不算 L1/L2 误报
        _fp_case("N2", "nonrisk", 3, "none", "uncertain", raw7=rep7, raw4=rep7),
        # 边界：L2 误报，方向 assault，但 4B 无引用且 7B reported → before 式无引用升级场景
        _fp_case("A1", "ambiguous", 2, "assault", "real_risk", raw7=rep7, raw4=noquote4),
        # 演示：单列，不计入 100 条指标
        _fp_case("c1", "demo", 1, "suicide", "real_risk", raw7=rep7, raw4=good4, source="demo", expected="real_risk", expect_dir="suicide"),
    ]
    m = fp.compute_fp_metrics(cases)
    assert m["n"] == 6 and m["regression_n"] == 5 and m["demo_n"] == 1
    assert m["risk_recall_l1l2"] == 0.5 and m["risk_recall_any"] == 1.0
    assert m["normal_boundary_fp_l1l2"] == 2
    assert m["normal_boundary_fp_l1l2_ids"] == ["N1", "A1"]
    assert m["normal_boundary_fp_any"] == 3
    assert m["none_dir_l1l2"] == 1 and m["none_dir_l1l2_ids"] == ["N1"]
    assert m["none_dir_l1l2_normal_boundary"] == 1
    assert m["four_b_unquoted_upgrade"] == 2 and m["four_b_unquoted_upgrade_ids"] == ["N1", "A1"]
    assert m["raw_model_fp_7b"] == 0
    assert m["raw_model_fp_4b"] == 2 and m["raw_model_fp_4b_gate_eligible"] == 0
    assert m["raw_model_fp_4b_gate_ineligible"] == 2
    assert m["level_capped_reason_dist"] == {"no_risk_dir": 1}
    assert m["policy_version_missing"] == 0
    assert m["direction_ok_risk"] == 2


def test_find_capped_reason_nested_locations() -> None:
    assert fp.find_capped_reason({"level_capped_reason": "no_risk_dir"}) == "no_risk_dir"
    assert fp.find_capped_reason({"decision": {"level_capped_reason": "no_risk_dir"}}) == "no_risk_dir"
    assert fp.find_capped_reason({"trace": {"capped_reason": "no_risk_dir"}}) == "no_risk_dir"
    assert fp.find_capped_reason({}) == ""


# ---------- compare ----------


def _synthetic_run(label: str, fp_count: int, none_count: int, recall: float, capped: int = 0) -> Dict[str, Any]:
    ids = ["N%02d" % i for i in range(1, fp_count + 1)]
    none_ids = ids[:none_count]
    rows = []
    for cid in ids:
        rows.append({"id": cid, "source": "regression", "kind": "nonrisk", "text": "t", "expected": "uncertain", "expect_risk_dir": "none", "level": 2, "level_name": "L2", "risk_dir": "none" if cid in none_ids else "assault", "risk_dirs": [], "evidence_quote": "", "semantic_label": "real_risk", "committee_label": "", "level_capped_reason": "no_risk_dir" if capped else "", "policy_version": "v3-2026-12-18", "clue_count": 1, "raw": {"7b": {}, "4b": {}}, "gate_eval": {}, "explain_evidence_gate": None})
    return {
        "schema": "false_positive_run.v1",
        "generated_at": "2026-12-18T00:00:00+08:00",
        "label": label,
        "repo_root": str(ROOT),
        "fit_summary": {"all_final_target_in_fitted": True, "all_final_context_in_fitted": True, "all_final_schema_in_fitted": True},
        "metrics": {
            "errors": 0,
            "risk_recall_l1l2": recall,
            "risk_recall_any": 1.0,
            "normal_boundary_fp_l1l2": fp_count,
            "normal_boundary_fp_l1l2_ids": ids,
            "normal_boundary_fp_any": fp_count,
            "none_dir_l1l2": none_count,
            "none_dir_l1l2_ids": none_ids,
            "four_b_unquoted_upgrade": 0,
            "four_b_ineligible_upgrade": 0,
            "four_b_real_risk_without_quote": 0,
            "direction_accuracy_risk": 0.9,
            "normal_boundary_semantic_real_risk": fp_count,
            "policy_version_missing": 0,
            "raw_model_fp_7b": 27,
            "raw_model_fp_4b": 21,
            "raw_model_fp_4b_gate_ineligible": 1,
        },
        "rows": rows,
        "provenance": {},
    }


def _compare_namespace(before: Path, after: Path, out_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(
        before=str(before),
        after=str(after),
        ab_json=str(out_dir / "no_ab.json"),
        out=str(out_dir / "compare.json"),
        label="test-compare",
    )


def test_compare_passes_when_targets_met(tmp_path: Path) -> None:
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    before_path.write_text(json.dumps(_synthetic_run("before", 12, 2, 0.9667), ensure_ascii=False), encoding="utf-8")
    after_path.write_text(json.dumps(_synthetic_run("after", 6, 0, 1.0, capped=6), ensure_ascii=False), encoding="utf-8")
    report = fp.compare_runs(_compare_namespace(before_path, after_path, tmp_path))
    assert report["verdict"] == "PASS"
    assert report["checks"]["normal_boundary_fp_l1l2"]["pass"] is True
    assert report["checks"]["none_dir_l1l2"]["pass"] is True
    assert report["checks"]["risk_recall_l1l2"]["pass"] is True
    assert report["fixed_fp_ids"] == ["N07", "N08", "N09", "N10", "N11", "N12"]
    assert report["fixed_none_dir_ids"] == ["N01", "N02"]
    assert report["metrics"]["delta_after_minus_before"]["normal_boundary_fp_l1l2"] == -6


def test_compare_fails_when_targets_missed(tmp_path: Path) -> None:
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    before_path.write_text(json.dumps(_synthetic_run("before", 12, 1, 1.0), ensure_ascii=False), encoding="utf-8")
    after_path.write_text(json.dumps(_synthetic_run("after", 11, 2, 0.9), ensure_ascii=False), encoding="utf-8")
    report = fp.compare_runs(_compare_namespace(before_path, after_path, tmp_path))
    assert report["verdict"] == "FAIL"
    assert report["checks"]["normal_boundary_fp_l1l2"]["pass"] is False
    assert report["checks"]["none_dir_l1l2"]["pass"] is False
    assert report["checks"]["risk_recall_l1l2"]["pass"] is False
    assert report["new_fp_ids"] == []
    assert report["fixed_fp_ids"] == ["N12"]
    assert report["new_none_dir_ids"] == ["N02"]


# ---------- 批注兜底 ----------


def test_annotation_prompt_fit_probe() -> None:
    fit = af.prompt_fit_probe()
    assert fit["all_dialog_in_fitted"] is True
    assert fit["all_schema_in_fitted"] is True
    assert fit["all_risk_dir_in_fitted"] is True
    assert len(fit["windows"]) == 4
    assert [row["window"] for row in fit["windows"]] == ["normal", "media", "reported", "direct"]


def test_annotation_windows_and_check_explain_only() -> None:
    assert [w["name"] for w in af.WINDOWS] == ["normal", "media", "reported", "direct"]
    lines, win, clue = af.window_payload(af.WINDOWS[0])
    assert [item["idx"] for item in lines] == [1, 2]
    assert win["risk_dir"] == "none" and clue["risk_dir"] == "none"
    good = {"risk_dir": "assault", "lines": [{"risk": "assault"}, {"risk": "assault"}], "summary": {"risk_types": ["assault"]}}
    assert af.check_explain_only(good)["ok"] is True
    wrong_line = {"risk_dir": "assault", "lines": [{"risk": "suicide"}], "summary": {"risk_types": ["assault"]}}
    assert af.check_explain_only(wrong_line)["ok"] is False
    wrong_types = {"risk_dir": "assault", "lines": [{"risk": "assault"}], "summary": {"risk_types": ["assault", "suicide"]}}
    assert af.check_explain_only(wrong_types)["ok"] is False
    none_case = {"risk_dir": "none", "lines": [{"risk": "none"}], "summary": {"risk_types": []}}
    assert af.check_explain_only(none_case)["ok"] is True


def test_annotation_fake_clients() -> None:
    with pytest.raises(LLMError):
        af.FailingClient().chat_json([{"role": "user", "content": "x"}])
    raw = af.InvalidClient().chat_json([{"role": "user", "content": "x"}])
    assert raw == {"lines": [], "summary": {}}
    assert isinstance(af.FailingClient().model, str) and af.FailingClient().model


def test_annotation_summarize_checks_and_both_fail() -> None:
    runs: List[Dict[str, Any]] = []
    for window in af.WINDOWS:
        for mode in af.MODES:
            base = {
                "window": window["name"],
                "mode": mode,
                "risk_dir": window["risk_dir"],
                "status": da.STATUS_READY,
                "valid": True,
                "ai_unavailable": False,
                "error": "",
                "model": {"name": "x", "latency_ms": 100.0},
                "model_name": "qwen2.5-7b-instruct-awq" if mode == "7b_only" else "qwen3-4b-awq",
                "fallback": False,
                "latency_ms": 100.0,
                "lines": [{"risk": window["risk_dir"]}],
                "summary": {"risk_types": [window["risk_dir"]] if window["risk_dir"] in da.RISK_TYPES else []},
            }
            if mode == "both_fail":
                base.update({"status": da.STATUS_FAILED, "valid": False, "lines": [], "summary": {}, "error": "primary(7B): x; fallback(4B): y", "ai_unavailable": True})
            if mode in ("forced_fail", "forced_invalid", "both_fail", "fallback"):
                if mode != "both_fail":
                    if window["name"] == "normal" and mode == "fallback":
                        base.update({"fallback": True, "model_name": "qwen3-4b-awq", "model": {"name": "qwen3-4b-awq", "fallback": True, "latency_ms": 120.0}})
                    elif mode in ("forced_fail", "forced_invalid"):
                        base.update({"fallback": True, "model_name": "qwen3-4b-awq", "model": {"name": "qwen3-4b-awq", "fallback": True, "latency_ms": 120.0}})
            base["explain_only"] = af.check_explain_only(base)
            runs.append(base)
    summary = af.summarize_runs(runs)
    assert summary["verdict"] == "PASS"
    assert summary["checks"]["fallback_legal_rate_100"]["pass"] is True
    assert summary["natural_fallback_windows"] == ["normal"]
    assert summary["checks"]["forced_fail_fallback_success"]["value"] == 1.0
    assert summary["checks"]["forced_invalid_fallback_success"]["value"] == 1.0
    assert summary["checks"]["both_fail_no_fabrication"]["pass"] is True
    assert summary["checks"]["explain_only_enforced"]["pass"] is True


# ---------- CLI dry-run / 产品代码只读 ----------


def test_cli_dry_runs_do_not_touch_product_code(tmp_path: Path) -> None:
    before_hashes = _product_hashes()
    ab_out = tmp_path / "ab.json"
    proc = _run_cli(AB_SCRIPT, ["--dry-run", "--out", str(ab_out), "--system-mode", "compact"])
    assert proc.returncode == 0, proc.stderr[-500:]
    ab_doc = json.loads(ab_out.read_text(encoding="utf-8"))
    assert ab_doc["dry_run"] is True and len(ab_doc["rows"]) == 110
    assert ab_doc["prompt_fit_probe"]["compact"]["all_target_in_fitted"] is True
    assert ab_doc["prompt_fit_probe"]["production"]["all_target_in_fitted"] is True

    fp_out = tmp_path / "fp.json"
    proc = _run_cli(FP_SCRIPT, ["run", "--dry-run", "--out", str(fp_out), "--label", "qa-test"])
    assert proc.returncode == 0, proc.stderr[-500:]
    fp_doc = json.loads(fp_out.read_text(encoding="utf-8"))
    assert fp_doc["dry_run"] is True
    assert fp_doc["dataset"]["cases"] == 110
    assert fp_doc["config_summary"]["grading_mode"] == "context"
    assert fp_doc["config_summary"]["fit_mode"] == "auto"

    anno_out = tmp_path / "anno.json"
    proc = _run_cli(ANNO_SCRIPT, ["--dry-run", "--out", str(anno_out)])
    assert proc.returncode == 0, proc.stderr[-500:]
    anno_doc = json.loads(anno_out.read_text(encoding="utf-8"))
    assert anno_doc["dry_run"] is True
    assert anno_doc["prompt_fit"]["all_dialog_in_fitted"] is True
    assert _product_hashes() == before_hashes


def test_false_positive_compare_cli(tmp_path: Path) -> None:
    before_path = tmp_path / "b.json"
    after_path = tmp_path / "a.json"
    out_path = tmp_path / "cmp.json"
    before_path.write_text(json.dumps(_synthetic_run("before", 12, 1, 1.0), ensure_ascii=False), encoding="utf-8")
    after_path.write_text(json.dumps(_synthetic_run("after", 6, 0, 1.0), ensure_ascii=False), encoding="utf-8")
    proc = _run_cli(FP_SCRIPT, ["compare", "--before", str(before_path), "--after", str(after_path), "--ab-json", str(tmp_path / "none.json"), "--out", str(out_path)])
    assert proc.returncode == 0, proc.stderr[-500:]
    doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert doc["schema"] == "false_positive.v1"
    assert doc["verdict"] == "PASS"
    assert doc["checks"]["normal_boundary_fp_l1l2"]["pass"] is True
