# -*- coding: utf-8 -*-
"""消息级音频（2026-12-20 §2.1–2.2）单测。

覆盖：
- /api/screen/messages 与 /api/screen/state 的 messages[] 带
  audio_available / audio_duration_ms（LATERAL 单条事件、无事件保留、clip 空/时长脏值降级）；
- GET /api/screen/messages/{message_id}/audio：免登录、200 audio/wav inline + no-store、
  message -> (node_id, ts) -> core.events.clip_ref，回退 clue.audio_ref，404/502 映射，
  audit_log actor=screen，审计失败不影响回放；
- resolve_message_audio_ref 查询口径（同 ts 多事件取非空 clip、按 created_at/event_id 稳定决胜）；
- SQL 含 LEFT JOIN LATERAL 且计数 FROM 不受影响（不放大行数）。

不连真实 PostgreSQL：FakeDB 按队列返回预置行并记录 SQL/参数；边缘代理用 mock。
运行：.venv/bin/python -m pytest -q tests/test_screen_audio.py
"""

from __future__ import annotations

import json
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

from app.portal.api import clues, screen  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """最小 db 桩：fetch_all/fetch_one 按队列弹出；execute 记录 audit 等写入。"""

    def __init__(
        self,
        rows: Optional[Sequence[Sequence[Dict[str, Any]]]] = None,
        ones: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
        execute_error: Optional[Exception] = None,
    ) -> None:
        self._rows = [list(item) for item in (rows or [])]
        self._ones = list(ones or [])
        self.execute_error = execute_error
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
        if self.execute_error is not None:
            raise self.execute_error
        return 1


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
    """一条 public.message 结果行（含 LATERAL 投影的音频列）。"""
    row: Dict[str, Any] = {
        "message_id": message_id,
        "ts": ts,
        "text": "第 %d 条消息" % message_id,
        "source": "transcript",
        "level": 3,
        "category": "emotion",
        "category_zh": "声学偏离",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "device_id": "DV-008",
        "device_sn": "XIAO-S3-001",
        "node_id": "cell-07-bed-01",
        "emotion": "亢奋",
        "emotion_score": 17.6,
        "emotion_detail": None,
        "slang": [],
        "acoustic_tags": [],
        "clue_id": "C-%06d" % message_id,
        "is_read": False,
        "link_level": 3,
        "audio_clip_ref": None,
        "audio_duration_ms": None,
    }
    row.update(overrides)
    return row


# ---------- §2.1 消息音频字段：SQL 与序列化 ----------


def test_screen_message_sql_uses_left_lateral_event_audio() -> None:
    """列表 SELECT 通过 LEFT JOIN LATERAL 取一条事件 clip/duration；COUNT FROM 不变。"""
    sql = screen.SCREEN_MESSAGE_SELECT
    assert "LEFT JOIN LATERAL (" in sql
    assert "ev.clip_ref AS audio_clip_ref" in sql
    assert "ev.duration_ms AS audio_duration_ms" in sql
    assert "FROM core.events e" in sql
    assert "e.node_id = m.node_id AND e.ts = m.ts" in sql
    # 同 (node_id, ts) 多条事件只取一条，避免消息行翻倍
    assert "LIMIT 1" in sql
    assert "ORDER BY (NULLIF(btrim(e.clip_ref), '') IS NOT NULL) DESC" in sql
    # LEFT JOIN + LEFT JOIN LATERAL：无事件消息仍保留（audio_available=false）
    assert "LEFT JOIN core.clues c" in sql
    assert " LEFT JOIN LATERAL (" in sql
    # COUNT 口径不带 LATERAL（不放大行数，也不为计数多查事件）
    assert "LATERAL" not in screen.SCREEN_MESSAGE_FROM
    assert "LEFT JOIN core.clues c" in screen.SCREEN_MESSAGE_FROM


def test_screen_messages_exposes_audio_fields(make_client) -> None:
    db = FakeDB(
        rows=[[
            message_row(9, 9000, audio_clip_ref="BOX01/20261220/172540_001.wav", audio_duration_ms=4200),
            message_row(8, 8000, audio_clip_ref=None, audio_duration_ms=None),
        ]],
        ones=[{"total": 2}],
    )
    body = make_client(db).get("/api/screen/messages?limit=5").json()
    first, second = body["items"]
    assert first["audio_available"] is True
    assert first["audio_duration_ms"] == 4200
    assert second["audio_available"] is False
    assert second["audio_duration_ms"] is None


def test_screen_message_audio_dirty_values_degrade() -> None:
    """clip 为空时即使 duration 有值也不可播；duration 脏值 -> null；0 是合法时长。"""
    no_clip = screen._screen_message_item(message_row(1, 1000, audio_clip_ref=" ", audio_duration_ms=5000))
    assert no_clip["audio_available"] is False
    assert no_clip["audio_duration_ms"] is None
    zero = screen._screen_message_item(message_row(2, 2000, audio_clip_ref="a.wav", audio_duration_ms=0))
    assert zero["audio_available"] is True
    assert zero["audio_duration_ms"] == 0
    negative = screen._screen_message_item(message_row(3, 3000, audio_clip_ref="a.wav", audio_duration_ms=-1))
    assert negative["audio_available"] is True
    assert negative["audio_duration_ms"] is None
    no_duration = screen._screen_message_item(message_row(4, 4000, audio_clip_ref="a.wav", audio_duration_ms=None))
    assert no_duration["audio_available"] is True
    assert no_duration["audio_duration_ms"] is None


def test_screen_state_messages_expose_audio_fields(make_client, monkeypatch) -> None:
    """/api/screen/state 的 messages[] 与 /api/screen/messages 同源带音频字段。"""
    monkeypatch.setattr(screen.common, "list_inmates", lambda db: [])
    monkeypatch.setattr(
        screen.clues, "list_clues", lambda *args, **kwargs: {"items": [], "total": 0}
    )
    db = FakeDB(
        rows=[
            [
                message_row(10, 10000, audio_clip_ref="BOX01/a.wav", audio_duration_ms=3000),
                message_row(9, 9000, audio_clip_ref=None, audio_duration_ms=None),
            ],
            [],  # verdicts
            [],  # stats
        ]
    )
    response = make_client(db).get("/api/screen/state?limit=5")
    assert response.status_code == 200, response.text
    messages = response.json()["messages"]
    assert [item["message_id"] for item in messages] == [10, 9]
    assert messages[0]["audio_available"] is True
    assert messages[0]["audio_duration_ms"] == 3000
    assert messages[1]["audio_available"] is False
    assert messages[1]["audio_duration_ms"] is None
    # 消息列表 SQL（fetch_all 第一次）带音频 LATERAL
    list_sql = db.calls[0][1]
    assert "LEFT JOIN LATERAL (" in list_sql


# ---------- §2.2 消息音频接口 ----------


def test_message_audio_event_clip_200_headers_and_audit(make_client, monkeypatch) -> None:
    """message -> (node_id, ts) -> core.events.clip_ref；返回 wav inline + no-store。"""
    calls: List[str] = []

    def fake_fetch(clip_ref: str, *args: Any, **kwargs: Any) -> bytes:
        calls.append(clip_ref)
        return b"RIFF0000WAVEfmt "

    monkeypatch.setattr(clues, "fetch_edge_clip", fake_fetch)
    db = FakeDB(
        ones=[
            {
                "message_id": 6475,
                "node_id": "cell-07-bed-01",
                "ts": 1797758740023,
                "clue_id": "C-000699",
            },
            {"clip_ref": "BOX01/20261220/172540_001.wav"},
        ]
    )
    response = make_client(db).get("/api/screen/messages/6475/audio")
    assert response.status_code == 200
    assert response.content == b"RIFF0000WAVEfmt "
    assert response.headers["content-type"].startswith("audio/wav")
    assert "inline" in response.headers["content-disposition"]
    assert "message-6475.wav" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    assert calls == ["BOX01/20261220/172540_001.wav"]

    # 解析查询：message 主键 -> events(node_id, ts)（同 ts 多事件优先非空 clip）
    msg_sql, msg_params = db.calls[0][1], db.calls[0][2]
    assert "FROM public.message" in msg_sql
    assert msg_params == (6475,)
    ev_sql, ev_params = db.calls[1][1], db.calls[1][2]
    assert "FROM core.events" in ev_sql
    assert "ORDER BY (NULLIF(btrim(clip_ref), '') IS NOT NULL) DESC" in ev_sql
    assert "LIMIT 1" in ev_sql
    assert ev_params == ("cell-07-bed-01", 1797758740023)

    # audit_log：actor=screen / action=audio.play / target=message:6475
    assert len(db.executes) == 1
    audit_sql, audit_params = db.executes[0]
    assert "INSERT INTO audit_log" in audit_sql
    assert audit_params[1] == "screen"
    assert audit_params[2] == "audio.play"
    assert audit_params[3] == "message:6475"
    detail = json.loads(audit_params[4])
    assert detail == {
        "message_id": 6475,
        "clip_ref": "BOX01/20261220/172540_001.wav",
        "bytes": len(b"RIFF0000WAVEfmt "),
    }


def test_message_audio_falls_back_to_clue_audio_ref(make_client, monkeypatch) -> None:
    """消息无事件 clip 时回退 message.clue_id -> core.clues.audio_ref。"""
    calls: List[str] = []
    monkeypatch.setattr(
        clues,
        "fetch_edge_clip",
        lambda clip_ref, *a, **k: calls.append(clip_ref) or b"WAV-CLUE",
    )
    db = FakeDB(
        ones=[
            {"message_id": 5, "node_id": "N-1", "ts": 5000, "clue_id": "C-000005"},
            {"clip_ref": None},  # 事件存在但 clip_ref 为空
            {"audio_ref": "EDGE-01/20261219/093159_001.wav"},
        ]
    )
    response = make_client(db).get("/api/screen/messages/5/audio")
    assert response.status_code == 200
    assert response.content == b"WAV-CLUE"
    assert calls == ["EDGE-01/20261219/093159_001.wav"]
    clue_sql = db.calls[2][1]
    assert "FROM core.clues" in clue_sql
    assert "audio_ref" in clue_sql
    assert db.calls[2][2] == ("C-000005",)


def test_message_audio_prefers_event_over_clue(make_client, monkeypatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr(
        clues, "fetch_edge_clip", lambda clip_ref, *a, **k: calls.append(clip_ref) or b"WAV"
    )
    db = FakeDB(
        ones=[
            {"message_id": 6, "node_id": "N-1", "ts": 6000, "clue_id": "C-000006"},
            {"clip_ref": "EVENT/6.wav"},
        ]
    )
    response = make_client(db).get("/api/screen/messages/6/audio")
    assert response.status_code == 200
    assert calls == ["EVENT/6.wav"]
    # 命中事件后不再查询 clues.audio_ref
    assert len([call for call in db.calls if call[0] == "fetch_one"]) == 2


def test_message_audio_no_event_no_clue_audio_404(make_client, monkeypatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr(
        clues, "fetch_edge_clip", lambda clip_ref, *a, **k: calls.append(clip_ref) or b"WAV"
    )
    db = FakeDB(
        ones=[
            {"message_id": 7, "node_id": "N-1", "ts": 7000, "clue_id": "C-000007"},
            None,  # 无事件
            {"audio_ref": ""},  # 线索无音频
        ]
    )
    response = make_client(db).get("/api/screen/messages/7/audio")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_NO_AUDIO"
    assert calls == []
    assert db.executes == []


def test_message_audio_message_not_found_404(make_client, monkeypatch) -> None:
    calls: List[str] = []
    monkeypatch.setattr(
        clues, "fetch_edge_clip", lambda clip_ref, *a, **k: calls.append(clip_ref) or b"WAV"
    )
    db = FakeDB(ones=[None])
    response = make_client(db).get("/api/screen/messages/999999/audio")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "E_AUDIO_NOT_FOUND"
    assert calls == []
    assert db.executes == []


def test_message_audio_without_node_ts_goes_straight_to_clue_fallback(
    make_client, monkeypatch
) -> None:
    """旧消息缺 node_id/ts：不查 events，直接回退 clue.audio_ref。"""
    calls: List[str] = []
    monkeypatch.setattr(
        clues, "fetch_edge_clip", lambda clip_ref, *a, **k: calls.append(clip_ref) or b"WAV"
    )
    db = FakeDB(
        ones=[
            {"message_id": 8, "node_id": None, "ts": None, "clue_id": "C-000008"},
            {"audio_ref": "CLUE/8.wav"},
        ]
    )
    response = make_client(db).get("/api/screen/messages/8/audio")
    assert response.status_code == 200
    assert calls == ["CLUE/8.wav"]
    # 只查了 message + clues，没有 events 查询
    fetch_ones = [call for call in db.calls if call[0] == "fetch_one"]
    assert len(fetch_ones) == 2
    assert "core.events" not in fetch_ones[1][1]


@pytest.mark.parametrize(
    "code,status,http",
    [
        ("E_AUDIO_EXPIRED", 404, 404),
        ("E_AUDIO_NOT_FOUND", 404, 404),
        ("E_AUDIO_UNAVAILABLE", 502, 502),
    ],
)
def test_message_audio_edge_errors_mapped(
    make_client, monkeypatch, code: str, status: int, http: int
) -> None:
    monkeypatch.setattr(
        clues,
        "fetch_edge_clip",
        lambda clip_ref, *a, **k: (_ for _ in ()).throw(
            PortalError(code, "edge error", status)
        ),
    )
    db = FakeDB(
        ones=[
            {"message_id": 9, "node_id": "N-1", "ts": 9000, "clue_id": None},
            {"clip_ref": "E/9.wav"},
        ]
    )
    response = make_client(db).get("/api/screen/messages/9/audio")
    assert response.status_code == http
    assert response.json()["error"]["code"] == code
    assert db.executes == []


def test_message_audio_audit_failure_does_not_break_playback(make_client, monkeypatch) -> None:
    monkeypatch.setattr(clues, "fetch_edge_clip", lambda *a, **k: b"WAV")
    db = FakeDB(
        ones=[
            {"message_id": 10, "node_id": "N-1", "ts": 10000, "clue_id": None},
            {"clip_ref": "E/10.wav"},
        ],
        execute_error=RuntimeError("audit down"),
    )
    response = make_client(db).get("/api/screen/messages/10/audio")
    assert response.status_code == 200
    assert response.content == b"WAV"


def test_message_audio_invalid_message_id_400(make_client) -> None:
    db = FakeDB()
    response = make_client(db).get("/api/screen/messages/not-a-number/audio")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


def test_message_audio_resolver_direct_no_audio_and_missing() -> None:
    db = FakeDB(ones=[None])
    with pytest.raises(PortalError) as exc:
        screen.resolve_message_audio_ref(db, 123)
    assert exc.value.code == "E_AUDIO_NOT_FOUND"
    assert exc.value.status == 404

    db2 = FakeDB(
        ones=[
            {"message_id": 1, "node_id": "N", "ts": 1, "clue_id": None},
            {"clip_ref": "  "},
        ]
    )
    with pytest.raises(PortalError) as exc2:
        screen.resolve_message_audio_ref(db2, 1)
    assert exc2.value.code == "E_NO_AUDIO"
    assert exc2.value.status == 404
