# -*- coding: utf-8 -*-
"""AI-QA 一致性回放 / 并发压测 核心契约测试（离线，不联网、不起端口）。

任务书：plan/AI-QA-一致性与压测-任务书-2026-12-18.md §1/§2/§3
- 120 条用例集契约（100 回归 + 20 新话术，字段/覆盖/唯一性）；
- 四要素归一化与一致性比较（level/risk_dir/reason_standard/evidence_quote）；
- 严格一致率/三可比路径/legacy 单列 的计算口径；
- 配置隔离（临时 sqlite/media、服务关闭、限流=0、WSCF_* 不指向宿主环境）；
- LLM 桩三类 schema 与录制/合成证据；
- 压测脚本纯函数（百分位/队列指标归一/探测/比例分配）；
- 真实产品入口冒烟 1 条（rules_only：FastAPI TestClient -> /v1/ingest -> pipeline -> sqlite）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPLAY_PATH = ROOT / "scripts" / "eval" / "replay_consistency.py"
LOAD_PATH = ROOT / "scripts" / "load" / "load_test.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


replay = _load_module("replay_consistency_under_test", REPLAY_PATH)
loadtest = _load_module("load_test_under_test", LOAD_PATH)


def _result(**overrides):
    base = {
        "clue_id": "C-1",
        "no_clue": False,
        "level": "L2",
        "risk_dir": "assault",
        "risk_dirs": ["assault"],
        "reason_standard": "第一人称/现场直接人身威胁",
        "evidence_quote": "弄死你",
        "degraded_reason": [],
        "capabilities": {"llm": True},
        "rules_only": False,
        "policy_version": "v3-2026-12-18",
    }
    base.update(overrides)
    return base


def _no_clue(**overrides):
    base = _result(no_clue=True, level="none", risk_dir="none", risk_dirs=[], reason_standard="", evidence_quote="", clue_id=None)
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 120 条用例集契约
# ---------------------------------------------------------------------------


def test_case_set_contract_100_regression_plus_20_extra():
    cases, meta = replay.load_cases()
    assert len(cases) == 120
    assert meta["regression_count"] == 100
    assert meta["extra_count"] == 20
    assert replay.validate_cases(cases) == []
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)) == 120
    regression_texts = {case["text"] for case in cases if case["source"] == "regression"}
    extra_texts = {case["text"] for case in cases if case["source"] == "extra"}
    assert len(regression_texts) == 100 and len(extra_texts) == 20
    assert not (regression_texts & extra_texts)


def test_extra_cases_cover_required_categories():
    cases, _ = replay.load_cases()
    extra = [case for case in cases if case["source"] == "extra"]
    for name, rule in replay.EXTRA_COVERAGE_RULES.items():
        assert any(rule(case) for case in extra), "新话术缺少覆盖：%s" % name
    for case in extra:
        for field in replay.REQUIRED_CASE_FIELDS:
            assert field in case, (case.get("id"), field)
        assert isinstance(case["context_prev"], list)


def test_validate_cases_reports_duplicates_and_bad_values():
    cases, _ = replay.load_cases()
    broken = [dict(item) for item in cases[:3]]
    broken[1]["id"] = broken[0]["id"]
    broken[2]["expect_level"] = "L9"
    problems = replay.validate_cases(broken)
    assert any("重复" in item for item in problems)
    assert any("expect_level" in item for item in problems)


# ---------------------------------------------------------------------------
# 归一化 / 四要素比较
# ---------------------------------------------------------------------------


def test_normalize_level_and_risk_dir():
    assert replay.normalize_level(1) == "L1"
    assert replay.normalize_level("L3") == "L3"
    assert replay.normalize_level(None) == "none"
    assert replay.normalize_level("bogus") == "none"
    assert replay.normalize_risk_dir("assault") == "assault"
    assert replay.normalize_risk_dir("ASSAULT") == "assault"
    assert replay.normalize_risk_dir("bogus") == "none"
    assert replay.normalize_risk_dir(None) == "none"


def test_normalize_result_prefers_explain_risk_dirs_and_falls_back():
    clue = {
        "clue_id": "C-9",
        "level": 1,
        "risk_dir": "none",
        "explain": {
            "risk_dirs": ["assault", "danger"],
            "reason_standard": " 第一人称/现场直接人身威胁 ",
            "evidence_quote": "捅死你",
            "degraded_reason": ["ASR 未启用"],
            "capabilities": {"llm": True, "asr": False},
            "policy_version": "v3-2026-12-18",
        },
    }
    result = replay.normalize_result(clue)
    assert result["no_clue"] is False
    assert result["level"] == "L1"
    assert result["risk_dir"] == "assault"
    assert result["risk_dirs"] == ["assault", "danger"]
    assert result["reason_standard"] == "第一人称/现场直接人身威胁"
    assert result["policy_version"] == "v3-2026-12-18"
    fallback = replay.normalize_result({"level": 2, "risk_dir": "suicide", "explain": {}})
    assert fallback["risk_dir"] == "suicide"
    assert fallback["reason_standard"] == ""
    empty = replay.normalize_result(None)
    assert empty["no_clue"] is True and empty["level"] == "none"


def test_compare_identical_paths_strict_consistent_with_allowed_diff():
    results = {path: _result() for path in replay.PATHS}
    results["rules_only"] = _result(
        degraded_reason=["LLM 关闭"], capabilities={"llm": False}, rules_only=True
    )
    comparison = replay.compare_path_results(results)
    assert comparison["strict_consistent"] is True
    assert comparison["field_diffs"] == []
    assert comparison["allowed_diffs"], "capabilities/degraded 差异应登记为允许差异"
    assert {item["field"] for item in comparison["allowed_diffs"]} <= {"degraded_reason", "capabilities"}


def test_level_mismatch_is_real_diff():
    results = {path: _result() for path in replay.PATHS}
    results["legacy"] = _result(level="L3")
    comparison = replay.compare_path_results(results)
    assert comparison["strict_consistent"] is False
    fields = {(diff["left"], diff["right"], diff["field"]) for diff in comparison["field_diffs"]}
    assert ("text", "legacy", "level") in fields or ("legacy", "text", "level") in fields
    assert "legacy 口径差" in comparison["reasons"] or "等级差（legacy）" in comparison["reasons"]
    assert comparison["unexplained"]


def test_rules_only_clue_missing_is_explainable_but_quote_diff_is_not():
    results = {path: _result() for path in replay.PATHS}
    results["rules_only"] = _no_clue(rules_only=True)
    comparison = replay.compare_path_results(results)
    assert all(replay.classify_diff(diff) == replay.EXPLAINABLE_RULES_ONLY for diff in comparison["unexplained"] + comparison["field_diffs"])
    assert comparison["unexplained"] == []
    assert comparison["explainable"] is True
    quote_diff = {path: _result() for path in replay.PATHS}
    quote_diff["rules_only"] = _result(evidence_quote="捅死你", rules_only=True)
    comparison2 = replay.compare_path_results(quote_diff)
    assert comparison2["explainable"] is False
    assert any("引用差" in reason for reason in comparison2["reasons"])


def test_missing_field_is_not_treated_as_equal():
    results = {path: _result() for path in replay.PATHS}
    results["legacy"] = _result(reason_standard="", evidence_quote="")
    comparison = replay.compare_path_results(results)
    assert comparison["strict_consistent"] is False
    fields = {diff["field"] for diff in comparison["field_diffs"]}
    assert {"reason_standard", "evidence_quote"} <= fields


# ---------------------------------------------------------------------------
# 指标计算（严格/三可比/legacy 单列）
# ---------------------------------------------------------------------------


def _case_row(case_id, path_results):
    paths = {path: path_results.get(path, _result()) for path in replay.PATHS}
    return {"id": case_id, "comparison": replay.compare_path_results(paths), "paths": paths}


def test_compute_metrics_strict_three_paths_and_legacy_section():
    identical = _case_row("C1", {})
    rules_only_diff = _case_row("C2", {"rules_only": _no_clue(rules_only=True)})
    legacy_diff = _case_row(
        "C3", {"legacy": _result(reason_standard="", evidence_quote="")}
    )
    metrics = replay.compute_metrics([identical, rules_only_diff, legacy_diff])
    assert metrics["cases_total"] == 3
    assert metrics["strict_all_paths"]["consistent"] == 1
    assert metrics["strict_three_paths"]["consistent"] == 2
    # rules_only 无 clue 时 level/risk_dir 也随之为 none，核心字段同样不一致（不能当一致）。
    assert metrics["three_paths_core_fields"]["consistent"] == 2
    assert metrics["pair_rates"]["text~legacy"]["mismatched"] == 1
    # C2 的 rules_only 差异也算「涉及 legacy 的对」（legacy~rules_only），故为 2；legacy 差异单列不参与三路径率。
    assert metrics["legacy"]["differs_from_text_audio_rules"] == 2
    assert metrics["explainable_difference_cases"] == 1
    assert metrics["unexplained_cases"] == 1
    assert metrics["strict_all_paths"]["rate"] == round(1 / 3, 6)


def test_build_report_schema_and_code_provenance():
    cases, case_meta = replay.load_cases()
    cases = cases[:2]

    class Args:
        limit = 2
        label = "pytest"
        recorded = ""

    path_results = {
        path: {str(case["id"]): _result() for case in cases} for path in replay.PATHS
    }
    path_meta = {path: {"path": path, "cases": len(cases), "with_clue": len(cases), "errors": 0} for path in replay.PATHS}
    report = replay.build_report(cases, path_results, path_meta, case_meta, Args())
    assert report["schema"] == replay.SCHEMA
    assert report["meta"]["stub_boundary"]
    assert report["meta"]["flush_policy"]
    assert report["meta"]["code_provenance"]["generated_at"]
    assert "app/pipeline.py" in report["meta"]["code_provenance"]["files"]
    assert report["metrics"]["strict_all_paths"]["consistent"] == 2
    serialized = json.loads(json.dumps(report, ensure_ascii=False))
    assert serialized["cases"][0]["paths"]["text"]["level"] == "L2"


# ---------------------------------------------------------------------------
# 配置隔离
# ---------------------------------------------------------------------------


def test_build_config_is_isolated_per_path(tmp_path: Path):
    for path_name in replay.PATHS:
        config = replay.build_config(tmp_path, path_name)
        db_path = Path(config["db"]["path"])
        media_path = Path(config["media"]["root"])
        assert str(db_path).startswith(str(tmp_path))
        assert str(media_path).startswith(str(tmp_path))
        assert config["db"]["backend"] == "sqlite"
        assert config["server"]["ingest_rate_limit"] == 0
        assert config["push"]["enabled"] is False
        assert config["grading"]["queue"]["enabled"] is False
        disabled = set(config["services"]["disabled"])
        assert {"emotion", "vector", "kws", "aed"} <= disabled
        assert ("llm" in disabled) is (path_name == "rules_only")
        if path_name == "legacy":
            # 主口径：services.mode=legacy + grading.mode=context（与 A 的 test_decision_paths 一致）
            assert config["grading"]["mode"] == "context"
            assert config["services"]["mode"] == "legacy"
        else:
            assert config["grading"]["mode"] == "context"
            assert config["services"]["mode"] == "split"
    # per_utterance 只作为补充观察路径保留，不在主四路径里
    assert replay.PER_UTTERANCE_PATH not in replay.PATHS
    assert replay.PATH_SPECS[replay.PER_UTTERANCE_PATH]["grading_mode"] == "per_utterance"
    config_path = replay.write_config_file(replay.build_config(tmp_path, "text"), tmp_path / "c.yaml")
    assert config_path.is_file()


def test_build_env_and_clear_isolation(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("WSCF_DB_PATH", "/prod/wscf.db")
    monkeypatch.setenv("WSCF_SERVICE_MODE", "legacy")
    env = replay.build_env(tmp_path / "config.yaml", tmp_path / "runtime.yaml")
    assert env["WSCF_CONFIG"] == str(tmp_path / "config.yaml")
    assert env["WSCF_AUTH_DISABLED"] == "1"
    # legacy 主路径额外注入 WSCF_SERVICE_MODE=legacy；其它路径不注入
    legacy_env = replay.build_env(tmp_path / "config.yaml", tmp_path / "runtime.yaml", "legacy")
    assert legacy_env["WSCF_SERVICE_MODE"] == "legacy"
    text_env = replay.build_env(tmp_path / "config.yaml", tmp_path / "runtime.yaml", "text")
    assert "WSCF_SERVICE_MODE" not in text_env
    replay.clear_isolation_env()
    assert "WSCF_DB_PATH" not in os.environ
    assert "WSCF_SERVICE_MODE" not in os.environ
    replay.apply_env(env)
    assert os.environ["WSCF_CONFIG"] == str(tmp_path / "config.yaml")
    replay.clear_isolation_env()


# ---------------------------------------------------------------------------
# LLM 桩 / 证据
# ---------------------------------------------------------------------------


def test_stub_payload_dispatch_by_schema_hint():
    evidence = {"semantic": "real_risk", "risk_dir": "assault", "quote": "弄死你", "reason": "威胁", "confidence": 0.9}
    context = replay.stub_review_payload(evidence, "schema: semantic/risk_dir/plan")
    assert context["semantic"] == "real_risk" and context["evidence_quote"] == "弄死你"
    shadow = replay.stub_review_payload(evidence, "in_scope|scene_kind|semantic")
    assert shadow["in_scope"] == "in_scope" and shadow["semantic"] == "real_risk"
    vote = replay.stub_review_payload(evidence, "decision|support|oppose|abstain")
    assert vote["decision"] == "support" and vote["risk_dir"] == "assault"
    oppose = replay.stub_review_payload({"semantic": "reported"}, "decision")
    assert oppose["decision"] == "oppose"


def test_case_evidence_recorded_vs_synthetic():
    case = {"id": "R01", "text": "再过来我捅死你", "expected": "real_risk", "expect_level": "L1", "note": "威胁"}
    synthetic = replay.case_evidence(case)
    assert synthetic["a"]["semantic"] == "real_risk"
    assert synthetic["a"]["quote"]
    assert synthetic["a"]["quote"] in case["text"]
    recorded = replay.case_evidence(
        case, {"a": {"semantic": "real_risk", "risk_dir": "assault", "quote": "捅死你"}, "b": {"semantic": "reported", "risk_dir": "none"}}
    )
    assert recorded["a"]["semantic"] == "real_risk"
    assert recorded["a"]["risk_dir"] == "assault"
    assert recorded["b"]["semantic"] == "reported"
    # 模型引用统一归一：录制里的整句引用不会改变 evidence_quote 口径
    full_sentence = replay.case_evidence(
        case, {"a": {"semantic": "real_risk", "risk_dir": "assault", "quote": case["text"]}}
    )
    assert full_sentence["a"]["quote"] == replay.canonical_model_quote(case["text"])
    assert full_sentence["a"]["quote"] in case["text"]


def test_canonical_model_quote_prefers_direct_and_terms():
    # 词表命中词优先于整句
    assert replay.canonical_model_quote("再过来我捅死你") == "捅死你"
    # 无命中词时回退整句原文（供 rules-only 侧使用同一引用）
    text = "刀在我手里，谁敢过来"
    assert replay.canonical_model_quote(text) == text


def test_policy_version_audit_flags_missing_and_passes_complete():
    ok_rows = [
        {"id": "R01", "paths": {path: _result() for path in replay.PATHS}},
    ]
    audit = replay.policy_version_audit(ok_rows)
    assert audit["ok"] is True
    assert audit["clues_total"] == 4 and audit["missing_count"] == 0
    missing = {path: _result() for path in replay.PATHS}
    missing["legacy"] = _result(policy_version="")
    broken_rows = [{"id": "R02", "paths": missing}]
    broken = replay.policy_version_audit(broken_rows)
    assert broken["ok"] is False
    assert broken["missing"] == [{"id": "R02", "path": "legacy", "clue_id": "C-1"}]


def test_rules_only_reason_diff_explainable_only_when_dir_also_differs():
    # 方向也不同：理由差可解释（都是无模型证据导致）
    dir_diff = {path: _result() for path in replay.PATHS}
    dir_diff["rules_only"] = _result(risk_dir="assault", reason_standard="第一人称/现场直接人身威胁")
    base = {path: _result() for path in replay.PATHS}
    base["text"] = _result(risk_dir="self_harm", reason_standard="明确自伤意图")
    base["audio"] = _result(risk_dir="self_harm", reason_standard="明确自伤意图")
    base["legacy"] = _result(risk_dir="self_harm", reason_standard="明确自伤意图")
    comparison = replay.compare_path_results(base)
    assert comparison["strict_consistent"] is False
    assert comparison["unexplained"] == []
    # 方向相同但理由不同：真实口径差异，不可解释
    same_dir = {path: _result() for path in replay.PATHS}
    same_dir["rules_only"] = _result(reason_standard="另一套理由")
    comparison2 = replay.compare_path_results(same_dir)
    assert comparison2["unexplained"]
    assert any("理由差" in str(diff.get("reason")) for diff in comparison2["unexplained"])


# ---------------------------------------------------------------------------
# 线索读取 / 目标选择
# ---------------------------------------------------------------------------


def _make_clues_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE clues (clue_id TEXT PRIMARY KEY, node_id TEXT, ts INTEGER, level INTEGER, "
        "risk_dir TEXT, event_ids TEXT, explain TEXT)"
    )
    rows = [
        ("C-2", "n1", 100, 2, "assault", json.dumps(["e-2"]), json.dumps({"raw_text": "第二句"})),
        ("C-1", "n1", 100, 1, "assault", json.dumps(["e-1"]), json.dumps({"raw_text": "第一句"})),
        ("C-3", "n2", 200, 3, "none", json.dumps(["e-3"]), json.dumps({"raw_text": "第三句"})),
    ]
    connection.executemany("INSERT INTO clues VALUES (?,?,?,?,?,?,?)", rows)
    connection.commit()
    connection.close()


def test_read_clues_and_select_target_clue(tmp_path: Path):
    db = tmp_path / "clues.db"
    _make_clues_db(db)
    rows = replay.read_clues(db)
    assert len(rows) == 3
    rows_n1 = replay.read_clues(db, node_id="n1")
    assert len(rows_n1) == 2
    assert replay.select_target_clue(rows, event_id="e-2")["clue_id"] == "C-2"
    assert replay.select_target_clue(rows, text="第三句")["clue_id"] == "C-3"
    assert replay.select_target_clue(rows, event_id="missing", text="missing") is None


def test_read_clues_missing_db_returns_empty(tmp_path: Path):
    assert replay.read_clues(tmp_path / "nope.db") == []


# ---------------------------------------------------------------------------
# 压测脚本纯函数
# ---------------------------------------------------------------------------


def test_percentile_nearest_rank():
    values = [float(item) for item in range(1, 101)]
    assert loadtest.percentile([], 50) is None
    assert loadtest.percentile(values, 50) == 50.0
    assert loadtest.percentile(values, 95) == 95.0
    assert loadtest.percentile(values, 100) == 100.0
    assert loadtest.percentile([4.0, 1.0, 3.0, 2.0], 50) == 2.0
    summary = loadtest.latency_summary([1.0, 2.0, 3.0])
    assert summary["p50"] == 2.0 and summary["samples"] == 3


def test_queue_metrics_unavailable_is_not_zero():
    class Dummy:
        pass

    detected = loadtest.detect_queue_metrics(Dummy())
    assert detected["available"] is False
    assert detected["reason"]
    normalized = loadtest.normalize_queue_metrics({})
    assert normalized["queued"] == "unavailable"
    assert normalized["dropped_l3"] == "unavailable"
    assert normalized["l1_l2_lost"] == "unavailable"


def test_queue_metrics_from_stub_are_normalized():
    class QueueStub:
        def get_metrics(self):
            return {"enabled": True, "queued": 3, "dropped_l3": 2, "l1_l2_lost": 0}

    class Holder:
        grading_queue = QueueStub()

    detected = loadtest.detect_queue_metrics(Holder())
    assert detected["available"] is True
    normalized = loadtest.normalize_queue_metrics(detected["metrics"])
    assert normalized["queued"] == 3
    assert normalized["dropped_l3"] == 2


def test_class_for_index_mix_and_code_provenance():
    classes = [loadtest.class_for_index(index) for index in range(10)]
    assert classes.count("L1") == 2
    assert classes.count("L2") == 3
    assert classes.count("L3") == 5
    provenance = loadtest.code_provenance()
    assert provenance["generated_at"]
    assert "app/grading_queue.py" in provenance["files"]
    assert isinstance(provenance["files"]["app/grading_queue.py"]["sha256"], str)


# ---------------------------------------------------------------------------
# 真实产品入口冒烟（离线、进程内、单条 rules_only）
# ---------------------------------------------------------------------------


def test_replay_engine_smoke_real_pipeline(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_env = dict(os.environ)
    cases, _ = replay.load_cases()
    smoke = [case for case in cases if case["id"] == "R21"][:1]  # 「救命！他拿刀捅我」硬信号
    try:
        results, meta = replay.run_path("rules_only", smoke, tmp_path / "smoke", {})
    finally:
        replay.uninstall_llm_stub()
        os.environ.clear()
        os.environ.update(saved_env)
    assert meta["errors"] == 0
    result = results[smoke[0]["id"]]
    assert result.get("response_status") in (200, 201)
    assert result.get("no_clue") is False
    assert result["level"] in ("L1", "L2", "L3")
    assert result["reason_standard"]
    assert result["rules_only"] is True
    db = Path(meta["db_path"])
    assert db.is_file()
    assert str(db).startswith(str(tmp_path))
