# -*- coding: utf-8 -*-
"""QA 脚本报告回归：merge 场景未运行时标 SKIP，不得误报 FAIL（2026-12-19）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("ppt13_acceptance", ROOT / "scripts" / "eval" / "ppt13_acceptance.py")
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _merge_run(key: str) -> Dict[str, Any]:
    return {
        "key": key,
        "summary": {
            "clues_onscreen": 1,
            "clues_total": 5,
            "suppressed_count": 4,
            "onscreen_singles": 0,
            "merged_count": 1,
            "merged_from_n": 4,
            "merged_level": 1,
            "merged_level_before": 1,
            "direct_single_level": 1,
            "all_clues": [],
            "merged_from": [],
        },
    }


def test_missing_merge_runs_are_skipped_not_failed() -> None:
    res = _MOD.evaluate_merge([], {}, "gate")
    assert res["passed"] is True
    skipped = [c for c in res["checks"] if c.get("skipped")]
    assert len(skipped) == len(_MOD.MERGE_GATE_PACKS) * 2
    assert all(c["pass"] is True for c in skipped)
    assert len(res["skipped"]) == len(skipped)
    info_skipped = [c for c in res["info_checks"] if c.get("skipped")]
    assert len(info_skipped) == len(_MOD.MERGE_INFO_PACKS) * 2


def test_present_merge_run_still_pass_fail_evaluated() -> None:
    runs: List[Dict[str, Any]] = [_merge_run("demo_fixed__merged_dialogue__merge")]
    res = _MOD.evaluate_merge(runs, {}, "gate")
    item = next(c for c in res["checks"] if c["id"].startswith("demo_fixed / 合并对话·四句短窗"))
    assert item["pass"] is True and not item.get("skipped")
    # demo_fixed 八句全量仍未运行 → 只标 SKIP；整体不应因缺项 FAIL
    assert res["passed"] is True
    assert any(c["id"].startswith("demo_fixed / 合并对话·八句全量") and c.get("skipped") for c in res["checks"])


def test_missing_run_not_met_rendering_marks_not_run(tmp_path: Path) -> None:
    """未运行的 merge 行渲染为 SKIP，而不是 FAIL。"""
    meta = {"generated_at": "2026-12-19T00:00:00+08:00", "mode": "gate", "run_dir": ".",
            "code_state": {}, "fixtures_manifest": "manifest.json", "app_root": "."}
    matrix = {"rows": [{
        "kind": "merge", "fixture": "merged_dialogue_full", "label": "合并对话·八句全量（28.17s）",
        "pack": "demo_fixed", "not_run": True, "pass_code": None, "pass_fallback": None,
        "actual": {}, "expected_code": {}, "expected_fallback": "", "run_key": "k", "error": "",
    }], "live": {}}
    gate = {"checks": [{"group": "B1-合并", "id": "demo_fixed / 合并对话·八句全量（28.17s）",
                         "pass": True, "skipped": True, "expected": "x", "actual": {"not_run": True}}],
            "passed": True, "skipped": ["demo_fixed / 合并对话·八句全量（28.17s）"]}
    fallback = {"checks": [], "passed": None, "cut_checks": []}
    baseline = {"available": False, "items": [], "unchanged": None, "baseline": None}
    out = tmp_path / "matrix.md"
    _MOD.write_matrix_md(out, meta, matrix, gate, fallback, baseline, {})
    md = out.read_text(encoding="utf-8")
    assert "| demo_fixed | 合并对话·八句全量（28.17s）" in md
    assert "SKIP" in md
    assert "[SKIP] **B1-合并 / demo_fixed / 合并对话·八句全量（28.17s）**" in md
