# -*- coding: utf-8 -*-
"""AI-3 修复 A：冲突时「方向」和「等级」分开取（判级边界修复任务书 §1）。

契约（2026-12-17）：
- 方向：按 grading.source_priority.<risk_dir> 选（rule/model，缺省 model），
  不再因另一来源等级更严重而改方向（否则 source_priority 被更高等级覆盖）；
- 等级：取 max(rule_level, model_level)（更高风险优先，数字更小），
  并受护栏/场景封顶（level_cap，数字越大越宽松：L3 = 不得 L1/L2）；
- explain.source_conflict 写 rule_dir/model_dir/chosen_dir/rule_level/model_level/
  chosen_level/priority；explain.multi_source_conflict=true；
- 无冲突（两边方向相同/任一为 none）时行为不变。

覆盖：resolve_source_conflict 纯函数 + pipeline 端到端（explain 落库字段）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from app import config as config_mod
from app import grading_context as gc
from app.db import Database
from app.pipeline import CenterPipeline


# ---------------------------------------------------------------------------
# resolve_source_conflict 纯函数
# ---------------------------------------------------------------------------


class TestResolveSourceConflictSplit:
    """方向按 source_priority、等级单独取更高风险者（修复 A）。"""

    def test_acceptance_rule_suicide_l3_vs_model_assault_l1(self) -> None:
        # 任务书验收 1：规则 suicide L3 vs 主判 assault L1，source_priority.suicide=rule
        # → 方向 suicide、等级 L1（更高风险优先）。
        result = gc.resolve_source_conflict(
            rule_dir="suicide",
            rule_level=3,
            model_dir="assault",
            model_level=1,
            priority={"suicide": "rule"},
        )
        assert result["conflict"] is True
        assert result["risk_dir"] == "suicide"
        assert result["chosen_dir"] == "suicide"
        assert result["source"] == "rule"
        assert result["priority"] == "rule"
        assert result["level"] == 1
        assert result["chosen_level"] == 1
        assert result["level_source"] == "model"  # 等级来自主判侧，方向来自规则侧
        assert result["rule_level"] == 3
        assert result["model_level"] == 1
        assert result["guard_capped"] is False
        assert "更高风险" in result["reason"]

    def test_acceptance_same_direction_keeps_model_level(self) -> None:
        # 任务书验收 2：规则 assault L2 vs 主判 assault L3 → 方向 assault、等级 L3（无冲突不变）。
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=2,
            model_dir="assault",
            model_level=3,
        )
        assert result["conflict"] is False
        assert result["risk_dir"] == "assault"
        assert result["level"] == 3
        assert result["source"] == "model"
        assert result["reason"] == ""

    def test_priority_model_direction_not_overridden_by_severer_rule_level(self) -> None:
        # 修复前「另一来源更严重 → 改方向」会让 source_priority 失效；修复后方向仍是主判。
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=1,
            model_dir="suicide",
            model_level=2,
            priority={"default": "model"},
        )
        assert result["risk_dir"] == "suicide"
        assert result["source"] == "model"
        assert result["level"] == 1  # 等级取更高风险（规则侧 L1）
        assert result["level_source"] == "rule"

    def test_priority_rule_direction_kept_when_model_level_more_severe(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=3,
            model_dir="suicide",
            model_level=1,
            priority={"default": "rule"},
        )
        assert result["risk_dir"] == "assault"
        assert result["source"] == "rule"
        assert result["level"] == 1
        assert result["level_source"] == "model"

    def test_level_cap_guards_and_scene(self) -> None:
        # 受护栏/场景封顶：等级不得比 L3 更严重（L3 = 不得 L1/L2）。
        result = gc.resolve_source_conflict(
            rule_dir="suicide",
            rule_level=1,
            model_dir="assault",
            model_level=3,
            priority={"default": "model"},
            level_cap=3,
        )
        assert result["risk_dir"] == "assault"
        assert result["level"] == 3
        assert result["guard_capped"] is True
        assert result["level_source"] == "guard"
        assert "封顶" in result["reason"]

    def test_level_cap_l2_blocks_l1(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="suicide",
            rule_level=1,
            model_dir="assault",
            model_level=1,
            level_cap=2,
        )
        assert result["level"] == 2
        assert result["guard_capped"] is True

    def test_level_cap_does_not_raise_severity(self) -> None:
        # 封顶只降不升：已是最宽松的 L3 时不再变化。
        result = gc.resolve_source_conflict(
            rule_dir="suicide",
            rule_level=3,
            model_dir="assault",
            model_level=3,
            level_cap=3,
        )
        assert result["level"] == 3
        assert result["guard_capped"] is False

    def test_flat_contract_fields_on_all_branches(self) -> None:
        for kwargs in (
            {"rule_dir": "suicide", "rule_level": 3, "model_dir": "assault", "model_level": 1},
            {"rule_dir": "none", "rule_level": None, "model_dir": "danger", "model_level": 2},
            {"rule_dir": "escape", "rule_level": 2, "model_dir": "none", "model_level": None},
        ):
            result = gc.resolve_source_conflict(**kwargs)
            for key in (
                "rule_dir", "model_dir", "chosen_dir",
                "rule_level", "model_level", "chosen_level",
                "priority", "source", "level_source", "guard_capped", "reason",
            ):
                assert key in result, (key, kwargs)

    def test_invalid_inputs_tolerated(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="bogus",
            rule_level=9,
            model_dir="suicide",
            model_level="L1",
            priority={"assault": "bogus"},
        )
        # 非法方向 → none；非法等级 → None；非法 priority → 默认 model。
        assert result["rule_dir"] == "none"
        assert result["rule_level"] is None
        assert result["model_level"] is None
        assert result["level"] is None
        assert result["conflict"] is False
        assert result["priority"] == "model"


# ---------------------------------------------------------------------------
# pipeline 端到端：explain.source_conflict 字段落库
# ---------------------------------------------------------------------------


def _review(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "danger",
        "confidence": 0.8,
        "reason": "复核",
        "quote": "想死",
        "quote_valid": True,
        "primary_model": "fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 10,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }
    base.update(overrides)
    return base


def _make_pipe(tmp_path, *, grading=None):
    overrides: Dict[str, Any] = {
        "db": {"path": str(tmp_path / "wscf.db"), "backend": "sqlite"},
        "grading": {
            "mode": "context",
            "shadow_ai": {"enabled": False},
            "ai_review": {"enabled": False},
        },
        "push": {"enabled": False},
        "services": {
            "mode": "split",
            "disabled": [],
            "expected_path": str(tmp_path / "service_expected.yaml"),
            "registry_path": str(tmp_path / "service_registry.yaml"),
        },
    }
    overrides["grading"].update(grading or {})
    cfg = config_mod.load_config(overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._emit_direct_threat_ai = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _seed(pipe: CenterPipeline, items: List[Any], node: str = "cell-07-bed-01") -> None:
    for ts, text in items:
        pipe._run_context(
            {"event_id": "E-%s" % ts, "ts": ts, "node_id": node, "type": "text", "text": text},
            transcript=None,
            audio_path=None,
        )


def _finalize(pipe: CenterPipeline, review: Dict[str, Any]) -> None:
    pipe._context_semantic_review = lambda payload: dict(review)  # type: ignore[assignment]
    with pipe._ctx_lock:
        session = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
    candidates = list(session.get("candidates") or [])
    entries = list(session.get("entries") or [])
    assert candidates, "快路径没有产生候选句"
    pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")


def _last_clue(db: Database):
    rows = list(
        db._conn()
        .execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id")
        .fetchall()
    )
    assert rows, "没有落库线索"
    return rows[-1]


def _explain_of(row: Any) -> Dict[str, Any]:
    explain = row["explain"]
    if isinstance(explain, str):
        return json.loads(explain)
    return explain or {}


def test_pipeline_conflict_direction_from_priority_level_higher_risk(tmp_path) -> None:
    # 规则方向 suicide（他说他想死）vs 主判方向 assault：默认 priority=model → 方向 assault；
    # 等级取两来源更高风险，并受规则侧护栏（引用/转述）封顶 L3。
    pipe, db = _make_pipe(tmp_path)
    _seed(pipe, [(1_000, "他说他想死")])
    _finalize(pipe, _review(risk_dir="assault", quote="想死"))
    row = _last_clue(db)
    explain = _explain_of(row)
    assert explain.get("multi_source_conflict") is True
    conflict = explain.get("source_conflict") or {}
    assert conflict["rule_dir"] == "suicide"
    assert conflict["model_dir"] == "assault"
    assert conflict["chosen_dir"] == "assault"
    assert conflict["rule_level"] == 3  # 规则-only：引用/转述护栏 L3
    assert conflict["model_level"] == 2
    assert conflict["chosen_level"] == 3  # 受护栏封顶
    assert conflict["priority"] == "model"
    assert conflict["level_source"] == "guard"
    assert conflict["guard_capped"] is True
    # 兼容旧字段
    assert conflict["chosen"] == "model"
    assert conflict["rule"]["risk_dir"] == "suicide"
    assert conflict["model"]["risk_dir"] == "assault"
    assert row["risk_dir"] == "assault"


def test_pipeline_conflict_rule_priority_keeps_direction(tmp_path) -> None:
    pipe, db = _make_pipe(
        tmp_path, grading={"source_priority": {"suicide": "rule"}}
    )
    _seed(pipe, [(1_000, "他说他想死")])
    _finalize(pipe, _review(risk_dir="assault", quote="想死"))
    row = _last_clue(db)
    explain = _explain_of(row)
    conflict = explain.get("source_conflict") or {}
    assert conflict["priority"] == "rule"
    assert conflict["chosen_dir"] == "suicide"
    assert conflict["chosen"] == "rule"
    assert row["risk_dir"] == "suicide"


def test_pipeline_no_conflict_behavior_unchanged(tmp_path) -> None:
    # 规则方向与主判方向一致（suicide）→ 不进入冲突选源，explain 不写 multi_source_conflict。
    pipe, db = _make_pipe(tmp_path)
    _seed(pipe, [(1_000, "他说他想死")])
    _finalize(pipe, _review(risk_dir="suicide", quote="想死"))
    row = _last_clue(db)
    explain = _explain_of(row)
    assert not explain.get("multi_source_conflict")
    assert not explain.get("source_conflict")
    assert row["risk_dir"] == "suicide"
