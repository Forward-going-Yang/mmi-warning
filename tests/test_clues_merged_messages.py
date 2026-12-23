# -*- coding: utf-8 -*-
"""P1-1：合并卡原始消息（merged_messages）后端解析与查询单测。

合并卡 explain.context.merged_from 里可能是事件 id（SIM-/BOX01- 等）、数字
message_id 或 source_id；2026-12-20 §2.4 起事件 id 走
core.events.event_id -> (node_id, ts) -> public.message 解析（成员消息 source_id
可能是数字，只按 source_id 匹配会落空）。这里覆盖：解析（含 limit=None）、
事件/数字/source_id 三路匹配、顺序保持、缺失 message 降级、去重、批量 attach 只查一次、
SQL 优先取非 clue 的系统摘要行、event_ids 数组兼容。
"""

from __future__ import annotations

import json
import unittest
from typing import Any, Dict, List, Optional

from app.portal.api import clues


def _row(
    message_id: int,
    source_id: str,
    ts: int,
    text: str,
    *,
    event_ids: Optional[List[str]] = None,
    source: str = "transcript",
    level: Optional[int] = None,
    category: Optional[str] = None,
    category_zh: Optional[str] = None,
    inmate_name: Optional[str] = None,
    emotion: Optional[str] = None,
    acoustic_tags: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "message_id": message_id,
        "source_id": source_id,
        "source": source,
        "event_ids": list(event_ids or []),
        "ts": ts,
        "text": text,
        "level": level,
        "category": category,
        "category_zh": category_zh,
        "inmate_id": "I-1",
        "node_id": "N-1",
        "emotion": emotion,
        "emotion_score": 0.8 if emotion else None,
        "emotion_detail": None,
        "acoustic_tags": acoustic_tags or [],
        "inmate_name": inmate_name,
    }


ROWS = [
    _row(
        101,
        "SIM-1000-a",
        1000,
        "我想死。",
        event_ids=["SIM-1000-a"],
        level=3,
        category="suicide",
        category_zh="自杀",
        inmate_name="张三",
        emotion="sad",
        acoustic_tags=["scream"],
    ),
    _row(102, "SIM-1001-b", 2000, "这话你别跟别人讲。", event_ids=["SIM-1001-b"]),
    _row(103, "SIM-1002-c", 3000, "嗯。", event_ids=["SIM-1002-c"]),
]


class FakeDB:
    def __init__(self, rows: Optional[List[Dict[str, Any]]] = None, error: Optional[Exception] = None):
        self.rows = list(rows or [])
        self.error = error
        self.calls: List[Any] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        return list(self.rows)


def _explain(ids: Any, before: str = "L3") -> Dict[str, Any]:
    return {
        "schema": "explain.v1",
        "corrections": {"merged": True},
        "context": {"merged_from": ids, "merged_level_before": before},
    }


class ParseMergedFromTest(unittest.TestCase):
    def test_parse_normalizes_and_dedupes(self):
        explain = _explain(["SIM-a", "SIM-a", 101, "", None, True, {"bad": 1}, "SIM-b"])
        self.assertEqual(clues.parse_merged_from(explain), ["SIM-a", "101", "SIM-b"])

    def test_non_merged_or_bad_explain_returns_empty(self):
        self.assertEqual(clues.parse_merged_from(None), [])
        self.assertEqual(clues.parse_merged_from({}), [])
        self.assertEqual(clues.parse_merged_from({"context": {"merged_from": "x"}}), [])
        self.assertEqual(clues.parse_merged_from({"context": None}), [])
        self.assertEqual(clues.parse_merged_from({"context": {"merged_from": []}}), [])

    def test_limit(self):
        ids = ["SIM-%d" % i for i in range(clues.MERGED_MESSAGES_LIMIT + 5)]
        self.assertEqual(len(clues.parse_merged_from(_explain(ids))), clues.MERGED_MESSAGES_LIMIT)
        # 大屏点卡相关消息传 limit=None：不截断
        self.assertEqual(len(clues.parse_merged_from(_explain(ids), limit=None)), len(ids))
        self.assertEqual(clues.parse_merged_from(_explain(ids), limit=0), [])

    def test_accepts_json_string_explain(self):
        explain = _explain(["SIM-a", 101])
        self.assertEqual(clues.parse_merged_from(json.dumps(explain)), ["SIM-a", "101"])
        self.assertEqual(clues.parse_merged_from("not-json"), [])


class LoadMergedMessagesTest(unittest.TestCase):
    def test_matches_event_ids_and_keeps_merged_from_order(self):
        db = FakeDB(ROWS)
        explain = _explain(["SIM-1001-b", "SIM-1000-a"])
        result = clues.load_merged_messages(db, explain)
        self.assertEqual([item["message_id"] for item in result], [102, 101])
        first = result[0]
        self.assertEqual(first["text"], "这话你别跟别人讲。")
        self.assertEqual(result[1]["category_zh"], "自杀")
        self.assertEqual(result[1]["emotion"], "sad")
        self.assertEqual(result[1]["acoustic_tags"], ["scream"])
        self.assertEqual(result[1]["inmate_name"], "张三")
        sql, params = db.calls[0]
        self.assertIn("source_id", sql)
        self.assertIn("message_id", sql)
        # 事件 id 走 core.events.event_id -> (node_id, ts) -> message；source_id 兼容；
        # 数字 id 走 message_id 主键（不扫描整表）。
        self.assertIn("core.events", sql)
        self.assertIn("e.event_id = ANY(%s)", sql)
        self.assertIn("e.node_id = m.node_id AND e.ts = m.ts", sql)
        self.assertIn("ARRAY_AGG(e.event_id", sql)
        self.assertEqual(
            params,
            (
                [],
                ["SIM-1001-b", "SIM-1000-a"],
                ["SIM-1001-b", "SIM-1000-a"],
            ),
        )

    def test_matches_numeric_message_ids(self):
        db = FakeDB(ROWS)
        result = clues.load_merged_messages(db, _explain([103, "101"]))
        self.assertEqual([item["message_id"] for item in result], [103, 101])
        # 数字 id 同时走 message_id 主键与 source_id 文本兼容；事件列表为空
        self.assertEqual(db.calls[0][1], ([103, 101], ["103", "101"], []))

    def test_resolves_event_id_via_events_node_ts(self):
        """P0-2 合并卡：成员消息 source_id 是数字，merged_from 是事件 id。"""
        rows = [
            _row(
                6475,
                "6014",
                1797758740023,
                "流程没变，时间到了。",
                event_ids=["SIM-1797758740023-ea8651"],
                source="transcript",
            ),
            _row(
                6476,
                "6015",
                1797758753433,
                "自然成别急着一时半会儿就在熬不住了。",
                event_ids=["SIM-1797758753433-8568c6"],
                source="transcript",
            ),
        ]
        db = FakeDB(rows)
        explain = _explain(
            ["SIM-1797758753433-8568c6", "SIM-1797758740023-ea8651"]
        )
        result = clues.load_merged_messages(db, explain)
        # 按 merged_from 原始顺序返回（不按 message_id/ts 重排）
        self.assertEqual([item["message_id"] for item in result], [6476, 6475])
        sql, params = db.calls[0]
        self.assertEqual(
            params,
            (
                [],
                [
                    "SIM-1797758753433-8568c6",
                    "SIM-1797758740023-ea8651",
                ],
                [
                    "SIM-1797758753433-8568c6",
                    "SIM-1797758740023-ea8651",
                ],
            ),
        )
        self.assertIn("EXISTS (SELECT 1 FROM core.events e", sql)

    def test_event_id_resolution_dedupes_same_message(self):
        rows = [
            _row(
                101,
                "6014",
                1000,
                "同一句",
                event_ids=["SIM-a", "BOX01-b"],
            )
        ]
        db = FakeDB(rows)
        result = clues.load_merged_messages(db, _explain(["BOX01-b", "SIM-a"]))
        self.assertEqual([item["message_id"] for item in result], [101])

    def test_event_ids_json_string_and_dirty_values(self):
        rows = [
            _row(101, "6014", 1000, "A", event_ids=['["SIM-a", "SIM-b"]']),
            _row(102, "6015", 2000, "B", event_ids=None),
        ]
        rows[0]["event_ids"] = '["SIM-a", "SIM-b"]'
        db = FakeDB(rows)
        result = clues.load_merged_messages(db, _explain(["SIM-b", "SIM-a"]))
        self.assertEqual([item["message_id"] for item in result], [101])

    def test_numeric_source_id_compat(self):
        """merged_from 为数字 source_id（非 message_id）时仍能通过 source_id 命中。"""
        rows = [_row(6475, "6014", 1000, "A", event_ids=["SIM-x"])]
        db = FakeDB(rows)
        result = clues.load_merged_messages(db, _explain(["6014"]))
        self.assertEqual([item["message_id"] for item in result], [6475])
        self.assertEqual(db.calls[0][1], ([6014], ["6014"], []))

    def test_sql_prefers_transcript_over_clue_summary(self):
        """同 (node_id, ts) 多条消息时 SQL 优先非 clue 摘要、再按 message_id 升序取。"""
        self.assertIn(
            "ORDER BY COALESCE(m.source = 'clue', FALSE), m.message_id",
            clues.MERGED_MESSAGE_SELECT,
        )

    def test_merged_query_params_split(self):
        self.assertEqual(
            clues.merged_query_params(["SIM-a", "6014", "101", "SIM-a"]),
            ([6014, 101], ["SIM-a", "6014", "101"], ["SIM-a"]),
        )
        self.assertEqual(clues.merged_id_params(["SIM-a", "101"]), (["SIM-a"], [101]))

    def test_missing_message_is_skipped(self):
        db = FakeDB(ROWS)
        result = clues.load_merged_messages(db, _explain(["SIM-missing", "SIM-1001-b"]))
        self.assertEqual([item["message_id"] for item in result], [102])

    def test_duplicate_ids_dedupe_by_message_id(self):
        db = FakeDB(ROWS)
        explain = _explain(["101", "SIM-1000-a", "SIM-1000-a"])
        result = clues.load_merged_messages(db, explain)
        self.assertEqual([item["message_id"] for item in result], [101])

    def test_empty_merged_from_does_not_query(self):
        db = FakeDB(ROWS)
        self.assertEqual(clues.load_merged_messages(db, {"schema": "explain.v1"}), [])
        self.assertEqual(db.calls, [])

    def test_query_error_degrades_to_empty(self):
        db = FakeDB(error=RuntimeError("db down"))
        self.assertEqual(clues.load_merged_messages(db, _explain(["101"])), [])


class AttachMergedMessagesTest(unittest.TestCase):
    def test_batch_attach_sets_only_merged_items(self):
        db = FakeDB(ROWS)
        merged = {"clue_id": "C-2", "explain": _explain(["SIM-1000-a", "SIM-1001-b"])}
        normal = {"clue_id": "C-1", "explain": {"schema": "explain.v1"}}
        old = {"clue_id": "C-0"}
        clues.attach_merged_messages(db, [merged, normal, old])
        self.assertEqual(len(merged["merged_messages"]), 2)
        self.assertNotIn("merged_messages", normal)
        self.assertNotIn("merged_messages", old)
        self.assertEqual(len(db.calls), 1)  # 批量查询只查一次

    def test_batch_missing_messages_do_not_add_field(self):
        db = FakeDB(ROWS)
        item = {"clue_id": "C-3", "explain": _explain(["SIM-missing"])}
        clues.attach_merged_messages(db, [item])
        self.assertNotIn("merged_messages", item)

    def test_no_merged_clues_does_not_query(self):
        db = FakeDB(ROWS)
        items = [{"clue_id": "C-1", "explain": {"schema": "explain.v1"}}]
        clues.attach_merged_messages(db, items)
        self.assertEqual(db.calls, [])

    def test_attach_empty_items(self):
        db = FakeDB(ROWS)
        self.assertEqual(clues.attach_merged_messages(db, []), [])
        self.assertEqual(db.calls, [])

    def test_query_error_degrades(self):
        db = FakeDB(error=RuntimeError("db down"))
        item = {"clue_id": "C-9", "explain": _explain(["101"])}
        clues.attach_merged_messages(db, [item])
        self.assertNotIn("merged_messages", item)


class NormalizeMergedMessageTest(unittest.TestCase):
    def test_item_fields(self):
        item = clues.merged_message_item(ROWS[0])
        self.assertEqual(item["message_id"], 101)
        self.assertEqual(item["ts"], 1000)
        self.assertEqual(item["text"], "我想死。")
        self.assertEqual(item["level"], 3)
        self.assertEqual(item["category"], "suicide")
        self.assertEqual(item["category_zh"], "自杀")
        self.assertEqual(item["inmate_name"], "张三")
        self.assertEqual(item["acoustic_tags"], ["scream"])

    def test_dirty_row_degrades(self):
        item = clues.merged_message_item({"message_id": "bad", "ts": None, "text": None})
        self.assertIsNone(item["message_id"])
        self.assertEqual(item["ts"], 0)
        self.assertEqual(item["text"], "")
        self.assertEqual(item["acoustic_tags"], [])


if __name__ == "__main__":
    unittest.main()
