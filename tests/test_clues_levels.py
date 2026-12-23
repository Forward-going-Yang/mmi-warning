# -*- coding: utf-8 -*-
"""线索列表多等级筛选（大屏 R2/R4 后端部分）单测。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数。
覆盖 levels 参数解析（逗号分隔 / 重复参数 / 去重升序 / 非法 400）、
build_filters 的 ANY 过滤与旧 level 单值兼容、list_clues 的 total 与列表同口径。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.portal.api import clues  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """最小 db 桩：fetch_all/fetch_one 按各自队列弹出结果，并记录 SQL/参数。"""

    def __init__(
        self,
        rows: Optional[Any] = None,
        ones: Optional[Any] = None,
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
    """构造只挂 clues 路由的最小 app（不跑 lifespan、不连真实 PG）。"""

    def _make(db: FakeDB) -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(clues.router, prefix="/api")
        return TestClient(app)

    return _make


def clue_row(clue_id: str = "C-000001", ts: int = 1000, level: int = 1) -> Dict[str, Any]:
    """一条 core.clues(+设备/犯人) 结果行（clue_item 需要的字段齐全）。"""
    return {
        "clue_id": clue_id,
        "ts": ts,
        "level": level,
        "risk_dir": "suicide",
        "room": "101",
        "node_id": "N-01",
        "chair_summary": "",
        "grade_status": "待复核",
        "demo": 0,
        "audio_ref": None,
        "context_refs": None,
        "explain": None,
        "session_id": None,
        "review_result": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "room_display": "101",
        "device_inmate_id": "P-001",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ([], None),
        ([""], None),
        ("1,2", [1, 2]),
        (["1", "2"], [1, 2]),
        (["1,2"], [1, 2]),
        ("3,1,3", [1, 3]),
        ([" 2 , 1 "], [1, 2]),
        ([1, 2], [1, 2]),
    ],
)
def test_normalize_levels(raw: Any, expected: Optional[List[int]]) -> None:
    """levels 参数：逗号分隔/重复参数/去重升序都归一为 [1,2,3] 子集。"""
    assert clues.normalize_levels(raw) == expected


@pytest.mark.parametrize("raw", ["4", "0", "x", ["1", "x"], "1,,4"])
def test_normalize_levels_invalid_raises(raw: Any) -> None:
    """非法等级 -> 400 E_INVALID_PAYLOAD（与 normalize_level 同口径）。"""
    with pytest.raises(PortalError) as info:
        clues.normalize_levels(raw)
    assert info.value.status == 400
    assert info.value.code == "E_INVALID_PAYLOAD"


def test_build_filters_levels_uses_any() -> None:
    """多选等级用 c.level = ANY(...)，不拼用户输入。"""
    where, params = clues.build_filters("all", None, None, levels=[1, 2])
    assert "c.level = ANY(%s)" in where
    assert params == [[1, 2]]
    assert where.count("c.level") == 1


def test_build_filters_legacy_single_level_still_works() -> None:
    """旧 /api/clues?level=2 单值过滤保持原 SQL。"""
    where, params = clues.build_filters("all", 2, None)
    assert "c.level = %s" in where
    assert "ANY" not in where
    assert params == [2]


def test_build_filters_levels_take_precedence_over_single_level() -> None:
    """同时传 level 与 levels 时以多选为准（前端新协议）。"""
    where, params = clues.build_filters("all", 2, None, levels=[1, 3])
    assert "c.level = ANY(%s)" in where
    assert "c.level = %s" not in where
    assert params == [[1, 3]]


def test_list_clues_levels_total_and_list_share_where() -> None:
    """total 与列表共用同一份 WHERE；levels 过滤参数一致。"""
    db = FakeDB(
        rows=[
            [clue_row("C-1", 3000, 1), clue_row("C-2", 2000, 2)],
            [],  # load_evidence_map
        ],
        ones=[{"total": 2}],
    )
    result = clues.list_clues(db, levels=[1, 2])
    assert result["total"] == 2
    assert [item["clue_id"] for item in result["items"]] == ["C-1", "C-2"]
    count_sql, count_params = db.calls[0][1], db.calls[0][2]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert count_params == [[1, 2]]
    assert list_params == [[1, 2], clues.DEFAULT_LIMIT]
    where = count_sql.split(" WHERE ", 1)[1]
    # 列表 SELECT 含子查询，不能用首个 " WHERE " 切分：取 ORDER BY 前的尾段比对。
    assert list_sql.split(" ORDER BY ", 1)[0].endswith(where)


def test_clues_route_accepts_levels_csv_and_repeated(make_client) -> None:
    """路由层：levels=1,2（逗号）与 levels=3&levels=1（重复）都要能解析。"""
    db = FakeDB(rows=[[clue_row()], []], ones=[{"total": 1}])
    body = make_client(db).get("/api/clues?levels=1,2&limit=10").json()
    assert body["total"] == 1
    assert db.calls[0][2] == [[1, 2]]

    db2 = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db2).get("/api/clues?levels=3&levels=1")
    assert db2.calls[0][2] == [[1, 3]]


def test_clues_route_rejects_invalid_levels(make_client) -> None:
    """非法 levels 直接 400，不查库。"""
    db = FakeDB()
    resp = make_client(db).get("/api/clues?levels=9")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []
