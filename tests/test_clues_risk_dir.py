# -*- coding: utf-8 -*-
"""GET /api/clues 风险方向筛选（P2-API）单测。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数。
覆盖 risk_dir 参数解析（单值 / 逗号分隔多值 / 重复参数 / 去重 / 大小写 / 非法 400）、
build_filters 的主方向/次方向命中过滤（RISK_DIRS_FILTER_SQL）与 level/levels 交集、
list_clues 的 total 与列表同 WHERE，以及路由层「不传时行为不变」。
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

#: P2 七类风险方向（与需求书 §1.1 一致）。
SEVEN_RISK_DIRS = [
    "suicide",
    "self_harm",
    "assault",
    "danger",
    "escape",
    "contraband",
    "collusion",
]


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


def clue_row(
    clue_id: str = "C-000001",
    ts: int = 1000,
    level: int = 1,
    risk_dir: str = "escape",
) -> Dict[str, Any]:
    """一条 core.clues(+设备/犯人) 结果行（clue_item 需要的字段齐全）。"""
    return {
        "clue_id": clue_id,
        "ts": ts,
        "level": level,
        "risk_dir": risk_dir,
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
        ("escape", ["escape"]),
        ("ESCAPE", ["escape"]),
        ("escape,contraband", ["escape", "contraband"]),
        (["escape", "contraband"], ["escape", "contraband"]),
        (["escape,contraband"], ["escape", "contraband"]),
        ("collusion,escape,collusion", ["collusion", "escape"]),
        (["  Escape , COLLUSION "], ["escape", "collusion"]),
        ("escape,,collusion", ["escape", "collusion"]),
        ("none", ["none"]),
        (",".join(SEVEN_RISK_DIRS), SEVEN_RISK_DIRS),
    ],
)
def test_normalize_risk_dirs(raw: Any, expected: Optional[List[str]]) -> None:
    """risk_dir 参数：单值 / 逗号分隔 / 重复参数 / 大小写空白都归一为合法方向列表。"""
    assert clues.normalize_risk_dirs(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "bogus",
        "risk",
        "suicid",
        "suicide,evil",
        ["escape", "x"],
        "escape;collusion",
        "风险",
    ],
)
def test_normalize_risk_dirs_invalid_raises(raw: Any) -> None:
    """非法方向 -> 400 E_INVALID_PAYLOAD（与 level/levels 同口径）。"""
    with pytest.raises(PortalError) as info:
        clues.normalize_risk_dirs(raw)
    assert info.value.status == 400
    assert info.value.code == "E_INVALID_PAYLOAD"


def test_build_filters_risk_dir_uses_any() -> None:
    """多选方向用主/次命中 SQL（RISK_DIRS_FILTER_SQL），用户输入只进参数、不拼进 SQL。"""
    where, params = clues.build_filters(
        "all", None, None, risk_dirs=["escape", "contraband"]
    )
    assert "c.risk_dir = ANY(%s)" in where
    assert "jsonb_array_elements_text" in where
    assert "explain->'risk_dirs'" in where
    assert where.count("ANY(%s)") == 2
    # 两处 %s 传同一份方向数组：主方向 c.risk_dir + 次方向 explain.risk_dirs。
    assert params == [["escape", "contraband"], ["escape", "contraband"]]
    assert "escape" not in where


def test_build_filters_risk_dir_intersects_single_level() -> None:
    """risk_dir 与旧 level 单值过滤 AND（取交集）。"""
    where, params = clues.build_filters("all", 2, None, risk_dirs=["escape"])
    assert "c.level = %s" in where
    assert "c.risk_dir = ANY(%s)" in where
    assert params == [2, ["escape"], ["escape"]]


def test_build_filters_risk_dir_intersects_levels() -> None:
    """risk_dir 与 levels 多选过滤 AND（取交集）。"""
    where, params = clues.build_filters(
        "all", None, None, levels=[1, 2], risk_dirs=["collusion"]
    )
    assert "c.level = ANY(%s)" in where
    assert "c.risk_dir = ANY(%s)" in where
    assert params == [[1, 2], ["collusion"], ["collusion"]]


def test_build_filters_without_risk_dir_unchanged() -> None:
    """不传 risk_dir 时 WHERE 与参数完全不变（旧客户端行为）。"""
    where, params = clues.build_filters("all", 2, "101")
    assert "risk_dir" not in where
    assert params == [2, "101"]


def test_build_filters_risk_dir_tolerates_dirty_values() -> None:
    """直接调用 build_filters 时脏值被忽略，不进入 SQL 参数（防御口径）。"""
    where, params = clues.build_filters(
        "all", None, None, risk_dirs=["escape", "bogus", "escape"]
    )
    assert params == [["escape"], ["escape"]]


def test_list_clues_risk_dir_total_and_list_share_where() -> None:
    """total 与列表共用同一份 WHERE；risk_dir 过滤参数一致。"""
    db = FakeDB(
        rows=[
            [
                clue_row("C-1", 3000, 1, "escape"),
                clue_row("C-2", 2000, 2, "contraband"),
            ],
            [],  # load_evidence_map
        ],
        ones=[{"total": 2}],
    )
    result = clues.list_clues(db, risk_dirs=["escape", "contraband"])
    assert result["total"] == 2
    assert [item["clue_id"] for item in result["items"]] == ["C-1", "C-2"]
    assert [item["risk_dir"] for item in result["items"]] == ["escape", "contraband"]
    assert [item["risk_label"] for item in result["items"]] == ["越狱风险", "违禁品"]
    count_sql, count_params = db.calls[0][1], db.calls[0][2]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    expected_dirs = [["escape", "contraband"], ["escape", "contraband"]]
    assert count_params == expected_dirs
    assert list_params == expected_dirs + [clues.DEFAULT_LIMIT]
    where = count_sql.split(" WHERE ", 1)[1]
    # 列表 SELECT 含子查询，不能用首个 " WHERE " 切分：取 ORDER BY 前的尾段比对。
    assert list_sql.split(" ORDER BY ", 1)[0].endswith(where)


def test_list_clues_risk_dir_intersects_level() -> None:
    """list_clues(level=1, risk_dirs=[...]) -> count 与列表参数都带交集条件。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    result = clues.list_clues(db, level=1, risk_dirs=["escape"])
    assert result["total"] == 0
    assert db.calls[0][2] == [1, ["escape"], ["escape"]]
    assert db.calls[1][2] == [1, ["escape"], ["escape"], clues.DEFAULT_LIMIT]


def test_clues_route_accepts_risk_dir_single_and_csv(make_client) -> None:
    """路由层：risk_dir=escape（单值）与 risk_dir=escape,contraband（逗号）都要能解析。"""
    db = FakeDB(rows=[[clue_row()], []], ones=[{"total": 1}])
    body = make_client(db).get("/api/clues?risk_dir=escape&limit=10").json()
    assert body["total"] == 1
    assert db.calls[0][2] == [["escape"], ["escape"]]

    db2 = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db2).get("/api/clues?risk_dir=escape,contraband")
    assert db2.calls[0][2] == [["escape", "contraband"], ["escape", "contraband"]]


def test_clues_route_risk_dir_repeated_params(make_client) -> None:
    """路由层兼容重复参数写法 risk_dir=escape&risk_dir=collusion（与 levels 同口径）。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dir=collusion&risk_dir=escape")
    assert db.calls[0][2] == [["collusion", "escape"], ["collusion", "escape"]]


def test_clues_route_risk_dir_intersects_level(make_client) -> None:
    """路由层：risk_dir 与 level 同时传 -> 参数按 AND 顺序下发。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?level=2&risk_dir=escape")
    assert db.calls[0][2] == [2, ["escape"], ["escape"]]
    assert db.calls[1][2] == [2, ["escape"], ["escape"], clues.DEFAULT_LIMIT]


def test_clues_route_rejects_invalid_risk_dir(make_client) -> None:
    """非法 risk_dir 直接 400，不查库。"""
    db = FakeDB()
    resp = make_client(db).get("/api/clues?risk_dir=bogus")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []

    db2 = FakeDB()
    resp2 = make_client(db2).get("/api/clues?risk_dir=escape,evil")
    assert resp2.status_code == 400
    assert resp2.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db2.calls == []


def test_clues_route_without_risk_dir_unchanged(make_client) -> None:
    """旧客户端不传 risk_dir：响应结构不变、WHERE 无风险方向条件。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    body = make_client(db).get("/api/clues").json()
    assert body == {"items": [], "total": 0}
    assert db.calls[0][2] == []
    assert db.calls[1][2] == [clues.DEFAULT_LIMIT]
