# -*- coding: utf-8 -*-
"""GET /api/clues 多风险方向（AI-2 契约层）单测。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数。
覆盖：
- risk_dirs_from_explain 旧数据兼容（None / JSON 字符串 / 非法 JSON / 非数组类型）
  与主方向在第一位、去重、最多 3 个、忽略 none/非法/布尔值；
- risk_labels_for 与方向一一对应；
- clue_item 的 risk_dirs / risk_labels（旧线索回退 [risk_dir]），
  risk_dir / risk_label 仍为主方向单值（向后兼容）；
- build_filters / list_clues 的主方向或次方向命中 SQL 全参数化
  （方向值只进参数、不进 SQL 文本）、与 level/levels 交集的参数顺序、
  total 与列表共用同一份 WHERE；
- 路由层 risk_dir / risk_dirs 同义合并（逗号分隔 / 重复参数 / 大小写空白归一）、
  非法值 400 且不查库；列表与详情的 risk_dirs / risk_labels 输出。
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


def clue_row(
    clue_id: str = "C-000001",
    ts: int = 1000,
    level: int = 1,
    risk_dir: str = "escape",
    explain: Any = None,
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
        "explain": explain,
        "session_id": None,
        "review_result": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "room_display": "101",
        "device_inmate_id": "P-001",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
    }


# ---------- risk_dirs_from_explain：主/次方向 + 旧数据兼容 ----------


def test_risk_dirs_from_explain_main_first_and_dedupe() -> None:
    """主方向固定第一位；次方向去重、大小写/空白归一。"""
    explain = {"risk_dirs": [" assault ", "Suicide", "assault", "escape"]}
    assert clues.risk_dirs_from_explain(explain, "suicide") == [
        "suicide",
        "assault",
        "escape",
    ]


def test_risk_dirs_from_explain_caps_at_max_three() -> None:
    """主方向 + 次方向最多 MAX_RISK_DIRS=3 个，超出截断。"""
    explain = {"risk_dirs": ["assault", "escape", "contraband", "collusion"]}
    dirs = clues.risk_dirs_from_explain(explain, "suicide")
    assert dirs == ["suicide", "assault", "escape"]
    assert len(dirs) == clues.MAX_RISK_DIRS == 3


def test_risk_dirs_from_explain_ignores_none_invalid_bool() -> None:
    """次方向忽略 none / 非法值 / 布尔值 / 数字（不崩、不写入列表）。"""
    explain = {"risk_dirs": ["none", None, True, False, "bogus", "escape", 3]}
    assert clues.risk_dirs_from_explain(explain, "assault") == ["assault", "escape"]


@pytest.mark.parametrize(
    "explain",
    [
        None,
        {},
        {"risk_dirs": None},
        {"risk_dirs": []},
        {"risk_dirs": "bogus"},
        {"risk_dirs": 3},
        {"risk_dirs": True},
        {"risk_dirs": {"escape": True}},
        "not-json",
        '["escape"]',
    ],
)
def test_risk_dirs_from_explain_legacy_and_bad_explain(explain: Any) -> None:
    """旧线索 / 空 explain / 非法 JSON / risk_dirs 非数组 -> 回退 [risk_dir] 且不抛异常。"""
    assert clues.risk_dirs_from_explain(explain, "escape") == ["escape"]


def test_risk_dirs_from_explain_accepts_json_string() -> None:
    """explain 是 JSON 字符串时按 dict 解析（旧数据兼容）。"""
    explain = '{"risk_dirs": ["escape", "suicide"]}'
    assert clues.risk_dirs_from_explain(explain, "suicide") == ["suicide", "escape"]


def test_risk_dirs_from_explain_secondary_string_value() -> None:
    """risk_dirs 是字符串（非数组）时按单值处理，非法值忽略。"""
    assert clues.risk_dirs_from_explain({"risk_dirs": "assault"}, "suicide") == [
        "suicide",
        "assault",
    ]


def test_risk_dirs_from_explain_normalizes_main() -> None:
    """主方向归一：未知值降级 danger；空值保持 none；次方向 none 忽略。"""
    assert clues.risk_dirs_from_explain(None, "bogus") == ["danger"]
    assert clues.risk_dirs_from_explain({}, None) == ["none"]
    assert clues.risk_dirs_from_explain(
        {"risk_dirs": ["none", "assault"]}, None
    ) == ["none", "assault"]


def test_risk_labels_for_aligns_with_dirs() -> None:
    """risk_labels_for 与方向一一对应（未知方向按 danger 标签）。"""
    dirs = ["suicide", "assault", "bogus"]
    labels = clues.risk_labels_for(dirs)
    assert labels == ["自杀风险", "伤人风险", "危险"]
    assert len(labels) == len(dirs)
    assert clues.risk_labels_for([]) == []
    assert clues.risk_labels_for(["none"]) == ["无风险指向"]


# ---------- clue_item：item 契约 ----------


def test_clue_item_legacy_row_falls_back_to_single_dir() -> None:
    """旧线索 explain=None -> risk_dirs == [risk_dir]、risk_labels == [risk_label]。"""
    item = clues.clue_item(clue_row(risk_dir="escape", explain=None))
    assert item["risk_dir"] == "escape"
    assert item["risk_label"] == "越狱风险"
    assert item["risk_dirs"] == ["escape"]
    assert item["risk_labels"] == ["越狱风险"]


def test_clue_item_multi_risk_main_first() -> None:
    """多风险线索：risk_dirs 主方向在前；risk_dir/risk_label 仍是主方向单值。"""
    row = clue_row(
        risk_dir="suicide",
        explain={"risk_dirs": ["suicide", "assault"]},
    )
    item = clues.clue_item(row)
    assert item["risk_dir"] == "suicide"
    assert item["risk_label"] == "自杀风险"
    assert item["risk_dirs"] == ["suicide", "assault"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险"]


def test_clue_item_unknown_risk_dir_degrades_to_danger() -> None:
    """未知主方向降级 danger，risk_dirs 与 risk_labels 同步。"""
    item = clues.clue_item(clue_row(risk_dir="bogus"))
    assert item["risk_dir"] == "danger"
    assert item["risk_labels"] == ["危险"]
    assert item["risk_dirs"] == ["danger"]


# ---------- build_filters / list_clues：主或次方向命中 SQL ----------


def test_build_filters_risk_dirs_uses_main_or_secondary_sql() -> None:
    """用主/次命中 SQL（RISK_DIRS_FILTER_SQL）；方向值只进参数、不拼进 SQL 文本。"""
    where, params = clues.build_filters(
        "all", None, None, risk_dirs=["escape", "assault"]
    )
    assert "c.risk_dir = ANY(%s)" in where
    assert "jsonb_array_elements_text" in where
    assert "jsonb_typeof" in where
    assert "explain->" in where
    assert clues.RISK_DIRS_FILTER_SQL in where
    assert where.count("%s") == 2
    # 两处 %s 传同一份方向数组：主方向 c.risk_dir + 次方向 explain.risk_dirs。
    assert params == [["escape", "assault"], ["escape", "assault"]]
    assert "escape" not in where and "assault" not in where


def test_build_filters_without_risk_dirs_matches_legacy() -> None:
    """不传风险方向时 WHERE / params 与旧口径完全一致。"""
    where, params = clues.build_filters("all", 2, "101")
    assert where == " WHERE c.level = %s AND COALESCE(c.room, i.room) = %s"
    assert params == [2, "101"]
    assert "risk_dir" not in where
    empty_where, empty_params = clues.build_filters("all", None, None)
    assert empty_where == ""
    assert empty_params == []


def test_build_filters_risk_dirs_intersect_single_level() -> None:
    """风险方向与旧 level 单值过滤 AND，参数顺序：level -> 方向两份。"""
    where, params = clues.build_filters("all", 2, None, risk_dirs=["escape"])
    assert "c.level = %s" in where
    assert clues.RISK_DIRS_FILTER_SQL in where
    assert params == [2, ["escape"], ["escape"]]


def test_build_filters_risk_dirs_intersect_levels_param_order() -> None:
    """levels 多选优先于单 level；参数顺序 levels -> 方向两份 -> 监室。"""
    where, params = clues.build_filters(
        "all", 2, "101", levels=[1, 3], risk_dirs=["collusion"]
    )
    assert "c.level = ANY(%s)" in where
    assert "c.level = %s" not in where
    assert params == [[1, 3], ["collusion"], ["collusion"], "101"]
    assert where.index("c.level = ANY(%s)") < where.index("c.risk_dir = ANY(%s)")


def test_list_clues_total_and_list_share_where() -> None:
    """total 与列表共用同一份 WHERE；风险方向两份参数与列表 limit 顺序正确。"""
    row = clue_row(
        "C-1", 3000, 1, "suicide", {"risk_dirs": ["suicide", "assault"]}
    )
    db = FakeDB(rows=[[row], []], ones=[{"total": 1}])
    result = clues.list_clues(db, risk_dirs=["assault"])
    assert result["total"] == 1
    item = result["items"][0]
    assert item["risk_dirs"] == ["suicide", "assault"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险"]
    count_sql, count_params = db.calls[0][1], db.calls[0][2]
    list_sql, list_params = db.calls[1][1], db.calls[1][2]
    assert "jsonb_array_elements_text" in count_sql
    assert count_params == [["assault"], ["assault"]]
    assert list_params == [["assault"], ["assault"], clues.DEFAULT_LIMIT]
    where = count_sql.split(" WHERE ", 1)[1]
    # 列表 SELECT 含子查询，不能用首个 " WHERE " 切分：取 ORDER BY 前的尾段比对。
    assert list_sql.split(" ORDER BY ", 1)[0].endswith(where)
    assert "assault" not in count_sql


def test_list_clues_without_risk_dirs_legacy_where() -> None:
    """不传风险方向时 list_clues 的 WHERE / params 与旧行为一致。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    clues.list_clues(db, level=2, room="101")
    assert db.calls[0][2] == [2, "101"]
    assert db.calls[1][2] == [2, "101", clues.DEFAULT_LIMIT]
    assert "risk_dir" not in db.calls[0][1]


# ---------- 路由层：risk_dir / risk_dirs 同义合并 ----------


def test_route_risk_dir_csv(make_client) -> None:
    """risk_dir=escape,assault（逗号分隔）-> 归一为方向数组两份参数。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dir=escape,assault")
    assert db.calls[0][2] == [["escape", "assault"], ["escape", "assault"]]


def test_route_risk_dirs_synonym(make_client) -> None:
    """risk_dirs 与 risk_dir 同义，单值也生效。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dirs=assault")
    assert db.calls[0][2] == [["assault"], ["assault"]]


def test_route_merges_risk_dir_and_risk_dirs(make_client) -> None:
    """risk_dir 与 risk_dirs 同时传时合并（去重），不丢任一方向。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dir=escape&risk_dirs=assault,collusion")
    assert db.calls[0][2] == [
        ["escape", "assault", "collusion"],
        ["escape", "assault", "collusion"],
    ]

    db2 = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db2).get("/api/clues?risk_dir=escape&risk_dirs=escape,assault")
    assert db2.calls[0][2] == [["escape", "assault"], ["escape", "assault"]]


def test_route_normalizes_case_and_whitespace(make_client) -> None:
    """大小写 / 前后空白归一（与 normalize_risk_dirs 同口径）。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dir=%20ESCAPE%20&risk_dirs=Assault")
    assert db.calls[0][2] == [["escape", "assault"], ["escape", "assault"]]


def test_route_risk_dirs_repeated_params(make_client) -> None:
    """重复参数 risk_dirs=collusion&risk_dirs=escape 也要能解析（与 risk_dir 同口径）。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db).get("/api/clues?risk_dirs=collusion&risk_dirs=escape")
    assert db.calls[0][2] == [["collusion", "escape"], ["collusion", "escape"]]

    db2 = FakeDB(rows=[[], []], ones=[{"total": 0}])
    make_client(db2).get("/api/clues?risk_dir=collusion&risk_dir=escape")
    assert db2.calls[0][2] == [["collusion", "escape"], ["collusion", "escape"]]


@pytest.mark.parametrize(
    "query",
    [
        "risk_dir=bogus",
        "risk_dirs=bogus",
        "risk_dir=escape&risk_dirs=evil",
        "risk_dir=escape,evil",
    ],
)
def test_route_rejects_invalid_risk_dirs_without_querying_db(
    make_client, query: str
) -> None:
    """非法风险方向直接 400 E_INVALID_PAYLOAD，且不查库。"""
    db = FakeDB()
    resp = make_client(db).get("/api/clues?" + query)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


def test_route_without_risk_dirs_unchanged(make_client) -> None:
    """旧客户端不传风险方向：响应结构不变、WHERE 无风险方向条件。"""
    db = FakeDB(rows=[[], []], ones=[{"total": 0}])
    body = make_client(db).get("/api/clues").json()
    assert body == {"items": [], "total": 0}
    assert db.calls[0][2] == []
    assert db.calls[1][2] == [clues.DEFAULT_LIMIT]
    assert "risk_dir" not in db.calls[0][1]


def test_route_response_item_exposes_risk_dirs_and_labels(make_client) -> None:
    """列表响应 item 带 risk_dirs / risk_labels（主方向在前）。"""
    row = clue_row(
        "C-1", 1000, 1, "suicide", {"risk_dirs": ["suicide", "assault"]}
    )
    db = FakeDB(rows=[[row], []], ones=[{"total": 1}])
    body = make_client(db).get("/api/clues").json()
    item = body["items"][0]
    assert item["risk_dir"] == "suicide"
    assert item["risk_dirs"] == ["suicide", "assault"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险"]


def test_detail_route_returns_risk_dirs_and_labels(make_client) -> None:
    """详情 /api/clues/{id} 同样返回 risk_dirs / risk_labels（行 explain 带 risk_dirs）。"""
    row = clue_row(
        "C-1", 1000, 1, "suicide", {"risk_dirs": ["suicide", "assault"]}
    )
    # get_clue: 线索行 fetch_all、证据 fetch_all、message fetch_one x2（均无）。
    db = FakeDB(rows=[[row], []], ones=[None, None])
    body = make_client(db).get("/api/clues/C-1").json()
    assert body["clue_id"] == "C-1"
    assert body["node_id"] == "N-01"
    assert body["risk_dir"] == "suicide"
    assert body["risk_dirs"] == ["suicide", "assault"]
    assert body["risk_labels"] == ["自杀风险", "伤人风险"]
