# -*- coding: utf-8 -*-
"""GET /api/screen/state 多风险方向透传单测（总计划 §1.1 / AI-2 任务书 §1 第 5、6 条）。

大屏「待复核线索」直接来自 clues.list_clues（clue_item 已输出 risk_dirs/risk_labels），
本文件证明 screen 侧是原样透传：不裁剪、不改写字段；多风险行主方向在前；
旧线索（explain=None / JSON 字符串 / 非法 JSON / 空对象）不崩并回退 [risk_dir]；
/api/screen/state 的 JSON 与 ETag/304 不受新增字段影响。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数
（写法同 tests/test_screen_messages.py）；area/cell 用例用 monkeypatch 替换
screen.common.list_inmates，其余用例让 FakeDB 的首个 fetch_all 返回空犯人列表。

运行：.venv/bin/python -m pytest -q tests/test_screen_risk_dirs.py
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


def clue_row(
    clue_id: str = "C-000001",
    ts: int = 1000,
    level: int = 2,
    risk_dir: str = "escape",
    explain: Any = None,
    inmate_id: str = "P-001",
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
        "device_inmate_id": inmate_id,
        "inmate_id": inmate_id,
        "inmate_name": "张某某",
    }


def _state_db(
    clue_rows: Sequence[Dict[str, Any]],
    *,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
    verdicts: Optional[Sequence[Dict[str, Any]]] = None,
    stats: Optional[Sequence[Dict[str, Any]]] = None,
    evidence: Optional[Sequence[Dict[str, Any]]] = None,
) -> FakeDB:
    """构造 build_screen_state 所需的顺序队列。

    首个 fetch_all 返回空列表（无过滤时是 list_inmates；area/cell 用例里是过滤后
    犯人卡的未读计数查询，两者都空），随后依次为 messages / verdicts / stats /
    clues 行 / evidence；fetch_one 只有 clues.list_clues 的 COUNT(*)。
    """
    return FakeDB(
        rows=[
            [],
            list(messages or []),
            list(verdicts or []),
            list(stats or []),
            [dict(row) for row in clue_rows],
            list(evidence or []),
        ],
        ones=[{"total": len(clue_rows)}],
    )


def _state_clue_item(clue_rows: Sequence[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
    """跑一遍 build_screen_state 并取回第一条待复核线索 item。"""
    state = screen.build_screen_state(_state_db(clue_rows, **kwargs), None, 60)
    return state["clues"]["items"][0]


# ---------- build_screen_state：多风险原样透传 ----------


def test_state_clues_items_carry_risk_dirs_passthrough() -> None:
    """多风险行：risk_dirs/risk_labels 原样出现在大屏 clues.items，单值字段不变。"""
    row = clue_row(
        "C-1",
        risk_dir="assault",
        explain={"risk_dirs": ["assault", "suicide"]},
    )
    db = _state_db([row])
    state = screen.build_screen_state(db, None, 60)
    assert set(state) == {
        "inmate_id",
        "area_id",
        "cell_id",
        "inmates",
        "messages",
        "verdicts",
        "stats",
        "clues",
    }
    assert state["clues"]["total"] == 1
    item = state["clues"]["items"][0]
    # 契约：主方向在第一位；risk_labels 与 risk_dirs 一一对应
    assert item["risk_dirs"] == ["assault", "suicide"]
    assert item["risk_labels"] == ["伤人风险", "自杀风险"]
    # 单值字段保持主方向（旧前端 / 旧消费方不受影响）
    assert item["risk_dir"] == "assault"
    assert item["risk_label"] == "伤人风险"
    # 透传证据：explain 原对象未被 screen 改写/删除，risk_dirs 仍在
    assert item["explain"] is row["explain"]
    assert item["explain"]["risk_dirs"] == ["assault", "suicide"]


def test_main_risk_dir_first_regardless_of_explain_order() -> None:
    """主方向永远在第一位：explain.risk_dirs 顺序打乱也不影响。"""
    item = _state_clue_item([
        clue_row(
            "C-1",
            risk_dir="suicide",
            explain={"risk_dirs": ["assault", "suicide", "escape"]},
        )
    ])
    assert item["risk_dirs"] == ["suicide", "assault", "escape"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险", "越狱风险"]
    assert item["risk_dir"] == "suicide"
    assert item["risk_label"] == "自杀风险"


def test_multi_risk_dedupe_and_cap_at_three() -> None:
    """多风险去重、最多 3 个（合同由 clue_item 保证，大屏只透传结果）。"""
    item = _state_clue_item([
        clue_row(
            "C-1",
            risk_dir="assault",
            explain={"risk_dirs": ["assault", "suicide", "escape", "contraband"]},
        )
    ])
    assert item["risk_dirs"] == ["assault", "suicide", "escape"]
    assert item["risk_labels"] == ["伤人风险", "自杀风险", "越狱风险"]


# ---------- build_screen_state：旧线索 / 脏 explain 不崩 ----------


@pytest.mark.parametrize(
    "explain",
    [
        None,
        "",
        "not-json",
        "{}",
        '{"risk_dirs": []}',
        '{"risk_dirs": null}',
        {"other": 1},
    ],
)
def test_legacy_clue_falls_back_to_single_risk_dir(explain: Any) -> None:
    """旧线索无 explain.risk_dirs（含非法 JSON / 空对象）-> 回退 [risk_dir]，不崩。"""
    item = _state_clue_item([clue_row("C-1", risk_dir="escape", explain=explain)])
    assert item["risk_dirs"] == ["escape"]
    assert item["risk_labels"] == ["越狱风险"]
    assert item["risk_dir"] == "escape"
    assert item["risk_label"] == "越狱风险"


def test_json_string_explain_still_yields_multi_risk() -> None:
    """explain 是 JSON 字符串（旧库常见）时也能解析出多风险，且不崩。"""
    item = _state_clue_item([
        clue_row(
            "C-1",
            risk_dir="assault",
            explain='{"risk_dirs": ["assault", "suicide"]}',
        )
    ])
    assert item["risk_dirs"] == ["assault", "suicide"]
    assert item["risk_labels"] == ["伤人风险", "自杀风险"]
    # explain 归一为 dict 后原样透传（parse_explain 语义）
    assert item["explain"] == {"risk_dirs": ["assault", "suicide"]}


def test_dirty_risk_dirs_values_ignored_without_crash() -> None:
    """explain.risk_dirs 脏值（非法方向 / none / 非字符串）被忽略，不抛异常。"""
    item = _state_clue_item([
        clue_row(
            "C-1",
            risk_dir="danger",
            explain={"risk_dirs": ["bogus", "none", "suicide", True, None]},
        )
    ])
    assert item["risk_dirs"] == ["danger", "suicide"]
    assert item["risk_labels"] == ["危险", "自杀风险"]


# ---------- _filter_clues_payload：只按犯人过滤，不裁剪字段 ----------


def test_filter_clues_payload_keeps_risk_fields_untouched() -> None:
    """area/cell 过滤用的 _filter_clues_payload 只筛 item，不重建/裁剪字段。"""
    first = {
        "clue_id": "C-1",
        "inmate_id": "P-001",
        "risk_dir": "assault",
        "risk_label": "伤人风险",
        "risk_dirs": ["assault", "suicide"],
        "risk_labels": ["伤人风险", "自杀风险"],
    }
    second = {
        "clue_id": "C-2",
        "inmate_id": "P-002",
        "risk_dir": "escape",
        "risk_label": "越狱风险",
        "risk_dirs": ["escape"],
        "risk_labels": ["越狱风险"],
    }
    payload = {"items": [first, second], "total": 2}
    filtered = screen._filter_clues_payload(payload, ["P-001"])
    assert filtered["total"] == 1
    assert filtered["items"][0] is first  # 只过滤，不重建 item
    assert filtered["items"][0]["risk_dirs"] == ["assault", "suicide"]
    assert filtered["items"][0]["risk_labels"] == ["伤人风险", "自杀风险"]
    # 不传犯人集合时原样返回（字段/对象都不动）
    assert screen._filter_clues_payload(payload, None) is payload


# ---------- clues.list_clues 调用口径（大屏待复核线索） ----------


def test_state_clues_query_is_pending_with_limit_30() -> None:
    """大屏待复核线索：status=pending、limit=30 由 screen 传给 clues.list_clues。"""
    db = _state_db([clue_row("C-1", risk_dir="escape")])
    screen.build_screen_state(db, None, 60)
    count_calls = [call for call in db.calls if call[0] == "fetch_one"]
    assert len(count_calls) == 1
    count_sql, count_params = count_calls[0][1], count_calls[0][2]
    assert "COUNT(*) AS total" in count_sql
    assert "c.grade_status IS NULL" in count_sql  # status="pending"
    assert count_params == []
    list_calls = [
        call
        for call in db.calls
        if call[0] == "fetch_all"
        and "ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s" in call[1]
    ]
    assert len(list_calls) == 1
    assert list_calls[0][2] == [30]


def test_inmate_filter_keeps_risk_fields_and_filters_clues() -> None:
    """inmate_id 过滤：messages/clues 都带犯人条件，item 的多风险字段仍在。"""
    db = _state_db([
        clue_row(
            "C-1",
            risk_dir="suicide",
            explain={"risk_dirs": ["suicide", "assault"]},
            inmate_id="P-001",
        )
    ])
    state = screen.build_screen_state(db, "P-001", 10)
    # 待复核线索按犯人过滤（SQL JOIN 到犯人表）
    count_sql, count_params = [
        (call[1], call[2]) for call in db.calls if call[0] == "fetch_one"
    ][0]
    assert "i.inmate_id = %s" in count_sql
    assert count_params == ["P-001"]
    list_calls = [
        call
        for call in db.calls
        if call[0] == "fetch_all"
        and "ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s" in call[1]
    ]
    assert list_calls[0][2] == ["P-001", 30]
    # 实时消息同样按犯人过滤
    message_calls = [
        call
        for call in db.calls
        if call[0] == "fetch_all"
        and "FROM message m " in call[1]
        and "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in call[1]
    ]
    assert len(message_calls) == 1
    assert "m.inmate_id = %s" in message_calls[0][1]
    assert message_calls[0][2] == ["P-001", 10]
    item = state["clues"]["items"][0]
    assert item["risk_dirs"] == ["suicide", "assault"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险"]


def test_area_cell_scope_keeps_risk_fields(make_client, monkeypatch) -> None:
    """area/cell 过滤：过滤参数仍传给 clues.list_clues，返回 item 的多风险字段仍在。"""
    inmates = [
        {"inmate_id": "P-001", "area_id": "A-01", "cell_id": "C-01", "devices": []},
        {"inmate_id": "P-002", "area_id": "A-01", "cell_id": "C-02", "devices": []},
        {"inmate_id": "P-003", "area_id": "A-02", "cell_id": "C-03", "devices": []},
    ]
    monkeypatch.setattr(
        screen.common,
        "list_inmates",
        lambda db, *args, **kwargs: [dict(item) for item in inmates],
    )
    rows = [
        clue_row("C-1", risk_dir="escape", explain=None, inmate_id="P-002"),
        clue_row(
            "C-2",
            risk_dir="assault",
            explain={"risk_dirs": ["assault", "suicide"]},
            inmate_id="P-002",
        ),
    ]
    db = _state_db(rows)
    state = screen.build_screen_state(db, None, 60, area_id="A-01", cell_id="C-02")
    # 犯人卡按 area+cell 收窄到 P-002
    assert [item["inmate_id"] for item in state["inmates"]] == ["P-002"]
    # 待复核线索的过滤走 SQL（与 /api/clues 同口径），参数带 area/cell
    count_sql, count_params = [
        (call[1], call[2]) for call in db.calls if call[0] == "fetch_one"
    ][0]
    assert "i.area_id = %s" in count_sql
    assert "i.cell_id = %s" in count_sql
    assert count_params == ["A-01", "C-02"]
    list_calls = [
        call
        for call in db.calls
        if call[0] == "fetch_all"
        and "ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s" in call[1]
    ]
    assert list_calls[0][2] == ["A-01", "C-02", 30]
    items = state["clues"]["items"]
    assert [item["risk_dirs"] for item in items] == [["escape"], ["assault", "suicide"]]
    assert [item["risk_labels"] for item in items] == [
        ["越狱风险"],
        ["伤人风险", "自杀风险"],
    ]

    # 路由层同样 200 且字段在 JSON 里（大屏真实消费路径）
    route_db = _state_db(rows)
    resp = make_client(route_db).get(
        "/api/screen/state?area_id=A-01&cell_id=C-02&limit=10"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [item["risk_dirs"] for item in body["clues"]["items"]] == [
        ["escape"],
        ["assault", "suicide"],
    ]


# ---------- /api/screen/state 路由：JSON + ETag/304 ----------


def test_state_route_json_exposes_risk_fields(make_client) -> None:
    """路由 200：clues.items[*] 带 risk_dirs/risk_labels，且主方向在第一位。"""
    rows = [
        clue_row(
            "C-1",
            ts=3000,
            level=1,
            risk_dir="assault",
            explain={"risk_dirs": ["assault", "suicide"]},
        ),
        clue_row("C-2", ts=2000, level=2, risk_dir="escape", explain=None),
    ]
    resp = make_client(_state_db(rows)).get("/api/screen/state?limit=10")
    assert resp.status_code == 200
    body = resp.json()
    assert "generated_at" in body
    items = body["clues"]["items"]
    assert [item["clue_id"] for item in items] == ["C-1", "C-2"]
    assert items[0]["risk_dirs"] == ["assault", "suicide"]
    assert items[0]["risk_labels"] == ["伤人风险", "自杀风险"]
    assert items[1]["risk_dirs"] == ["escape"]
    assert items[1]["risk_labels"] == ["越狱风险"]
    for item in items:
        # 每条线索都带两个字段（前端 AI-6 不必自行回退）
        assert isinstance(item["risk_dirs"], list) and item["risk_dirs"]
        assert isinstance(item["risk_labels"], list)
        assert len(item["risk_labels"]) == len(item["risk_dirs"])
        # 主方向 = 单值字段，在数组第一位
        assert item["risk_dirs"][0] == item["risk_dir"]
        assert item["risk_labels"][0] == item["risk_label"]


def test_state_route_etag_stable_for_same_payload(make_client) -> None:
    """新增字段不影响 ETag 稳定性：同 payload 带 If-None-Match 仍 304。"""
    rows = [
        clue_row(
            "C-1",
            ts=3000,
            risk_dir="assault",
            explain={"risk_dirs": ["assault", "suicide"]},
        ),
        clue_row("C-2", ts=2000, risk_dir="escape", explain=None),
    ]
    first = make_client(_state_db(rows)).get("/api/screen/state?limit=10")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert etag
    second = make_client(_state_db(rows)).get(
        "/api/screen/state?limit=10", headers={"If-None-Match": etag}
    )
    assert second.status_code == 304
    assert second.headers["etag"] == etag
    assert second.content == b""


def test_state_etag_changes_when_multi_risk_changes(make_client) -> None:
    """risk_dirs 变化会改变 ETag（证明字段进入响应体参与指纹，未被裁掉）。"""
    base = clue_row(
        "C-1",
        ts=3000,
        risk_dir="assault",
        explain={"risk_dirs": ["assault"]},
    )
    more = clue_row(
        "C-1",
        ts=3000,
        risk_dir="assault",
        explain={"risk_dirs": ["assault", "suicide"]},
    )
    first = make_client(_state_db([base])).get("/api/screen/state?limit=10")
    etag = first.headers["etag"]
    second = make_client(_state_db([more])).get(
        "/api/screen/state?limit=10", headers={"If-None-Match": etag}
    )
    assert second.status_code == 200
    body = second.json()
    assert body["clues"]["items"][0]["risk_dirs"] == ["assault", "suicide"]
