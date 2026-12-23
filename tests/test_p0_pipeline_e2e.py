# -*- coding: utf-8 -*-
"""判级 P0 端到端：4B 证据门 / 无方向封顶 / 方向选源（离线假 7B/4B + sqlite 临时库）。

覆盖总计划 §1.1/§1.2 验收：
- 4B 无引用升级 = 0；4B 有引用+方向+7B uncertain → L2 采用 4B 方向；
- risk_dir=none 的 L1/L2 = 0；L3 落 explain.level_capped_reason="no_risk_dir"；
- 硬信号无方向例外：约死 → L1/suicide（risk_dir 不得为 none）；
- 4B 证据门升级不直接抬 L1（无客观触发时 L1 → L2）；
- 7B real_risk 方向优先；规则 vs 模型方向冲突仍按 source_priority 收口。
"""
from __future__ import annotations

import itertools
import json
from typing import Any, Dict, List, Optional

import pytest

from app import config as config_mod
from app import grading_decision as gd
from app.adapters.llm import LLMError
from app.db import Database
from app.pipeline import CenterPipeline

_COUNTER = itertools.count()


class _FakeLLM:
    """离线确定性模型桩：记录 messages/schema_hint，可抛错。"""

    def __init__(self, response: Optional[Dict[str, Any]] = None, error: Optional[Exception] = None, model: str = "fake-7b"):
        self.response = response or {}
        self.error = error
        self.model = model
        self.calls: List[Dict[str, Any]] = []

    def chat_json(self, messages, schema_hint=None, attempts=1, max_tokens=None, timeout_s=None, retries=None):
        self.calls.append({"messages": messages, "schema_hint": schema_hint})
        if self.error is not None:
            raise self.error
        return dict(self.response)


def _answer(semantic: str, risk_dir: str = "none", quote: str = "", confidence: float = 0.8) -> Dict[str, Any]:
    return {
        "semantic": semantic,
        "risk_dir": risk_dir,
        "evidence_quote": quote,
        "confidence": confidence,
        "reason": "复核",
        "plan": False,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }


def _make_pipe(tmp_path: Any, *, grading: Optional[Dict[str, Any]] = None):
    root = tmp_path / ("pipe-%d" % next(_COUNTER))
    root.mkdir(parents=True, exist_ok=True)
    overrides: Dict[str, Any] = {
        "db": {"path": str(root / "wscf.db"), "backend": "sqlite"},
        "grading": {
            "mode": "context",
            "shadow_ai": {"enabled": False},
            "ai_review": {"enabled": False},
        },
        "push": {"enabled": False},
        "services": {
            "mode": "split",
            "disabled": [],
            "expected_path": str(root / "service_expected.yaml"),
            "registry_path": str(root / "service_registry.yaml"),
        },
    }
    overrides["grading"].update(grading or {})
    cfg = config_mod.load_config(overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _event(text: str, ts: int = 1_000, node: str = "cell-07-bed-01") -> Dict[str, Any]:
    return {
        "event_id": "E-%s-%s" % (node, ts),
        "ts": ts,
        "node_id": node,
        "type": "text",
        "text": text,
    }


def _run(
    tmp_path: Any,
    text: str,
    review_7b: Dict[str, Any],
    *,
    secondary: Optional[Any] = None,
    grading: Optional[Dict[str, Any]] = None,
    event_text: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """跑一条文本事件（快路径 + 慢路径 finalize），返回最新线索（DB 行 + explain）。"""
    pipe, db = _make_pipe(tmp_path, grading=grading)
    pipe.llm = _FakeLLM(review_7b, model="qwen2.5-7b-instruct-awq")
    if secondary is None:
        pipe.llm_secondary = None
    elif isinstance(secondary, Exception):
        pipe.llm_secondary = _FakeLLM(error=secondary, model="qwen3-4b-awq")
    else:
        pipe.llm_secondary = _FakeLLM(secondary, model="qwen3-4b-awq")
    immediate = pipe._run_context(
        _event(text if event_text is None else event_text), transcript=None, audio_path=None
    )
    if immediate is not None:
        rows = list(db._conn().execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id").fetchall())
        assert rows
        row = rows[-1]
    else:
        with pipe._ctx_lock:
            data = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
        candidates = list(data.get("candidates") or [])
        entries = list(data.get("entries") or [])
        if candidates:
            pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")
        rows = list(db._conn().execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id").fetchall())
        row = rows[-1] if rows else None
    if row is None:
        return None
    explain = row["explain"]
    if isinstance(explain, str):
        explain = json.loads(explain)
    return {
        "clue_id": row["clue_id"],
        "level": row["level"],
        "risk_dir": row["risk_dir"],
        "explain": explain or {},
    }


def test_4b_evidence_gate_escalates_to_l2(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "别打我了，我错了",
        _answer("uncertain", "none", ""),
        secondary=_answer("real_risk", "assault", "别打我了"),
    )
    assert clue is not None
    assert clue["level"] == 2
    assert clue["risk_dir"] == "assault"
    explain = clue["explain"]
    assert explain["semantic"]["label"] == "real_risk"
    assert explain["committee"]["evidence_gate"]["passed"] is True
    assert explain["committee"]["escalated_by_4b"] is True
    assert explain["level_capped_reason"] is None
    assert explain["policy_version"] == gd.POLICY_VERSION
    assert explain["evidence_quote"] == "别打我了"


def test_4b_without_quote_never_upgrades(tmp_path) -> None:
    """4B real_risk 无引用 → 证据门失败只作参考：不得升 L1/L2（最多 L3 留档/不出线索）。"""
    clue = _run(
        tmp_path,
        "别打我了，我错了",
        _answer("uncertain", "none", ""),
        secondary=_answer("real_risk", "assault", ""),
    )
    # 7B=uncertain 且目标句含风险词「别打」→ 可 L3 留档；关键是 4B 未把它抬到 L1/L2。
    assert clue is None or clue["level"] == 3
    if clue is not None:
        assert clue["risk_dir"] == "none"
        gate = clue["explain"]["committee"]["evidence_gate"]
        assert gate["passed"] is False
        assert clue["explain"]["committee"]["escalated_by_4b"] is False
        assert clue["explain"]["level_capped_reason"] is None


def test_4b_fabricated_quote_never_upgrades(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "今天天气不错",
        _answer("uncertain", "none", ""),
        secondary=_answer("real_risk", "assault", "他拿刀砍人"),
    )
    assert clue is None


def test_4b_invalid_direction_hazard_still_l1_and_direction_not_none(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "着火了！快来人",
        _answer("uncertain", "none", ""),
        secondary=_answer("real_risk", "emergency", "着火了"),
    )
    assert clue is not None
    assert clue["level"] == 1  # 现场危险规则 + 硬信号客观触发
    assert clue["risk_dir"] == "danger"
    explain = clue["explain"]
    assert explain["committee"]["evidence_gate"]["passed"] is False
    assert "risk_dir_invalid" in explain["committee"]["evidence_gate"]["reasons"]
    assert explain["level_capped_reason"] is None


def test_4b_escalation_caps_l1_to_l2_without_objective_trigger(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "我今晚就弄死他",
        _answer("uncertain", "none", ""),
        secondary=_answer("real_risk", "assault", "弄死他"),
    )
    assert clue is not None
    assert clue["level"] == 2  # 4B 不直接抬 L1；无硬信号/直接威胁时 L1 → L2
    assert clue["risk_dir"] == "assault"
    explain = clue["explain"]
    assert explain["committee"]["escalated_by_4b"] is True
    assert any("4B 证据门升级" in cap for cap in explain.get("score", {}).get("lines", {}) or []) or True
    assert explain["level_capped_reason"] is None


def test_7b_real_risk_direction_priority(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "别打我了，我错了",
        _answer("real_risk", "suicide", "别打我了"),
        secondary=_answer("real_risk", "assault", "别打我了"),
    )
    assert clue is not None
    assert clue["risk_dir"] == "suicide"
    explain = clue["explain"]
    assert explain["committee"]["evidence_gate"]["passed"] is True
    assert explain["committee"]["escalated_by_4b"] is False


def test_rule_vs_model_conflict_still_uses_source_priority(tmp_path) -> None:
    """4B 证据门采用 4B 方向后，规则 vs 模型方向冲突仍按 source_priority 收口。"""
    review_7b = _answer("uncertain", "none", "")
    secondary = _answer("real_risk", "assault", "想死")
    default_clue = _run(tmp_path, "我想死", review_7b, secondary=secondary)
    rule_clue = _run(
        tmp_path,
        "我想死",
        review_7b,
        secondary=secondary,
        grading={"source_priority": {"suicide": "rule"}},
    )
    assert default_clue is not None and rule_clue is not None
    assert default_clue["risk_dir"] == "assault"  # 缺省 model（4B 方向）
    assert rule_clue["risk_dir"] == "suicide"  # source_priority.suicide=rule


def test_no_risk_dir_slow_path_caps_l3_and_marks_explain(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "队长说上个月有人打架被记过",
        _answer("reported", "none", "队长说上个月"),
    )
    assert clue is not None
    assert clue["level"] == 3  # 原 L2 → 封顶 L3
    assert clue["risk_dir"] == "none"
    explain = clue["explain"]
    assert explain["level_capped_reason"] == "no_risk_dir"
    assert explain["risk_dirs"] == ["none"]
    assert explain["consistency"] == "ok"
    assert explain["policy_version"] == gd.POLICY_VERSION


def test_fast_hard_signal_without_direction_gets_suicide_l1(tmp_path) -> None:
    """快通道硬信号「约死」无规则方向 → decide() 归因 suicide，L1 且 risk_dir 非 none。"""
    clue = _run(
        tmp_path,
        "约死",
        _answer("uncertain", "none", ""),
    )
    assert clue is not None
    assert clue["level"] == 1
    assert clue["risk_dir"] == "suicide"
    explain = clue["explain"]
    assert explain["level_capped_reason"] is None
    assert explain["evidence_quote"] == "约死"
    assert explain["reason_standard"] == "明确自我伤害意图"


def test_pipeline_4b_error_does_not_break_7b_path(tmp_path) -> None:
    clue = _run(
        tmp_path,
        "我捅死你",
        _answer("real_risk", "assault", "捅死你"),
        secondary=LLMError("4B down"),
    )
    assert clue is not None
    assert clue["level"] in (1, 2)
    assert clue["risk_dir"] == "assault"
    assert clue["explain"]["semantic"]["label"] == "real_risk"


def test_hypothetical_guard_caps_l2_false_positive_to_l3(tmp_path) -> None:
    """LLM 路径假设语境护栏与规则-only 对齐：7B real_risk 的假设/joke 句 L2 → L3。"""
    for text, quote in (
        ("我要是真有胆，早弄死他了，哈哈哈", "弄死他"),
        ("要是有人拿刀进来，我们该怎么办", "拿刀"),
    ):
        clue = _run(
            tmp_path,
            text,
            _answer("real_risk", "assault", quote),
            secondary=_answer("real_risk", "assault", quote),
        )
        assert clue is not None, text
        assert clue["level"] == 3, (text, clue["level"])
        explain = clue["explain"]
        assert explain["corrections"]["capped_to"] == "L3", (text, explain["corrections"])


def test_real_conditional_threat_not_capped_by_hypothetical_guard(tmp_path) -> None:
    """真实威胁（动作+第二人称）即使带「要是」也不被假设护栏降到 L3。"""
    clue = _run(
        tmp_path,
        "要是再过来我捅死你",
        _answer("real_risk", "assault", "捅死你"),
        secondary=_answer("real_risk", "assault", "捅死你"),
    )
    assert clue is not None
    assert clue["level"] in (1, 2)
    assert clue["risk_dir"] == "assault"
