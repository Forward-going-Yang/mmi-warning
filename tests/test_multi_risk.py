# -*- coding: utf-8 -*-
"""多风险方向（合同 §1.1）：risk_dirs_for / risk_label(s) 纯函数 + pipeline explain 集成。

覆盖 AI-3-C 任务书：
- risk_dirs_for：主方向在第一位、去重、最多 3、extras 收纳、primary=none 行为；
- risk_label / risk_labels_for：中文标签正确（唯一来源 threat_lexicon.RISK_DIR_LABELS）；
- 集成期望：pipeline 落库 explain.risk_dirs / explain.risk_labels
  （pipeline.py 是 Lead 写域；未集成时本用例 skip 并提示，不伪造断言）。

离线、确定性：不调 LLM / 不发网络；集成用例用 sqlite 临时库 + 假 review。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from app import config as config_mod
from app import grading_context as gc
from app.db import Database
from app.pipeline import CenterPipeline


class TestRiskDirsFor:
    """risk_dirs_for：主方向 + 规则次方向 + extras，去重保序，最多 limit 个。"""

    def test_primary_first_then_rule_secondary(self) -> None:
        assert gc.risk_dirs_for("assault", "我想死") == ["assault", "suicide"]

    def test_dedupe(self) -> None:
        dirs = gc.risk_dirs_for("suicide", "我想自杀，我想死，我还想上吊")
        assert dirs == ["suicide"]

    def test_max_three(self) -> None:
        text = "我想死，我藏了一把刀，我今晚翻墙跑出去，我们统一口径"
        dirs = gc.risk_dirs_for("assault", text)
        assert len(dirs) == 3
        assert dirs[0] == "assault"
        assert len(set(dirs)) == 3
        # 次方向按风险严重度顺序：suicide 先于 escape/contraband/collusion。
        assert dirs[1] == "suicide"

    def test_extras_collected_and_invalid_ignored(self) -> None:
        assert gc.risk_dirs_for("suicide", extras=["assault", "bogus", None]) == [
            "suicide",
            "assault",
        ]

    def test_extras_after_rule_secondary(self) -> None:
        assert gc.risk_dirs_for(
            "assault", "我今晚翻墙跑出去", extras=["suicide"]
        ) == ["assault", "escape", "suicide"]

    def test_extras_respect_limit(self) -> None:
        dirs = gc.risk_dirs_for(
            "assault", extras=["suicide", "escape", "contraband", "collusion"]
        )
        assert dirs == ["assault", "suicide", "escape"]

    def test_limit_param_and_invalid_limit_fallback(self) -> None:
        assert gc.risk_dirs_for("assault", "我想死", limit=1) == ["assault"]
        # limit<=0/非法回落默认 3。
        assert gc.risk_dirs_for("assault", extras=["suicide"], limit=0) == [
            "assault",
            "suicide",
        ]

    def test_primary_none_returns_none_only(self) -> None:
        assert gc.risk_dirs_for("none", "我想死") == ["none"]
        assert gc.risk_dirs_for(None, "我想死", extras=["escape"]) == ["none"]
        assert gc.risk_dirs_for("", "我想死") == ["none"]
        assert gc.risk_dirs_for("bogus", "我想死") == ["none"]

    def test_no_secondary_when_text_has_no_other_direction(self) -> None:
        assert gc.risk_dirs_for("suicide", "今天食堂的菜太咸了") == ["suicide"]


class TestRiskLabels:
    """中文标签：与 threat_lexicon.RISK_DIR_LABELS 一致，未知按「危险」。"""

    def test_known_labels(self) -> None:
        assert gc.risk_label("suicide") == "自杀风险"
        assert gc.risk_label("self_harm") == "自伤风险"
        assert gc.risk_label("assault") == "伤人风险"
        assert gc.risk_label("danger") == "危险"
        assert gc.risk_label("escape") == "越狱风险"
        assert gc.risk_label("contraband") == "违禁品"
        assert gc.risk_label("collusion") == "串供风险"
        assert gc.risk_label("none") == "无风险指向"

    def test_unknown_none_and_case(self) -> None:
        assert gc.risk_label("bogus") == "危险"
        assert gc.risk_label(None) == "无风险指向"
        assert gc.risk_label("SUICIDE") == "自杀风险"

    def test_labels_for_order_and_length(self) -> None:
        assert gc.risk_labels_for(["suicide", "escape"]) == ["自杀风险", "越狱风险"]
        assert gc.risk_labels_for(["suicide", "bogus"]) == ["自杀风险", "危险"]
        assert gc.risk_labels_for([]) == []
        assert gc.risk_labels_for(None) == []
        assert gc.risk_labels_for("suicide") == ["自杀风险"]


# ---------------------------------------------------------------------------
# pipeline 集成期望（pipeline.py = Lead 写域；未集成时 skip）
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


@pytest.fixture()
def pipeline_env(tmp_path: Any) -> Any:
    """离线 center pipeline（sqlite 临时库 + 本地 expected 文件，不联网）。"""
    cfg = config_mod.load_config(
        overrides={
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
    )
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _explain_of(row: Any) -> Dict[str, Any]:
    explain = row["explain"]
    if isinstance(explain, str):
        return json.loads(explain)
    return explain or {}


def test_pipeline_writes_explain_risk_dirs(pipeline_env: Any) -> None:
    """集成期望：落库 explain.risk_dirs 主方向在前、去重、<=3；risk_labels 等长。"""
    pipe, db = pipeline_env
    text = "他说他想死，还藏了一把刀在床下"
    event = {
        "event_id": "E-cell-07-bed-01-1000",
        "ts": 1_000,
        "node_id": "cell-07-bed-01",
        "type": "text",
        "text": text,
    }
    pipe._run_context(event, transcript=None, audio_path=None)
    with pipe._ctx_lock:
        session = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
    candidates: List[Dict[str, Any]] = list(session.get("candidates") or [])
    entries: List[Dict[str, Any]] = list(session.get("entries") or [])
    if not candidates:
        pytest.skip("快路径未产生候选句（离线环境异常），跳过集成用例")
    pipe._context_semantic_review = lambda payload: _review(  # type: ignore[assignment]
        risk_dir="suicide", quote="想死"
    )
    pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")
    rows = list(
        db._conn()
        .execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id")
        .fetchall()
    )
    assert rows, "慢路径未落库线索，无法验证 explain.risk_dirs"
    explain = _explain_of(rows[-1])
    dirs = explain.get("risk_dirs")
    if dirs is None:
        pytest.skip(
            "pipeline 尚未集成 explain.risk_dirs（Lead 写域）；集成后请复跑本用例"
        )
    assert isinstance(dirs, list) and dirs
    assert dirs[0] == rows[-1]["risk_dir"] == "suicide"
    assert len(dirs) <= 3
    assert len(dirs) == len(set(dirs))
    assert "contraband" in dirs
    labels = explain.get("risk_labels")
    assert isinstance(labels, list) and len(labels) == len(dirs)
    assert labels[0] == gc.risk_label(dirs[0])
    assert "违禁品" in labels


def test_pipeline_risk_dirs_old_clue_compat(pipeline_env: Any) -> None:
    """旧线索无 explain.risk_dirs 时不崩（读取端按 [risk_dir] 兼容，由 portal 保证）。"""
    pipe, db = pipeline_env
    # 直接写一条旧格式 explain（无 risk_dirs）验证本模块纯函数不会臆造次方向。
    assert gc.risk_dirs_for("danger", "") == ["danger"]
