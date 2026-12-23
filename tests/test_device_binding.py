# -*- coding: utf-8 -*-
"""设备/罪犯绑定规则（plan/设备绑定规则-需求-2026-12-15.md）单元测试。

不连真实 PostgreSQL：FakeDB 在内存里维护监区/监室/犯人/设备表，按接口实际发出的
SQL 语义响应查询，并应用 INSERT/UPDATE，覆盖需求 §5 验收矩阵：
跨监区、同监区不同监室、同监室不同床位、同监室同床位、空设备不绑定、重复 node_id、
罪犯已被其他设备绑定（1:1）、犯人换监跟随（绑定保留 + 设备位置同步 + 审计 + node_id 不变）、
旧设备/旧接口兼容。

运行方式（仓库根目录）::

    .venv/bin/python -m pytest -q tests/test_device_binding.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.portal import auth as portal_auth  # noqa: E402
from app.portal.api import devices  # noqa: E402
from app.portal.api import inmates as inmates_api  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """内存版 portal DB：只实现设备绑定相关接口用到的 SQL 语义。

    - fetch_one/fetch_all 按 SQL 片段识别查询，返回 dict（与 psycopg dict_row 一致）；
    - execute 处理 INSERT INTO device / INSERT INTO audit_log / UPDATE device/inmate；
    - 所有发生的 SQL 与审计都留在 executed / audits 里供断言。
    """

    def __init__(
        self,
        areas: Optional[List[Dict[str, Any]]] = None,
        cells: Optional[List[Dict[str, Any]]] = None,
        inmates: Optional[List[Dict[str, Any]]] = None,
        devices: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.areas = {str(row["area_id"]): dict(row) for row in areas or []}
        self.cells = {str(row["cell_id"]): dict(row) for row in cells or []}
        self.inmates = {str(row["inmate_id"]): dict(row) for row in inmates or []}
        self.devices = {str(row["device_id"]): dict(row) for row in devices or []}
        self.audits: List[Dict[str, Any]] = []
        self.executed: List[Any] = []

    # ---------- 查询 ----------

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        text = sql.lower()
        values = list(params or [])
        if "max(cast(substring" in text:
            return {"max_seq": self._max_device_seq()}
        if "from prison_area" in text:
            row = self.areas.get(str(values[0])) if values else None
            if row and "deleted_at is null" in text and row.get("deleted_at") is not None:
                return None
            return dict(row) if row else None
        if "from cell" in text:
            row = self.cells.get(str(values[0])) if values else None
            if row and "deleted_at is null" in text and row.get("deleted_at") is not None:
                return None
            return dict(row) if row else None
        if "from inmate" in text:
            row = self.inmates.get(str(values[0])) if values else None
            if row and "deleted_at is null" in text and row.get("deleted_at") is not None:
                return None
            return dict(row) if row else None
        if "from device" in text:
            return self._fetch_one_device(text, values)
        return None

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        text = sql.lower()
        values = list(params or [])
        if "from cell" in text:
            rows = [dict(row) for row in self.cells.values() if row.get("deleted_at") is None]
            if "area_id = %s" in text and values:
                rows = [row for row in rows if row.get("area_id") == values[0]]
            return sorted(rows, key=lambda row: str(row.get("name") or ""))
        if "from device d" in text:
            device = self.devices.get(str(values[0])) if values else None
            if device is None or device.get("deleted_at") is not None:
                return []
            return [self._device_with_inmate(device)]
        return []

    def _fetch_one_device(self, text: str, values: list) -> Optional[Dict[str, Any]]:
        active = [row for row in self.devices.values() if row.get("deleted_at") is None]
        if "device_sn = %s" in text:
            for row in active:
                if row.get("device_sn") != values[0]:
                    continue
                if "device_id <> %s" in text and row.get("device_id") == values[-1]:
                    continue
                return dict(row)
            return None
        if "lower(ip_address) = lower(%s)" in text:
            for row in active:
                if str(row.get("ip_address") or "").lower() != str(values[0] or "").lower():
                    continue
                if "device_id <> %s" in text and row.get("device_id") == values[-1]:
                    continue
                return dict(row)
            return None
        if "node_id = %s" in text:
            for row in active:
                if row.get("node_id") != values[0]:
                    continue
                if "device_id <> %s" in text and row.get("device_id") == values[-1]:
                    continue
                return dict(row)
            return None
        if "inmate_id = %s" in text:
            for row in active:
                if row.get("inmate_id") != values[0]:
                    continue
                if "device_id <> %s" in text and row.get("device_id") == values[-1]:
                    continue
                return dict(row)
            return None
        return None

    def _device_with_inmate(self, device: Dict[str, Any]) -> Dict[str, Any]:
        columns = (
            "device_id", "device_sn", "name", "type", "model", "node_id", "ip_address",
            "location", "status", "last_seen_at", "area_id", "cell_id", "inmate_id",
        )
        row = {column: device.get(column) for column in columns}
        inmate = self.inmates.get(str(device.get("inmate_id") or ""))
        area = self.areas.get(str(device.get("area_id") or ""))
        row["inmate_no"] = inmate.get("inmate_no") if inmate else None
        row["inmate_name"] = inmate.get("name") if inmate else None
        row["area_name"] = area.get("name") if area else None
        return row

    def _max_device_seq(self) -> Optional[int]:
        seqs = []
        for row in self.devices.values():
            device_id = str(row.get("device_id") or "")
            tail = device_id.split("-", 1)[1] if "-" in device_id else ""
            if device_id.startswith("DV-") and tail.isdigit():
                seqs.append(int(tail))
        return max(seqs) if seqs else None

    # ---------- 写入 ----------

    def execute(self, sql: str, params: Any = None) -> int:
        self.executed.append((sql, list(params or [])))
        text = sql.strip()
        upper = text.upper()
        if upper.startswith("INSERT INTO"):
            self._insert(text, list(params or []))
        elif upper.startswith("UPDATE"):
            self._update(text, list(params or []))
        return 1

    def _insert(self, text: str, values: list) -> None:
        table = text.split("(", 1)[0].split()[-1].lower()
        if table == "audit_log":
            detail = values[4] if len(values) > 4 else None
            self.audits.append(
                {
                    "ts": values[0],
                    "actor": values[1],
                    "action": values[2],
                    "target": values[3],
                    "detail": json.loads(detail) if detail else {},
                }
            )
            return
        columns = [column.strip() for column in text.split("(", 1)[1].split(")", 1)[0].split(",")]
        literal = text.split("VALUES", 1)[1].strip()
        literal = literal[1:-1] if literal.startswith("(") else literal
        tokens = [token.strip() for token in literal.split(",")]
        remaining = iter(values)
        row: Dict[str, Any] = {}
        for column, token in zip(columns, tokens):
            if token == "%s":
                row[column] = next(remaining)
            elif token.upper() == "NULL":
                row[column] = None
            else:
                row[column] = token.strip("'")
        row.setdefault("deleted_at", None)
        self.devices[str(row["device_id"])] = row

    def _update(self, text: str, values: list) -> None:
        head, rest = text.split(" SET ", 1)
        table = head.split()[-1].lower()
        set_text, _where_text = rest.split(" WHERE ", 1)
        remaining = iter(values)
        updates: Dict[str, Any] = {}
        for chunk in set_text.split(","):
            column, _, token = chunk.partition("=")
            token = token.strip()
            if token == "%s":
                updates[column.strip()] = next(remaining)
            elif token.upper() == "NULL":
                updates[column.strip()] = None
            else:
                updates[column.strip()] = token.strip("'")
        where_values = list(remaining)
        if table == "device":
            target = next((value for value in where_values if str(value) in self.devices), None)
            if target is not None:
                self.devices[str(target)].update(updates)
        elif table == "inmate":
            target = next((value for value in where_values if str(value) in self.inmates), None)
            if target is not None:
                self.inmates[str(target)].update(updates)


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    """PortalError -> 契约错误体（与 app/portal/main.py 一致）。"""
    return JSONResponse(exc.payload(), status_code=exc.status)


async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """参数校验失败 -> 400 E_INVALID_PAYLOAD（与 app/portal/main.py 一致）。"""
    return JSONResponse(
        {"error": {"code": "E_INVALID_PAYLOAD", "message": "参数不合法"}},
        status_code=400,
    )


@pytest.fixture()
def make_client():
    """构造只挂 devices 路由的最小 app（不跑 lifespan、不连真实 PG）。"""

    def _make(db: FakeDB) -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(devices.router, prefix="/api")
        app.dependency_overrides[portal_auth.current_user] = lambda: {
            "user_id": "U-000001",
            "police_id": "900001",
            "sub": "900001",
            "role": "root",
        }
        return TestClient(app)

    return _make


def _make_db() -> FakeDB:
    """演示库快照：一监区 07/08 监室，二监区 03 监室。"""
    return FakeDB(
        areas=[
            {"area_id": "A-01", "code": "JQ-01", "name": "一监区"},
            {"area_id": "A-02", "code": "JQ-02", "name": "二监区"},
        ],
        cells=[
            {"cell_id": "C-07", "area_id": "A-01", "name": "07监室"},
            {"cell_id": "C-08", "area_id": "A-01", "name": "08监室"},
            {"cell_id": "C-03", "area_id": "A-02", "name": "03监室"},
            {
                "cell_id": "C-OLD",
                "area_id": "A-01",
                "name": "旧监室",
                "deleted_at": 1700000000000,
            },
        ],
        inmates=[
            {
                "inmate_id": "P-001",
                "inmate_no": "2024001",
                "name": "张某某",
                "area_id": "A-01",
                "cell_id": "C-07",
                "bed": "01床",
            },
            {
                "inmate_id": "P-002",
                "inmate_no": "2024002",
                "name": "李某某",
                "area_id": "A-01",
                "cell_id": "C-07",
                "bed": "02床",
            },
            {
                "inmate_id": "P-003",
                "inmate_no": "2024003",
                "name": "王某某",
                "area_id": "A-02",
                "cell_id": "C-03",
                "bed": "01床",
            },
            {
                "inmate_id": "P-004",
                "inmate_no": "2024004",
                "name": "刘某某",
                "area_id": "A-01",
                "cell_id": "C-08",
                "bed": "01床",
            },
            {
                "inmate_id": "P-005",
                "inmate_no": "2024005",
                "name": "陈某某",
                "area_id": "A-01",
                "cell_id": None,
                "room": "07监室",
                "bed": "05床",
            },
            {
                "inmate_id": "P-006",
                "inmate_no": "2024006",
                "name": "杨某某",
                "area_id": "A-01",
                "cell_id": None,
                "room": "08监室",
                "bed": "01床",
            },
            {
                "inmate_id": "P-007",
                "inmate_no": "2024007",
                "name": "赵某某",
                "area_id": "A-01",
                "cell_id": None,
                "room": None,
                "bed": None,
            },
        ],
        devices=[
            {
                "device_id": "DV-001",
                "device_sn": "XIAO-S3-001",
                "name": "07监室-01床 拾音终端",
                "type": "microphone",
                "model": None,
                "node_id": "cell-07-bed-01",
                "ip_address": "192.168.1.101",
                "location": "07监室-01床",
                "status": "offline",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": "C-07",
                "inmate_id": "P-001",
                "deleted_at": None,
            },
            {
                "device_id": "DV-002",
                "device_sn": "XIAO-S3-002",
                "name": "旧设备（无监室字段）",
                "type": "microphone",
                "model": None,
                "node_id": None,
                "ip_address": "192.168.1.102",
                "location": None,
                "status": "offline",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": None,
                "inmate_id": None,
                "deleted_at": None,
            },
            {
                "device_id": "DV-003",
                "device_sn": "XIAO-S3-003",
                "name": "07监室-04床 拾音终端",
                "type": "microphone",
                "model": None,
                "node_id": "cell-07-bed-04",
                "ip_address": "192.168.1.103",
                "location": "07监室-04床",
                "status": "offline",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": "C-07",
                "inmate_id": None,
                "deleted_at": None,
            },
            {
                "device_id": "DV-004",
                "device_sn": "XIAO-S3-004",
                "name": "旧设备（node_id 可解析监室/床位）",
                "type": "microphone",
                "model": None,
                "node_id": "cell-08-bed-01",
                "ip_address": "192.168.1.104",
                "location": None,
                "status": "offline",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": None,
                "inmate_id": None,
                "deleted_at": None,
            },
            {
                "device_id": "DV-009",
                "device_sn": "XIAO-S3-009",
                "name": "已软删设备",
                "type": "microphone",
                "model": None,
                "node_id": "cell-07-bed-77",
                "ip_address": "192.168.1.109",
                "location": "07监室-77床",
                "status": "retired",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": "C-07",
                "inmate_id": None,
                "deleted_at": 1700000000000,
            },
            {
                "device_id": "DV-006",
                "device_sn": "XIAO-S3-006",
                "name": "旧设备（监室已软删）",
                "type": "microphone",
                "model": None,
                "node_id": None,
                "ip_address": "192.168.1.106",
                "location": "旧监室-01床",
                "status": "retired",
                "last_seen_at": None,
                "area_id": "A-01",
                "cell_id": "C-OLD",
                "inmate_id": None,
                "deleted_at": None,
            },
        ],
    )


def _payload(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "device_sn": "XIAO-S3-101",
        "ip_address": "192.168.1.201",
        "node_id": "cell-07-bed-03",
        "area_id": "A-01",
        "cell_id": "C-07",
        "inmate_id": None,
    }
    payload.update(overrides)
    return payload


def _error(response: Any) -> Dict[str, Any]:
    assert response.status_code >= 400, response.text
    return response.json()["error"]


# ---------- §5 验收矩阵 ----------


def test_create_unbound_device_allowed(make_client) -> None:
    """空设备（不绑定）：允许，且按床位预填位置。"""
    db = _make_db()
    client = make_client(db)
    response = client.post("/api/devices", json=_payload())
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["inmate_id"] is None
    assert device["cell_id"] == "C-07"
    assert device["location"] == "07监室-03床"
    assert db.devices[device["device_id"]]["inmate_id"] is None


def test_create_legacy_payload_without_cell_allowed(make_client) -> None:
    """旧接口/旧前端不带 cell_id：行为兼容，不强制监室。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-102",
        "ip_address": "192.168.1.202",
        "inmate_id": None,
    }
    response = client.post("/api/devices", json=payload)
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["cell_id"] is None
    assert device["node_id"] == "192.168.1.202"


def test_create_same_cell_same_bed_ok(make_client) -> None:
    """同监室同床位绑定：成功。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-02", inmate_id="P-002"),
    )
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["inmate_id"] == "P-002"
    assert device["cell_id"] == "C-07"
    assert device["location"] == "07监室-02床"


def test_create_cross_area_bind_rejected(make_client) -> None:
    """一监区设备绑定二监区犯人：400，提示具体监区。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-103",
        "ip_address": "192.168.1.203",
        "area_id": "A-01",
        "inmate_id": "P-003",
    }
    response = client.post("/api/devices", json=payload)
    error = _error(response)
    assert response.status_code == 400
    assert "一监区" in error["message"]
    assert "二监区" in error["message"]


def test_create_same_area_diff_cell_rejected(make_client) -> None:
    """同监区不同监室：400，提示具体监室。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-09", inmate_id="P-004"),
    )
    error = _error(response)
    assert response.status_code == 400
    assert "07监室" in error["message"]
    assert "08监室" in error["message"]


def test_create_same_cell_diff_bed_rejected(make_client) -> None:
    """同监室不同床位（能解析时）：400。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-09", inmate_id="P-002"),
    )
    error = _error(response)
    assert response.status_code == 400
    assert "09床" in error["message"]
    assert "02床" in error["message"]


def test_create_duplicate_node_id_conflict(make_client) -> None:
    """重复 node_id：409 E_DUPLICATE（软删的不算由唯一索引保证）。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-01"),
    )
    error = _error(response)
    assert response.status_code == 409
    assert error["code"] == "E_DUPLICATE"
    assert "node_id" in error["message"]


def test_create_reuses_node_id_of_soft_deleted_device(make_client) -> None:
    """重复 node_id 只算未删除的：软删设备的 node_id 可复用（§2 第 1 条）。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-77"),
    )
    assert response.status_code == 200, response.text


def test_bind_legacy_inmate_without_cell_uses_room(make_client) -> None:
    """旧犯人只有 room 文本：按监室名解析后仍做同监室/同床位校验。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-05", inmate_id="P-005"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["cell_id"] == "C-07"


def test_bind_legacy_inmate_different_room_rejected(make_client) -> None:
    """旧犯人只有 room 文本且监室不同：400。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-05", inmate_id="P-006"),
    )
    error = _error(response)
    assert response.status_code == 400
    assert "07监室" in error["message"]
    assert "08监室" in error["message"]


def test_create_inmate_already_bound_conflict(make_client) -> None:
    """罪犯已被其他设备绑定：409（1:1 保持）。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-09", inmate_id="P-001"),
    )
    error = _error(response)
    assert response.status_code == 409
    assert error["code"] == "E_BINDING_CONFLICT"


def test_area_cell_mismatch_payload_rejected(make_client) -> None:
    """设备 area_id 与 cell_id 推导监室不一致：400。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(area_id="A-02", cell_id="C-07"),
    )
    assert response.status_code == 400
    assert "不一致" in _error(response)["message"]


def test_bind_cross_cell_rejected(make_client) -> None:
    """绑定接口：同监区不同监室 400。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-003/bind", json={"inmate_id": "P-004"})
    error = _error(response)
    assert response.status_code == 400
    assert "07监室" in error["message"]
    assert "08监室" in error["message"]


def test_bind_same_cell_diff_bed_rejected(make_client) -> None:
    """绑定接口：同监室不同床位 400（床位都能解析时）。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-003/bind", json={"inmate_id": "P-002"})
    error = _error(response)
    assert response.status_code == 400
    assert "04床" in error["message"]
    assert "02床" in error["message"]


def test_bind_inmate_without_cell_rejected(make_client) -> None:
    """设备已知监室、犯人未分配监室：无法校验同监室，400（不放宽为同监区）。"""
    db = _make_db()
    client = make_client(db)
    response = client.post(
        "/api/devices",
        json=_payload(node_id="cell-07-bed-09", inmate_id="P-007"),
    )
    error = _error(response)
    assert response.status_code == 400
    assert "未分配监室" in error["message"]


def test_bind_unbind_allowed(make_client) -> None:
    """inmate_id=null 解绑允许，设备仍在原监室（位置保留）。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-001/bind", json={"inmate_id": None})
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["inmate_id"] is None
    assert device["cell_id"] == "C-07"
    assert device["location"] == "07监室-01床"


def test_bind_inmate_already_bound_conflict(make_client) -> None:
    """绑定接口：罪犯已被其他设备绑定 409。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-002/bind", json={"inmate_id": "P-001"})
    error = _error(response)
    assert response.status_code == 409
    assert error["code"] == "E_BINDING_CONFLICT"


def test_bind_legacy_device_only_area_checks_area(make_client) -> None:
    """旧设备只有监区：至少校验同监区，绑定通过后补全监室/位置。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-002/bind", json={"inmate_id": "P-002"})
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["inmate_id"] == "P-002"
    assert device["cell_id"] == "C-07"
    assert device["location"] == "07监室-02床"


def test_bind_legacy_device_resolves_node_id_bed(make_client) -> None:
    """旧设备没有 cell_id：用 node_id（cell-08-bed-01）解析同监室同床位。"""
    db = _make_db()
    client = make_client(db)
    response = client.put("/api/devices/DV-004/bind", json={"inmate_id": "P-004"})
    assert response.status_code == 200, response.text
    assert response.json()["cell_id"] == "C-08"


def test_update_bound_device_change_cell_requires_unbind(make_client) -> None:
    """编辑已绑定设备：换监室必须先解绑，返回 400。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-001",
        "ip_address": "192.168.1.101",
        "node_id": "cell-08-bed-05",
        "area_id": "A-01",
        "cell_id": "C-08",
        "location": "08监室-01床",
        "inmate_id": "P-001",
    }
    response = client.put("/api/devices/DV-001", json=payload)
    error = _error(response)
    assert response.status_code == 400
    assert "先解绑" in error["message"]


def test_update_bound_device_change_bed_requires_unbind(make_client) -> None:
    """编辑已绑定设备：同监室换床位同样要求先解绑（400）。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-001",
        "ip_address": "192.168.1.101",
        "node_id": "cell-07-bed-09",
        "area_id": "A-01",
        "cell_id": "C-07",
        "location": "07监室-09床",
        "inmate_id": "P-001",
    }
    response = client.put("/api/devices/DV-001", json=payload)
    error = _error(response)
    assert response.status_code == 400
    assert "先解绑" in error["message"]


def test_update_legacy_payload_preserves_cell_and_node(make_client) -> None:
    """旧前端 PUT 不带 cell_id：保留原监室与 node_id，行为兼容。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-001",
        "name": "改个名字",
        "ip_address": "192.168.1.101",
        "node_id": "cell-07-bed-01",
        "area_id": "A-01",
        "location": "07监室-01床",
        "inmate_id": "P-001",
    }
    response = client.put("/api/devices/DV-001", json=payload)
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["cell_id"] == "C-07"
    assert device["node_id"] == "cell-07-bed-01"
    assert device["inmate_id"] == "P-001"


def test_update_duplicate_node_id_conflict(make_client) -> None:
    """编辑成其他设备的 node_id：409 E_DUPLICATE。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-002",
        "ip_address": "192.168.1.102",
        "node_id": "cell-07-bed-01",
        "inmate_id": None,
    }
    response = client.put("/api/devices/DV-002", json=payload)
    error = _error(response)
    assert response.status_code == 409
    assert error["code"] == "E_DUPLICATE"


def test_update_device_bind_same_cell_same_bed_ok(make_client) -> None:
    """编辑接口给旧设备补监室并绑定同监室同床位的犯人：成功。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-002",
        "ip_address": "192.168.1.102",
        "node_id": "cell-07-bed-02",
        "area_id": "A-01",
        "cell_id": "C-07",
        "location": "07监室-02床",
        "inmate_id": "P-002",
    }
    response = client.put("/api/devices/DV-002", json=payload)
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["inmate_id"] == "P-002"
    assert device["cell_id"] == "C-07"
    assert device["location"] == "07监室-02床"


def test_update_device_bind_cross_cell_rejected(make_client) -> None:
    """编辑接口绑定不同监室犯人：400。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-002",
        "ip_address": "192.168.1.102",
        "node_id": "cell-07-bed-09",
        "area_id": "A-01",
        "cell_id": "C-07",
        "location": "07监室-09床",
        "inmate_id": "P-004",
    }
    response = client.put("/api/devices/DV-002", json=payload)
    error = _error(response)
    assert response.status_code == 400
    assert "07监室" in error["message"]
    assert "08监室" in error["message"]


def test_update_device_with_soft_deleted_cell_preserved(make_client) -> None:
    """设备原监室已软删：编辑时允许原样保留，不因监室已删除而 400。"""
    db = _make_db()
    client = make_client(db)
    payload = {
        "device_sn": "XIAO-S3-006",
        "name": "旧设备改名",
        "ip_address": "192.168.1.106",
        "area_id": "A-01",
        "cell_id": "C-OLD",
        "location": "旧监室-01床",
        "inmate_id": None,
    }
    response = client.put("/api/devices/DV-006", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["cell_id"] == "C-OLD"


def test_transfer_then_update_device_ok(make_client) -> None:
    """换监跟随后再按新位置保存设备：不应误判「更换监室/床位需先解绑」。"""
    db = _make_db()
    client = make_client(db)
    devices.follow_inmate_transfer(
        db,
        "P-001",
        old_area_id="A-01",
        old_cell_id="C-07",
        old_bed="01床",
        new_area_id="A-02",
        new_cell_id="C-03",
        new_bed="02床",
    )
    # 换监本身由 inmates.update 完成，这里同步模拟犯人已迁到新监室
    db.inmates["P-001"].update({"area_id": "A-02", "cell_id": "C-03", "bed": "02床"})
    payload = {
        "device_sn": "XIAO-S3-001",
        "name": "07监室-01床 拾音终端（跟随后）",
        "ip_address": "192.168.1.101",
        "node_id": "cell-07-bed-01",  # 换监后 node_id 保持不变（旧床位）
        "area_id": "A-02",
        "cell_id": "C-03",
        "location": "03监室-02床",  # 当前床位以 location 为准
        "inmate_id": "P-001",
    }
    response = client.put("/api/devices/DV-001", json=payload)
    assert response.status_code == 200, response.text
    device = response.json()
    assert device["cell_id"] == "C-03"
    assert device["location"] == "03监室-02床"
    assert device["node_id"] == "cell-07-bed-01"


def test_transfer_then_rebind_device_ok(make_client) -> None:
    """换监跟随后解绑再重新绑定该犯人：床位比较以 location 为准，应成功。"""
    db = _make_db()
    client = make_client(db)
    devices.follow_inmate_transfer(
        db,
        "P-001",
        old_area_id="A-01",
        old_cell_id="C-07",
        old_bed="01床",
        new_area_id="A-02",
        new_cell_id="C-03",
        new_bed="02床",
    )
    db.inmates["P-001"].update({"area_id": "A-02", "cell_id": "C-03", "bed": "02床"})
    unbind = client.put("/api/devices/DV-001/bind", json={"inmate_id": None})
    assert unbind.status_code == 200, unbind.text
    response = client.put("/api/devices/DV-001/bind", json={"inmate_id": "P-001"})
    assert response.status_code == 200, response.text
    assert response.json()["cell_id"] == "C-03"


# ---------- 换监跟随（规则 5） ----------


def test_follow_inmate_transfer_keeps_binding_and_node_id() -> None:
    """犯人换监：绑定保留、设备 area/cell/location 跟随、node_id 不变、审计有记录。"""
    db = _make_db()
    result = devices.follow_inmate_transfer(
        db,
        "P-001",
        old_area_id="A-01",
        old_cell_id="C-07",
        old_bed="01床",
        new_area_id="A-02",
        new_cell_id="C-03",
        new_bed="02床",
    )
    assert result is not None
    device = db.devices["DV-001"]
    assert device["inmate_id"] == "P-001"
    assert device["area_id"] == "A-02"
    assert device["cell_id"] == "C-03"
    assert device["location"] == "03监室-02床"
    assert device["node_id"] == "cell-07-bed-01"
    audit = db.audits[-1]
    assert audit["action"] == "device.follow_transfer"
    assert audit["actor"] == "系统"
    assert audit["target"] == "DV-001"
    assert audit["detail"]["from"]["cell_id"] == "C-07"
    assert audit["detail"]["to"]["cell_id"] == "C-03"
    assert audit["detail"]["to"]["location"] == "03监室-02床"


def test_follow_inmate_transfer_without_device_returns_none() -> None:
    """犯人未绑定设备：换监不产生设备更新与审计。"""
    db = _make_db()
    result = devices.follow_inmate_transfer(
        db,
        "P-002",
        old_area_id="A-01",
        old_cell_id="C-07",
        old_bed="02床",
        new_area_id="A-02",
        new_cell_id="C-03",
        new_bed="01床",
    )
    assert result is None
    assert db.audits == []


def test_inmate_update_hook_follows_device_transfer() -> None:
    """inmates.update 的换监钩子：只有 area/cell/bed 变化才跟随并写审计。"""
    db = _make_db()
    current = {"area_id": "A-01", "cell_id": "C-07", "bed": "01床"}
    unchanged = {"area_id": "A-01", "cell_id": "C-07", "bed": "01床"}
    inmates_api._sync_device_after_transfer(db, "P-001", current, unchanged)
    assert db.audits == []
    assert db.devices["DV-001"]["cell_id"] == "C-07"
    moved = {"area_id": "A-01", "cell_id": "C-08", "bed": "01床"}
    inmates_api._sync_device_after_transfer(db, "P-001", current, moved)
    device = db.devices["DV-001"]
    assert device["cell_id"] == "C-08"
    assert device["location"] == "08监室-01床"
    assert device["node_id"] == "cell-07-bed-01"
    assert db.audits[-1]["action"] == "device.follow_transfer"


def test_device_payload_accepts_cell_id() -> None:
    """请求体新增 cell_id 字段（前端级联选择）。"""
    payload = devices.DevicePayload(
        device_sn="XIAO-S3-999",
        ip_address="192.168.1.250",
        cell_id="C-07",
    )
    assert payload.cell_id == "C-07"
