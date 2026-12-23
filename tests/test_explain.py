# -*- coding: utf-8 -*-
"""F-002：统一解释对象 ExplainV1 的组装、守卫/修正归一化与落库透传。

覆盖：
- build_explain_v1 的固定 schema（字段/等级/分数构成/context/measures/fast_path）；
- 快通道 semantic=null + ai_called=false（不伪造语义分）；
- guards 键名归一（threat_lexicon quote/fiction -> 契约 quotation/media）；
- quote_valid=false 时 L1 降 L2（hard constraint）；
- core.clues.explain 落库读取（SQLite 往返 + 旧线索 None + 幂等补列）。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import grading_context as gc  # noqa: E402
from app.db import Database  # noqa: E402


def _fast_explain() -> dict:
    return gc.build_explain_v1(
        trace_id="E-0001",
        ts=1_797_253_906_000,
        session_id="S-1",
        raw_text="你等着我今天就杀了你",
        grade=1,
        score=25,
        trace={"applied": [{"factor": "hard_signal", "weight": 25}]},
        context=gc.explain_context(window_ms=60_000),
        semantic=None,
        committee=None,
        factors=gc.explain_factors(
            hard_signal={"rule_id": "direct_threat", "matched": ["杀了你"]},
        ),
        guards={"fiction": False},
        quote_valid=True,
        corrections=gc.explain_corrections(
            fast_path=True, ai_called=False, hard_signal_direct=True
        ),
        measures=gc.explain_measures(level=1),
        fast_path=gc.explain_fast_path(
            matched_phrase="杀了你",
            rule_id="direct_threat",
            gate_result="pass",
            direct_threat_conditions={"first_person": True, "target": True},
            ai_called=False,
        ),
    )


def test_schema_and_grade_fields() -> None:
    explain = _fast_explain()
    assert explain["schema"] == "explain.v1"
    assert explain["grade"] == "L1"
    assert explain["trace_id"] == "E-0001"
    assert explain["ts"] == 1_797_253_906_000
    assert explain["session_id"] == "S-1"
    assert explain["raw_text"] == "你等着我今天就杀了你"
    assert explain["review_status"] == "pending"


def test_fast_path_does_not_fake_semantic_score() -> None:
    explain = _fast_explain()
    assert explain["semantic"] is None
    assert explain["committee"] is None
    assert explain["fast_path"]["ai_called"] is False
    assert explain["corrections"]["fast_path"] is True
    assert explain["corrections"]["ai_called"] is False
    assert explain["score"]["parts"]["semantic"] == 0


def test_score_block_lines_and_parts() -> None:
    explain = _fast_explain()
    score = explain["score"]
    assert score["threshold_profile"] == "hand"
    assert score["lines"] == {"l1": 65, "l2": 55, "l3": 20}
    assert set(score["parts"]) == set(gc.EXPLAIN_PART_KEYS)
    assert score["parts"]["hard_signal"] == 25
    assert sum(score["parts"].values()) == score["total"] == 25


def test_grade_none_and_measures_by_level() -> None:
    empty = gc.build_explain_v1(grade=None)
    assert empty["grade"] == "NONE"
    l1 = gc.explain_measures(level=1, push_enabled=True, min_push_level=1, sign_timeout_sec=60)
    assert l1["color"] == "red" and l1["push"] is True and l1["sign_required"] is True
    assert l1["sign_timeout_sec"] == 60 and l1["priority"] == "P0" and l1["text"] == "立即处置"
    l2 = gc.explain_measures(level=2, push_enabled=True, min_push_level=1)
    assert l2["color"] == "yellow" and l2["push"] is False
    assert l2["sign_required"] is False and l2["review_required"] is True and l2["priority"] == "P1"
    l3 = gc.explain_measures(level=3)
    assert l3["color"] == "gray" and l3["review_required"] is False and l3["priority"] == "P2"


def test_guards_contract_key_names() -> None:
    guards = gc.explain_guards(
        {"quote": True, "fiction": True, "dream": True, "past": True}, quote_valid=False
    )
    assert guards["quotation"] is True
    assert guards["media"] is True
    assert guards["dream"] is True
    assert guards["past"] is True
    assert guards["quote_valid"] is False
    for key in (
        "negation", "hypothetical", "joke", "third_person", "attempted",
    ):
        assert key in guards and guards[key] is False


def test_quote_valid_false_caps_l1() -> None:
    assert gc.cap_l1_by_quote(1, False) == (2, True)
    assert gc.cap_l1_by_quote(1, True) == (1, False)
    assert gc.cap_l1_by_quote(2, False) == (2, False)
    assert gc.cap_l1_by_quote(None, False) == (None, False)


def test_context_block_and_window_coverage() -> None:
    context = gc.explain_context(
        prev=[{"ts": 1, "text": "前句"}],
        next_items=[{"ts": 3, "text": "后句"}],
        window_ms=60_000,
        merged_from=["E-1", "E-2"],
        merged_level_before=3,
    )
    assert context["prev"] == [{"ts": 1, "text": "前句"}]
    assert context["next"] == [{"ts": 3, "text": "后句"}]
    assert context["window_sec"] == 60
    assert context["window_coverage"]["window_s"] == 60
    assert context["window_coverage"]["prev_n"] == 1
    assert context["window_coverage"]["degraded_to_single"] is False
    assert context["merged_from"] == ["E-1", "E-2"]
    assert context["merged_level_before"] == "L3"


def test_corrections_normalization() -> None:
    corrections = gc.explain_corrections(
        capped_to=3, floor_l2=True, fast_path=False, ai_called=True, merged=True
    )
    assert corrections["capped_to"] == "L3"
    assert corrections["floor_l2"] is True
    assert corrections["merged"] is True
    assert corrections["cooldown"] is False


def test_review_status_mapping() -> None:
    assert gc.explain_review_status("待复核") == "pending"
    assert gc.explain_review_status("已复核") == "reviewed"
    assert gc.explain_review_status("关闭") == "closed"
    assert gc.explain_review_status(None) == "pending"


def test_slow_path_explain_keeps_semantic_and_committee() -> None:
    explain = gc.build_explain_v1(
        grade=2,
        score=55,
        trace={"applied": [{"factor": "semantic", "weight": 40}]},
        semantic={
            "label": "real_risk",
            "model": "qwen2.5-7b-instruct-awq",
            "evidence_quotes": ["弄死你"],
            "reason": "7B=实时风险",
            "confidence": None,
            "latency_ms": 412.3,
            "available": True,
        },
        committee={
            "model_4b": "qwen3-4b-awq",
            "label": "reported",
            "reason": "转述",
            "confidence": None,
            "latency_ms": 300.1,
            "disagreement": True,
            "conservative_choice": "L2",
        },
        quote_valid=True,
    )
    assert explain["semantic"]["label"] == "real_risk"
    assert explain["semantic"]["evidence_quotes"] == ["弄死你"]
    assert explain["committee"]["model_4b"] == "qwen3-4b-awq"
    assert explain["committee"]["disagreement"] is True
    assert explain["committee"]["conservative_choice"] == "L2"


# ---------------------------------------------------------------------------
# 落库：core.clues.explain（SQLite 等价 schema，幂等补列 / 旧线索 None）
# ---------------------------------------------------------------------------


def _clue(ts: int, level: int = 1, explain: dict | None = None) -> dict:
    return {
        "ts": ts,
        "node_id": "node-a",
        "risk_dir": "assault",
        "confidence": "high",
        "level": level,
        "status": "new",
        "event_ids": ["E-%d" % ts],
        "grade_status": "待复核",
        "explain": explain,
    }


def test_explain_roundtrip_and_clue_id_fill(tmp_path: Path) -> None:
    path = str(tmp_path / "wscf.db")
    db = Database(path=path)
    explain = _fast_explain()
    assert explain["clue_id"] == ""
    stored = db.create_clue(_clue(1_000, 1, explain), [], [])
    got = db.get_clue(stored["clue_id"])
    assert got["explain"]["schema"] == "explain.v1"
    assert got["explain"]["clue_id"] == stored["clue_id"]
    assert got["explain"]["grade"] == "L1"


def test_legacy_clue_without_explain_returns_none(tmp_path: Path) -> None:
    path = str(tmp_path / "wscf.db")
    db = Database(path=path)
    stored = db.create_clue(_clue(2_000, 3, None), [], [])
    assert db.get_clue(stored["clue_id"])["explain"] is None


def test_reopen_old_db_applies_explain_column_idempotently(tmp_path: Path) -> None:
    path = str(tmp_path / "wscf.db")
    first = Database(path=path)
    created = first.create_clue(_clue(3_000, 1, _fast_explain()), [], [])
    # 再开一次：走「旧库补列」幂等路径，不得报错、不得丢数据
    second = Database(path=path)
    reloaded = second.get_clue(created["clue_id"])
    assert reloaded["explain"]["clue_id"] == created["clue_id"]


def test_old_db_without_explain_column_is_patched(tmp_path: Path) -> None:
    """模拟升级前的旧库（clues 无 explain 列）：启动补列后旧线索可读、新线索可写。"""
    path = str(tmp_path / "wscf.db")
    db = Database(path=path)
    legacy = db.create_clue(_clue(4_000, 3, None), [], [])
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE clues DROP COLUMN explain")
        conn.commit()
    finally:
        conn.close()
    upgraded = Database(path=path)  # 启动幂等补列：ADD COLUMN explain
    assert upgraded.get_clue(legacy["clue_id"])["explain"] is None
    created = upgraded.create_clue(_clue(5_000, 1, _fast_explain()), [], [])
    assert upgraded.get_clue(created["clue_id"])["explain"]["grade"] == "L1"
