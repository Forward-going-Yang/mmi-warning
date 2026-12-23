# -*- coding: utf-8 -*-
"""GET /api/screen/messages 单测（大屏消息流改造 R1–R5 后端部分）。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数。
覆盖：倒序分页、游标（同 ts 用 message_id 决胜）、total 与列表过滤一致、
has_more 边界、area/cell 犯人集合推导、空集合短路、limit 校验、消息字段完整。

运行：.venv/bin/python -m pytest -q tests/test_screen_messages.py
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
    """最小 db 桩：fetch_all/fetch_one 按各自队列弹出结果，并记录 SQL/参数。"""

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


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    """PortalError -> 契约错误体（与 app/portal/main.py 一致）。"""
    return JSONResponse(exc.payload(), status_code=exc.status)


async def _validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """参数校验失败 -> 400 E_INVALID_PAYLOAD（与 app/portal/main.py 一致）。"""
    return JSONResponse(
        {"error": {"code": "E_INVALID_PAYLOAD", "message": "参数不合法"}},
        status_code=400,
    )


@pytest.fixture()
def make_client():
    """构造只挂 screen 路由的最小 app（不跑 lifespan、不连真实 PG）。"""

    def _make(db: FakeDB) -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(screen.router, prefix="/api")
        return TestClient(app)

    return _make


def message_row(message_id: int, ts: int, **overrides: Any) -> Dict[str, Any]:
    """一条 public.message 结果行（message_item 需要的字段齐全，clue_id 已有）。"""
    row = {
        "message_id": message_id,
        "ts": ts,
        "text": "第 %d 条消息" % message_id,
        "level": 3,
        "category": "context",
        "category_zh": "语境留档",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "device_id": "D-001",
        "device_sn": "WSCF-0001",
        "node_id": "N-01",
        "emotion": "平静",
        "emotion_score": 0.12,
        "emotion_detail": {"primary": "平静"},
        "slang": [{"term": "跑路", "meaning": "逃跑"}],
        "acoustic_tags": ["shout"],
        "clue_id": "C-%06d" % message_id,
        "is_read": False,
    }
    row.update(overrides)
    return row


def _ids(body: Dict[str, Any]) -> List[int]:
    return [item["message_id"] for item in body["items"]]


def test_first_page_default_limit_desc_with_total(make_client) -> None:
    db = FakeDB(rows=[[message_row(12, 5000), message_row(11, 4000)]], ones=[{"total": 8}])
    resp = make_client(db).get("/api/screen/messages")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "items",
        "total",
        "has_more",
        "next_before_ts",
        "next_before_message_id",
    }
    # 后端按 ts DESC, message_id DESC 返回（前端不再排序）
    assert _ids(body) == [12, 11]
    assert body["total"] == 8
    assert body["has_more"] is False
    assert body["next_before_ts"] == 4000
    assert body["next_before_message_id"] == 11
    # 先 count 再列表；列表多取 1 条（默认 30 + 1）用于判断 has_more
    assert db.calls[0][0] == "fetch_one"
    assert "COUNT(*)" in db.calls[0][1]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "FROM message m" in list_sql
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in list_sql
    assert list_params == [31]


def test_has_more_when_extra_row_returned(make_client) -> None:
    db = FakeDB(
        rows=[[message_row(3, 3000), message_row(2, 2000), message_row(1, 1000)]],
        ones=[{"total": 3}],
    )
    body = make_client(db).get("/api/screen/messages?limit=2").json()
    assert body["has_more"] is True
    # 多取的第 3 条只用于判断 has_more，不返回给前端
    assert _ids(body) == [3, 2]
    assert (body["next_before_ts"], body["next_before_message_id"]) == (2000, 2)

    # 结果不足 limit+1：已到最后一页
    db2 = FakeDB(rows=[[message_row(2, 2000), message_row(1, 1000)]], ones=[{"total": 2}])
    body2 = make_client(db2).get("/api/screen/messages?limit=2").json()
    assert body2["has_more"] is False
    assert _ids(body2) == [2, 1]


def test_cursor_uses_last_row_and_same_ts_tiebreak(make_client) -> None:
    # 同一毫秒 3 条：limit=2 时游标必须带 message_id，否则下一页会重复 ts=3000 的消息
    db = FakeDB(
        rows=[[message_row(9, 3000), message_row(8, 3000), message_row(7, 3000)]],
        ones=[{"total": 4}],
    )
    body = make_client(db).get("/api/screen/messages?limit=2").json()
    assert _ids(body) == [9, 8]
    assert body["next_before_ts"] == 3000
    assert body["next_before_message_id"] == 8

    db2 = FakeDB(rows=[[message_row(7, 3000)]], ones=[{"total": 4}])
    body2 = make_client(db2).get(
        "/api/screen/messages?limit=2&before_ts=3000&before_message_id=8"
    ).json()
    list_sql, list_params = db2.calls[1][1], db2.calls[1][2]
    assert "(m.ts, m.message_id) < (%s, %s)" in list_sql
    # 参数顺序：筛选项 -> 游标 (ts, id) -> limit+1
    assert list_params == [3000, 8, 3]
    assert _ids(body2) == [7]
    assert body2["has_more"] is False


def test_partial_cursor_is_ignored(make_client) -> None:
    """只给 before_ts 或只给 before_message_id 不构成游标（按无游标处理）。"""
    db = FakeDB(rows=[[message_row(1, 1000)]], ones=[{"total": 1}])
    make_client(db).get("/api/screen/messages?before_ts=5000")
    assert "(m.ts, m.message_id) < (%s, %s)" not in db.calls[1][1]


def test_inmate_filter_used_by_count_and_list(make_client) -> None:
    db = FakeDB(rows=[[message_row(2, 2000)]], ones=[{"total": 1}])
    body = make_client(db).get("/api/screen/messages?inmate_id=P-001&limit=5").json()
    assert body["total"] == 1
    count_sql, count_params = db.calls[0][1], db.calls[0][2]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    # count 与列表共用同一份 FROM（含 core.clues JOIN，保证 link_level/total 口径一致）
    # 去规则化：大屏消息固定排除 source='clue' 的系统判级摘要（列表/count 同一 WHERE）。
    assert count_sql == (
        "SELECT COUNT(*) AS total " + screen.SCREEN_MESSAGE_FROM
        + " WHERE m.source IS DISTINCT FROM 'clue' AND m.inmate_id = %s"
    )
    assert count_params == ["P-001"]
    assert list_sql.startswith(
        screen.SCREEN_MESSAGE_SELECT
        + " WHERE m.source IS DISTINCT FROM 'clue' AND m.inmate_id = %s"
    )
    assert list_params == ["P-001", 6]


def test_source_clue_summaries_hidden_from_screen(make_client) -> None:
    """去规则化：source='clue' 的系统摘要不出现在大屏消息列表，且 total 同口径。"""
    db = FakeDB(
        rows=[[message_row(2, 2000, source="transcript")]],
        ones=[{"total": 1}],
    )
    body = make_client(db).get("/api/screen/messages?limit=5").json()
    assert body["items"][0]["source"] == "transcript"
    count_sql = db.calls[0][1]
    list_sql = db.calls[1][1]
    assert "m.source IS DISTINCT FROM 'clue'" in count_sql
    assert "m.source IS DISTINCT FROM 'clue'" in list_sql
    # 两者 WHERE 完全一致（只是列表多 ORDER/LIMIT）；列表 SELECT 含 LATERAL 子查询，
    # 其内部也有 WHERE，故从最后一个 WHERE 切出主查询条件。
    where = count_sql.rsplit(" WHERE ", 1)[1]
    assert list_sql.rsplit(" WHERE ", 1)[1].startswith(where + " ORDER BY")


def test_area_cell_scope_filters_total_and_list(make_client) -> None:
    inmates = [
        {"inmate_id": "P-001", "area_id": "A-01", "cell_id": "C-01"},
        {"inmate_id": "P-002", "area_id": "A-01", "cell_id": "C-02"},
        {"inmate_id": "P-003", "area_id": "A-02", "cell_id": "C-03"},
    ]
    db = FakeDB(rows=[inmates, [message_row(4, 4000)]], ones=[{"total": 1}])
    body = make_client(db).get(
        "/api/screen/messages?area_id=A-01&cell_id=C-02&limit=10"
    ).json()
    assert body["total"] == 1
    assert _ids(body) == [4]
    # 第一次只查犯人集合（避免组装整份犯人卡）
    scope_sql, scope_params = db.calls[0][1], db.calls[0][2]
    assert "FROM inmate" in scope_sql
    assert "deleted_at IS NULL" in scope_sql
    assert scope_params == ("A-01", "C-02")
    count_sql, count_params = db.calls[1][1], db.calls[1][2]
    list_sql, list_params = db.calls[2][1], db.calls[2][2]
    # area/cell -> 犯人集合（只保留同时命中两级的 P-002）
    assert count_params == [["P-002"]]
    assert list_params == [["P-002"], 11]
    # total 与列表必须用同一份 WHERE（过滤一致性）
    where = count_sql.rsplit(" WHERE ", 1)[1]
    assert list_sql.rsplit(" WHERE ", 1)[1].startswith(where + " ORDER BY")


def test_empty_scope_short_circuits(make_client) -> None:
    """监区/监室没有在押犯人：直接空页，不查 count/列表（与 state 语义一致）。"""
    db = FakeDB(rows=[[]])
    resp = make_client(db).get("/api/screen/messages?area_id=A-99")
    assert resp.status_code == 200
    assert resp.json() == {
        "items": [],
        "total": 0,
        "has_more": False,
        "next_before_ts": None,
        "next_before_message_id": None,
    }
    assert len(db.calls) == 1


def test_empty_page_has_null_cursor(make_client) -> None:
    db = FakeDB(rows=[[]], ones=[{"total": 0}])
    body = make_client(db).get("/api/screen/messages").json()
    assert body["items"] == []
    assert body["total"] == 0
    assert body["has_more"] is False
    assert body["next_before_ts"] is None
    assert body["next_before_message_id"] is None


@pytest.mark.parametrize("limit", [0, 201])
def test_limit_out_of_range_rejected(make_client, limit: int) -> None:
    db = FakeDB()
    resp = make_client(db).get("/api/screen/messages?limit=%d" % limit)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


def test_message_fields_preserved(make_client) -> None:
    db = FakeDB(rows=[[message_row(7, 7000)]], ones=[{"total": 1}])
    item = make_client(db).get("/api/screen/messages?limit=1").json()["items"][0]
    for key in (
        "message_id",
        "ts",
        "text",
        "level",
        "inmate_id",
        "inmate_name",
        "device_id",
        "device_sn",
        "node_id",
        "emotion",
        "emotion_score",
        "emotion_detail",
        "acoustic_tags",
        "slang",
        "clue_id",
        "is_read",
        "link_level",
    ):
        assert key in item, key
    # 行里没有关联等级 -> null（不编造等级）
    assert item["link_level"] is None
    assert item["emotion"] == "平静"
    assert item["emotion_score"] == 0.12
    assert item["emotion_detail"] == {"primary": "平静"}
    assert item["acoustic_tags"] == ["shout"]
    assert item["slang"] == [{"term": "跑路", "meaning": "逃跑"}]
    assert item["clue_id"] == "C-000007"
    assert item["node_id"] == "N-01"


class PagingDB:
    """按 SQL 语义模拟真实分页：用于验证多页游标推进不重不漏、无乱序。"""

    def __init__(self, rows: Sequence[Dict[str, Any]]) -> None:
        # 模拟 ORDER BY ts DESC, message_id DESC 的库内顺序。
        self.rows = sorted(
            rows, key=lambda row: (row["ts"], row["message_id"]), reverse=True
        )
        self.calls: List[Tuple[str, str, Any]] = []

    def fetch_one(self, sql: str, params: Any = None) -> Dict[str, Any]:
        self.calls.append(("fetch_one", sql, params))
        assert "COUNT(*)" in sql
        return {"total": len(self.rows)}

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        if "FROM inmate" in sql:  # area/cell 集合查询（本用例不传）
            return []
        values = list(params or [])
        limit = int(values[-1])
        if "(m.ts, m.message_id) < (%s, %s)" in sql:
            before_ts, before_id = int(values[-3]), int(values[-2])
            selected = [
                row
                for row in self.rows
                if (row["ts"], row["message_id"]) < (before_ts, before_id)
            ]
        else:
            selected = list(self.rows)
        return [dict(row) for row in selected[:limit]]


def test_walk_all_pages_no_duplicate_no_gap(make_client) -> None:
    """从最新翻到 has_more=false：同 ts 边界不重复、不遗漏、严格倒序。"""
    rows = [
        message_row(9, 3000),
        message_row(8, 3000),
        message_row(7, 3000),
        message_row(6, 2000),
        message_row(5, 2000),
        message_row(4, 1000),
        message_row(3, 1000),
    ]
    db = PagingDB(rows)
    client = make_client(db)
    path = "/api/screen/messages?limit=3"
    seen: List[int] = []
    pages = 0
    while True:
        body = client.get(path).json()
        pages += 1
        assert pages <= 10, "分页未收敛（has_more 一直为 true）"
        assert body["total"] == 7, body
        seen.extend(_ids(body))
        if not body["has_more"]:
            break
        assert body["next_before_ts"] is not None
        assert body["next_before_message_id"] is not None
        path = "/api/screen/messages?limit=3&before_ts=%d&before_message_id=%d" % (
            body["next_before_ts"],
            body["next_before_message_id"],
        )
    assert pages == 3  # 3 条 + 3 条 + 1 条
    assert seen == [9, 8, 7, 6, 5, 4, 3]
    assert len(set(seen)) == len(seen)


# ---------- R3：等级多选过滤（消息流联动） ----------


def test_levels_filter_sql_and_total_consistency(make_client) -> None:
    db = FakeDB(
        rows=[[message_row(9, 9000, link_level=1), message_row(7, 7000, link_level=2)]],
        ones=[{"total": 2}],
    )
    body = make_client(db).get("/api/screen/messages?levels=1,2&limit=5").json()
    assert body["total"] == 2
    assert [item["link_level"] for item in body["items"]] == [1, 2]
    count_sql, count_params = db.calls[0][1], db.calls[0][2]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    # 关联等级过滤：COALESCE(线索等级, 消息等级) 命中选中集合
    assert "COALESCE(c.level, m.level) = ANY(%s)" in count_sql
    assert "LEFT JOIN core.clues c ON c.clue_id = m.clue_id" in count_sql
    assert count_params == [[1, 2]]
    assert list_params == [[1, 2], 6]
    # 列表 SELECT 自带 link_level（前端消息流据此联动过滤/统计）
    assert "COALESCE(c.level, m.level) AS link_level" in list_sql
    # total 与列表必须用同一份 WHERE（过滤一致性）
    where = count_sql.rsplit(" WHERE ", 1)[1]
    assert list_sql.rsplit(" WHERE ", 1)[1].startswith(where + " ORDER BY")


def test_levels_accept_repeated_params_dedup_and_sort(make_client) -> None:
    db = FakeDB(rows=[[]], ones=[{"total": 0}])
    make_client(db).get("/api/screen/messages?levels=3&levels=1&levels=3")
    # 重复参数 -> 去重升序；列表参数顺序：等级 -> 游标 -> limit
    assert db.calls[1][2] == [[1, 3], 31]


def test_levels_with_cursor_parameter_order(make_client) -> None:
    db = FakeDB(rows=[[message_row(6, 2000, link_level=1)]], ones=[{"total": 3}])
    body = make_client(db).get(
        "/api/screen/messages?levels=1&before_ts=3000&before_message_id=8&limit=2"
    ).json()
    assert db.calls[1][2] == [[1], 3000, 8, 3]
    assert _ids(body) == [6]


def test_levels_intersect_with_area_cell_scope(make_client) -> None:
    inmates = [{"inmate_id": "P-001", "area_id": "A-01", "cell_id": "C-01"}]
    db = FakeDB(
        rows=[inmates, [message_row(5, 5000, link_level=2)]],
        ones=[{"total": 1}],
    )
    body = make_client(db).get("/api/screen/messages?area_id=A-01&levels=2&limit=10").json()
    assert body["total"] == 1
    assert _ids(body) == [5]
    assert db.calls[1][2] == [["P-001"], [2]]
    assert db.calls[2][2] == [["P-001"], [2], 11]


@pytest.mark.parametrize("query", ["levels=4", "levels=x", "levels=1,x"])
def test_levels_invalid_rejected(make_client, query: str) -> None:
    db = FakeDB()
    resp = make_client(db).get("/api/screen/messages?" + query)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


def test_levels_empty_value_means_no_filter(make_client) -> None:
    db = FakeDB(rows=[[message_row(1, 1000)]], ones=[{"total": 1}])
    body = make_client(db).get("/api/screen/messages?levels=").json()
    assert body["total"] == 1
    assert "COALESCE(c.level, m.level) = ANY(%s)" not in db.calls[0][1]


def test_link_level_invalid_value_degrades_to_null(make_client) -> None:
    db = FakeDB(rows=[[message_row(2, 2000, link_level=9)]], ones=[{"total": 1}])
    item = make_client(db).get("/api/screen/messages?limit=1").json()["items"][0]
    assert item["link_level"] is None


class LevelsPagingDB:
    """模拟真实库的等级过滤 + 游标分页：验证筛选后翻页不重不漏、total 恒定。"""

    def __init__(self, rows: Sequence[Dict[str, Any]], levels: Sequence[int]) -> None:
        self.levels = [int(level) for level in levels]
        # 关联等级：link_level 优先，缺失回退消息正文等级（与 SQL COALESCE 同义）。
        self.rows = [
            row
            for row in rows
            if (row.get("link_level") if row.get("link_level") is not None else row.get("level"))
            in self.levels
        ]
        self.rows.sort(key=lambda row: (row["ts"], row["message_id"]), reverse=True)
        self.calls: List[Tuple[str, str, Any]] = []

    def fetch_one(self, sql: str, params: Any = None) -> Dict[str, Any]:
        self.calls.append(("fetch_one", sql, params))
        assert "COUNT(*)" in sql
        # count 与列表用同一份等级过滤参数
        assert list(params or [])[0] == self.levels
        return {"total": len(self.rows)}

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        values = list(params or [])
        assert values[0] == self.levels
        limit = int(values[-1])
        if "(m.ts, m.message_id) < (%s, %s)" in sql:
            before_ts, before_id = int(values[-3]), int(values[-2])
            selected = [
                row
                for row in self.rows
                if (row["ts"], row["message_id"]) < (before_ts, before_id)
            ]
        else:
            selected = list(self.rows)
        return [dict(row) for row in selected[:limit]]


def test_walk_pages_with_levels_no_duplicate_no_gap(make_client) -> None:
    """选 L1 后从最新翻到 has_more=false：total 恒定、不重复、不遗漏、严格倒序。"""
    rows = [
        message_row(9, 3000, link_level=1),
        message_row(8, 3000, link_level=2),
        message_row(7, 3000, link_level=1),
        message_row(6, 2000, link_level=1),
        message_row(5, 2000, link_level=3),
        message_row(4, 1000, link_level=1),
    ]
    db = LevelsPagingDB(rows, [1])
    client = make_client(db)
    path = "/api/screen/messages?levels=1&limit=2"
    seen: List[int] = []
    pages = 0
    while True:
        body = client.get(path).json()
        pages += 1
        assert pages <= 10, "分页未收敛（has_more 一直为 true）"
        assert body["total"] == 4, body
        seen.extend(_ids(body))
        if not body["has_more"]:
            break
        path = (
            "/api/screen/messages?levels=1&limit=2&before_ts=%d&before_message_id=%d"
            % (body["next_before_ts"], body["next_before_message_id"])
        )
    assert pages == 2  # 2 条 + 2 条
    assert seen == [9, 7, 6, 4]
