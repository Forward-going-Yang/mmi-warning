# -*- coding: utf-8 -*-
"""GET/POST /api/screen/recording 单测（8502 大屏板子录音按钮，2026-12-20）。

不连真实 PostgreSQL / 板子：FakeDB 记录 SQL 与参数，httpx.request 按 URL 返回预置结果。
覆盖：
- 监室/犯人/设备三种范围过滤（SQL 与参数、犯人优先忽略 cell_id）；
- 聚合口径 on / off / mixed / none / unknown；失败不伪造 on/off；
- POST 必须带范围（免登录接口禁止全局关板子）、只调板子 /recording 不调边缘；
- 板子不可达 / 404 旧固件 / 非 JSON -> 逐台真实 error；
- 审计 screen.recording.set 落库；旧数据 cell_id 为空按绑定犯人监室兜底。

运行：.venv/bin/python -m pytest -q tests/test_screen_recording.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.portal.api import recording, screen_recording  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """最小 db 桩：记录 SQL/参数，fetch_all 返回预置设备行，execute 记录审计。"""

    def __init__(self, devices: Optional[Sequence[Dict[str, Any]]] = None) -> None:
        self.devices = [dict(item) for item in (devices or [])]
        self.calls: List[Dict[str, Any]] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append({"kind": "fetch_all", "sql": sql, "params": params})
        return [dict(item) for item in self.devices]

    def execute(self, sql: str, params: Any = None) -> int:
        self.calls.append({"kind": "execute", "sql": sql, "params": params})
        return 1


class Resp:
    """httpx.Response 的最小替身。"""

    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status_code = status
        self._payload = payload

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def device(device_id: str, ip: str, node_id: str = "cell-07-bed-01") -> Dict[str, Any]:
    return {
        "device_id": device_id,
        "device_sn": "SN-" + device_id,
        "node_id": node_id,
        "ip_address": ip,
    }


def patch_boards(monkeypatch: pytest.MonkeyPatch, handler):
    """替换 recording.httpx.request（screen_recording 复用同一模块），返回调用记录。"""
    calls: List[Dict[str, Any]] = []

    def fake_request(method: str, url: str, params: Any = None, timeout: Any = None, trust_env: Any = None):
        calls.append({"method": method, "url": url, "params": params})
        result = handler(url, params)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(recording.httpx, "request", fake_request)
    return calls


def ok_handler(url: str, params: Any):
    """GET 读状态返回 recording=true；带 enabled 参数时按请求值回读。"""
    if params is None:
        return Resp(200, {"ok": True, "recording": True})
    return Resp(200, {"ok": True, "recording": params.get("enabled") == "1"})


async def _portal_error_handler(request: Request, exc: PortalError) -> JSONResponse:
    return JSONResponse(exc.payload(), status_code=exc.status)


async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse({"error": {"code": "E_INVALID_PAYLOAD", "message": "参数不合法"}}, status_code=400)


def make_client(db: FakeDB) -> TestClient:
    app = FastAPI()
    app.state.portal = SimpleNamespace(
        db=db,
        config=SimpleNamespace(edge_api="http://192.168.1.156:8765"),
        auth=None,
    )
    app.add_exception_handler(PortalError, _portal_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.include_router(screen_recording.router, prefix="/api")
    return TestClient(app)


def audits(db: FakeDB) -> List[Dict[str, Any]]:
    return [
        call for call in db.calls
        if call["kind"] == "execute" and "audit_log" in (call["sql"] or "")
    ]

# ---------- GET：范围过滤 + 聚合 ----------


def test_get_cell_scope_filters_devices_and_aggregates_on(monkeypatch) -> None:
    db = FakeDB([device("DV-014", "192.168.1.103"), device("DV-008", "192.168.1.100")])
    calls = patch_boards(monkeypatch, ok_handler)
    resp = make_client(db).get("/api/screen/recording?cell_id=C-M712e39bb")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True and body["state"] == "on" and body["enabled"] is True
    assert body["targets"] == 2 and len(body["boards"]) == 2
    assert body["scope"] == {"cell_id": "C-M712e39bb", "inmate_id": None, "device_id": None}
    assert body["error"] is None and isinstance(body["updated_at"], int)
    # 监室过滤 + 旧数据兜底：device.cell_id 或绑定犯人所在监室
    sql = db.calls[0]["sql"]
    assert "cell_id = %s OR inmate_id IN (SELECT inmate_id FROM inmate WHERE cell_id = %s" in sql
    assert db.calls[0]["params"] == ["C-M712e39bb", "C-M712e39bb"]
    # 只探测板子，不碰边缘 /admin/*
    assert len(calls) == 2 and all(call["url"].endswith("/recording") for call in calls)
    assert all("/admin/" not in call["url"] for call in calls)


def test_get_inmate_scope_ignores_cell_and_filters_inmate(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, ok_handler)
    body = make_client(db).get('/api/screen/recording?cell_id=C-M712e39bb&inmate_id=P-001').json()
    assert body["available"] is True and body["state"] == "on"
    assert body["scope"] == {"cell_id": None, "inmate_id": "P-001", "device_id": None}
    sql = db.calls[0]["sql"]
    assert "inmate_id = %s" in sql
    assert "cell_id = %s OR" not in sql
    assert db.calls[0]["params"] == ["P-001"]


def test_get_mixed_state_does_not_fake_enabled(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100"), device("DV-014", "192.168.1.103")])

    def handler(url: str, params: Any):
        if url.startswith("http://192.168.1.100"):
            return Resp(200, {"recording": True})
        return Resp(200, {"recording": False})

    patch_boards(monkeypatch, handler)
    body = make_client(db).get("/api/screen/recording?cell_id=C-03").json()
    assert body["available"] is True
    assert body["state"] == "mixed"
    assert body["enabled"] is None
    assert body["error"] is None


def test_get_off_state(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, lambda url, params: Resp(200, {"data": {"paused": True}}))
    body = make_client(db).get("/api/screen/recording?inmate_id=P-001").json()
    assert body["available"] is True and body["state"] == "off" and body["enabled"] is False


def test_get_no_scope_returns_hint_without_probing(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    calls = patch_boards(monkeypatch, ok_handler)
    body = make_client(db).get("/api/screen/recording").json()
    assert body["available"] is False and body["state"] == "none"
    assert body["error"] == screen_recording.NO_SCOPE_ERROR == "请选择监室/犯人"
    assert body["boards"] == [] and body["targets"] == 0
    assert calls == [] and db.calls == []


def test_get_scope_without_devices_returns_none(monkeypatch) -> None:
    db = FakeDB([])
    calls = patch_boards(monkeypatch, ok_handler)
    body = make_client(db).get("/api/screen/recording?cell_id=C-EMPTY").json()
    assert body["available"] is False and body["state"] == "none"
    assert body["error"] == screen_recording.NO_DEVICE_ERROR
    assert calls == []


def test_get_board_failure_is_real_error_not_fake_state(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, lambda url, params: httpx.ConnectError("board down"))
    body = make_client(db).get("/api/screen/recording?inmate_id=P-001").json()
    assert body["available"] is False and body["state"] == "unknown" and body["enabled"] is None
    assert "不可达" in body["error"] and "SN-DV-008" in body["error"]
    assert body["boards"][0]["ok"] is False and body["boards"][0]["recording"] is None


def test_get_old_firmware_404_reports_upgrade_hint(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, lambda url, params: Resp(404, {"error": "not found"}))
    body = make_client(db).get("/api/screen/recording?inmate_id=P-001").json()
    assert body["available"] is False and body["state"] == "unknown"
    assert "固件未升级" in body["error"]

# ---------- POST：范围必填、只控板子、失败不伪造 ----------


def test_post_requires_scope(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    calls = patch_boards(monkeypatch, ok_handler)
    resp = make_client(db).post("/api/screen/recording", json={"enabled": False})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "E_INVALID"
    assert "不允许全局控制板子" in resp.json()["error"]["message"]
    assert calls == [] and db.calls == []


def test_post_cell_scope_pauses_only_cell_boards_without_edge_and_audits(monkeypatch) -> None:
    db = FakeDB([device("DV-012", "192.168.1.101"), device("DV-013", "192.168.1.102")])
    calls = patch_boards(monkeypatch, ok_handler)
    body = make_client(db).post(
        "/api/screen/recording", json={"enabled": False, "cell_id": "C-03"}
    ).json()
    assert body["ok"] is True and body["available"] is True
    assert body["state"] == "off" and body["enabled"] is False
    assert body["requested"] is False and body["targets"] == 2
    # 每台板子带 enabled=0 的 GET /recording（固件语义），绝不调用边缘 /admin/*
    assert len(calls) == 2
    assert all(call["url"].endswith("/recording") for call in calls)
    assert all("/admin/" not in call["url"] for call in calls)
    assert all(call["params"] == {"enabled": "0"} for call in calls)
    # 审计：actor=screen / action=screen.recording.set / target=cell:C-03
    rows = audits(db)
    assert len(rows) == 1
    ts, actor, action, target, detail = rows[0]["params"]
    assert actor == "screen" and action == "screen.recording.set" and target == "cell:C-03"
    assert json.loads(detail)["enabled"] is False
    assert json.loads(detail)["state"] == "off"


def test_post_inmate_scope_uses_inmate_only(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    calls = patch_boards(monkeypatch, ok_handler)
    body = make_client(db).post(
        "/api/screen/recording",
        json={"enabled": True, "cell_id": "C-M712e39bb", "inmate_id": "P-001"},
    ).json()
    assert body["scope"] == {"cell_id": None, "inmate_id": "P-001", "device_id": None}
    assert db.calls[0]["params"] == ["P-001"]
    assert calls and calls[0]["params"] == {"enabled": "1"}
    assert audits(db)[0]["params"][3] == "inmate:P-001"


def test_post_device_scope(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    calls = patch_boards(monkeypatch, ok_handler)
    body = make_client(db).post(
        "/api/screen/recording", json={"enabled": False, "device_id": "DV-008"}
    ).json()
    assert body["available"] is True and body["state"] == "off"
    assert "device_id = %s" in db.calls[0]["sql"]
    assert db.calls[0]["params"] == ["DV-008"]
    assert len(calls) == 1 and calls[0]["params"] == {"enabled": "0"}


def test_post_failure_returns_real_error_and_does_not_pretend_success(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, lambda url, params: httpx.ConnectError("board down"))
    resp = make_client(db).post(
        "/api/screen/recording", json={"enabled": True, "inmate_id": "P-001"}
    )
    assert resp.status_code == 200  # 与 /api/recording 一致：失败不抛 500，逐台 error
    body = resp.json()
    assert body["ok"] is False and body["available"] is False
    assert body["state"] == "unknown" and body["enabled"] is None
    assert body["requested"] is True
    assert "不可达" in body["error"]
    assert body["boards"][0]["ok"] is False
    # 失败也要留痕（便于现场核查谁在什么时候尝试停过）
    assert len(audits(db)) == 1


def test_post_all_boards_ok_but_one_fails_is_not_available(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100"), device("DV-014", "192.168.1.103")])

    def handler(url: str, params: Any):
        if "192.168.1.103" in url:
            return httpx.ReadTimeout("slow")
        return Resp(200, {"recording": False})

    patch_boards(monkeypatch, handler)
    body = make_client(db).post(
        "/api/screen/recording", json={"enabled": False, "cell_id": "C-M712e39bb"}
    ).json()
    assert body["available"] is False and body["state"] == "unknown"
    assert "超时" in body["error"]
    assert body["boards"][0]["ok"] is True  # 成功的那台仍如实返回（但不聚合为 off）
    assert body["boards"][1]["ok"] is False


def test_post_non_json_board_response_is_error(monkeypatch) -> None:
    db = FakeDB([device("DV-008", "192.168.1.100")])
    patch_boards(monkeypatch, lambda url, params: Resp(200, ValueError("no json")))
    body = make_client(db).post(
        "/api/screen/recording", json={"enabled": True, "inmate_id": "P-001"}
    ).json()
    assert body["available"] is False and body["state"] == "unknown"
    assert "非 JSON" in body["error"]
