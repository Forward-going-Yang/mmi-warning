# -*- coding: utf-8 -*-
"""AI-3 判级收口（Lead 集成）端到端测试。

覆盖总计划 §1/任务书 §3 的验收点（pipeline.py 为 Lead 写域）：
- 合并开关：grading.merge.enabled=false（默认）不出合并卡/不写 merged_from；true 时按 window_sec 生效；
- 多风险：explain.risk_dirs 主方向在前、去重、最多 3 个，explain.risk_labels 中文标签；
- 冲突策略：规则 vs 主判方向冲突按 grading.source_priority 选源，写 multi_source_conflict + 两个来源；
- 规则兜底多方向：LLM 关闭时 decide_rules_only 多方向打分，歧义 → danger + risk_ambiguous + L2；
- AI 不可用：reason_model_hidden / dialog_annotation.status=failed / ai_unavailable，不伪造批注；
- 批注只解释：批注逐条 risk 后端覆盖为主判 risk_dir、role=explain_only，判级字段不变。
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional

import pytest

from app import config as config_mod
from app import dialog_annotate as da
from app import grading_context as gc
from app.db import Database
from app.pipeline import CenterPipeline


def _review(**overrides: Any) -> Dict[str, Any]:
    """慢路径假 review（不联网）：默认 real_risk + 有效引用。"""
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


def _make_pipe(tmp_path, *, disabled=(), grading=None):
    """建一条离线 center pipeline（sqlite 临时库 + 本地 expected 文件，不联网）。"""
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
            "disabled": list(disabled),
            "expected_path": str(tmp_path / "service_expected.yaml"),
            "registry_path": str(tmp_path / "service_registry.yaml"),
        },
    }
    overrides["grading"].update(grading or {})
    cfg = config_mod.load_config(overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _event(text: str, ts: int, node: str = "cell-07-bed-01") -> Dict[str, Any]:
    return {
        "event_id": "E-%s-%s" % (node, ts),
        "ts": ts,
        "node_id": node,
        "type": "text",
        "text": text,
    }


def _seed(pipe: CenterPipeline, items: List[Any], node: str = "cell-07-bed-01") -> None:
    """灌快路径（只入候选/会话缓冲，不跑定时器）。"""
    for ts, text in items:
        pipe._run_context(_event(text, ts, node), transcript=None, audio_path=None)


def _session(pipe: CenterPipeline, session_id: str = "cell-07-bed-01") -> Dict[str, Any]:
    with pipe._ctx_lock:
        return dict(pipe._ctx_sessions.get(session_id) or {})


def _finalize(
    pipe: CenterPipeline,
    review: Optional[Dict[str, Any]] = None,
    session_id: str = "cell-07-bed-01",
) -> None:
    """直接跑慢路径单条判级（review=None 时要求 LLM 关闭）。"""
    if review is None:
        def _forbid(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            raise AssertionError("LLM 已关闭，慢路径不应调用 _context_semantic_review")

        pipe._context_semantic_review = _forbid  # type: ignore[assignment]
    else:
        def _fake(payload: Dict[str, Any]) -> Dict[str, Any]:
            return dict(review)

        pipe._context_semantic_review = _fake  # type: ignore[assignment]
    session = _session(pipe, session_id)
    candidates = list(session.get("candidates") or [])
    entries = list(session.get("entries") or [])
    assert candidates, "快路径没有产生候选句"
    pipe._finalize_candidate(session_id, candidates[-1], entries, [], 0, "")


def _clues(db: Database) -> List[Any]:
    return list(db._conn().execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id").fetchall())


def _explain_of(row: Any) -> Dict[str, Any]:
    explain = row["explain"]
    if isinstance(explain, str):
        return json.loads(explain)
    return explain or {}


# ---------------------------------------------------------------------------
# §1.2 合并开关
# ---------------------------------------------------------------------------


def test_merge_disabled_by_default_does_not_emit(monkeypatch, tmp_path) -> None:
    """enabled=false（默认）：finalize 不调用 _emit_window_merge，不出合并卡/merged_from。"""
    pipe, db = _make_pipe(tmp_path)
    calls: List[Any] = []
    monkeypatch.setattr(pipe, "_emit_window_merge", lambda *args, **kwargs: calls.append(args))
    pipe._context_semantic_review = lambda payload: _review()  # type: ignore[assignment]
    _seed(pipe, [(1_000, "我头疼，想去医务室"), (31_000, "他说他想死，我拦住了")])
    pipe._finalize_context("cell-07-bed-01")
    assert calls == []
    for row in _clues(db):
        explain = _explain_of(row)
        context = explain.get("context") or {}
        assert not context.get("merged_from"), "关合并后不应写 merged_from"
        assert (explain.get("corrections") or {}).get("merged") is not True


def test_merge_enabled_uses_configured_window(monkeypatch, tmp_path) -> None:
    """enabled=true：调用合并分析，窗口取 grading.merge.window_sec。"""
    pipe, _db = _make_pipe(
        tmp_path,
        grading={"merge": {"enabled": True, "window_sec": 30}},
    )
    calls: List[Any] = []
    monkeypatch.setattr(pipe, "_emit_window_merge", lambda *args, **kwargs: calls.append(args))
    pipe._context_semantic_review = lambda payload: _review()  # type: ignore[assignment]
    _seed(pipe, [(1_000, "我头疼，想去医务室"), (31_000, "他说他想死，我拦住了")])
    pipe._finalize_context("cell-07-bed-01")
    assert len(calls) == 1
    assert calls[0][3] == 30_000


# ---------------------------------------------------------------------------
# §1.1 多风险方向
# ---------------------------------------------------------------------------


def test_explain_risk_dirs_main_first_and_max_three(tmp_path) -> None:
    """一条线索可带主+次方向：主方向在第一位、去重、最多 3 个、中文标签。"""
    pipe, db = _make_pipe(tmp_path)
    _seed(pipe, [(1_000, "他说他想死，还说藏了一把刀在床下")])
    _finalize(pipe, _review(risk_dir="suicide", quote="想死"))
    rows = _clues(db)
    assert rows
    explain = _explain_of(rows[-1])
    dirs = explain.get("risk_dirs")
    assert isinstance(dirs, list) and dirs
    assert dirs[0] == rows[-1]["risk_dir"] == "suicide"
    assert len(dirs) <= 3
    assert len(dirs) == len(set(dirs))
    assert "contraband" in dirs
    labels = explain.get("risk_labels")
    assert isinstance(labels, list) and len(labels) == len(dirs)
    assert labels[0] == "自杀风险"
    assert "违禁品" in labels


def test_risk_dirs_helper_contract(tmp_path) -> None:
    """grading_context.risk_dirs_for：主方向/次方向/去重/上限。"""
    dirs = gc.risk_dirs_for("suicide", text="他说他想死，还藏了一把刀")
    assert dirs[0] == "suicide"
    assert "contraband" in dirs
    assert len(dirs) <= 3
    assert len(dirs) == len(set(dirs))
    assert gc.risk_dirs_for("none", text="他说他想死") == ["none"]
    assert gc.risk_dirs_for("assault", extras=["assault", "suicide"]) == ["assault", "suicide"]


# ---------------------------------------------------------------------------
# §1.4 冲突策略
# ---------------------------------------------------------------------------


def test_source_conflict_default_model_and_rule_priority(tmp_path) -> None:
    """规则 suicide vs 主判 assault：默认 model；source_priority 可按 risk_dir 指定 rule。"""
    text = "他说他想死"
    pipe, db = _make_pipe(tmp_path)
    _seed(pipe, [(1_000, text)])

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("fast path 不应调用 LLM")

    pipe._emit_direct_threat_ai = _forbid  # type: ignore[assignment]
    _finalize(pipe, _review(risk_dir="assault", quote="想死"))
    row = _clues(db)[-1]
    explain = _explain_of(row)
    assert explain.get("multi_source_conflict") is True
    conflict = explain.get("source_conflict") or {}
    assert conflict["rule"]["risk_dir"] == "suicide"
    assert conflict["model"]["risk_dir"] == "assault"
    assert conflict["chosen"] == "model"
    assert row["risk_dir"] == "assault"

    pipe2, db2 = _make_pipe(
        tmp_path / "rule",
        grading={"source_priority": {"suicide": "rule"}},
    )
    pipe2._emit_direct_threat_ai = _forbid  # type: ignore[assignment]
    _seed(pipe2, [(1_000, text)])
    _finalize(pipe2, _review(risk_dir="assault", quote="想死"))
    row2 = _clues(db2)[-1]
    explain2 = _explain_of(row2)
    assert explain2.get("multi_source_conflict") is True
    assert (explain2.get("source_conflict") or {})["chosen"] == "rule"
    assert row2["risk_dir"] == "suicide"


# ---------------------------------------------------------------------------
# §1.5 规则兜底多方向
# ---------------------------------------------------------------------------


def test_rules_only_multi_direction_ambiguous(tmp_path) -> None:
    """LLM 关闭：多方向并列/分差小 → danger + risk_ambiguous + L2 待复核。"""
    text = "我藏了一把刀，还说要翻墙"
    scores = gc.score_rule_risk_dirs(text)
    rule_dir, ambiguous = gc.pick_rule_risk_dir(scores)
    assert ambiguous, "预期该文本多方向并列（scores=%r）" % scores
    assert rule_dir == "danger"
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    _seed(pipe, [(1_000, text)])
    _finalize(pipe, None)
    row = _clues(db)[-1]
    explain = _explain_of(row)
    assert explain.get("risk_ambiguous") is True
    assert explain.get("rules_only") is True
    assert row["risk_dir"] == "danger"
    assert int(row["level"]) == 2


def test_rules_only_single_direction_not_ambiguous(tmp_path) -> None:
    """LLM 关闭：单方向文本仍出 L1/L2/L3，不被歧义规则误伤。"""
    text = "我今晚翻墙跑出去"
    scores = gc.score_rule_risk_dirs(text)
    _dir, ambiguous = gc.pick_rule_risk_dir(scores)
    assert ambiguous is False
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    _seed(pipe, [(1_000, text)])
    _finalize(pipe, None)
    row = _clues(db)[-1]
    explain = _explain_of(row)
    assert explain.get("risk_ambiguous") is False
    assert row["risk_dir"] == "escape"
    assert row["level"] in (1, 2, 3)


# ---------------------------------------------------------------------------
# §1.4 AI 不可用标记
# ---------------------------------------------------------------------------


def test_ai_unavailable_marks_explain(tmp_path) -> None:
    """LLM 关闭：reason_model_hidden=true、dialog_annotation.status=failed、不伪造批注。"""
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    _seed(pipe, [(1_000, "我想死")])
    _finalize(pipe, None)
    explain = _explain_of(_clues(db)[-1])
    assert explain.get("ai_unavailable") is True
    assert explain.get("reason_model_hidden") is True
    annotation = explain.get("dialog_annotation") or {}
    assert annotation.get("status") == da.STATUS_FAILED
    assert annotation.get("role") == da.ROLE_EXPLAIN_ONLY
    assert annotation.get("ai_unavailable") is True
    assert annotation.get("lines") == []
    assert "AI" in str(annotation.get("error") or "")


def test_fast_channel_l1_multi_risk_and_ai_marker(tmp_path) -> None:
    """快通道 L1 卡同样带多风险与 AI 不可用标记（LLM 关闭时只存不判）。"""
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    pipe._run_context(
        _event("救命，他拿刀砍人", 1_000), transcript=None, audio_path=None
    )
    rows = _clues(db)
    assert rows, "硬信号快通道应出 L1"
    assert int(rows[-1]["level"]) == 1
    explain = _explain_of(rows[-1])
    assert explain.get("risk_dirs", [None])[0] == rows[-1]["risk_dir"]
    assert "assault" in explain.get("risk_dirs")
    assert len(explain.get("risk_labels") or []) == len(explain["risk_dirs"])
    assert explain.get("ai_unavailable") is True
    assert explain.get("reason_model_hidden") is True
    assert (explain.get("dialog_annotation") or {}).get("status") == da.STATUS_FAILED


# ---------------------------------------------------------------------------
# §1.3 批注只解释（pipeline 写回端到端）
# ---------------------------------------------------------------------------


class _RecordingDB:
    def __init__(self, explain: Dict[str, Any]) -> None:
        self.explain = dict(explain)
        self.writes: List[Dict[str, Any]] = []

    def get_clue_explain(self, clue_id: str) -> Dict[str, Any]:
        return dict(self.explain)

    def update_clue_explain(self, clue_id: str, explain: Dict[str, Any]) -> bool:
        self.writes.append(dict(explain))
        return True


class _WrongRiskClient:
    """模型批注故意给出与主判不同的方向，验证后端强制覆盖。"""

    def chat_json(self, messages, schema_hint=None, timeout_s=None, retries=None, max_tokens=None):
        return {
            "lines": [
                {"idx": 1, "risk": "suicide", "evidence": "想死", "annotation": "表达轻生念头"},
                {"idx": 2, "risk": "escape", "evidence": "翻墙", "annotation": "提到翻墙"},
            ],
            "summary": {"risk_types": ["suicide", "escape"], "level_hint": "L1", "reason": "x", "plan": "", "measures": []},
        }


def test_annotation_is_explain_only_end_to_end(tmp_path) -> None:
    """批注逐条 risk 被覆盖为主判 risk_dir，role=explain_only，判级字段不变。"""
    pipe, _db = _make_pipe(tmp_path)
    db = _RecordingDB({"schema": "explain.v1", "clue_id": "C-9", "grade": "L2", "risk_dir": "assault"})
    pipe.db = db
    pipe.llm = _WrongRiskClient()
    lines = [
        {"idx": 1, "text": "他说他想死"},
        {"idx": 2, "text": "还说今晚翻墙出去"},
    ]
    window = {"clue_id": "C-9", "risk_dir": "assault", "level": 2}
    pipe._run_dialog_annotation("C-9", lines, window)
    assert len(db.writes) == 1
    explain = db.writes[0]
    assert explain["grade"] == "L2"
    assert explain["risk_dir"] == "assault"
    annotation = explain["dialog_annotation"]
    assert annotation["role"] == da.ROLE_EXPLAIN_ONLY
    assert annotation["status"] == da.STATUS_READY
    assert [line["risk"] for line in annotation["lines"]] == ["assault", "assault"]
    assert annotation["summary"]["risk_types"] == ["assault"]


def test_annotation_failure_marks_ai_unavailable(tmp_path) -> None:
    """批注 AI 调用失败：status=failed + ai_unavailable，不写伪造批注内容。"""
    pipe, _db = _make_pipe(tmp_path)
    db = _RecordingDB({"schema": "explain.v1", "clue_id": "C-9", "grade": "L2"})
    pipe.db = db

    class _BoomClient:
        def chat_json(self, *args, **kwargs):
            raise RuntimeError("llm down")

    pipe.llm = _BoomClient()
    window = {"clue_id": "C-9", "risk_dir": "suicide", "level": 2}
    pipe._run_dialog_annotation("C-9", [{"idx": 1, "text": "我想死"}], window)
    explain = db.writes[0]
    annotation = explain["dialog_annotation"]
    assert annotation["status"] == da.STATUS_FAILED
    assert annotation["role"] == da.ROLE_EXPLAIN_ONLY
    assert annotation["lines"] == []
    assert explain["ai_unavailable"] is True
    assert explain["reason_model_hidden"] is True
