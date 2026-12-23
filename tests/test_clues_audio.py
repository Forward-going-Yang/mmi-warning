# -*- coding: utf-8 -*-
"""线索音频回听（2026-12-20 §2.5 + 音频源决定）单测。

覆盖：
- resolve_audio_ref 兜底链：audio_ref -> event_ids[0] -> 合并卡 merged_from[0] -> 404；
  「仅当 audio_ref/event_ids 为空且 merged_from 非空」时走合并卡兜底；
- AUDIO_REF_SQL（history/clues 列表同口径）包含三段且顺序正确；
- fetch_edge_clip：先边缘 /v1/clips；404/410/连接失败回退中心 /v1/evidence（带
  X-Service-Token）；中心 200 返回音频；两边 404 -> 404；中心不可达 -> 502；
  边缘 403/5xx 直接 502 不回退；
- /api/clues/{id}/audio：合并卡 audio_ref/event_ids 为空时经 merged_from[0] 取 clip，
  边缘 404 后中心 200 回放成功，audit actor=screen。

不连真实 PostgreSQL / 网络：FakeDB + mock urllib.request.urlopen。
运行：.venv/bin/python -m pytest -q tests/test_clues_audio.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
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
    def __init__(
        self,
        rows: Optional[List[List[Dict[str, Any]]]] = None,
        ones: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> None:
        self._rows = [list(item) for item in (rows or [])]
        self._ones = list(ones or [])
        self.calls: List[Tuple[str, str, Any]] = []
        self.executes: List[Tuple[str, Any]] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql: str, params: Any = None) -> int:
        self.calls.append(("execute", sql, params))
        self.executes.append((sql, params))
        return 1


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
    def _make(db: FakeDB, mode: str = "screen") -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(
            db=db, config=SimpleNamespace(mode=mode, center_api=""), auth=None
        )
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(clues.router, prefix="/api")
        return TestClient(app)

    return _make


def clue_row(
    clue_id: str = "C-000704",
    *,
    audio_ref: Optional[str] = None,
    event_ids: str = "[]",
    explain: Any = None,
) -> Dict[str, Any]:
    return {
        "clue_id": clue_id,
        "audio_ref": audio_ref,
        "event_ids": event_ids,
        "explain": explain,
    }


# ---------- resolve_audio_ref：audio_ref -> event_ids[0] -> merged_from[0] ----------


def test_resolve_audio_ref_prefers_clue_audio_ref() -> None:
    db = FakeDB(rows=[[clue_row(audio_ref="BOX01/clue.wav", event_ids='["E-1"]')]])
    assert clues.resolve_audio_ref(db, "C-000704") == "BOX01/clue.wav"
    assert [call[0] for call in db.calls] == ["fetch_all"]  # 不再查 events


def test_resolve_audio_ref_falls_back_to_first_event_clip() -> None:
    db = FakeDB(
        rows=[[clue_row(audio_ref=None, event_ids='["E-1","E-2"]')]],
        ones=[{"clip_ref": "BOX01/event1.wav"}],
    )
    assert clues.resolve_audio_ref(db, "C-1") == "BOX01/event1.wav"
    assert db.calls[1][0] == "fetch_one"
    assert db.calls[1][2] == ("E-1",)


def test_resolve_audio_ref_falls_back_to_merged_from_first_event() -> None:
    """合并卡 audio_ref/event_ids 为空：merged_from[0] -> core.events.clip_ref。"""
    explain = {"context": {"merged_from": ["SIM-m1", "SIM-m2"]}}
    db = FakeDB(
        rows=[[clue_row(clue_id="C-000704", event_ids="[]", explain=explain)]],
        ones=[{"clip_ref": "BOX01/20261220/172540_001.wav"}],
    )
    assert (
        clues.resolve_audio_ref(db, "C-000704")
        == "BOX01/20261220/172540_001.wav"
    )
    assert db.calls[1][2] == ("SIM-m1",)


def test_resolve_audio_ref_does_not_use_merged_when_event_ids_present_but_no_clip() -> None:
    """event_ids 非空但事件无 clip：按合同不回退 merged_from（保留 404 语义）。"""
    explain = {"context": {"merged_from": ["SIM-m1"]}}
    db = FakeDB(
        rows=[[clue_row(event_ids='["E-1"]', explain=explain)]],
        ones=[{"clip_ref": ""}],
    )
    with pytest.raises(PortalError) as exc:
        clues.resolve_audio_ref(db, "C-1")
    assert exc.value.code == "E_NO_AUDIO"
    assert exc.value.status == 404
    # 只查了 event_ids[0] 的事件，没有继续查 merged_from[0]
    assert len([call for call in db.calls if call[0] == "fetch_one"]) == 1


def test_resolve_audio_ref_merged_event_missing_404_no_audio() -> None:
    explain = {"context": {"merged_from": ["SIM-missing"]}}
    db = FakeDB(
        rows=[[clue_row(event_ids="[]", explain=explain)]],
        ones=[None],
    )
    with pytest.raises(PortalError) as exc:
        clues.resolve_audio_ref(db, "C-1")
    assert exc.value.code == "E_NO_AUDIO"
    assert exc.value.status == 404


def test_resolve_audio_ref_missing_clue_404_not_found() -> None:
    db = FakeDB(rows=[[]])
    with pytest.raises(PortalError) as exc:
        clues.resolve_audio_ref(db, "C-missing")
    assert exc.value.code == "E_NOT_FOUND"
    assert exc.value.status == 404


def test_resolve_audio_ref_json_string_explain_and_no_merged() -> None:
    explain = json.dumps({"context": {"merged_from": ["SIM-m1"]}})
    db = FakeDB(
        rows=[[clue_row(event_ids="[]", explain=explain)]],
        ones=[{"clip_ref": "MERGED.wav"}],
    )
    assert clues.resolve_audio_ref(db, "C-1") == "MERGED.wav"

    db2 = FakeDB(rows=[[clue_row(event_ids="bad-json", explain=None)]], ones=[None])
    with pytest.raises(PortalError) as exc:
        clues.resolve_audio_ref(db2, "C-1")
    assert exc.value.code == "E_NO_AUDIO"


def test_audio_ref_sql_chain_order() -> None:
    """AUDIO_REF_SQL：audio_ref -> event_ids[0] -> merged_from[0]（仅 event_ids 为空时）。"""
    sql = clues.AUDIO_REF_SQL
    assert "c.audio_ref" in sql
    assert "c.event_ids" in sql
    assert "merged_from" in sql
    assert sql.index("c.audio_ref") < sql.index("c.event_ids") < sql.index("merged_from")
    assert "CASE WHEN" in sql and "IS NULL THEN" in sql
    assert clues.MERGED_AUDIO_REF_SQL in sql
    # 历史/列表/详情复用同一 SQL 片段
    assert clues.AUDIO_REF_SQL in clues.CLUE_SELECT


# ---------- fetch_edge_clip：边缘 -> 中心 evidence 回退 ----------


class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> bytes:
        return self.data

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def _http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", None, None)


def _header(call: Dict[str, Any], name: str) -> Optional[str]:
    for key, value in call["headers"].items():
        if key.lower() == name.lower():
            return value
    return None


@pytest.fixture()
def edge_env(monkeypatch):
    monkeypatch.setenv("WSCF_EDGE_API", "http://edge.test:8765")
    monkeypatch.setenv("WSCF_CENTER_API", "http://center.test:8080")
    monkeypatch.setenv("WSCF_CENTER_SERVICE_TOKEN", "svc-token")
    monkeypatch.setenv("WSCF_EDGE_CLIP_TOKEN", "edge-token")


def _install_urlopen(monkeypatch, responses: List[Any]) -> List[Dict[str, Any]]:
    """responses 按调用顺序：bytes -> 200；int -> 对应 HTTPError；Exception -> 抛出。"""
    calls: List[Dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float = 0) -> FakeResponse:
        calls.append(
            {
                "url": request.full_url,
                "headers": dict(request.header_items()),
                "timeout": timeout,
            }
        )
        outcome = responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, int):
            raise _http_error(request.full_url, outcome)
        return FakeResponse(outcome)

    monkeypatch.setattr(clues.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_fetch_edge_200_returns_without_center(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(monkeypatch, [b"EDGE-WAV"])
    assert clues.fetch_edge_clip("BOX01/20261220/172540_001.wav") == b"EDGE-WAV"
    assert len(calls) == 1
    assert calls[0]["url"] == (
        "http://edge.test:8765/v1/clips/BOX01/20261220/172540_001.wav"
    )
    assert _header(calls[0], "X-Edge-Token") == "edge-token"
    assert _header(calls[0], "Accept") == "audio/wav"


def test_fetch_edge_404_falls_back_to_center_evidence(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(monkeypatch, [404, b"CENTER-WAV"])
    assert clues.fetch_edge_clip("BOX01/20261220/172540_001.wav") == b"CENTER-WAV"
    assert len(calls) == 2
    assert calls[0]["url"].startswith("http://edge.test:8765/v1/clips/")
    assert calls[1]["url"] == (
        "http://center.test:8080/v1/evidence/BOX01/20261220/172540_001.wav"
    )
    assert _header(calls[1], "X-Service-Token") == "svc-token"
    assert _header(calls[1], "Accept") == "audio/wav"


def test_fetch_edge_410_falls_back_to_center(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(monkeypatch, [410, b"CENTER-WAV"])
    assert clues.fetch_edge_clip("BOX01/old.wav") == b"CENTER-WAV"
    assert len(calls) == 2


def test_fetch_edge_connection_failure_falls_back_to_center(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(
        monkeypatch, [urllib.error.URLError("refused"), b"CENTER-WAV"]
    )
    assert clues.fetch_edge_clip("BOX01/new.wav") == b"CENTER-WAV"
    assert len(calls) == 2


def test_fetch_both_404_is_404_not_found(edge_env, monkeypatch) -> None:
    _install_urlopen(monkeypatch, [404, 404])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/missing.wav")
    assert exc.value.code == "E_AUDIO_NOT_FOUND"
    assert exc.value.status == 404


def test_fetch_edge_410_center_404_is_expired(edge_env, monkeypatch) -> None:
    _install_urlopen(monkeypatch, [410, 404])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/expired.wav")
    assert exc.value.code == "E_AUDIO_EXPIRED"
    assert exc.value.status == 404


def test_fetch_edge_unreachable_center_404_is_not_found(edge_env, monkeypatch) -> None:
    _install_urlopen(monkeypatch, [urllib.error.URLError("refused"), 404])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/missing.wav")
    assert exc.value.code == "E_AUDIO_NOT_FOUND"
    assert exc.value.status == 404


def test_fetch_center_unreachable_after_edge_failure_is_502(edge_env, monkeypatch) -> None:
    _install_urlopen(monkeypatch, [404, urllib.error.URLError("center down")])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/a.wav")
    assert exc.value.code == "E_AUDIO_UNAVAILABLE"
    assert exc.value.status == 502


def test_fetch_edge_503_no_center_fallback(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(monkeypatch, [503])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/a.wav")
    assert exc.value.code == "E_AUDIO_UNAVAILABLE"
    assert exc.value.status == 502
    assert len(calls) == 1  # 边缘 5xx 不回退中心


def test_fetch_edge_403_no_center_fallback(edge_env, monkeypatch) -> None:
    calls = _install_urlopen(monkeypatch, [403])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/a.wav")
    assert exc.value.code == "E_AUDIO_UNAVAILABLE"
    assert exc.value.status == 502
    assert len(calls) == 1


def test_fetch_center_500_after_edge_404_is_502(edge_env, monkeypatch) -> None:
    _install_urlopen(monkeypatch, [404, 500])
    with pytest.raises(PortalError) as exc:
        clues.fetch_edge_clip("BOX01/a.wav")
    assert exc.value.code == "E_AUDIO_UNAVAILABLE"
    assert exc.value.status == 502


def test_fetch_default_service_token_and_center_override(edge_env, monkeypatch) -> None:
    monkeypatch.delenv("WSCF_CENTER_SERVICE_TOKEN", raising=False)
    calls = _install_urlopen(monkeypatch, [404, b"WAV"])
    assert (
        clues.fetch_edge_clip(
            "BOX01/a.wav", center_api="http://cfg-center:9000", service_token="custom"
        )
        == b"WAV"
    )
    assert calls[1]["url"] == "http://cfg-center:9000/v1/evidence/BOX01/a.wav"
    assert _header(calls[1], "X-Service-Token") == "custom"

    calls2 = _install_urlopen(monkeypatch, [404, b"WAV"])
    assert clues.fetch_edge_clip("BOX01/b.wav") == b"WAV"
    assert _header(calls2[1], "X-Service-Token") == "wscf-service-local"


def test_center_api_falls_back_to_portal_config(monkeypatch) -> None:
    monkeypatch.delenv("WSCF_CENTER_API", raising=False)
    monkeypatch.setattr(
        "app.portal.config.get_config",
        lambda: SimpleNamespace(center_api="http://portal-config-center:8080"),
    )
    assert clues.center_api_base() == "http://portal-config-center:8080"


def test_build_center_evidence_url_keeps_clip_slashes_and_escapes() -> None:
    url = clues.build_center_evidence_url(
        "BOX01/20261220/172540_001.wav", "http://center.test:8080/"
    )
    assert url == "http://center.test:8080/v1/evidence/BOX01/20261220/172540_001.wav"
    spaced = clues.build_center_evidence_url("BOX01/a b.wav", "http://center.test:8080")
    assert spaced.endswith("/v1/evidence/BOX01/a%20b.wav")


# ---------- /api/clues/{id}/audio：合并卡回听 + 边缘 404 回退中心 ----------


def test_clue_audio_endpoint_merged_card_uses_center_fallback(
    make_client, edge_env, monkeypatch
) -> None:
    """C-000704 形态：audio_ref/event_ids 为空 -> merged_from[0] -> 边缘 404 -> 中心 200。"""
    explain = {
        "context": {
            "merged_from": ["SIM-1797758740023-ea8651", "SIM-1797758753433-8568c6"]
        }
    }
    db = FakeDB(
        rows=[[clue_row(clue_id="C-000704", event_ids="[]", explain=explain)]],
        ones=[{"clip_ref": "BOX01/20261220/172540_001.wav"}],
    )
    calls = _install_urlopen(monkeypatch, [404, b"CENTER-WAV"])
    response = make_client(db).get("/api/clues/C-000704/audio")
    assert response.status_code == 200, response.text
    assert response.content == b"CENTER-WAV"
    assert response.headers["content-type"].startswith("audio/wav")
    assert "inline" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    # 事件查询用 merged_from[0]
    assert db.calls[1][2] == ("SIM-1797758740023-ea8651",)
    # 先边缘、后中心
    assert len(calls) == 2
    assert calls[0]["url"].endswith("/v1/clips/BOX01/20261220/172540_001.wav")
    assert calls[1]["url"] == (
        "http://center.test:8080/v1/evidence/BOX01/20261220/172540_001.wav"
    )
    # 审计：screen 免登录，actor=screen / action=audio.play / target=clue_id
    assert len(db.executes) == 1
    audit_params = db.executes[0][1]
    assert audit_params[1] == "screen"
    assert audit_params[2] == "audio.play"
    assert audit_params[3] == "C-000704"
    detail = json.loads(audit_params[4])
    assert detail["clip_ref"] == "BOX01/20261220/172540_001.wav"
    assert detail["bytes"] == len(b"CENTER-WAV")


def test_clue_audio_endpoint_no_audio_404(make_client, monkeypatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr(
        clues, "fetch_edge_clip", lambda clip_ref, *a, **k: calls.append(clip_ref) or b"X"
    )
    db = FakeDB(rows=[[clue_row(audio_ref=None, event_ids="[]", explain=None)]])
    response = make_client(db).get("/api/clues/C-000001/audio")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NO_AUDIO"
    assert calls == []


def test_clue_audio_endpoint_missing_clue_404(make_client) -> None:
    db = FakeDB(rows=[[]])
    response = make_client(db).get("/api/clues/C-missing/audio")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NOT_FOUND"
