# -*- coding: utf-8 -*-
"""B-002：60 秒上下文窗口严格化 + window_coverage。

窗口口径（任务书 §3）：
- 慢通道只取 |ts - 当前| <= 60000 的前 2 / 后 2 句，超窗句丢弃并计数；
- 无前/后句时 degraded_to_single=true（大屏必须显示，不得静默退化）；
- 合并窗口要求同会话、相邻 <=60s 且首尾（最早→最晚）<=60s。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import grading_context as gc  # noqa: E402
from app.merge_window import should_merge  # noqa: E402

WINDOW_MS = 60_000


def row(ts: int, text: str) -> dict:
    """构造一条上下文行。"""
    return {"ts": ts, "text": text}


# ---------------------------------------------------------------------------
# select_context_ordered：窗口过滤 + coverage
# ---------------------------------------------------------------------------


def test_out_of_window_prev_next_dropped() -> None:
    """超窗的前/后句被丢弃并计入 dropped_*，窗口内前后句保留。"""
    center = 100_000
    entries = [
        row(0, "很旧的前句"),  # |0-100k|=100s > 60s
        row(50_000, "前一句"),  # 50s
        row(70_000, "紧邻前句"),  # 30s
        row(center, "当前句"),
        row(130_000, "后一句"),  # 30s
        row(170_000, "超窗后句"),  # 70s
    ]
    selected = gc.select_context_ordered(entries, center, "当前句", 2, 2, WINDOW_MS)
    assert [item["text"] for item in selected["prev"]] == ["前一句", "紧邻前句"]
    assert [item["text"] for item in selected["next"]] == ["后一句"]
    assert selected["window_coverage"] == {
        "window_s": 60,
        "prev_n": 2,
        "next_n": 1,
        "dropped_prev": 1,
        "dropped_next": 1,
        "degraded_to_single": False,
    }


def test_degraded_to_single_when_no_sibling() -> None:
    """前后句都超窗时退化单句：degraded_to_single=true 且不静默。"""
    entries = [row(10_000, "旧句"), row(100_000, "当前句"), row(190_000, "未来句")]
    selected = gc.select_context_ordered(entries, 100_000, "当前句", 2, 2, WINDOW_MS)
    assert selected["prev"] == []
    assert selected["next"] == []
    assert selected["window_coverage"]["degraded_to_single"] is True
    assert selected["window_coverage"]["dropped_prev"] == 1
    assert selected["window_coverage"]["dropped_next"] == 1


def test_no_window_keeps_legacy_selection() -> None:
    """不传 window_ms 时保持旧行为（不过滤、coverage 如实标 window_s=None）。"""
    entries = [row(0, "前1"), row(1_000, "前2"), row(2_000, "当前"), row(5_000, "后")]
    selected = gc.select_context_ordered(entries, 2_000, "当前", 1, 1)
    assert [item["text"] for item in selected["prev"]] == ["前2"]
    assert [item["text"] for item in selected["next"]] == ["后"]
    coverage = selected["window_coverage"]
    assert coverage["window_s"] is None
    assert coverage["dropped_prev"] == 0
    assert coverage["degraded_to_single"] is False


def test_missing_ts_dropped_when_window_on() -> None:
    """缺 ts 的行无法证明在窗口内，启用窗口时丢弃并计数。"""
    entries = [{"text": "无 ts 前句"}, row(100_000, "当前句")]
    selected = gc.select_context_ordered(entries, 100_000, "当前句", 2, 2, WINDOW_MS)
    assert selected["prev"] == []
    assert selected["window_coverage"]["dropped_prev"] == 1
    assert selected["window_coverage"]["degraded_to_single"] is True


def test_filter_window_entries() -> None:
    """filter_window_entries 只保留 |ts-current|<=window。"""
    rows = [row(0, "旧"), row(100_000, "当前附近"), {"ts": None, "text": "无 ts"}]
    kept = gc.filter_window_entries(rows, 100_000, WINDOW_MS)
    assert [item["text"] for item in kept] == ["当前附近"]
    assert gc.filter_window_entries(rows, 100_000, None) == [
        {"ts": 0, "text": "旧"},
        {"ts": 100_000, "text": "当前附近"},
        {"ts": None, "text": "无 ts"},
    ]


def test_select_context_rows_newest_first() -> None:
    """select_context 兼容 DB「新的在前」顺序，并透传窗口过滤。"""
    rows = [row(130_000, "后"), row(100_000, "当前"), row(50_000, "前")]
    selected = gc.select_context(rows, 100_000, "当前", 2, 2, WINDOW_MS)
    assert [item["text"] for item in selected["prev"]] == ["前"]
    assert [item["text"] for item in selected["next"]] == ["后"]
    assert selected["window_coverage"]["window_s"] == 60


def test_window_coverage_helper_shape() -> None:
    """coverage 六字段固定（前端按此渲染，不自行推导）。"""
    coverage = gc.window_coverage(WINDOW_MS, [row(1, "前")], [], 0, 2)
    assert coverage == {
        "window_s": 60,
        "prev_n": 1,
        "next_n": 0,
        "dropped_prev": 0,
        "dropped_next": 2,
        "degraded_to_single": False,
    }


# ---------------------------------------------------------------------------
# merge_window：首尾 <= 60s 严格化
# ---------------------------------------------------------------------------


def msg(ts: int, text: str, session_id: str = "s1") -> dict:
    return {"ts": ts, "text": text, "session_id": session_id}


def test_merge_span_longer_than_window_rejected() -> None:
    """相邻都在 60s 内，但首尾跨 120s：不得合并（B-002 首尾口径）。"""
    messages = [msg(0, "甲"), msg(60_000, "乙"), msg(120_000, "丙")]
    assert should_merge(messages) is False


def test_merge_span_equal_to_window_allowed() -> None:
    """首尾恰好 60s：允许合并。"""
    messages = [msg(0, "甲"), msg(30_000, "乙"), msg(60_000, "丙")]
    assert should_merge(messages) is True


def test_merge_different_session_rejected() -> None:
    """不同会话即使时间相邻也不合并。"""
    messages = [msg(0, "甲", "a"), msg(1_000, "乙", "b")]
    assert should_merge(messages) is False
