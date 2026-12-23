# -*- coding: utf-8 -*-
"""点卡相关消息 GET /api/screen/messages?clue_id= 单测（2026-12-20 §2.3）。

覆盖：
- 普通线索：m.clue_id = clue_id（+ clue.event_ids 解析消息）；传 clue_id 时忽略
  levels/before/area/cell/inmate；返回结构不变（items/total/has_more/next_before_*）；
- 合并卡：按 explain.context.merged_from（event_id -> core.events -> (node_id, ts)
  -> public.message）取成员，不再并 m.clue_id；数字 message_id / source_id 兼容；
  同时纳入 clue.event_ids；去重；ts DESC, message_id DESC；
- C-000704 真实数据形态：m.clue_id=6474 的触发句不返回，只返回 6475-6479 共 5 条；
- total=返回条数、has_more=false、next_before_*=null；未知线索/无线索返回空页；
- clue_id 为空时回退普通游标分页（不改变既有行为）。

不连真实 PostgreSQL：RelatedFakeDB 模拟 core.clues / core.events / public.message
三表关联与本模块 WHERE 语义，用于验证 C-000704 行为；其余用顺序 FakeDB 校验 SQL/参数。
运行：.venv/bin/python -m pytest -q tests/test_screen_related.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.portal.api import screen  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """最小 db 桩：fetch_all/fetch_one 按队列弹出并记录 SQL/参数。"""

    def __init__(
        self,
        rows: Optional[Sequence[Sequence[Dict[str, Any]]]] = None,
        ones: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
    ) -> None:
        self._rows = [list(item) for item in (rows or [])]
        self._ones = list(ones or [])
        self.calls: List[Tuple[str, str, Any]] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None


class RelatedFakeDB:
    """模拟 core.clues / core.events / public.message 关联，执行本模块相关消息 WHERE。"""

    def __init__(
        self,
        clues: Sequence[Dict[str, Any]],
        events: Sequence[Dict[str, Any]],
        messages: Sequence[Dict[str, Any]],
    ) -> None:
        self.clues = [dict(item) for item in clues]
        self.events = [dict(item) for item in events]
        self.messages = [dict(item) for item in messages]
        self.calls: List[Tuple[str, str, Any]] = []

    def _clue_messages(self, sql: str, params: Any) -> List[Dict[str, Any]]:
        values = list(params or [])
        limit = int(values.pop())
        predicates: List[Any] = []
        if "m.clue_id = %s" in sql:
            clue_id = values.pop(0)
            predicates.append(lambda m: m.get("clue_id") == clue_id)
        if "m.message_id = ANY(%s::bigint[])" in sql:
            numeric = set(values.pop(0))
            predicates.append(lambda m: m.get("message_id") in numeric)
        if "m.source_id = ANY(%s)" in sql:
            text_ids = set(values.pop(0))
            predicates.append(lambda m: m.get("source_id") in text_ids)
        if "e.event_id = ANY(%s)" in sql:
            candidates = set(values.pop(0))
            event_keys = {
                (event["node_id"], event["ts"])
                for event in self.events
                if event["event_id"] in candidates
            }
            predicates.append(lambda m: (m.get("node_id"), m.get("ts")) in event_keys)
        assert not values, "未消费的 SQL 参数: %r" % (values,)
        assert predicates, "WHERE 缺少过滤条件"
        rows = [
            m
            for m in self.messages
            if m.get("source") != "clue"
            and any(predicate(m) for predicate in predicates)
        ]
        rows.sort(key=lambda m: (m["ts"], m["message_id"]), reverse=True)
        return [dict(m) for m in rows[:limit]]

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        self.calls.append(("fetch_one", sql, params))
        if "FROM core.clues c WHERE c.clue_id = %s" in sql:
            target = params[0] if params else None
            for row in self.clues:
                if row["clue_id"] == target:
                    return dict(row)
            return None
        return None

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        if "FROM core.clues" in sql and "node_id = ANY(%s)" in sql:
            node_ids, timestamps = params
            return [
                dict(row)
                for row in self.clues
                if row.get("node_id") in node_ids and row.get("ts") in timestamps
            ]
        if "ORDER BY m.ts DESC, m.message_id DESC" in sql:
            return self._clue_messages(sql, params)
        return []


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    return JSONResponse(exc.payload(), status_code=exc.status)


async def _validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": "E_INVALID_PAYLOAD", "message": "参数不合法"}},
        status_code=400,
    )


@pytest.fixture()
def make_client():
    def _make(db: Any) -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(screen.router, prefix="/api")
        return TestClient(app)

    return _make


def message_row(
    message_id: int,
    ts: int,
    *,
    clue_id: Optional[str] = None,
    text: Optional[str] = None,
    source: str = "transcript",
    source_id: Optional[str] = None,
    node_id: str = "cell-07-bed-01",
    **overrides: Any,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "message_id": message_id,
        "ts": ts,
        "text": text or "消息 %d" % message_id,
        "source": source,
        "source_id": source_id,
        "level": 2,
        "category": "context",
        "category_zh": "语境留档",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "device_id": "DV-008",
        "device_sn": "XIAO-S3-001",
        "node_id": node_id,
        "emotion": "平静",
        "emotion_score": 0.1,
        "emotion_detail": None,
        "slang": [],
        "acoustic_tags": [],
        "clue_id": clue_id,
        "is_read": False,
        "link_level": 2,
        "audio_clip_ref": "BOX01/20261220/172540_001.wav",
        "audio_duration_ms": 4200,
    }
    row.update(overrides)
    return row


C000704_EVENT_IDS = [
    "SIM-1797758740023-ea8651",
    "SIM-1797758753433-8568c6",
    "SIM-1797758759043-008f3c",
    "SIM-1797758767263-5effab",
    "SIM-1797758772273-5c932f",
]
C000704_MEMBER_TS = [
    1797758740023,
    1797758753433,
    1797758759043,
    1797758767263,
    1797758772273,
]
C000704_MEMBER_CLUES = ["C-000699", "C-000700", "C-000701", "C-000702", "C-000703"]
C000704_OWN_TS = 1797758733483


def c000704_data() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """真实库 C-000704 形态：5 条 merged_from 事件 -> 6475-6479；另有一条
    m.clue_id=C-000704 的触发句 6474（不在 merged_from 内）。"""
    clues = [
        {
            "clue_id": "C-000704",
            "event_ids": "[]",
            "explain": {"context": {"merged_from": list(C000704_EVENT_IDS)}},
        }
    ]
    events = [
        {
            "event_id": event_id,
            "node_id": "cell-07-bed-01",
            "ts": ts,
        }
        for event_id, ts in zip(C000704_EVENT_IDS, C000704_MEMBER_TS)
    ]
    messages = [
        message_row(
            6474,
            C000704_OWN_TS,
            clue_id="C-000704",
            text="那之前说好的安排，还能不能如期走？",
            source_id="6013",
        )
    ]
    for index, (ts, old_clue) in enumerate(
        zip(C000704_MEMBER_TS, C000704_MEMBER_CLUES)
    ):
        messages.append(
            message_row(
                6475 + index,
                ts,
                clue_id=old_clue,
                text="成员消息 %d" % (6475 + index),
                source_id=str(6014 + index),
            )
        )
        # 同 (node_id, ts) 的 source='clue' 系统判级摘要（大屏不应返回）
        messages.append(
            message_row(
                9000 + index,
                ts,
                clue_id=old_clue,
                text="判级摘要 %d" % index,
                source="clue",
                source_id=old_clue,
            )
        )
    return clues, events, messages


def _ids(body: Dict[str, Any]) -> List[int]:
    return [item["message_id"] for item in body["items"]]


# ---------- 普通线索 ----------


def test_normal_clue_filters_by_clue_id_and_event_ids(make_client) -> None:
    clue = {
        "clue_id": "C-000724",
        "event_ids": '["SIM-1797767136791-f7f30b"]',
        "explain": {"schema": "explain.v1"},
    }
    rows = [[
        message_row(
            6540,
            1797767136791,
            clue_id="C-000724",
            text="流程没变，时间到了。",
            node_id="cell-07-bed-01",
        )
    ]]
    db = FakeDB(rows=rows, ones=[clue])
    response = make_client(db).get("/api/screen/messages", params={"clue_id": "C-000724", "limit": "100"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "items",
        "total",
        "has_more",
        "next_before_ts",
        "next_before_message_id",
    }
    assert _ids(body) == [6540]
    assert body["total"] == 1
    assert body["has_more"] is False
    assert body["next_before_ts"] is None
    assert body["next_before_message_id"] is None
    item = body["items"][0]
    assert item["clue_id"] == "C-000724"
    assert item["audio_available"] is True
    assert item["audio_duration_ms"] == 4200

    # 只查 1 次 clue + 1 次消息；没有 count / area 犯人集合查询
    assert [call[0] for call in db.calls] == ["fetch_one", "fetch_all"]
    clue_sql, clue_params = db.calls[0][1], db.calls[0][2]
    assert "FROM core.clues c WHERE c.clue_id = %s" in clue_sql
    assert clue_params == ("C-000724",)
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "m.source IS DISTINCT FROM 'clue'" in list_sql
    assert "m.clue_id = %s" in list_sql
    assert "EXISTS (SELECT 1 FROM core.events e" in list_sql
    assert "e.event_id = ANY(%s) AND e.node_id = m.node_id AND e.ts = m.ts" in list_sql
    assert "LEFT JOIN LATERAL (" in list_sql
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in list_sql
    assert list_params == ["C-000724", ["SIM-1797767136791-f7f30b"], 100]


def test_normal_clue_without_event_ids(make_client) -> None:
    clue = {"clue_id": "C-1", "event_ids": "[]", "explain": None}
    db = FakeDB(rows=[[message_row(1, 1000, clue_id="C-1")]], ones=[clue])
    body = make_client(db).get("/api/screen/messages?clue_id=C-1").json()
    assert _ids(body) == [1]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "EXISTS (SELECT 1 FROM core.events e" not in list_sql
    assert list_params == ["C-1", 30]


def test_clue_id_ignores_levels_before_area_cell_inmate(make_client) -> None:
    """传 clue_id 时忽略 levels（连非法 levels 也不报错）与 before/area/cell/inmate。"""
    db = FakeDB(
        rows=[[message_row(5, 5000, clue_id="C-5")]],
        ones=[{"clue_id": "C-5", "event_ids": "[]", "explain": {}}],
    )
    response = make_client(db).get(
        "/api/screen/messages",
        params={
            "clue_id": "C-5",
            "levels": "4,bad",
            "area_id": "A-99",
            "cell_id": "C-99",
            "inmate_id": "P-999",
            "before_ts": "999999",
            "before_message_id": "999999",
            "limit": "10",
        },
    )
    assert response.status_code == 200, response.text
    assert _ids(response.json()) == [5]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "(m.ts, m.message_id) < (%s, %s)" not in list_sql
    assert "m.inmate_id" not in list_sql.split("WHERE", 1)[1]
    assert "m.source IS DISTINCT FROM 'clue' AND m.clue_id = %s" in list_sql
    assert list_params == ["C-5", 10]
    # 没有 scope 犯人集合查询 / COUNT 查询
    assert [call[0] for call in db.calls] == ["fetch_one", "fetch_all"]
    assert all("FROM inmate" not in call[1] for call in db.calls)


def test_clue_id_empty_string_uses_normal_pagination(make_client) -> None:
    """clue_id= 空串视为未传，仍走普通游标分页（COUNT + 列表）。"""
    db = FakeDB(
        rows=[[message_row(2, 2000, clue_id="C-2")]],
        ones=[{"total": 1}],
    )
    body = make_client(db).get("/api/screen/messages?clue_id=&limit=5").json()
    assert _ids(body) == [2]
    assert body["total"] == 1
    assert "COUNT(*)" in db.calls[0][1]
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in db.calls[1][1]


def test_unknown_clue_returns_empty_page_without_message_query(make_client) -> None:
    db = FakeDB(rows=[], ones=[None])
    response = make_client(db).get("/api/screen/messages?clue_id=C-NOPE&limit=100")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [],
        "total": 0,
        "has_more": False,
        "next_before_ts": None,
        "next_before_message_id": None,
    }
    assert [call[0] for call in db.calls] == ["fetch_one"]


# ---------- 合并卡：C-000704 真实数据形态 ----------


def test_c000704_returns_exactly_five_member_messages(make_client) -> None:
    """C-000704：merged_from 5 条 + 2 条 source='clue' 摘要 + 1 条 m.clue_id 触发句。

    合并卡分支只取 merged_from，不并 m.clue_id -> 恰好 5 条（6475-6479），
    顺序 ts DESC, message_id DESC（6479..6475），且 source='clue' 摘要被排除。
    """
    clues, events, messages = c000704_data()
    db = RelatedFakeDB(clues, events, messages)
    response = make_client(db).get(
        "/api/screen/messages", params={"clue_id": "C-000704", "limit": "100"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert _ids(body) == [6479, 6478, 6477, 6476, 6475]
    assert body["total"] == 5
    assert body["has_more"] is False
    assert body["next_before_ts"] is None
    assert body["next_before_message_id"] is None
    # 6474（m.clue_id=C-000704 的触发句）不在相关消息内；5 条成员仍指向旧 suppressed clue
    assert 6474 not in _ids(body)
    assert [item["clue_id"] for item in body["items"]] == [
        "C-000703",
        "C-000702",
        "C-000701",
        "C-000700",
        "C-000699",
    ]
    # 消息级音频字段随相关消息一起返回
    assert all(item["audio_available"] for item in body["items"])
    assert body["items"][0]["audio_duration_ms"] == 4200

    # SQL 口径：合并卡不按 m.clue_id 过滤；走 source_id / events(event_id -> node_id+ts)
    list_call = [call for call in db.calls if call[0] == "fetch_all"][0]
    sql, params = list_call[1], list_call[2]
    assert "m.clue_id = %s" not in sql
    assert "m.source_id = ANY(%s)" in sql
    assert "EXISTS (SELECT 1 FROM core.events e" in sql
    assert "e.event_id = ANY(%s) AND e.node_id = m.node_id AND e.ts = m.ts" in sql
    assert params == [list(C000704_EVENT_IDS), list(C000704_EVENT_IDS), 100]


def test_c000704_limit_truncates_and_total_equals_returned(make_client) -> None:
    clues, events, messages = c000704_data()
    db = RelatedFakeDB(clues, events, messages)
    body = make_client(db).get(
        "/api/screen/messages", params={"clue_id": "C-000704", "limit": "3"}
    ).json()
    assert _ids(body) == [6479, 6478, 6477]
    assert body["total"] == 3
    assert body["has_more"] is False


def test_merged_numeric_merged_from_uses_message_id_clause(make_client) -> None:
    clue = {
        "clue_id": "C-OLD",
        "event_ids": "[]",
        "explain": {"context": {"merged_from": ["6475", "6476"]}},
    }
    rows = [[
        message_row(6476, 2000, clue_id="C-1"),
        message_row(6475, 1000, clue_id="C-2"),
    ]]
    db = FakeDB(rows=rows, ones=[clue])
    body = make_client(db).get("/api/screen/messages?clue_id=C-OLD").json()
    assert _ids(body) == [6476, 6475]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "m.message_id = ANY(%s::bigint[])" in list_sql
    assert "m.clue_id = %s" not in list_sql
    assert "EXISTS (SELECT 1 FROM core.events e" not in list_sql
    assert list_params == [[6475, 6476], ["6475", "6476"], 30]


def test_merged_source_id_fallback_when_event_missing(make_client) -> None:
    """merged_from 为事件 id 但 events 表缺失时，仍兼容 message.source_id。"""
    clue = {
        "clue_id": "C-SRC",
        "event_ids": "[]",
        "explain": {"context": {"merged_from": ["BOX01-old-0001"]}},
    }
    rows = [[message_row(100, 1000, clue_id=None, source_id="BOX01-old-0001")]]
    db = FakeDB(rows=rows, ones=[clue])
    body = make_client(db).get("/api/screen/messages?clue_id=C-SRC").json()
    assert _ids(body) == [100]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "m.source_id = ANY(%s)" in list_sql
    assert "EXISTS (SELECT 1 FROM core.events e" in list_sql
    assert list_params == [["BOX01-old-0001"], ["BOX01-old-0001"], 30]


def test_merged_clue_event_ids_are_included(make_client) -> None:
    """合并卡同时有 event_ids 时也纳入事件解析（与 merged_from 合并去重）。"""
    clue = {
        "clue_id": "C-MIX",
        "event_ids": '["SIM-B"]',
        "explain": {"context": {"merged_from": ["SIM-A"]}},
    }
    rows = [[
        message_row(2, 2000, clue_id="C-OLD1"),
        message_row(1, 1000, clue_id="C-OLD2"),
    ]]
    db = FakeDB(rows=rows, ones=[clue])
    body = make_client(db).get("/api/screen/messages?clue_id=C-MIX").json()
    assert _ids(body) == [2, 1]
    list_params = db.calls[1][2]
    assert list_params == [["SIM-A"], ["SIM-A", "SIM-B"], 30]


def test_related_messages_dedupe_by_message_id(make_client) -> None:
    """同一 message_id 经多条路径命中时只返回一次（防御性去重，保持倒序）。"""
    clue = {"clue_id": "C-DUP", "event_ids": "[]", "explain": {}}
    rows = [[
        message_row(5, 5000, clue_id="C-DUP"),
        message_row(5, 5000, clue_id="C-DUP"),
        message_row(4, 4000, clue_id="C-DUP"),
    ]]
    db = FakeDB(rows=rows, ones=[clue])
    body = make_client(db).get("/api/screen/messages?clue_id=C-DUP").json()
    assert _ids(body) == [5, 4]
    assert body["total"] == 2
    assert body["has_more"] is False


def test_related_messages_ignore_source_clue_summaries(make_client) -> None:
    """相关消息 SQL 固定排除 source='clue'（与主消息流同口径）。"""
    clue = {"clue_id": "C-1", "event_ids": "[]", "explain": {}}
    db = FakeDB(rows=[[message_row(1, 1000, clue_id="C-1")]], ones=[clue])
    make_client(db).get("/api/screen/messages?clue_id=C-1")
    sql = db.calls[1][1]
    assert "m.source IS DISTINCT FROM 'clue'" in sql


def test_related_messages_query_error_propagates(make_client) -> None:
    """数据库查询异常不伪装成空列表（交给统一 500 E_INTERNAL 处理）。"""

    class BrokenDB(FakeDB):
        def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
            raise RuntimeError("db down")

    db = BrokenDB(ones=[{"clue_id": "C-1", "event_ids": "[]", "explain": {}}])
    app = FastAPI()

    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "E_INTERNAL", "message": "服务内部错误"}}, status_code=500
        )

    app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
    app.add_exception_handler(PortalError, _portal_error_handler)
    app.add_exception_handler(Exception, _unhandled)
    app.include_router(screen.router, prefix="/api")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/screen/messages?clue_id=C-1")
    assert response.status_code == 500


def test_clue_related_where_direct_contract() -> None:
    """_clue_related_where 纯函数：普通/合并分支的 WHERE 与参数顺序。"""
    clauses, params = screen._clue_related_where(
        "C-1", '["E-1"]', {"context": {"merged_from": ["SIM-A"]}}
    )
    assert clauses[0] == "m.source IS DISTINCT FROM 'clue'"
    merged = clauses[1]
    assert "m.source_id = ANY(%s)" in merged
    assert "e.event_id = ANY(%s)" in merged
    assert params == [["SIM-A"], ["SIM-A", "E-1"]]

    clauses2, params2 = screen._clue_related_where("C-2", "[]", None)
    assert clauses2 == ["m.source IS DISTINCT FROM 'clue'", "m.clue_id = %s"]
    assert params2 == ["C-2"]


def test_clue_related_page_has_no_pagination_cursor_fields(make_client) -> None:
    clues, events, messages = c000704_data()
    db = RelatedFakeDB(clues, events, messages)
    body = make_client(db).get("/api/screen/messages?clue_id=C-000704&limit=100").json()
    assert set(body) == {
        "items",
        "total",
        "has_more",
        "next_before_ts",
        "next_before_message_id",
    }
    assert body["next_before_ts"] is None
    assert body["next_before_message_id"] is None
