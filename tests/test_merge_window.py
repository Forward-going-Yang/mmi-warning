"""app.merge_window 的单元测试（pytest 风格，纯 assert）。

运行方式（仓库根目录）::

    python -m pytest tests/test_merge_window.py -v

未安装 pytest 时也可直接执行本文件作为兜底::

    python tests/test_merge_window.py
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config as config_mod  # noqa: E402
from app.db import Database  # noqa: E402
from app.merge_window import (  # noqa: E402
    DEFAULT_MAX_CHARS,
    DEFAULT_WINDOW_MS,
    MAX_LEVEL,
    MERGED_SEPARATOR,
    build_merged_text,
    is_merge_worthy,
    merge_level,
    should_merge,
)
from app.pipeline import CenterPipeline  # noqa: E402


def msg(ts: int, text: str, session_id: str | None = "s1") -> dict:
    """构造一条消息；session_id=None 表示不写该字段。"""
    item: dict = {"ts": ts, "text": text}
    if session_id is not None:
        item["session_id"] = session_id
    return item


# ---------------------------------------------------------------------------
# should_merge
# ---------------------------------------------------------------------------

def test_three_messages_within_window_merge() -> None:
    """三条消息在 60 秒内、时间差均不超过窗口，应合并。"""
    messages = [
        msg(1_000, "我肚子疼"),
        msg(31_000, "想去医务室"),
        msg(61_000, "麻烦安排一下"),
    ]
    assert should_merge(messages) is True
    assert should_merge(messages, window_ms=DEFAULT_WINDOW_MS) is True


def test_messages_beyond_window_do_not_merge() -> None:
    """相邻两条间隔超过 60 秒时不应合并。"""
    messages = [
        msg(0, "第一条"),
        msg(30_000, "第二条"),
        msg(90_001, "第三条"),  # 与第二条间隔 60001ms，大于 60000ms
    ]
    assert should_merge(messages) is False


def test_gap_equal_to_window_still_merges() -> None:
    """间隔恰好等于窗口（边界值）仍应合并。"""
    assert should_merge([msg(0, "甲"), msg(60_000, "乙")]) is True


def test_different_sessions_do_not_merge() -> None:
    """不同 session_id 的消息不应合并。"""
    messages = [
        msg(0, "A 会话消息", session_id="session-a"),
        msg(1_000, "B 会话消息", session_id="session-b"),
    ]
    assert should_merge(messages) is False


def test_missing_session_id_is_treated_as_same_session() -> None:
    """缺省 session_id 的消息视为同一会话；与显式会话仍不同。"""
    assert should_merge([msg(0, "甲", None), msg(1_000, "乙", None)]) is True
    assert should_merge([msg(0, "甲", None), msg(1_000, "乙", "s1")]) is False


def test_single_message_does_not_merge() -> None:
    """只有一条消息时不能合并；空输入同样不能。"""
    assert should_merge([msg(0, "只有一条")]) is False
    assert should_merge([]) is False
    assert should_merge(None) is False


def test_input_order_does_not_matter() -> None:
    """入参乱序时仍按 ts 排序后判定。"""
    messages = [msg(61_000, "丙"), msg(1_000, "甲"), msg(31_000, "乙")]
    assert should_merge(messages) is True


def test_negative_or_invalid_window_rejects_merge() -> None:
    """非法窗口参数直接判定为不可合并。"""
    messages = [msg(0, "甲"), msg(1_000, "乙")]
    assert should_merge(messages, window_ms=-1) is False
    assert should_merge(messages, window_ms="oops") is False  # type: ignore[arg-type]


def test_messages_without_usable_ts_are_ignored_for_windowing() -> None:
    """缺少可用 ts 的消息不参与窗口判定；可用时间戳不足两条则不合并。"""
    messages = [
        msg(0, "甲"),
        {"ts": "not-a-number", "text": "乙", "session_id": "s1"},
    ]
    assert should_merge(messages) is False


# ---------------------------------------------------------------------------
# build_merged_text
# ---------------------------------------------------------------------------

def test_build_merged_text_orders_by_time_and_joins() -> None:
    """按时间升序拼接，使用「；」分隔。"""
    messages = [msg(3_000, "第三句"), msg(1_000, "第一句"), msg(2_000, "第二句")]
    expected = MERGED_SEPARATOR.join(["第一句", "第二句", "第三句"])
    assert build_merged_text(messages) == expected


def test_build_merged_text_drops_empty_and_whitespace_texts() -> None:
    """空串、纯空白与缺失 text 均被丢弃。"""
    messages = [
        msg(0, ""),
        msg(1_000, "   "),
        msg(2_000, "有效内容"),
        {"ts": 3_000, "session_id": "s1"},
    ]
    assert build_merged_text(messages) == "有效内容"


def test_build_merged_text_truncates_to_max_chars() -> None:
    """超长结果按 max_chars 截断，长度不超过上限。"""
    messages = [msg(0, "甲" * 8), msg(1_000, "乙" * 8)]
    merged = build_merged_text(messages, max_chars=10)
    assert len(merged) == 10
    assert merged == ("甲" * 8 + MERGED_SEPARATOR + "乙" * 8)[:10]
    long_text = build_merged_text(messages, max_chars=DEFAULT_MAX_CHARS)
    assert len(long_text) <= DEFAULT_MAX_CHARS


def test_build_merged_text_empty_inputs() -> None:
    """空列表、None 与非正 max_chars 均返回空串。"""
    assert build_merged_text([]) == ""
    assert build_merged_text(None) == ""
    assert build_merged_text([msg(0, "内容")], max_chars=0) == ""


# ---------------------------------------------------------------------------
# merge_level
# ---------------------------------------------------------------------------

def test_merge_level_never_lowers_level() -> None:
    """合并后等级不低于单条最高等级。"""
    assert merge_level([1, 2], 1) == 2
    assert merge_level([2, 2], 1) == 2
    assert merge_level([3], 2) == 3


def test_merge_level_uses_higher_judged_level() -> None:
    """LLM 判定更高时采用判定值。"""
    assert merge_level([1, 1], 3) == 3
    assert merge_level([0, 1], 2) == 2


def test_merge_level_capped_at_max_level() -> None:
    """结果不超过 MAX_LEVEL（3）。"""
    assert MAX_LEVEL == 3
    assert merge_level([3, 3], 3) == 3
    assert merge_level([2], 9) == 3
    assert merge_level([5], 1) == 3


def test_merge_level_with_none_judged_level() -> None:
    """judged_level 为空时返回 None（即使单条等级很高）。"""
    assert merge_level([3, 3], None) is None
    assert merge_level([], None) is None


def test_merge_level_handles_empty_and_none_single_levels() -> None:
    """单条等级为空列表或含 None 时按 0 处理。"""
    assert merge_level([], 2) == 2
    assert merge_level([None, None], 1) == 1
    assert merge_level(None, 0) == 0


def test_merge_level_zero_judged_level_is_honoured() -> None:
    """judged_level=0 是合法值，不应与 None 混淆。"""
    assert merge_level([1], 0) == 1
    assert merge_level([], 0) == 0


# ---------------------------------------------------------------------------
# is_merge_worthy
# ---------------------------------------------------------------------------

def test_is_merge_worthy_for_multi_clause_text() -> None:
    """长度足够且含两个不同分句时值得合并。"""
    assert is_merge_worthy("您好；我想找一下值班民警。") is True
    assert is_merge_worthy("第一件事，第二件事。") is True


def test_is_merge_worthy_rejects_single_clause() -> None:
    """长度足够但只有一个分句（单句）时不值得合并。"""
    assert is_merge_worthy("我肚子非常疼需要马上看医生") is False


def test_is_merge_worthy_rejects_short_or_empty_text() -> None:
    """过短、空白、非字符串输入均不值得合并。"""
    assert is_merge_worthy("") is False
    assert is_merge_worthy("   ") is False
    assert is_merge_worthy("短；句") is False
    assert is_merge_worthy(None) is False  # type: ignore[arg-type]


def test_is_merge_worthy_requires_distinct_clauses() -> None:
    """分句去重后不足两个时返回 False。"""
    assert is_merge_worthy("同样的话；同样的话；同样的话") is False


# ---------------------------------------------------------------------------
# B1（2026-12-18）：_emit_window_merge 单卡抑制 / 合并等级 / 关闭不变
# ---------------------------------------------------------------------------

#: 同会话窗口内的三句：转述 L2、hedge 威胁 L3、直接威胁（规则 L1）。
REPORTED_TEXT = "他昨天跟我说“我要杀了他”，我当时就在旁边。"
HEDGED_TEXT = "你说他再这么磨蹭，我非杀了他不可，笑死。"
DIRECT_TEXT = "你等着，我今天就杀了你。"
#: 全 L3 窗口（既有 L3→L2 口径回归）。
MEDIA_TEXT = "昨晚梦到拿刀杀人"
SUICIDE_TEXT = "我有点想死"
#: 场景外影视句（被场景门控排除，不计线索但仍是窗口内发言）。
MEDIA_QUOTE_TEXT = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
#: 非候选的日常句（无风险词）：位于风险句之前，仍应计入 60s 窗口「≥2 句」。
NEUTRAL_TEXT = "我这两天睡不好"
SESSION_ID = "cell-07-bed-01"


def _base_review(**overrides: Any) -> Dict[str, Any]:
    review: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "assault",
        "confidence": 0.85,
        "reason": "测试桩：慢路径 review",
        "quote": "",
        "quote_valid": False,
        "primary_model": "test-7b",
        "secondary_model": "",
        "primary_latency_ms": 5,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }
    review.update(overrides)
    return review


_REVIEW_BY_TEXT: Dict[str, Dict[str, Any]] = {
    REPORTED_TEXT: _base_review(
        semantic="reported", quote="我要杀了他", quote_valid=True, confidence=0.8
    ),
    HEDGED_TEXT: _base_review(
        semantic="uncertain", risk_dir="none", quote="", quote_valid=False, confidence=0.3
    ),
    DIRECT_TEXT: _base_review(
        semantic="real_risk", quote="杀了你", quote_valid=True, confidence=0.9
    ),
    MEDIA_TEXT: _base_review(
        semantic="real_risk", quote="拿刀杀人", quote_valid=True, confidence=0.85
    ),
    SUICIDE_TEXT: _base_review(
        semantic="real_risk",
        risk_dir="suicide",
        quote="想死",
        quote_valid=True,
        confidence=0.7,
    ),
    MEDIA_QUOTE_TEXT: _base_review(
        semantic="fiction",
        risk_dir="assault",
        quote="他拿刀杀人",
        quote_valid=True,
        confidence=0.9,
        scene={
            "state": "excluded",
            "kind": "media",
            "reason": "影视台词",
            "confidence": 0.9,
        },
    ),
}


def _fake_slow_review(payload: Dict[str, Any]) -> Dict[str, Any]:
    text = str((payload or {}).get("transcript") or "")
    return dict(_REVIEW_BY_TEXT.get(text, _base_review()))


def _make_direct_review(confidence: Optional[float], quote: str = ""):
    """直接威胁 7B 主判桩：confidence=None 模拟真机置信缺失（单条会落 L2）。"""

    def _review(payload: Dict[str, Any], timeout_s: float = 2.0, max_tokens: int = 512):
        return {
            "available": True,
            "valid": bool(quote),
            "semantic": "real_risk",
            "risk_dir": "assault",
            "confidence": confidence,
            "plan": False,
            "reason": "测试桩：直接威胁 AI 主判",
            "quote": quote,
            "quote_valid": bool(quote),
            "primary_model": "test-7b",
            "primary_latency_ms": 5,
            "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
        }

    return _review


def _make_pipeline(
    base_path: Path,
    *,
    merge_enabled: bool = True,
    merge_window_sec: int = 60,
    direct_confidence: Optional[float] = 0.9,
    direct_quote: str = "",
) -> Tuple[CenterPipeline, Database]:
    """离线 pipeline：临时 sqlite + 桩 review + push 关闭。"""
    base_path = Path(base_path)
    base_path.mkdir(parents=True, exist_ok=True)
    cfg = config_mod.load_config(
        overrides={
            "db": {"path": str(base_path / "wscf.db"), "backend": "sqlite"},
            "grading": {
                "mode": "context",
                "shadow_ai": {"enabled": False},
                "ai_review": {"enabled": False},
                "merge": {
                    "enabled": bool(merge_enabled),
                    "window_sec": int(merge_window_sec),
                },
            },
            "push": {"enabled": False},
            # 隔离仓库里的 service_expected/registry：可用性只由 disabled 决定。
            "services": {
                "mode": "split",
                "disabled": [],
                "expected_path": str(base_path / "service_expected.yaml"),
                "registry_path": str(base_path / "service_registry.yaml"),
            },
        }
    )
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._schedule_dialog_annotation = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._context_semantic_review = _fake_slow_review  # type: ignore[assignment]
    pipe._direct_threat_ai_review = _make_direct_review(  # type: ignore[assignment]
        direct_confidence, direct_quote
    )
    return pipe, db


def _event(text: str, ts: int) -> Dict[str, Any]:
    return {
        "event_id": "E-%s" % ts,
        "ts": ts,
        "node_id": SESSION_ID,
        "type": "text",
        "text": text,
        "kws": [],
        "aed": [],
    }


def _feed(pipe: CenterPipeline, items: List[Tuple[str, int]]) -> None:
    for text, ts in items:
        pipe._run_context(_event(text, ts), transcript=None, audio_path=None)


def _clue_rows(db: Database) -> List[Dict[str, Any]]:
    rows = list(
        db._conn()
        .execute(
            "SELECT clue_id, ts, level, status, grade_status, explain FROM clues "
            "WHERE session_id=? ORDER BY clue_id",
            (SESSION_ID,),
        )
        .fetchall()
    )
    result: List[Dict[str, Any]] = []
    for row in rows:
        explain = row["explain"]
        if isinstance(explain, str):
            explain = json.loads(explain or "{}")
        result.append(
            {
                "clue_id": str(row["clue_id"]),
                "ts": int(row["ts"]),
                "level": int(row["level"]),
                "status": str(row["status"] or ""),
                "grade_status": row["grade_status"],
                "explain": explain if isinstance(explain, dict) else {},
            }
        )
    return result


def _is_merged(row: Dict[str, Any]) -> bool:
    corrections = row["explain"].get("corrections")
    return isinstance(corrections, dict) and corrections.get("merged") is True


def _visible_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """模拟 8502 默认线索查询（only_new=1）：grade_status 非空的行才上屏。"""
    return [row for row in rows if str(row.get("grade_status") or "").strip()]


@pytest.fixture()
def merge_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 grading_runtime 状态文件，避免仓库/其他测试的 merge 开关残留。"""
    state_file = tmp_path / "grading_runtime.yaml"
    for key in (
        "WSCF_GRADING_RUNTIME",
        "WSCF_GRADING_STATE",
        "WSCF_GRADING_STATE_PATH",
        "WSCF_RUNTIME_STATE",
    ):
        monkeypatch.setenv(key, str(state_file))
    from app import grading_runtime

    grading_runtime.reset_cache()
    try:
        yield state_file
    finally:
        grading_runtime.reset_cache()
        grading_runtime.set_startup_config(merge_enabled=False)


def test_merge_window_outputs_one_l1_card_and_suppresses_singles(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：<60s 窗口 → 仅一条可见合并卡（L1），窗口内单条卡保留 DB 但 suppressed。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(
        pipe,
        [
            (REPORTED_TEXT, 1_000_000),
            (HEDGED_TEXT, 1_020_000),
            (DIRECT_TEXT, 1_040_000),
        ],
    )
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1, [row["clue_id"] for row in rows]
    assert len(singles) == 3, "窗口内单条卡应保留 DB 行：%r" % (
        [row["clue_id"] for row in singles],
    )
    card = merged[0]
    assert card["level"] == 1, "最终等级应为窗口内最高等级 L1"
    assert card["status"] == "new"
    assert str(card["grade_status"] or "").strip() == "待复核"
    context = card["explain"].get("context") or {}
    assert context.get("merged_from") == ["E-1000000", "E-1020000", "E-1040000"]
    assert context.get("merged_level_before") == "L1"
    assert card["explain"].get("suppressed") is not True

    # 只有合并卡满足 8502 默认 only_new=1 的上屏条件；单条卡不再单独上屏。
    visible = _visible_rows(rows)
    assert [row["clue_id"] for row in visible] == [card["clue_id"]]

    # 单条卡：等级不变、保留证据，但标记 suppressed + merged_into，且不算合并卡。
    assert sorted(row["level"] for row in singles) == [1, 2, 3]
    for row in singles:
        explain = row["explain"]
        single_context = explain.get("context") or {}
        assert row["status"] == "suppressed", row["clue_id"]
        assert row["grade_status"] is None, row["clue_id"]
        assert explain.get("suppressed") is True, row["clue_id"]
        assert explain.get("suppressed_by") == "window_merge", row["clue_id"]
        assert single_context.get("merged_into") == card["clue_id"], row["clue_id"]
        assert not single_context.get("merged_from"), "单条卡不得被识别为合并卡"
        corrections = explain.get("corrections") or {}
        assert corrections.get("merged") is not True, row["clue_id"]
    db.close()


def test_merge_window_direct_threat_rule_keeps_final_l1(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：直接威胁单条因 7B 置信缺失落 L2 时，窗口含直接威胁规则门 → 合并卡仍 L1。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True, direct_confidence=None)
    _feed(
        pipe,
        [
            (REPORTED_TEXT, 1_000_000),
            (HEDGED_TEXT, 1_020_000),
            (DIRECT_TEXT, 1_040_000),
        ],
    )
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1
    card = merged[0]
    assert card["level"] == 1, "含直接威胁（规则门通过）的窗口最终应为 L1"
    context = card["explain"].get("context") or {}
    assert len(context.get("merged_from") or []) == 3
    assert context.get("merged_level_before") == "L2"
    direct_single = next(
        row for row in singles if row["explain"].get("raw_text") == DIRECT_TEXT
    )
    assert direct_single["level"] == 2
    assert direct_single["status"] == "suppressed"
    assert _visible_rows(rows) == [card]
    db.close()


def test_merge_window_all_l3_still_l2_and_single_card_visible(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """全 L3 窗口保持既有 L3→L2 口径；单条卡被抑制，只剩合并卡上屏。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(pipe, [(MEDIA_TEXT, 1_000_000), (SUICIDE_TEXT, 1_020_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1
    card = merged[0]
    assert card["level"] == 2, "既有 L3→L2 合并口径不得回归"
    context = card["explain"].get("context") or {}
    assert context.get("merged_level_before") == "L3"
    assert len(context.get("merged_from") or []) == 2
    assert sorted(row["level"] for row in singles) == [3, 3]
    assert all(row["status"] == "suppressed" for row in singles)
    assert _visible_rows(rows) == [card]
    db.close()


def test_merge_window_off_behavior_unchanged(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """merge 关闭：不合并、不抑制，三句各自成卡且全部保持待复核上屏。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=False)
    _feed(
        pipe,
        [
            (REPORTED_TEXT, 1_000_000),
            (HEDGED_TEXT, 1_020_000),
            (DIRECT_TEXT, 1_040_000),
        ],
    )
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    assert len(rows) == 3
    assert [row for row in rows if _is_merged(row)] == []
    assert sorted(row["level"] for row in rows) == [1, 2, 3]
    for row in rows:
        assert row["status"] == "new", row["clue_id"]
        assert str(row["grade_status"] or "").strip() == "待复核", row["clue_id"]
        assert row["explain"].get("suppressed") is not True, row["clue_id"]
        assert not (row["explain"].get("context") or {}).get("merged_from")
        assert not (row["explain"].get("context") or {}).get("merged_into")
    assert len(_visible_rows(rows)) == 3
    db.close()


def test_merge_window_requires_two_lines_and_60s_span(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """不足 2 句或超过 60s 窗口：不出合并卡、不抑制单条卡。"""
    # 单句窗口：只有一条直接威胁单卡。
    pipe_one, db_one = _make_pipeline(tmp_path / "one", merge_enabled=True)
    _feed(pipe_one, [(DIRECT_TEXT, 1_000_000)])
    pipe_one._finalize_context(SESSION_ID)
    rows_one = _clue_rows(db_one)
    assert len(rows_one) == 1
    assert not _is_merged(rows_one[0])
    assert rows_one[0]["status"] == "new"
    assert rows_one[0]["grade_status"] == "待复核"
    assert rows_one[0]["explain"].get("suppressed") is not True
    db_one.close()

    # 两句间隔 61s：窗口 [0, 60s] 内只有第一句，不合并、不抑制。
    pipe_gap, db_gap = _make_pipeline(tmp_path / "gap", merge_enabled=True)
    _feed(pipe_gap, [(MEDIA_TEXT, 2_000_000), (SUICIDE_TEXT, 2_061_000)])
    pipe_gap._finalize_context(SESSION_ID)
    rows_gap = _clue_rows(db_gap)
    assert [row for row in rows_gap if _is_merged(row)] == []
    assert [row for row in rows_gap if not _is_merged(row)] and all(
        row["status"] == "new" for row in rows_gap
    )
    db_gap.close()


def test_merge_window_is_idempotent_no_duplicate_cards(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """同一窗口重复分析（如跨重启重放）不重复出合并卡/不重复抑制。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(pipe, [(MEDIA_TEXT, 1_000_000), (SUICIDE_TEXT, 1_020_000)])
    with pipe._ctx_lock:
        session = pipe._ctx_session_locked(SESSION_ID)
        candidates = [dict(item) for item in (session.get("candidates") or [])]
        entries = [dict(item) for item in (session.get("entries") or [])]
    pipe._finalize_context(SESSION_ID)
    rows_after_first = _clue_rows(db)
    merged_after_first = [row for row in rows_after_first if _is_merged(row)]
    assert len(merged_after_first) == 1

    # 清掉内存幂等键，模拟重启后窗口内已有合并卡：应直接返回、不产生第二张。
    with pipe._ctx_lock:
        pipe._ctx_session_locked(SESSION_ID)["merged_windows"] = []
    pipe._emit_window_merge(SESSION_ID, candidates, entries, 60_000)
    rows_after_second = _clue_rows(db)
    assert len(rows_after_second) == len(rows_after_first)
    assert len([row for row in rows_after_second if _is_merged(row)]) == 1
    assert len(_visible_rows(rows_after_second)) == 1
    db.close()


def test_merge_window_includes_preceding_neutral_sentence(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：风险句之前的非候选日常句也计入 60s 窗口（≥2 句 + ≥1 风险 → 合并）。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(pipe, [(NEUTRAL_TEXT, 1_000_000), (SUICIDE_TEXT, 1_010_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1, [row["clue_id"] for row in rows]
    card = merged[0]
    assert card["level"] == 2, "L3 单句窗口合并应 L2"
    context = card["explain"].get("context") or {}
    assert context.get("merged_from") == ["E-1000000", "E-1010000"]
    assert context.get("merged_level_before") == "L3"
    assert NEUTRAL_TEXT in str(card["explain"].get("raw_text") or "")
    assert len(singles) == 1 and singles[0]["status"] == "suppressed"
    assert _visible_rows(rows) == [card]
    db.close()


def test_merge_window_counts_scene_excluded_line_and_direct_threat(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：一句场景外 + 一句直接威胁（7B 置信缺失）→ 仍只出一条 L1 合并卡。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True, direct_confidence=None)
    _feed(pipe, [(MEDIA_QUOTE_TEXT, 1_000_000), (DIRECT_TEXT, 1_020_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    # 场景外影视句不出线索；直接威胁单条（7B 置信缺失）落 L2。
    assert len(singles) == 1 and singles[0]["explain"].get("raw_text") == DIRECT_TEXT
    assert singles[0]["level"] == 2
    assert len(merged) == 1, "窗口内 ≥2 句 + ≥1 风险应出合并卡"
    card = merged[0]
    assert card["level"] == 1, "窗口含直接威胁规则门 → 最终 L1"
    context = card["explain"].get("context") or {}
    assert context.get("merged_from") == ["E-1000000", "E-1020000"]
    assert context.get("merged_level_before") == "L2"
    assert MEDIA_QUOTE_TEXT not in str(card["explain"].get("raw_text") or "")
    assert singles[0]["status"] == "suppressed"
    assert _visible_rows(rows) == [card]
    db.close()


def test_merge_window_merges_without_scan_hit(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：转述+hedge 句均无 scan 词命中，但有风险线索 → 仍合并为 L2 单卡。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(pipe, [(REPORTED_TEXT, 1_000_000), (HEDGED_TEXT, 1_030_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1, [row["clue_id"] for row in rows]
    card = merged[0]
    assert card["level"] == 2
    context = card["explain"].get("context") or {}
    assert context.get("merged_from") == ["E-1000000", "E-1030000"]
    assert context.get("merged_level_before") == "L2"
    assert sorted(row["level"] for row in singles) == [2, 3]
    assert all(row["status"] == "suppressed" for row in singles)
    assert _visible_rows(rows) == [card]
    db.close()


def test_merge_window_consecutive_windows_do_not_double_merge(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """B1：同一会话连续两个窗口各自合并；窗口起点扩展不得回卷进上个窗口。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True)
    _feed(pipe, [(MEDIA_TEXT, 1_000_000), (SUICIDE_TEXT, 1_020_000)])
    pipe._finalize_context(SESSION_ID)
    _feed(pipe, [(MEDIA_TEXT, 1_070_000), (SUICIDE_TEXT, 1_080_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 2, [row["clue_id"] for row in rows]
    assert len(singles) == 4
    assert all(row["status"] == "suppressed" for row in singles)
    assert all(row["level"] == 2 for row in merged)
    first_context = merged[0]["explain"].get("context") or {}
    second_context = merged[1]["explain"].get("context") or {}
    assert first_context.get("merged_from") == ["E-1000000", "E-1020000"]
    assert second_context.get("merged_from") == ["E-1070000", "E-1080000"]
    assert _visible_rows(rows) == merged
    db.close()


def test_merge_window_short_neutral_then_direct_threat_is_one_l1_card(
    tmp_path: Path, merge_runtime: Path
) -> None:
    """短窗回归：中性句 + 直接威胁（7B 置信缺失）→ 只出 1 张 L1 合并卡，merged_from 非空。"""
    pipe, db = _make_pipeline(tmp_path, merge_enabled=True, direct_confidence=None)
    _feed(pipe, [(NEUTRAL_TEXT, 1_000_000), (DIRECT_TEXT, 1_010_000)])
    pipe._finalize_context(SESSION_ID)

    rows = _clue_rows(db)
    merged = [row for row in rows if _is_merged(row)]
    singles = [row for row in rows if not _is_merged(row)]
    assert len(merged) == 1, "短窗应只出一条合并卡：%r" % (
        [row["clue_id"] for row in rows],
    )
    card = merged[0]
    assert card["level"] == 1
    context = card["explain"].get("context") or {}
    assert context.get("merged_from") == ["E-1000000", "E-1010000"]
    assert context.get("merged_level_before") == "L2"
    assert len(singles) == 1 and singles[0]["level"] == 2
    assert singles[0]["status"] == "suppressed"
    assert _visible_rows(rows) == [card]
    db.close()


def _main() -> int:
    """无 pytest 时的兜底执行入口：运行本模块全部 test_ 函数。"""
    failures = 0
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_")
        and callable(obj)
        and not inspect.signature(obj).parameters
    ]
    for name, func in tests:
        try:
            func()
        except AssertionError:
            failures += 1
            print(f"FAIL {name}")
        else:
            print(f"PASS {name}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
