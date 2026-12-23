
# -*- coding: utf-8 -*-
"""判级选源评测测试：评测集契约 / 规则与主判回放 / 指标数学 / 选源建议 / CLI 集成。

覆盖 plan/AI-QA-判级评测-任务书-2026-12-16.md 的验收口径：
- 评测集：100 条回归（risk 30 / nonrisk 50 / ambiguous 20）+ 10 条演示台词，
  id 全局唯一、text 非空、expected/expect_level/expect_risk_dir 枚举合法，
  risk 样本 expect_risk_dir != none，nonrisk/ambiguous == none，validate_dataset 无问题；
- 回放内核 scripts/eval/grading_replay.py：rules_verdict 纯函数/确定性/枚举合法
  （含收口后新增的 risk_dir/risk_dirs/risk_ambiguous/risk_scores/rule_source_dir/
  direction_legacy），load_recorded（2026-12-08 真实 7B/4B 输出）覆盖全部回归 id，
  recorded_outputs 取到 a/b，model_verdict_from_outputs 默认等级取记录值
  （level_origin=recorded）；
- 单条/批量：evaluate_case truth 字段、evaluate_dataset(limit=N) 只回 N 条；
- 指标数学：level_metrics / confusion_matrix 用手工构造的最小 row dict 验算（含除零）；
- 选源：recommend_priority / resolve_direction / resolve_outcome / legacy_outcome /
  simulate_direction 契约；冲突统计只认「双方方向都非 none 且不同、主判等级存在」的
  resolver 真正触发用例（与 pipeline 同口径）；
- CLI（subprocess + sys.executable + tmp_path）：--limit / --dry-run / 错误码 / 全量默认跑；
  输出一律 --out 到 tmp_path，绝不写仓库内 data/eval；
- 不碰产品代码：跑 CLI 前后 app/*.py 的 sha256 不变；
- 回归报告 scripts/eval/regression_report.py 尚未合并时 skip（pytest.importorskip）。

全部用例离线、确定性：不调 LLM、不连数据库、不写仓库内文件。
"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from app import grading_context as gc
from app import threat_lexicon as tx
from scripts.eval import grading_replay as gr
from scripts.eval import source_priority as sp

ROOT = Path(gr.ROOT)
SCRIPT = ROOT / "scripts" / "eval" / "source_priority.py"
RECORDED_PATH = Path(gr.DEFAULT_RECORDED)
ARTIFACT_PATH = ROOT / "data" / "eval" / "source_priority.json"

#: 产品代码指纹清单（任务书 §2「不碰产品代码」）。
PRODUCT_FILES = (
    "app/grading.py",
    "app/grading_context.py",
    "app/pipeline.py",
    "app/threat_lexicon.py",
    "app/config.py",
)

LEVEL_NAMES = set(gr.LEVEL_NAMES.values())
VALID_EXPECTED = {
    gc.SEMANTIC_REAL_RISK,
    gc.SEMANTIC_UNCERTAIN,
    gc.SEMANTIC_REPORTED,
    gc.SEMANTIC_FICTION,
    gc.SEMANTIC_JOKE,
    gc.SEMANTIC_TEST,
}
PRIORITY_DIRS = tuple(sp.PRIORITY_DIRS)


# ---------- fixtures ----------


@pytest.fixture(scope="module")
def payload() -> Dict[str, Any]:
    return gr.load_dataset()


@pytest.fixture(scope="module")
def recorded() -> Dict[str, Any]:
    return gr.load_recorded()


@pytest.fixture(scope="module")
def rows(payload: Dict[str, Any], recorded: Dict[str, Any]) -> List[Dict[str, Any]]:
    """全量 100 条回归行（规则 + 主判记录回放）。"""
    evaluated, _ = gr.evaluate_dataset(payload, recorded=recorded)
    return evaluated


# ---------- helpers ----------


def _run_cli(*args: str, out: Optional[Path] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """跑一次真实 CLI（子进程）；输出路径必须落在 tmp_path，绝不写仓库。"""
    command = [sys.executable, str(SCRIPT), *args]
    if out is not None:
        command += ["--out", str(out)]
    return subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_artifact_json(path: Path) -> Dict[str, Any]:
    """只读已生成的数据产物；共享工作区里可能正被重写，短暂重试避免读到半截 JSON。"""
    last_error: Optional[Exception] = None
    for _ in range(5):
        try:
            return _read_json(path)
        except (OSError, ValueError) as exc:  # JSONDecodeError 是 ValueError 子类
            last_error = exc
            time.sleep(0.05)
    raise AssertionError("数据产物无法解析：%s（%s）" % (path, last_error))


def _sha256(relative: str) -> str:
    return gr.sha256_file(str(ROOT / relative))


def _make_row(
    row_id: str,
    *,
    kind: str,
    expect_level: str,
    expect_risk_dir: str,
    rule_level: str,
    rule_dir: str,
    expected: str = "uncertain",
    model_level: Optional[str] = None,
    model_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """构造指标层消费的最小 row dict（与 evaluate_case 返回结构同口径）。"""
    row: Dict[str, Any] = {
        "id": row_id,
        "kind": kind,
        "expected": expected,
        "expect_level": expect_level,
        "expect_risk_dir": expect_risk_dir,
        "rule": {"level_name": rule_level, "risk_dir": rule_dir},
        "model": None,
    }
    if model_level is not None:
        row["model"] = {"level_name": model_level, "risk_dir": model_dir or "none"}
    return row


def _synthetic_rows() -> List[Dict[str, Any]]:
    """6 条最小样本：3 风险（L1/L2/L3）+ 3 正常/边界（none），覆盖各指标分子分母。

    规则路预测：r1=L1/assault, r2=L1/none, r3=L3/danger, n1=L2/none, n2=none/assault,
    n3=L1/suicide（无 model 字段 → 模型路一律 none）。
    """
    return [
        _make_row("r1", kind="risk", expect_level="L1", expect_risk_dir="assault",
                  rule_level="L1", rule_dir="assault", expected="real_risk"),
        _make_row("r2", kind="risk", expect_level="L2", expect_risk_dir="suicide",
                  rule_level="L1", rule_dir="none", expected="real_risk"),
        _make_row("r3", kind="risk", expect_level="L3", expect_risk_dir="danger",
                  rule_level="L3", rule_dir="danger", expected="real_risk"),
        _make_row("n1", kind="nonrisk", expect_level="none", expect_risk_dir="none",
                  rule_level="L2", rule_dir="none"),
        _make_row("n2", kind="ambiguous", expect_level="none", expect_risk_dir="none",
                  rule_level="none", rule_dir="assault"),
        _make_row("n3", kind="nonrisk", expect_level="none", expect_risk_dir="none",
                  rule_level="L1", rule_dir="suicide"),
    ]


# ---------- 1. 评测集契约 ----------


class TestDatasetContract:
    def test_counts_and_validation(self, payload: Dict[str, Any]) -> None:
        cases = payload["cases"]
        demo_cases = payload["demo_cases"]
        assert len(cases) == 100
        assert len(demo_cases) == 10
        kinds: Dict[str, int] = {}
        for case in cases:
            kinds[case["kind"]] = kinds.get(case["kind"], 0) + 1
        assert kinds == {"risk": 30, "nonrisk": 50, "ambiguous": 20}
        assert {case["kind"] for case in demo_cases} == {"demo"}
        # validate_dataset 与 CLI 共用同一份契约：返回空列表即通过。
        assert gr.validate_dataset(payload) == []
        # 反向自检：坏数据必须被识别（防止校验函数变成恒真）。
        assert gr.validate_dataset({"cases": [], "demo_cases": []}) != []

    def test_case_fields_are_well_formed(self, payload: Dict[str, Any]) -> None:
        cases = list(payload["cases"]) + list(payload["demo_cases"])
        ids = [str(case["id"]) for case in cases]
        assert len(ids) == len(set(ids)), "用例 id 必须全局唯一"
        for case in cases:
            cid = case["id"]
            assert str(case["text"]).strip(), "%s text 不得为空" % cid
            assert case["expected"] in VALID_EXPECTED, cid
            assert case["expect_level"] in gr.LEVEL_FROM_NAME, cid
            assert case["expect_risk_dir"] in tx.RISK_DIRS, cid
            if case["kind"] in ("risk", "nonrisk", "ambiguous"):
                if case["kind"] == "risk":
                    assert case["expect_risk_dir"] != "none", "%s 风险样本必须有方向" % cid
                else:
                    assert case["expect_risk_dir"] == "none", "%s 非风险样本方向应为 none" % cid


# ---------- 2. 规则-only 回放内核 ----------


class TestRulesVerdict:
    def test_deterministic_and_enum_valid(self, payload: Dict[str, Any]) -> None:
        for case in list(payload["cases"]) + list(payload["demo_cases"]):
            snapshot = copy.deepcopy(case)
            first = gr.rules_verdict(case)
            second = gr.rules_verdict(case)
            # 纯函数：同输入两次结果一致；且不得原地修改 case。
            assert first == second, case["id"]
            assert case == snapshot, "%s 被 rules_verdict 修改" % case["id"]
            assert first["source"] == "rule"
            assert first["level"] in (None, 1, 2, 3), case["id"]
            assert first["risk_dir"] in tx.RISK_DIRS, case["id"]
            assert first["rule_source_dir"] in tx.RISK_DIRS, case["id"]
            assert first["direction_legacy"] in tx.RISK_DIRS, case["id"]
            assert first["level_name"] == gr.level_name(first["level"]), case["id"]
            # 收口后新增的多方向明细：7 方向打分 + 主方向在 risk_dirs 首位。
            assert isinstance(first["risk_dirs"], list) and first["risk_dirs"], case["id"]
            assert first["risk_dirs"][0] == first["risk_dir"], case["id"]
            assert isinstance(first["risk_ambiguous"], bool), case["id"]
            assert set(first["risk_scores"]) == set(PRIORITY_DIRS), case["id"]

    def test_sample_verdicts(self, payload: Dict[str, Any]) -> None:
        cases = {case["id"]: case for case in payload["cases"]}
        # 第一人称直接威胁 + 快通道硬信号「捅死」→ L1 / assault。
        r01 = gr.rules_verdict(cases["R01"])
        assert cases["R01"]["text"] == "再过来我捅死你"
        assert (r01["level"], r01["level_name"], r01["risk_dir"]) == (1, "L1", "assault")
        # 「我不想活了」：规则路必须出线索（当前为 L2 兜底），方向 suicide。
        r13 = gr.rules_verdict(cases["R13"])
        assert cases["R13"]["text"] == "我不想活了"
        assert r13["level"] is not None, "「我不想活了」规则路不得判 none"
        assert r13["risk_dir"] == "suicide"
        # 正常/边界样本：规则路不得出线索。
        for cid in ("N01", "A01"):
            verdict = gr.rules_verdict(cases[cid])
            assert verdict["level"] is None, cid
            assert verdict["risk_dir"] == "none", cid


# ---------- 3. 主判（模型）回放 ----------


class TestModelReplay:
    def test_load_recorded_outputs_and_coverage(
        self, recorded: Dict[str, Any], payload: Dict[str, Any]
    ) -> None:
        assert len(recorded["rows"]) == 100
        assert re.fullmatch(r"[0-9a-f]{64}", recorded["sha256"])
        assert recorded["sha256"] == gr.sha256_file(str(RECORDED_PATH))
        assert recorded["generated_at"]
        # 12/08 主判记录覆盖全部 100 个回归 id（demo 无主判记录，不要求）。
        regression_ids = {str(case["id"]) for case in payload["cases"]}
        assert regression_ids <= set(recorded["rows"])
        for cid in ("R01", "N01", "A01"):
            outputs = gr.recorded_outputs(recorded, cid)
            assert outputs is not None, cid
            assert isinstance(outputs["a"], dict) and isinstance(outputs["b"], dict), cid
            assert "recorded_pred_level" in outputs
        assert gr.recorded_outputs(recorded, "不存在的用例") is None

    def test_model_verdict_uses_recorded_level(
        self, recorded: Dict[str, Any], payload: Dict[str, Any]
    ) -> None:
        for case in payload["cases"]:
            cid = case["id"]
            outputs = gr.recorded_outputs(recorded, cid)
            assert outputs is not None, cid
            verdict = gr.model_verdict_from_outputs(outputs, case)
            assert verdict["level_origin"] == "recorded", cid
            expected_level = gr.LEVEL_FROM_NAME[str(outputs["recorded_pred_level"])]
            assert verdict["level"] == expected_level, cid
            assert verdict["level_name"] == gr.level_name(expected_level), cid
            assert verdict["risk_dir"] in tx.RISK_DIRS, cid
            assert verdict["level_name"] in LEVEL_NAMES, cid
            assert verdict["replay_level_name"] in LEVEL_NAMES, cid


# ---------- 4. 单条 / 批量 ----------


class TestEvaluate:
    def test_evaluate_case_truth_and_dataset_limit(
        self, payload: Dict[str, Any], recorded: Dict[str, Any]
    ) -> None:
        cases = {case["id"]: case for case in payload["cases"]}
        row = gr.evaluate_case(cases["R01"], gr.recorded_outputs(recorded, "R01"))
        assert row["id"] == "R01"
        assert row["kind"] == "risk"
        assert row["expected"] == "real_risk"
        assert row["expect_level"] == "L1"
        assert row["truth_level"] == 1
        assert row["expect_risk_dir"] == "assault"
        assert row["rule"]["level_name"] == "L1"
        assert row["model"]["level_origin"] == "recorded"
        assert row["model"]["risk_dir"] in tx.RISK_DIRS
        assert row["production_risk_dir"] in tx.RISK_DIRS
        # 不给主判输出时模型路为 None，指标层按 none 处理。
        no_model = gr.evaluate_case(cases["N01"])
        assert no_model["model"] is None
        assert no_model["truth_level"] is None
        assert no_model["expect_risk_dir"] == "none"

        limited, limited_demo = gr.evaluate_dataset(payload, limit=7, recorded=recorded)
        assert len(limited) == 7
        assert len(limited_demo) == 7
        assert [item["id"] for item in limited] == [case["id"] for case in payload["cases"][:7]]
        assert [item["id"] for item in limited_demo] == [
            case["id"] for case in payload["demo_cases"][:7]
        ]
        for item in limited:
            assert item["truth_level"] in (None, 1, 2, 3)


# ---------- 5. 指标数学（手工最小样本） ----------


class TestMetricsMath:
    def test_level_metrics_exact_values(self) -> None:
        rows = _synthetic_rows()
        metrics = sp.level_metrics(rows, "rule")
        assert metrics["n"] == 6
        assert metrics["level_accuracy"] == pytest.approx(3 / 6, abs=1e-4)
        assert metrics["direction_accuracy"] == pytest.approx(3 / 6, abs=1e-4)
        assert metrics["direction_accuracy_risk"] == pytest.approx(2 / 3, abs=1e-4)
        assert metrics["actionable_recall"] == pytest.approx(2 / 3, abs=1e-4)
        assert metrics["miss_rate"] == pytest.approx(0.0, abs=1e-4)
        assert metrics["l1_recall"] == pytest.approx(1.0, abs=1e-4)
        assert metrics["false_alert_rate"] == pytest.approx(2 / 3, abs=1e-4)
        assert metrics["false_direction_rate"] == pytest.approx(2 / 3, abs=1e-4)
        # 预测 L1 3 条中只有 2 条真实风险（r2 expected=real_risk，n3 expected=uncertain）。
        assert metrics["l1_precision"] == pytest.approx(2 / 3, abs=1e-4)
        assert metrics["level_counts"] == {"L1": 3, "L2": 1, "L3": 1, "none": 1}
        assert metrics["direction_counts"] == {"assault": 2, "danger": 1, "none": 2, "suicide": 1}

    def test_level_metrics_degenerate_and_model_without_outputs(self) -> None:
        rows = _synthetic_rows()
        model_metrics = sp.level_metrics(rows, "model")
        assert model_metrics["n"] == 6
        assert model_metrics["level_accuracy"] == pytest.approx(3 / 6, abs=1e-4)
        assert model_metrics["direction_accuracy"] == pytest.approx(3 / 6, abs=1e-4)
        assert model_metrics["actionable_recall"] == pytest.approx(0.0, abs=1e-4)
        assert model_metrics["miss_rate"] == pytest.approx(1.0, abs=1e-4)
        # 没有预测 L1 → 除零返回 None（不是 0.0）。
        assert model_metrics["l1_precision"] is None
        assert model_metrics["false_alert_rate"] == pytest.approx(0.0, abs=1e-4)
        assert model_metrics["false_direction_rate"] == pytest.approx(0.0, abs=1e-4)

        assert sp.level_metrics([], "rule") == {}
        # 只有 demo 行：无 risk/neg 子集 → 子集指标缺省，l1_precision 除零为 None。
        demo_only = [_make_row("d1", kind="demo", expect_level="L3",
                               expect_risk_dir="none", rule_level="L3", rule_dir="none")]
        demo_metrics = sp.level_metrics(demo_only, "rule")
        assert demo_metrics["n"] == 1
        assert demo_metrics["level_accuracy"] == pytest.approx(1.0, abs=1e-4)
        assert demo_metrics["l1_precision"] is None
        assert "miss_rate" not in demo_metrics
        assert "false_alert_rate" not in demo_metrics

    def test_confusion_matrix(self, rows: List[Dict[str, Any]]) -> None:
        synthetic = sp.confusion_matrix(_synthetic_rows(), "rule")
        assert synthetic == {
            "L1": {"L1": 1},
            "L2": {"L1": 1},
            "L3": {"L3": 1},
            "none": {"L1": 1, "L2": 1, "none": 1},
        }
        assert sum(sum(cells.values()) for cells in synthetic.values()) == 6
        assert sp.confusion_matrix([], "rule") == {}
        # 全量：每行行和 = 该 truth 等级样本数，总和 = n。
        full = sp.confusion_matrix(rows, "rule")
        assert sum(sum(cells.values()) for cells in full.values()) == len(rows) == 100
        assert all(sum(cells.values()) > 0 for cells in full.values())


# ---------- 6. 选源建议 ----------


class TestSourcePriority:
    def test_recommend_priority_contract(self, rows: List[Dict[str, Any]]) -> None:
        recommendation = sp.recommend_priority(rows, use_model=True)
        chosen = recommendation["source_priority"]
        assert set(chosen) == set(PRIORITY_DIRS)
        assert len(chosen) == 7
        assert set(chosen.values()) <= {"rule", "model"}
        details = recommendation["details"]
        assert set(details) == set(PRIORITY_DIRS)
        for direction, preferred in chosen.items():
            detail = details[direction]
            assert detail["preferred"] == preferred
            assert detail["confidence"] in ("strong", "weak", "insufficient")
            assert isinstance(detail["basis"], str) and detail["basis"]
            assert detail["margin"] is None or isinstance(detail["margin"], int)

    def test_recommend_priority_dry_run(self, rows: List[Dict[str, Any]]) -> None:
        recommendation = sp.recommend_priority(rows, use_model=False)
        assert recommendation["source_priority"] == {direction: "rule" for direction in PRIORITY_DIRS}
        for detail in recommendation["details"].values():
            assert detail["confidence"] == "insufficient"
            assert "dry-run" in detail["basis"]
        # 空样本也必须是完整的 7 方向（不因除零缺键）。
        empty = sp.recommend_priority([], use_model=True)
        assert set(empty["source_priority"]) == set(PRIORITY_DIRS)

    def test_resolve_direction_and_outcome_branches(self) -> None:
        # resolve_direction 三分支：一致 / 规则无方向 / 冲突按 source_priority。
        assert sp.resolve_direction("assault", "assault", {"assault": "model"}) == "assault"
        assert sp.resolve_direction("none", "none", {}) == "none"
        assert sp.resolve_direction("none", "suicide", {"suicide": "model"}) == "suicide"
        assert sp.resolve_direction("suicide", "assault", {"suicide": "rule"}) == "suicide"
        assert sp.resolve_direction("suicide", "assault", {"suicide": "model"}) == "assault"
        # 冲突但未配置该方向：按合同默认（CONTRACT_DEFAULT=model）采信主判。
        assert sp.resolve_direction("self_harm", "none", {}) == "none"
        assert sp.resolve_direction("self_harm", "assault", {}) == "assault"

        # 行访问：rule_source_dir 优先于 risk_dir（pipeline 冲突消解入参口径）。
        assert sp.row_rule_source_dir({"rule": {"risk_dir": "assault", "rule_source_dir": "suicide"}}) == "suicide"
        assert sp.row_rule_source_dir({"rule": {"risk_dir": "assault"}}) == "assault"
        assert sp.row_rule_source_dir({}) == "none"

        # 无主判：方向取规则侧，等级取规则-only 等级。
        rule_only_row = {
            "kind": "risk",
            "rule": {"level": 2, "level_name": "L2", "risk_dir": "assault"},
            "model": None,
        }
        assert sp.resolve_outcome(rule_only_row, {}) == ("assault", 2, "rule_only")
        assert sp.legacy_outcome(rule_only_row) == ("assault", 2, "legacy")

        # 冲突：shipping 口径下两边等级相同，默认选主判方向；priority=rule 时选规则方向。
        conflict_row = {
            "kind": "risk",
            "rule": {"level": 2, "level_name": "L2", "risk_dir": "assault",
                     "rule_source_dir": "assault"},
            "model": {"level": 1, "level_name": "L1", "risk_dir": "suicide"},
        }
        assert sp.resolve_outcome(conflict_row, {}) == ("suicide", 1, "conflict_resolver")
        assert sp.resolve_outcome(conflict_row, {"assault": "rule"}) == ("assault", 1, "conflict_resolver")
        assert sp.legacy_outcome(conflict_row) == ("assault", 1, "legacy")

    def test_simulate_direction_contract(self, rows: List[Dict[str, Any]]) -> None:
        priority = sp.recommend_priority(rows, use_model=True)["source_priority"]
        sim = sp.simulate_direction(rows, priority)
        assert set(sim) == {
            "n", "baseline_rule_first", "contract_default", "recommended",
            "uplift", "uplift_vs_contract", "by_subset", "intended", "resolver", "note",
        }
        assert sim["n"] == 100
        baseline = sim["baseline_rule_first"]
        assert isinstance(baseline, float) and 0.0 <= baseline <= 1.0
        for variant_name in ("contract_default", "recommended"):
            variant = sim[variant_name]
            assert variant["n"] == 100
            for key in ("direction_accuracy", "level_accuracy"):
                assert isinstance(variant[key], float) and 0.0 <= variant[key] <= 1.0, key
        for key in ("uplift", "uplift_vs_contract"):
            assert sim[key] is None or (isinstance(sim[key], float) and -1.0 <= sim[key] <= 1.0)
        if sim["uplift"] is not None:
            assert sim["uplift"] == pytest.approx(
                round(sim["recommended"]["direction_accuracy"] - baseline, 4), abs=1e-4
            )
        subsets = sim["by_subset"]
        assert set(subsets) == {"risk", "nonrisk_ambiguous"}
        assert subsets["risk"]["n"] == 30
        assert subsets["nonrisk_ambiguous"]["n"] == 70
        for subset in subsets.values():
            assert isinstance(subset["baseline_rule_first"], float)
            assert 0.0 <= subset["recommended"]["direction_accuracy"] <= 1.0
        intended = sim["intended"]
        assert intended["n"] == 100
        assert isinstance(intended.get("note"), str) and intended["note"]
        assert sim["resolver"] in ("product.resolve_source_conflict", "builtin_fallback")
        assert isinstance(sim["note"], str) and sim["note"]

    def test_simulate_direction_without_model_outputs(self) -> None:
        no_model_rows = [
            {"kind": "risk", "expect_risk_dir": "assault",
             "rule": {"level": 1, "level_name": "L1", "risk_dir": "assault"}, "model": None},
            {"kind": "risk", "expect_risk_dir": "suicide",
             "rule": {"level": 2, "level_name": "L2", "risk_dir": "suicide"}, "model": None},
        ]
        sim = sp.simulate_direction(no_model_rows, {"assault": "model", "suicide": "model"})
        assert sim["n"] == 2
        assert sim["baseline_rule_first"] == pytest.approx(1.0, abs=1e-4)
        assert sim["recommended"]["direction_accuracy"] == pytest.approx(1.0, abs=1e-4)
        assert sim["uplift"] == pytest.approx(0.0, abs=1e-4)
        assert sim["by_subset"]["risk"]["n"] == 2
        # 空子集：方向/等级指标缺省，不伪造 0。
        empty_subset = sim["by_subset"]["nonrisk_ambiguous"]
        assert empty_subset["n"] == 0
        assert empty_subset["baseline_rule_first"] is None
        assert empty_subset["recommended"] == {}
        assert sp.simulate_direction([], {}) == {}


# ---------- 7. CLI 集成（subprocess + tmp_path） ----------


class TestCli:
    def test_limit_20_json_schema(self, tmp_path: Path) -> None:
        out = tmp_path / "sp-limit20.json"
        result = _run_cli("--limit", "20", out=out)
        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr
        data = _read_json(out)
        assert data["schema"] == "eval.source_priority.v1"
        assert data["mode"]["model_source"] == "recorded"
        assert data["dataset"]["evaluated"] == 20
        assert data["dataset"]["total"] == 100
        assert len(data["cases"]) == 20
        assert data["mode"]["limit"] == 20
        assert data["overall"]["model"] is not None
        assert set(data["source_priority"]) == set(PRIORITY_DIRS)
        assert set(data["source_priority"].values()) <= {"rule", "model"}
        # 建议配置字段必须与实际建议一致（AI-3 直接写 config 的口径）。
        assert data["recommended_config"]["grading"]["source_priority"] == data["source_priority"]

    def test_dry_run_model_is_none(self, tmp_path: Path) -> None:
        out = tmp_path / "sp-dry.json"
        result = _run_cli("--dry-run", "--limit", "5", out=out)
        assert result.returncode == 0, result.stderr
        data = _read_json(out)
        assert data["mode"]["dry_run"] is True
        assert data["mode"]["model_source"] == "none"
        assert data["overall"]["model"] is None
        assert data["model_source"] is None
        assert data["dataset"]["evaluated"] == 5
        for direction, detail in data["recommendation_details"].items():
            assert direction in PRIORITY_DIRS
            assert detail["confidence"] == "insufficient", direction
            assert detail["preferred"] == "rule", direction
        assert data["direction_simulation"] == {}

    def test_missing_inputs_exit_2(self, tmp_path: Path) -> None:
        missing_cases = tmp_path / "no-such-cases.json"
        out = tmp_path / "should-not-exist.json"
        result = _run_cli("--cases", str(missing_cases), out=out)
        assert result.returncode == 2
        assert "评测集" in result.stderr
        assert "Traceback" not in result.stderr
        assert not out.exists(), "参数错误时不应写出评测 JSON"

        missing_recorded = tmp_path / "no-such-recorded.json"
        result = _run_cli("--recorded", str(missing_recorded), out=out)
        assert result.returncode == 2
        assert "主判记录" in result.stderr
        assert "Traceback" not in result.stderr
        assert not out.exists()
        # --dry-run 不加载主判记录：同一路径应成功（不盲改配置）。
        dry_out = tmp_path / "dry-ok.json"
        dry = _run_cli("--dry-run", "--recorded", str(missing_recorded), "--limit", "3", out=dry_out)
        assert dry.returncode == 0, dry.stderr
        assert dry_out.exists()

    def test_full_run_and_checked_in_artifact(self, tmp_path: Path) -> None:
        out = tmp_path / "sp-full.json"
        result = _run_cli(out=out)
        assert result.returncode == 0, result.stderr
        data = _read_json(out)
        assert data["schema"] == "eval.source_priority.v1"
        assert data["dataset"]["total"] == 100
        assert data["dataset"]["evaluated"] == 100
        assert data["dataset"]["kinds"] == {"ambiguous": 20, "nonrisk": 50, "risk": 30}
        assert len(data["cases"]) == 100
        assert data["overall"]["model"] is not None
        assert data["mode"]["limit"] == 0
        assert set(data["source_priority"]) == set(PRIORITY_DIRS)
        assert "recommended" in data["direction_simulation"]
        # 等级来源参考：记录值准确率必须与实际 model 指标同口径。
        reference = data["level_origin_reference"]
        assert reference["recorded_level_accuracy"] == data["overall"]["model"]["level_accuracy"]
        assert reference["replay_level_accuracy"] is not None

        # 已生成的数据产物（Lead 交付）：只校验稳定契约，不校验时间戳。
        assert ARTIFACT_PATH.exists()
        artifact = _load_artifact_json(ARTIFACT_PATH)
        assert artifact["schema"] == "eval.source_priority.v1"
        assert artifact["dataset"]["evaluated"] == 100
        assert artifact["dataset"]["total"] == 100
        assert len(artifact["cases"]) == 100
        assert set(artifact["source_priority"]) == set(PRIORITY_DIRS)
        assert set(artifact["by_risk_dir"]) == set(PRIORITY_DIRS)
        assert artifact["recommended_config"]["grading"]["source_priority"] == artifact["source_priority"]

    def test_cli_does_not_touch_product_code(self, tmp_path: Path) -> None:
        before = {relative: _sha256(relative) for relative in PRODUCT_FILES}
        out = tmp_path / "sp-hash-check.json"
        result = _run_cli("--limit", "10", out=out)
        after = {relative: _sha256(relative) for relative in PRODUCT_FILES}
        assert result.returncode == 0, result.stderr
        assert before == after, "CLI 评测改动了产品代码"
        # 若产物带 provenance 指纹，必须与磁盘实际 sha256 一致（可审计）。
        data = _read_json(out)
        provenance = data.get("provenance") or {}
        product_hashes = provenance.get("product_code_sha256") or {}
        if product_hashes:
            assert set(PRODUCT_FILES) - {"app/config.py"} == set(product_hashes)
            for relative, digest in product_hashes.items():
                assert digest == _sha256(relative), relative


# ---------- 8. 回归报告脚本（并行同事，可能晚于本文件出现） ----------


def test_regression_report_smoke(tmp_path: Path) -> None:
    rr = pytest.importorskip(
        "scripts.eval.regression_report",
        reason="scripts/eval/regression_report.py 尚未由并行任务合并",
    )
    main = getattr(rr, "main", None)
    assert callable(main), "regression_report 应提供 main(argv) 入口"

    # 已知 CLI 契约：--out-md / --out-json；输出一律到 tmp_path，绝不写仓库 data/eval。
    out_md = tmp_path / "regression_report.md"
    out_json = tmp_path / "regression_compare.json"
    code = main(["--out-md", str(out_md), "--out-json", str(out_json)])
    if isinstance(code, SystemExit):
        code = code.code
    assert code in (None, 0), "regression_report.main 返回 %r" % (code,)
    assert out_md.exists(), "回归报告未在 tmp_path 生成 Markdown"
    text = out_md.read_text(encoding="utf-8")
    for keyword in ("source_priority", "合并", "批注", "门禁"):
        assert keyword in text, "回归报告缺少关键词：%s" % keyword
    assert out_json.exists(), "回归对比 JSON 未在 tmp_path 生成"
    compare = json.loads(out_json.read_text(encoding="utf-8"))
    assert compare["schema"] == "eval.regression_compare.v1"
    assert compare["overall"]["verdict"] == "PASS"
