# -*- coding: utf-8 -*-
"""复核页后端单测（2026-12-21 8502 复核页合同 §1-§4）。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数/写入。
覆盖：
- 表迁移（db.ensure_cell_schema + schema.sql 同步 + main 路由注册）；
- 参数归一 / 状态口径（线索 & 情绪）/ 候选范围 / 排序分页；
- 列表字段与筛选（status/kind/tag/area/cell/inmate/from_ms/to_ms/limit/offset）；
- 详情 clue（合并卡 / 普通 L1/L2 / 关联 L3 / 转写回退 / 音频 / emotion / AI / push）；
- 详情 emotion（无线索 / 关联 L3 线索 / 关联线索 AI / 404/400）；
- 复核动作副作用（grade_status / level / message.level / pushes ack/withdrawn /
  review_record / audit_log / actor）；
- 消息 review_kind / review_id（/api/screen/state、/api/screen/messages、clue_id 聚焦）；
- admin 登录与 actor、screen 免登录。

运行：.venv/bin/python -m pytest -q tests/test_reviews_api.py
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

from app import auth as core_auth  # noqa: E402
from app.portal import db as portal_db  # noqa: E402
from app.portal.api import clues, reviews, screen  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩：FakeDB / 最小 app ----------


class FakeDB:
    """最小 db 桩：rows/ones 按调用顺序出队；execute 记录写入并返回 1。

    rows 的每一项是一行结果列表（单行可直接传 dict，自动包成 [dict]）；
    ones 的每一项是 fetch_one 的一行结果。
    """

    def __init__(self, rows: Optional[Sequence[Any]] = None, ones: Optional[Sequence[Any]] = None) -> None:
        self._rows = [
            list(item) if isinstance(item, (list, tuple)) else [item]
            for item in (rows or [])
        ]
        self._ones = list(ones or [])
        self.calls: List[Tuple[str, str, Any]] = []
        self.executed: List[Tuple[str, Any]] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql: str, params: Any = None) -> int:
        self.calls.append(("execute", sql, params))
        self.executed.append((sql, params))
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
    """构造只挂 reviews + screen 路由的最小 app（不跑 lifespan、不连真实 PG）。"""

    def _make(db: FakeDB, mode: str = "screen") -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(
            db=db, config=SimpleNamespace(mode=mode), auth=None
        )
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(reviews.router, prefix="/api")
        app.include_router(screen.router, prefix="/api")
        return TestClient(app)

    return _make


def _calls(db: FakeDB, kind: str) -> List[Tuple[str, str, Any]]:
    return [call for call in db.calls if call[0] == kind]


def _executes(db: FakeDB) -> List[Tuple[str, Any]]:
    return list(db.executed)


def _exec_with(db: FakeDB, needle: str) -> List[Tuple[str, Any]]:
    return [(sql, params) for sql, params in db.executed if needle in sql]


def _error(body: Dict[str, Any]) -> Tuple[str, str]:
    return body["error"]["code"], body["error"]["message"]


# ---------- 数据工厂 ----------


def make_emotion_detail(**overrides: Any) -> Dict[str, Any]:
    """public.message.emotion_detail 真实结构（2026-12-21 样本）。"""
    data: Dict[str, Any] = {
        "dims": {
            "rate": {"z": 0.141, "level": "接近基准", "change": "+3.9%"},
            "pitch": {"z": 4.0, "level": "显著升高", "change": "+130.5%"},
            "loudness": {"z": 4.0, "level": "显著升高", "change": "+4.5 dB"},
            "intonation": {"z": 1.377, "level": "升高", "change": "+203.0%"},
        },
        "level": "alarm",
        "primary": "愤怒",
        "ranking": [
            {"state": "愤怒", "confidence": 58.5},
            {"state": "喜悦", "confidence": 31.9},
        ],
        "version": 1,
        "evidence": ["音高显著升高", "音量显著升高", "语调升高"],
        "deviation": 14.362,
        "confidence": 58.5,
    }
    data.update(overrides)
    return data


def make_explain(**overrides: Any) -> Dict[str, Any]:
    """ExplainV1 子集：semantic + committee + dialog_annotation + raw_text 等。"""
    data: Dict[str, Any] = {
        "schema": "explain.v1",
        "raw_text": "你等着我今天就杀了你。",
        "grade": "L2",
        "risk_dirs": ["assault"],
        "semantic": {
            "label": "real_risk",
            "model": "qwen2.5-7b-instruct-awq",
            "reason": "第一人称/现场直接人身威胁",
            "available": True,
            "confidence": 0.8,
            "latency_ms": 753.9,
            "evidence_quotes": ["杀了你"],
        },
        "committee": {
            "label": "real_risk",
            "model_4b": "qwen3-4b-awq",
            "reason": "4B 同意 7B 结论",
            "disagreement": False,
            "risk_dir": "assault",
        },
        "dialog_annotation": {
            "schema": "dialog_annotation.v1",
            "status": "ready",
            "valid": True,
            "role": "explain_only",
            "ai_unavailable": False,
            "model": {"name": "qwen2.5-7b-instruct-awq", "latency_ms": 858.3},
            "summary": {
                "risk_types": ["assault"],
                "level_hint": "L2",
                "reason": "存在直接人身威胁",
                "plan": "扬言动手",
                "measures": ["加强监控", "谈话教育"],
            },
        },
        "reason_standard": "第一人称/现场直接人身威胁",
        "evidence_quote": "杀了你",
    }
    data.update(overrides)
    return data


def clue_row(clue_id: str = "C-000827", ts: int = 1000, level: int = 2, **overrides: Any) -> Dict[str, Any]:
    """REVIEW_CLUE_SELECT 结果行（非 suppressed 的线索）。"""
    row: Dict[str, Any] = {
        "clue_id": clue_id,
        "ts": ts,
        "level": level,
        "risk_dir": "assault",
        "room": None,
        "node_id": "cell-07-bed-01",
        "chair_summary": "判级摘要",
        "grade_status": "待复核",
        "clue_status": "new",
        "event_ids": "[]",
        "audio_ref": "BOX01/20261221/160108_001.wav",
        "explain": make_explain(),
        "review_result": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "room_display": "07监室",
        "device_inmate_id": "P-001",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "area_id": "A-01",
        "cell_id": "C-M712e39bb",
        "rr_decision": None,
        "rr_note": None,
        "rr_reviewer": None,
        "rr_reviewed_at": None,
        "rr_prev_level": None,
        "push_status": None,
    }
    row.update(overrides)
    return row


def emotion_row(message_id: int = 7054, ts: int = 1000, **overrides: Any) -> Dict[str, Any]:
    """REVIEW_EMOTION_SELECT 结果行（默认：无关联线索的亢奋消息）。"""
    row: Dict[str, Any] = {
        "message_id": message_id,
        "ts": ts,
        "text": "到了，我真没事，那我先去核名单好。",
        "level": 3,
        "emotion": "亢奋",
        "emotion_score": 14.36,
        "emotion_detail": make_emotion_detail(),
        "clue_id": None,
        "node_id": "cell-07-bed-01",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "room": "07监室",
        "area_id": "A-01",
        "cell_id": "C-M712e39bb",
        "linked_clue_id": None,
        "linked_clue_level": None,
        "linked_clue_risk_dir": None,
        "linked_clue_chair_summary": None,
        "linked_clue_grade_status": None,
        "linked_clue_status": None,
        "linked_clue_explain": None,
        "linked_clue_rr_decision": None,
        "audio_clip_ref": "BOX01/20261221/160118_001.wav",
        "audio_duration_ms": 3960,
        "rr_decision": None,
        "rr_note": None,
        "rr_reviewer": None,
        "rr_reviewed_at": None,
        "rr_prev_level": None,
        "push_status": None,
    }
    row.update(overrides)
    return row


def linked_emotion_row(message_id: int = 7052, **overrides: Any) -> Dict[str, Any]:
    """关联 L3 线索（C-000827 形态）的亢奋消息行。"""
    row = emotion_row(
        message_id=message_id,
        ts=1797840068458,
        text="哎，这两天睡不好，什么都不想干，哎，说了也没用。",
        emotion_score=14.36,
        clue_id="C-000827",
        linked_clue_id="C-000827",
        linked_clue_level=3,
        linked_clue_risk_dir="danger",
        linked_clue_chair_summary="现场危险事件",
        linked_clue_grade_status="待复核",
        linked_clue_status="new",
        linked_clue_explain=make_explain(
            raw_text="哎，这两天睡不好，什么都不想干，哎，说了也没用。",
            grade="L3",
            risk_dirs=["danger"],
            reason_standard="现场危险事件",
            evidence_quote="哎，这两天睡不好，什么都不想干",
            semantic={
                "label": "uncertain",
                "model": "qwen2.5-7b-instruct-awq",
                "reason": "7B=实时风险；4B=实时风险；4B证据门=未通过",
                "available": True,
                "confidence": 0.8,
                "evidence_quotes": ["哎，这两天睡不好，什么都不想干"],
            },
            committee={
                "label": "real_risk",
                "model_4b": "qwen3-4b-awq",
                "reason": "",
                "disagreement": False,
                "risk_dir": "none",
            },
            dialog_annotation={
                "schema": "dialog_annotation.v1",
                "status": "failed",
                "valid": False,
                "role": "explain_only",
                "ai_unavailable": False,
                "model": {"name": "qwen2.5-7b-instruct-awq", "fallback": True},
                "summary": {},
            },
        ),
        audio_clip_ref="BOX01/20261221/160108_001.wav",
    )
    row.update(overrides)
    return row


def related_row(message_id: int = 6475, ts: int = 4000, **overrides: Any) -> Dict[str, Any]:
    """SCREEN_MESSAGE_SELECT 结果行（复核详情 messages[] 用）。"""
    row: Dict[str, Any] = {
        "message_id": message_id,
        "ts": ts,
        "text": "成员消息 %d" % message_id,
        "level": 2,
        "emotion": "亢奋",
        "emotion_score": 12.5,
        "emotion_detail": make_emotion_detail(deviation=12.5, confidence=50.0),
        "audio_clip_ref": "BOX01/20261220/172540_001.wav",
        "audio_duration_ms": 4200,
        "clue_id": "C-000699",
        "clue_level": 2,
        "clue_status": "suppressed",
        "linked_clue_id": "C-000699",
    }
    row.update(overrides)
    return row


def screen_row(message_id: int = 7044, **overrides: Any) -> Dict[str, Any]:
    """SCREEN_MESSAGE_SELECT 结果行（大屏消息 item 用，含新增的关联线索列）。"""
    row: Dict[str, Any] = {
        "message_id": message_id,
        "ts": 1000,
        "text": "消息 %s" % message_id,
        "source": "transcript",
        "level": 2,
        "category": None,
        "category_zh": None,
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "device_id": "D-001",
        "device_sn": "WSCF-0001",
        "node_id": "cell-07-bed-01",
        "emotion": "平静",
        "emotion_score": 0.0,
        "emotion_detail": None,
        "slang": [],
        "acoustic_tags": [],
        "clue_id": "C-000824",
        "is_read": False,
        "link_level": 2,
        "linked_clue_id": "C-000824",
        "clue_status": "new",
        "clue_level": 2,
        "audio_clip_ref": "BOX01/a.wav",
        "audio_duration_ms": 3000,
    }
    row.update(overrides)
    return row


# ---------- 1. 表迁移 / 路由注册 ----------


def test_review_record_ddl_in_db_and_schema_sql() -> None:
    """§3：review_record DDL 同时落在 db.ensure_cell_schema 与 schema.sql。"""
    ddl = "\n".join(portal_db.REVIEW_SCHEMA_DDL)
    for piece in (
        "CREATE TABLE IF NOT EXISTS review_record",
        "item_type",
        "item_id",
        "decision",
        "note",
        "reviewer",
        "reviewed_at",
        "created_at",
        "prev_level",
        "PRIMARY KEY (item_type, item_id)",
        "idx_review_record_reviewed",
        "review_record(item_type, reviewed_at DESC)",
    ):
        assert piece in ddl, piece
    schema_sql = (ROOT / "app/portal/sql/schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS review_record" in schema_sql
    assert "idx_review_record_reviewed" in schema_sql
    for column in ("item_type", "item_id", "decision", "note", "reviewer", "reviewed_at", "created_at", "prev_level"):
        assert column in schema_sql


def test_ensure_cell_schema_executes_review_ddl_idempotently() -> None:
    """启动迁移路径：ensure_cell_schema 会执行 review_record 建表 + 索引（幂等 DDL）。"""
    db = FakeDB()
    stats = portal_db.ensure_cell_schema(db, backfill=False)
    assert stats == {"cells_created": 0, "cells_restored": 0, "inmates_linked": 0}
    executed = [sql for sql, _ in db.executed]
    joined = "\n".join(executed)
    assert "CREATE TABLE IF NOT EXISTS review_record" in joined
    assert "idx_review_record_reviewed" in joined
    # 旧表迁移仍在：不改旧表结构，只新增 review_record（表名不带 public. 前缀，走 search_path）
    assert any("CREATE TABLE IF NOT EXISTS cell" in sql for sql in executed)
    assert not any("ALTER TABLE review_record" in sql for sql in executed)


def test_main_registers_review_routes() -> None:
    """app/portal/main.py 已挂载 /api/reviews 三条路由。"""
    from app.portal.main import app  # noqa: PLC0415 - 延迟导入，避免影响其它单测

    paths = app.openapi().get("paths", {})
    assert sorted(paths["/api/reviews"]) == ["get"]
    assert sorted(paths["/api/reviews/{kind}/{item_id}"]) == ["get"]
    assert sorted(paths["/api/reviews/{kind}/{item_id}/review"]) == ["post"]


# ---------- 2. 参数归一 / 状态口径（纯函数） ----------


def test_normalize_status_kind_tag() -> None:
    assert reviews.normalize_status_filter(None) == "pending"
    assert reviews.normalize_status_filter("") == "pending"
    assert reviews.normalize_status_filter("  ") == "pending"
    for value in ("pending", "confirmed", "false_positive", "recheck", "all"):
        assert reviews.normalize_status_filter(value) == value
    assert reviews.normalize_status_filter("PENDING") == "pending"
    assert reviews.normalize_status_filter("False_Positive") == "false_positive"
    for bad in ("bad", "reviewed", "closed", "l1"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_status_filter(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"
        assert excinfo.value.status == 400

    assert reviews.normalize_kind_filter(None) == "all"
    assert reviews.normalize_kind_filter("") == "all"
    assert reviews.normalize_kind_filter("all") == "all"
    assert reviews.normalize_kind_filter("clue") == "clue"
    assert reviews.normalize_kind_filter("EMOTION") == "emotion"
    for bad in ("review", "both", "c"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_kind_filter(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    assert reviews.normalize_tag_filter(None) is None
    assert reviews.normalize_tag_filter("") is None
    assert reviews.normalize_tag_filter("all") is None
    assert reviews.normalize_tag_filter("ALL") is None
    assert reviews.normalize_tag_filter("l1") == "l1"
    assert reviews.normalize_tag_filter("L2") == "l2"
    assert reviews.normalize_tag_filter(" 亢奋 ") == "亢奋"
    assert reviews.normalize_tag_filter("低落") == "低落"
    for bad in ("l3", "level1", "anxious", "兴奋"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_tag_filter(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    assert reviews.normalize_item_kind("clue") == "clue"
    assert reviews.normalize_item_kind("EMOTION") == "emotion"
    for bad in ("all", "", "review"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_item_kind(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"


def test_normalize_paging_ms_decision_note_actor() -> None:
    assert reviews.normalize_limit(None) == 50
    assert reviews.normalize_limit("") == 50
    assert reviews.normalize_limit("10") == 10
    assert reviews.normalize_limit(200) == 200
    assert reviews.normalize_limit(500) == 200
    assert reviews.normalize_limit("999") == 200
    for bad in (0, -1, "0", "abc", "1.5"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_limit(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    assert reviews.normalize_offset(None) == 0
    assert reviews.normalize_offset("") == 0
    assert reviews.normalize_offset("5") == 5
    assert reviews.normalize_offset(0) == 0
    for bad in (-1, "-1", "abc"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_offset(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    assert reviews.normalize_ms(None, "from_ms") is None
    assert reviews.normalize_ms("", "from_ms") is None
    assert reviews.normalize_ms("1797818000000", "from_ms") == 1797818000000
    assert reviews.normalize_ms(-1, "from_ms") == -1
    for bad in ("abc", "1.5", "2026-12-21"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_ms(bad, "from_ms")
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    for value in ("confirmed", "false_positive", "recheck"):
        assert reviews.normalize_decision(value) == value
    assert reviews.normalize_decision("CONFIRMED") == "confirmed"
    for bad in (None, "", "closed", "reviewed", "reject"):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_decision(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    assert reviews.normalize_note(None) is None
    assert reviews.normalize_note("") is None
    assert reviews.normalize_note("   ") is None
    assert reviews.normalize_note("  核实无误  ") == "核实无误"
    assert reviews.normalize_note("x" * 500) == "x" * 500
    for bad in ("x" * 501, 123, ["a"]):
        with pytest.raises(PortalError) as excinfo:
            reviews.normalize_note(bad)
        assert excinfo.value.code == "E_INVALID_PAYLOAD"

    # actor：screen 固定 screen；admin 优先 police_id（JWT sub 即 police_id），其次 name。
    assert reviews.review_actor({"name": "screen", "sub": "screen", "role": "screen"}) == "screen"
    assert reviews.review_actor({"police_id": "900001", "sub": "900001", "name": "系统管理员"}) == "900001"
    assert reviews.review_actor({"sub": "900003", "name": "值班民警"}) == "900003"
    assert reviews.review_actor({"name": "值班民警"}) == "值班民警"
    assert reviews.review_actor({}) == "screen"
    assert reviews.review_actor(None) == "screen"

    assert reviews._message_id_from_text("7054") == 7054
    assert reviews._message_id_from_text(" 7054 ") == 7054
    for bad in ("abc", "", "0", "-1", "7054.0", None, "7 054"):
        assert reviews._message_id_from_text(bad) is None, bad


def test_clue_effective_status_and_grade_label() -> None:
    # 无 review_record：按 grade_status 归一（§2.1）
    for value in (None, "", "  ", "pending", "PENDING", "待复核"):
        assert reviews.clue_effective_status(value) == "pending", repr(value)
    for value in ("关闭", "已关闭", "closed", "CLOSED", " Closed "):
        assert reviews.clue_effective_status(value) == "false_positive", repr(value)
    for value in ("已复核", "reviewed", "复核中"):
        assert reviews.clue_effective_status(value) == "confirmed", repr(value)
    # 有 review_record：decision 优先（忽略 grade_status）
    assert reviews.clue_effective_status("待复核", "false_positive") == "false_positive"
    assert reviews.clue_effective_status("关闭", "recheck") == "recheck"
    assert reviews.clue_effective_status("已复核", "confirmed") == "confirmed"
    assert reviews.clue_effective_status("关闭", "recheck") == "recheck"
    # 记录脏值不生效，回退 grade_status
    assert reviews.clue_effective_status("已复核", "bogus") == "confirmed"
    assert reviews.clue_effective_status("待复核", "") == "pending"

    assert reviews.grade_status_label(None) == "待复核"
    assert reviews.grade_status_label("") == "待复核"
    assert reviews.grade_status_label("pending") == "待复核"
    assert reviews.grade_status_label("待复核") == "待复核"
    assert reviews.grade_status_label("closed") == "关闭"
    assert reviews.grade_status_label("已关闭") == "关闭"
    assert reviews.grade_status_label("关闭") == "关闭"
    assert reviews.grade_status_label("已复核") == "已复核"


def test_emotion_effective_status_matrix() -> None:
    # 无关联线索 -> pending
    assert reviews.emotion_effective_status(emotion_row()) == "pending"
    # 关联 L3 非 suppressed：按 L3 线索 grade_status 映射
    base = dict(linked_clue_id="C-000827", linked_clue_level=3, linked_clue_status="new")
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status="待复核")) == "pending"
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status=None)) == "pending"
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status="已复核")) == "confirmed"
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status="关闭")) == "false_positive"
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status="closed")) == "false_positive"
    assert reviews.emotion_effective_status(emotion_row(**base, linked_clue_grade_status="已关闭")) == "false_positive"
    # 关联 L2 / suppressed 线索：不参与情绪状态推导 -> pending
    assert reviews.emotion_effective_status(
        emotion_row(linked_clue_id="C-000824", linked_clue_level=2, linked_clue_status="new", linked_clue_grade_status="已复核")
    ) == "pending"
    assert reviews.emotion_effective_status(
        emotion_row(linked_clue_id="C-000699", linked_clue_level=3, linked_clue_status="suppressed", linked_clue_grade_status="已复核")
    ) == "pending"
    # review_record 优先
    assert reviews.emotion_effective_status(
        emotion_row(rr_decision="recheck", **base, linked_clue_grade_status="已复核")
    ) == "recheck"
    assert reviews.emotion_effective_status(
        emotion_row(rr_decision="confirmed", **base, linked_clue_grade_status="关闭")
    ) == "confirmed"
    assert reviews.emotion_effective_status(
        emotion_row(rr_decision="bogus", **base, linked_clue_grade_status="关闭")
    ) == "false_positive"


def test_scope_rules_and_sql_contract() -> None:
    """§1.1/§1.2：候选范围 SQL 与 is_*_reviewable 口径。"""
    clue_where = reviews.CLUE_CANDIDATE_WHERE
    assert "c.status <> 'suppressed'" in clue_where
    assert "c.level IN (1, 2)" in clue_where
    emotion_where = reviews.EMOTION_CANDIDATE_WHERE
    assert "m.emotion IN ('亢奋', '低落')" in emotion_where
    assert "m.clue_id IS NULL" in emotion_where
    assert "c.status <> 'suppressed' AND c.level = 3" in emotion_where
    assert "c.clue_id IS NULL" in emotion_where
    # 线索 SELECT 带音频兜底 / 复核记录 / 推送 / 字段
    assert "core.events" in reviews.REVIEW_CLUE_SELECT
    assert "public.review_record" in reviews.REVIEW_CLUE_SELECT
    assert "core.pushes" in reviews.REVIEW_CLUE_SELECT
    assert "c.event_ids" in reviews.REVIEW_CLUE_SELECT
    assert "c.status AS clue_status" in reviews.REVIEW_CLUE_SELECT
    # 情绪 SELECT 带关联线索 / 线索复核记录 / 事件音频 / 推送
    assert "public.review_record" in reviews.REVIEW_EMOTION_SELECT
    assert "linked_clue_id" in reviews.REVIEW_EMOTION_SELECT
    assert "linked_clue_rr_decision" in reviews.REVIEW_EMOTION_SELECT
    assert "ev.clip_ref AS audio_clip_ref" in reviews.REVIEW_EMOTION_SELECT
    assert "core.events" in reviews.REVIEW_EMOTION_SELECT

    # is_clue_reviewable：存在且非 suppressed（L3 也允许详情/重复复核）
    assert reviews.is_clue_reviewable(clue_row(clue_status="new", level=1)) is True
    assert reviews.is_clue_reviewable(clue_row(clue_status="new", level=3)) is True
    assert reviews.is_clue_reviewable(clue_row(clue_status="suppressed")) is False
    assert reviews.is_clue_reviewable(clue_row(clue_status="suppressed", level=3)) is False
    assert reviews.is_clue_reviewable(None) is False
    assert reviews.is_clue_reviewable({}) is False

    # is_emotion_reviewable：emotion 亢奋/低落 且（无 clue 或 关联 L3 非 suppressed）
    assert reviews.is_emotion_reviewable(emotion_row()) is True
    assert reviews.is_emotion_reviewable(emotion_row(emotion="低落")) is True
    assert reviews.is_emotion_reviewable(emotion_row(emotion="正常")) is False
    assert reviews.is_emotion_reviewable(emotion_row(emotion=None)) is False
    assert reviews.is_emotion_reviewable(emotion_row(message_id=None)) is False
    l3 = dict(linked_clue_id="C-000827", linked_clue_level=3, linked_clue_status="new")
    assert reviews.is_emotion_reviewable(linked_emotion_row()) is True
    assert reviews.is_emotion_reviewable(linked_emotion_row(linked_clue_status="suppressed")) is False
    assert reviews.is_emotion_reviewable(linked_emotion_row(linked_clue_level=2)) is False
    assert reviews.is_emotion_reviewable(linked_emotion_row(linked_clue_level=1)) is False
    # 悬挂 clue_id（关联线索缺失）按“无 clue”处理 -> 可复核
    dangling = emotion_row(clue_id="C-MISSING", linked_clue_id=None)
    assert reviews.is_emotion_reviewable(dangling) is True
    # 合并卡 suppressed 成员（clue_id 指向 suppressed 成员线索）-> 不可复核
    member = emotion_row(clue_id="C-000699", linked_clue_id="C-000699", linked_clue_level=2, linked_clue_status="suppressed")
    assert reviews.is_emotion_reviewable(member) is False


def test_sort_candidates_and_filter_candidates() -> None:
    """排序：ts DESC -> clue 在前 -> id DESC；筛选：全条件 AND、时间含端点。"""
    candidates = [
        reviews.clue_candidate(clue_row("C-000008", ts=2000, level=1)),
        reviews.clue_candidate(clue_row("C-000009", ts=3000, level=2)),
        reviews.clue_candidate(clue_row("C-000010", ts=3000, level=1)),
        reviews.emotion_candidate(emotion_row(7052, ts=2000)),
        reviews.emotion_candidate(emotion_row(7053, ts=3000)),
        reviews.emotion_candidate(emotion_row(7054, ts=3000)),
    ]
    ordered = reviews.sort_candidates(candidates)
    assert [item["id"] for item in ordered] == [
        "C-000010",
        "C-000009",
        "7054",
        "7053",
        "C-000008",
        "7052",
    ]

    def _clue(cid: str, ts: int, level: int, **kw: Any) -> Dict[str, Any]:
        row = clue_row(cid, ts=ts, level=level, **kw)
        return reviews.clue_candidate(row)

    def _emo(mid: int, ts: int, **kw: Any) -> Dict[str, Any]:
        return reviews.emotion_candidate(emotion_row(mid, ts=ts, **kw))

    pool = [
        _clue("C-000001", 1000, 1, grade_status="待复核", area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        _clue("C-000002", 2000, 2, grade_status="已复核", area_id="A-02", cell_id="C-02", inmate_id="P-002"),
        _clue("C-000003", 3000, 2, grade_status="待复核", rr_decision="recheck", area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        _clue("C-000004", 4000, 2, grade_status="待复核", rr_decision="false_positive", area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        _emo(7001, 1000, area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        _emo(7002, 2000, emotion="低落", linked_clue_id="C-9", linked_clue_level=3, linked_clue_status="new", linked_clue_grade_status="已复核", area_id="A-02", cell_id="C-02", inmate_id="P-002"),
        _emo(7003, 3000, rr_decision="false_positive", area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        _emo(7004, 4000, emotion="低落", rr_decision="recheck", area_id="A-02", cell_id="C-02", inmate_id="P-002"),
    ]

    def _ids(items: Sequence[Dict[str, Any]]) -> List[str]:
        return [item["id"] for item in items]

    def _pick(*args: Any, **kwargs: Any) -> List[str]:
        """筛选 + 排序后的 id 列表（路由层先 filter 再 sort）。"""
        return _ids(reviews.sort_candidates(reviews.filter_candidates(pool, *args, **kwargs)))

    # 默认 pending + 全部类型
    assert _pick() == ["C-000001", "7001"]
    # 状态筛选
    assert _pick(status="confirmed", kind="clue") == ["C-000002"]
    assert _pick(status="confirmed", kind="emotion") == ["7002"]
    assert _pick(status="false_positive") == ["C-000004", "7003"]
    assert _pick(status="recheck") == ["7004", "C-000003"]
    assert len(reviews.filter_candidates(pool, status="all")) == 8
    # 类型筛选
    assert _pick(kind="clue", status="all") == [
        "C-000004",
        "C-000003",
        "C-000002",
        "C-000001",
    ]
    assert _pick(kind="emotion", status="all") == [
        "7004",
        "7003",
        "7002",
        "7001",
    ]
    # 标签筛选：l1/l2 只命中线索；亢奋/低落只命中情绪
    assert _pick(status="all", tag="l2") == ["C-000004", "C-000003", "C-000002"]
    assert _pick(status="all", tag="l1") == ["C-000001"]
    assert _pick(status="all", tag="亢奋") == ["7003", "7001"]
    assert _pick(status="all", tag="低落") == ["7004", "7002"]
    assert reviews.filter_candidates(pool, status="all", kind="clue", tag="亢奋") == []
    assert reviews.filter_candidates(pool, status="all", kind="emotion", tag="l1") == []
    # 监区 / 监室 / 犯人（AND）
    assert _pick(status="all", area_id="A-01") == [
        "C-000004",
        "C-000003",
        "7003",
        "C-000001",
        "7001",
    ]
    assert _pick(status="all", area_id="A-02", cell_id="C-02") == [
        "7004",
        "C-000002",
        "7002",
    ]
    assert _pick(status="all", inmate_id="P-002") == [
        "7004",
        "C-000002",
        "7002",
    ]
    assert reviews.filter_candidates(pool, status="all", area_id="A-02", inmate_id="P-001") == []
    # 时间（含端点）
    assert _pick(status="all", from_ms=2000, to_ms=3000) == [
        "C-000003",
        "7003",
        "C-000002",
        "7002",
    ]
    assert _pick(status="all", from_ms=2000, to_ms=2000) == ["C-000002", "7002"]
    assert _pick(status="all", from_ms=4001) == []
    assert _pick(status="all", to_ms=999) == []
    # 组合 AND：kind + status + tag + inmate
    assert _pick(kind="clue", status="all", tag="l2", inmate_id="P-001") == ["C-000004", "C-000003"]



# ---------- 3. 映射纯函数（AI / 情绪证据 / 线索块 / 相关消息） ----------


def test_semantic_label_zh_and_emotion_level() -> None:
    """合同 §4.2 label_zh 六项映射 + 未知原样；情绪偏离 warn/alarm 阈值 5.0/7.0。"""
    expected = {
        "real_risk": "实时风险",
        "reported": "转述",
        "fiction": "影视虚构",
        "test": "测试",
        "uncertain": "不确定",
        "unavailable": "不可用",
    }
    for label, zh in expected.items():
        assert reviews.semantic_label_zh(label) == zh
        assert reviews.semantic_label_zh(label.upper()) == zh
    assert reviews.semantic_label_zh("unknown_label") == "unknown_label"
    assert reviews.semantic_label_zh(None) is None
    assert reviews.semantic_label_zh("  ") is None

    assert reviews.emotion_level(None) is None
    assert reviews.emotion_level(4.99) == "normal"
    assert reviews.emotion_level(5.0) == "warn"
    assert reviews.emotion_level(6.99) == "warn"
    assert reviews.emotion_level(7.0) == "alarm"
    assert reviews.emotion_level(14.36) == "alarm"


def test_emotion_block_mapping() -> None:
    """emotion 证据块：deviation=emotion_score、level/primary/evidence/dims/confidence/thresholds。"""
    block = reviews.build_emotion_block(emotion_row())
    assert block is not None
    assert block["message_id"] == 7054
    assert block["label"] == "亢奋"
    assert block["deviation"] == 14.36
    assert block["level"] == "alarm"
    assert block["primary"] == "愤怒"
    assert block["evidence"] == ["音高显著升高", "音量显著升高", "语调升高"]
    assert block["dims"]["pitch"] == {"z": 4.0, "level": "显著升高", "change": "+130.5%"}
    assert block["confidence"] == 58.5
    assert block["thresholds"] == {"warn": 5.0, "alarm": 7.0}

    # 无情绪偏离 -> None（不伪造）
    assert reviews.build_emotion_block(emotion_row(emotion="正常")) is None
    assert reviews.build_emotion_block(emotion_row(emotion=None)) is None
    assert reviews.build_emotion_block(None) is None

    # emotion_score 缺失 -> 回退 emotion_detail.deviation；level 缺失 -> 按阈值推导
    fallback = reviews.build_emotion_block(
        emotion_row(emotion_score=None, emotion_detail=make_emotion_detail(deviation=9.586, level=None))
    )
    assert fallback is not None
    assert fallback["deviation"] == 9.586
    assert fallback["level"] == "alarm"
    warn = reviews.build_emotion_block(
        emotion_row(emotion_score=None, emotion_detail=make_emotion_detail(deviation=6.0, level=None))
    )
    assert warn is not None and warn["level"] == "warn"
    # emotion_detail 为 JSON 字符串 / 缺失也能解析
    as_string = reviews.build_emotion_block(
        emotion_row(emotion_detail=json.dumps(make_emotion_detail(), ensure_ascii=False))
    )
    assert as_string is not None and as_string["primary"] == "愤怒"
    minimal = reviews.build_emotion_block(
        emotion_row(emotion_score=5.5, emotion_detail=None)
    )
    assert minimal is not None
    assert minimal["deviation"] == 5.5
    assert minimal["level"] == "warn"
    assert minimal["primary"] is None
    assert minimal["evidence"] == []
    assert minimal["dims"] == {}
    assert minimal["confidence"] is None


def test_ai_block_full_mapping() -> None:
    """ai 块：semantic/committee/dialog_annotation 映射与 label_zh。"""
    ai = reviews.build_ai_block(make_explain())
    assert ai == {
        "available": True,
        "semantic": {
            "label": "real_risk",
            "label_zh": "实时风险",
            "model": "qwen2.5-7b-instruct-awq",
            "reason": "第一人称/现场直接人身威胁",
            "confidence": 0.8,
            "evidence_quotes": ["杀了你"],
        },
        "committee": {
            "label": "real_risk",
            "label_zh": "实时风险",
            "model": "qwen3-4b-awq",
            "reason": "4B 同意 7B 结论",
            "disagreement": False,
            "risk_dir": "assault",
        },
        "annotation": {
            "status": "ready",
            "valid": True,
            "model": "qwen2.5-7b-instruct-awq",
            "reason": "存在直接人身威胁",
            "plan": "扬言动手",
            "measures": ["加强监控", "谈话教育"],
            "level_hint": "L2",
        },
    }


def test_ai_block_label_zh_for_committee_and_semantic() -> None:
    for label, zh in (
        ("real_risk", "实时风险"),
        ("reported", "转述"),
        ("fiction", "影视虚构"),
        ("test", "测试"),
        ("uncertain", "不确定"),
        ("unavailable", "不可用"),
    ):
        explain = {
            "semantic": {"label": label, "model": "m", "reason": "r", "available": label != "unavailable", "confidence": 0.5, "evidence_quotes": []},
            "committee": {"label": label, "model_4b": "qwen3-4b-awq", "reason": "r2", "disagreement": label == "fiction", "risk_dir": "none"},
        }
        ai = reviews.build_ai_block(explain)
        assert ai is not None
        assert ai["semantic"]["label_zh"] == zh
        assert ai["committee"]["label_zh"] == zh
        assert ai["committee"]["disagreement"] is (label == "fiction")
        assert ai["annotation"] is None
        assert ai["available"] is (label != "unavailable")


def test_ai_block_absent_empty_and_unavailable() -> None:
    """无 AI 不伪造：空/失败/不可用时映射规则。"""
    # 无任何 AI 块 / explain 为 None -> None
    assert reviews.build_ai_block(None) is None
    assert reviews.build_ai_block("not-json") is None
    assert reviews.build_ai_block({"raw_text": "x", "semantic": None, "committee": None}) is None
    # 旧合并卡 C-000704 形态：semantic/committee 为 null、无 dialog_annotation -> None
    assert reviews.build_ai_block({"raw_text": "流程没变", "semantic": None, "committee": None}) is None
    # 空 committee（label/model_4b 皆空）-> null；semantic 仍映射
    explain = make_explain(committee={"label": "", "model_4b": "", "reason": "", "disagreement": False, "risk_dir": None})
    ai = reviews.build_ai_block(explain)
    assert ai is not None and ai["committee"] is None and ai["semantic"] is not None
    # 仅批注（C-000046 形态：semantic/committee 为 null）-> ai 对象，available=True
    only_ann = {"raw_text": "x", "semantic": None, "committee": None, "dialog_annotation": make_explain()["dialog_annotation"]}
    ai = reviews.build_ai_block(only_ann)
    assert ai is not None
    assert ai["available"] is True
    assert ai["semantic"] is None and ai["committee"] is None
    assert ai["annotation"]["status"] == "ready"
    # 批注失败（C-000827 形态）：semantic uncertain 可用 -> available=True；annotation 保留 failed
    failed = linked_emotion_row()["linked_clue_explain"]
    ai = reviews.build_ai_block(failed)
    assert ai is not None
    assert ai["available"] is True
    assert ai["semantic"]["label"] == "uncertain"
    assert ai["semantic"]["label_zh"] == "不确定"
    assert ai["committee"]["label"] == "real_risk"
    assert ai["committee"]["risk_dir"] == "none"
    assert ai["annotation"] == {
        "status": "failed",
        "valid": False,
        "model": "qwen2.5-7b-instruct-awq",
        "reason": "",
        "plan": "",
        "measures": [],
        "level_hint": None,
    }
    # AI 不可用：semantic=unavailable + ai_unavailable=true + 空 committee + failed 批注 -> available=False
    unavailable = {
        "raw_text": "x",
        "ai_unavailable": True,
        "reason_model_hidden": True,
        "semantic": {"label": "unavailable", "available": False, "model": "", "reason": "规则兜底", "confidence": None, "evidence_quotes": []},
        "committee": {"label": "", "model_4b": "", "reason": "", "disagreement": False},
        "dialog_annotation": {"status": "failed", "valid": False, "model": {"name": "m"}, "summary": {}},
    }
    ai = reviews.build_ai_block(unavailable)
    assert ai is not None
    assert ai["available"] is False
    assert ai["semantic"]["label_zh"] == "不可用"
    assert ai["committee"] is None
    # 仅 pending 批注：ai 对象存在但 available=False
    pending = {"dialog_annotation": {"schema": "dialog_annotation.v1", "status": "pending", "valid": False, "summary": {}}}
    ai = reviews.build_ai_block(pending)
    assert ai is not None and ai["available"] is False
    assert ai["annotation"]["status"] == "pending"
    assert ai["annotation"]["valid"] is False
    # annotation model 为字符串 / summary 带 risk_types 等额外字段时只取合同字段
    ann = reviews.build_ai_block(
        {"dialog_annotation": {"status": "ready", "valid": True, "model": "qwen-x", "summary": {"reason": "r", "plan": "p", "measures": ["a", "b"], "level_hint": "l1"}}}
    )
    assert ann is not None and ann["annotation"]["model"] == "qwen-x"
    assert ann["annotation"]["level_hint"] == "L1"
    assert ann["annotation"]["measures"] == ["a", "b"]


def test_clue_block_mapping() -> None:
    status = "pending"
    block = reviews.build_clue_block(
        {
            "clue_id": "C-000777",
            "level": 2,
            "risk_dir": "suicide",
            "chair_summary": "判级摘要",
            "grade_status": "待复核",
            "explain": make_explain(
                risk_dirs=["assault", "suicide"],
                reason_standard="明确自我伤害意图",
                evidence_quote="不想活了",
            ),
            "push_status": "pending",
        },
        status,
    )
    assert block == {
        "clue_id": "C-000777",
        "level": 2,
        "risk_dir": "suicide",
        "risk_label": "自杀风险",
        "risk_dirs": ["suicide", "assault"],
        "risk_labels": ["自杀风险", "伤人风险"],
        "reason_standard": "明确自我伤害意图",
        "evidence_quote": "不想活了",
        "chair_summary": "判级摘要",
        "grade_status": "待复核",
        "review_status": "pending",
        "review_status_label": "待复核",
        "push_status": "pending",
    }

    # evidence_quote 缺失 -> 回退 semantic.evidence_quotes[0]；仍无 -> 空串
    fallback = reviews.build_clue_block(
        {
            "clue_id": "C-000778",
            "level": 1,
            "risk_dir": "assault",
            "chair_summary": "",
            "grade_status": "关闭",
            "explain": make_explain(evidence_quote="", semantic={"label": "real_risk", "evidence_quotes": ["引用一"]}),
            "push_status": None,
        },
        "false_positive",
    )
    assert fallback["evidence_quote"] == "引用一"
    assert fallback["grade_status"] == "关闭"
    assert fallback["review_status"] == "false_positive"
    assert fallback["review_status_label"] == "误报"
    assert fallback["push_status"] is None
    no_quote = reviews.build_clue_block(
        {"clue_id": "C-000779", "level": 1, "risk_dir": "none", "grade_status": None, "explain": None}, "pending"
    )
    assert no_quote["evidence_quote"] == ""
    assert no_quote["reason_standard"] == ""
    assert no_quote["risk_dirs"] == ["none"]
    assert no_quote["risk_labels"] == ["无风险指向"]
    assert no_quote["grade_status"] == "待复核"
    assert no_quote["chair_summary"] == ""


def test_push_status_view_contract_enum(make_client) -> None:
    """推送状态归一：escalated -> pending；未知 -> null（§4.1/§4.2 枚举只有 pending|acked|withdrawn|null）。"""
    assert reviews.push_status_view("pending") == "pending"
    assert reviews.push_status_view("acked") == "acked"
    assert reviews.push_status_view("withdrawn") == "withdrawn"
    assert reviews.push_status_view("escalated") == "pending"
    assert reviews.push_status_view("ESCALATED") == "pending"
    assert reviews.push_status_view("failed") is None
    assert reviews.push_status_view(None) is None

    escalated = clue_row("C-000824", ts=3000, level=2, push_status="escalated", explain=make_explain(), audio_ref="a.wav")
    detail = make_client(FakeDB(rows=[[escalated], []])).get("/api/reviews/clue/C-000824").json()
    assert detail["push"] == {"status": "pending"}
    assert detail["clue"]["push_status"] == "pending"

    unknown = clue_row("C-000825", ts=3000, level=2, push_status="failed", explain=make_explain())
    detail2 = make_client(FakeDB(rows=[[unknown], []])).get("/api/reviews/clue/C-000825").json()
    assert detail2["push"] is None
    assert detail2["clue"]["push_status"] is None


def test_related_message_item_pick_and_clue_text() -> None:
    item = reviews.related_message_item(related_row(6475, ts=4000, audio_clip_ref="a.wav"))
    assert item == {
        "message_id": 6475,
        "ts": 4000,
        "text": "成员消息 6475",
        "level": 2,
        "emotion": "亢奋",
        "emotion_score": 12.5,
        "audio_available": True,
        "audio_url": "/api/screen/messages/6475/audio",
    }
    no_audio = reviews.related_message_item(related_row(6476, audio_clip_ref=None, emotion="正常", emotion_score=0.0))
    assert no_audio["audio_available"] is False
    assert no_audio["audio_url"] == "/api/screen/messages/6476/audio"
    assert no_audio["emotion"] == "正常"

    # pick_emotion_row：只在 亢奋/低落 中取偏离最高；忽略正常/未评估；平分取更新者
    rows = [
        related_row(1, ts=1000, emotion="亢奋", emotion_score=9.0),
        related_row(2, ts=2000, emotion="低落", emotion_score=7.0),
        related_row(3, ts=3000, emotion="亢奋", emotion_score=12.0),
        related_row(4, ts=4000, emotion="正常", emotion_score=30.0),
        related_row(5, ts=5000, emotion=None, emotion_score=40.0),
    ]
    picked = reviews.pick_emotion_row(rows)
    assert picked is not None and picked["message_id"] == 3
    tie = [
        related_row(10, ts=1000, emotion="亢奋", emotion_score=12.0),
        related_row(11, ts=2000, emotion="低落", emotion_score=12.0),
    ]
    assert reviews.pick_emotion_row(tie)["message_id"] == 11  # ts 新者优先
    assert reviews.pick_emotion_row([related_row(1, emotion="正常")]) is None
    assert reviews.pick_emotion_row([]) is None
    # emotion_score 缺失时回退 detail.deviation 参与比较
    fb = [
        related_row(20, ts=1000, emotion="亢奋", emotion_score=None, emotion_detail=make_emotion_detail(deviation=8.0)),
        related_row(21, ts=1000, emotion="亢奋", emotion_score=None, emotion_detail=make_emotion_detail(deviation=11.0)),
    ]
    assert reviews.pick_emotion_row(fb)["message_id"] == 21

    # clue_text：raw_text -> chair_summary -> 关联消息文本（最新）；都没有 -> ""
    row = clue_row("C-1")
    assert reviews.clue_text(row, {"raw_text": "原文"}, [related_row(1, text="消息")]) == "原文"
    assert reviews.clue_text(row, {"raw_text": "  "}, [related_row(1, text="消息")]) == "判级摘要"
    row2 = clue_row("C-1", chair_summary="")
    assert reviews.clue_text(row2, {"raw_text": ""}, [related_row(1, text="消息一"), related_row(2, text="消息二")]) == "消息一"
    assert reviews.clue_text(row2, None, []) == ""


# ---------- 4. GET /api/reviews（列表） ----------


def test_list_default_pending_sorted_and_item_fields(make_client) -> None:
    """§4.1：默认 pending/all、排序 ts DESC -> clue 优先 -> id DESC、字段完整。"""
    clue_rows = [
        clue_row("C-000010", ts=3000, level=2),
        clue_row("C-000009", ts=3000, level=1, risk_dir="escape"),
        clue_row("C-000008", ts=2000, level=2, chair_summary="", explain=make_explain(raw_text="")),
    ]
    emo_rows = [
        emotion_row(7054, ts=3000),
        emotion_row(7053, ts=3000, emotion="低落", emotion_score=6.2),
        linked_emotion_row(7052, ts=2000),
    ]
    db = FakeDB(
        rows=[
            clue_rows,
            emo_rows,
            [],  # C-000010 相关消息
            [],  # C-000009 相关消息
            [related_row(7008, ts=2500, text="关联消息文本", emotion_score=8.8)],  # C-000008 相关消息
        ]
    )
    resp = make_client(db).get("/api/reviews")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"items", "total", "limit", "offset"}
    assert body["total"] == 6
    assert body["limit"] == 50
    assert body["offset"] == 0
    assert [item["id"] for item in body["items"]] == [
        "C-000010",
        "C-000009",
        "7054",
        "7053",
        "C-000008",
        "7052",
    ]
    assert [item["kind"] for item in body["items"]] == ["clue", "clue", "emotion", "emotion", "clue", "emotion"]

    # 列表项字段严格按 §4.1（22 键）
    list_keys = {
        "kind", "id", "ts", "level", "emotion", "emotion_score", "risk_dir", "risk_label",
        "status", "status_label", "note", "reviewer", "reviewed_at", "room", "inmate_id",
        "inmate_name", "node_id", "text", "audio_available", "audio_url", "clue_id", "message_id",
    }
    for item in body["items"]:
        assert set(item) == list_keys, item

    first = body["items"][0]
    assert first["kind"] == "clue"
    assert first["id"] == "C-000010"
    assert first["clue_id"] == "C-000010"
    assert first["message_id"] is None
    assert first["ts"] == 3000
    assert first["level"] == 2
    assert first["emotion"] is None and first["emotion_score"] is None
    assert first["risk_dir"] == "assault" and first["risk_label"] == "伤人风险"
    assert first["status"] == "pending" and first["status_label"] == "待复核"
    assert (first["note"], first["reviewer"], first["reviewed_at"]) == (None, None, None)
    assert first["room"] == "07监室"
    assert first["inmate_id"] == "P-001" and first["inmate_name"] == "张某某"
    assert first["node_id"] == "cell-07-bed-01"
    assert first["text"] == "你等着我今天就杀了你。"
    assert first["audio_available"] is True
    assert first["audio_url"] == "/api/clues/C-000010/audio"

    # 普通线索 text 回退：raw_text 空、chair_summary 空 -> 关联消息文本；emotion 取偏离最高
    fallback = body["items"][4]
    assert fallback["id"] == "C-000008"
    assert fallback["text"] == "关联消息文本"
    assert fallback["emotion"] == "亢奋"
    assert fallback["emotion_score"] == 8.8

    # emotion 项：无关联线索 -> risk null；audio_url 指消息音频
    emo_no_clue = body["items"][2]
    assert emo_no_clue["kind"] == "emotion"
    assert emo_no_clue["id"] == "7054"
    assert emo_no_clue["message_id"] == 7054
    assert emo_no_clue["clue_id"] is None
    assert emo_no_clue["level"] == 3
    assert emo_no_clue["emotion"] == "亢奋" and emo_no_clue["emotion_score"] == 14.36
    assert emo_no_clue["risk_dir"] is None and emo_no_clue["risk_label"] is None
    assert emo_no_clue["text"] == "到了，我真没事，那我先去核名单好。"
    assert emo_no_clue["audio_available"] is True
    assert emo_no_clue["audio_url"] == "/api/screen/messages/7054/audio"
    assert emo_no_clue["room"] == "07监室" and emo_no_clue["inmate_id"] == "P-001"

    # emotion 项关联 L3 线索 -> risk_dir/risk_label/clue_id 取关联线索
    emo_l3 = body["items"][5]
    assert emo_l3["id"] == "7052"
    assert emo_l3["clue_id"] == "C-000827"
    assert emo_l3["risk_dir"] == "danger" and emo_l3["risk_label"] == "危险"
    assert emo_l3["audio_url"] == "/api/screen/messages/7052/audio"

    # 候选查询：先线索（§1.1 WHERE）再情绪（§1.2 WHERE），随后逐线索取相关消息
    fetches = _calls(db, "fetch_all")
    assert len(fetches) == 5
    assert "FROM core.clues c" in fetches[0][1] and "c.status <> 'suppressed' AND c.level IN (1, 2)" in fetches[0][1]
    assert "FROM public.message m" in fetches[1][1] and "m.emotion IN ('亢奋', '低落')" in fetches[1][1]
    for call in fetches[2:]:
        assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in call[1]
        assert call[2][-1] == 200


def test_list_emotion_audio_available_uses_event_clip(make_client) -> None:
    """emotion 的 audio_available 只看消息事件 clip_ref（无 clip -> false，不伪造）。"""
    rows = [
        emotion_row(7054, ts=2000, audio_clip_ref="BOX01/a.wav"),
        emotion_row(7053, ts=1000, audio_clip_ref=None),
    ]
    db = FakeDB(rows=[rows])
    body = make_client(db).get("/api/reviews?kind=emotion").json()
    assert [item["audio_available"] for item in body["items"]] == [True, False]
    assert [item["audio_url"] for item in body["items"]] == [
        "/api/screen/messages/7054/audio",
        "/api/screen/messages/7053/audio",
    ]
    # kind=emotion 不查线索表
    assert len(db.calls) == 1
    assert "FROM public.message m" in db.calls[0][1]


def test_list_status_kind_tag_filters_via_route(make_client) -> None:
    # status=confirmed&kind=emotion：关联 L3 线索已复核 -> 推 confirmed；不查线索表
    confirmed = linked_emotion_row(7052, linked_clue_grade_status="已复核", linked_clue_rr_decision=None)
    db = FakeDB(rows=[[confirmed, emotion_row(7054)]])
    body = make_client(db).get("/api/reviews?status=confirmed&kind=emotion").json()
    assert [item["id"] for item in body["items"]] == ["7052"]
    assert body["items"][0]["status"] == "confirmed" and body["items"][0]["status_label"] == "已确认"
    assert len(db.calls) == 1

    # kind=clue&status=pending：只查线索；仅 pending 进列表；关联消息查询 1 次
    pending_clue = clue_row("C-000010", ts=2000, level=1)
    reviewed_clue = clue_row("C-000009", ts=1000, level=2, grade_status="已复核")
    db2 = FakeDB(rows=[[pending_clue, reviewed_clue], []])
    body2 = make_client(db2).get("/api/reviews?kind=clue").json()
    assert [item["id"] for item in body2["items"]] == ["C-000010"]
    assert body2["total"] == 1
    assert len([c for c in db2.calls if c[0] == "fetch_all"]) == 2
    assert "FROM core.clues c" in db2.calls[0][1]
    assert "FROM message m" in db2.calls[1][1]

    # tag=L1&status=all&kind=all：只命中 L1 线索（情绪项无 l1 标签）
    l1 = clue_row("C-000010", ts=3000, level=1)
    l2 = clue_row("C-000009", ts=2000, level=2)
    db3 = FakeDB(rows=[[l1, l2], [emotion_row(7054)], []])
    body3 = make_client(db3).get("/api/reviews?tag=L1&status=all").json()
    assert [item["id"] for item in body3["items"]] == ["C-000010"]

    # tag=低落&status=all：只命中低落情绪；线索页为空 -> 不取相关消息
    db4 = FakeDB(rows=[[l1], [emotion_row(7054, emotion="亢奋"), emotion_row(7053, emotion="低落", ts=2000)]])
    body4 = make_client(db4).get("/api/reviews?tag=低落&status=all").json()
    assert [item["id"] for item in body4["items"]] == ["7053"]
    assert len(db4.calls) == 2

    # tag=亢奋&kind=clue：合法组合但无交集 -> 空；不取相关消息
    db5 = FakeDB(rows=[[l1]])
    body5 = make_client(db5).get("/api/reviews?tag=亢奋&kind=clue&status=all").json()
    assert body5["items"] == [] and body5["total"] == 0
    assert len(db5.calls) == 1

    # 默认 status=pending：已复核线索不进默认列表（grade_status=已复核 -> confirmed）
    db6 = FakeDB(rows=[[reviewed_clue], []])
    body6 = make_client(db6).get("/api/reviews?kind=clue").json()
    assert body6["items"] == [] and body6["total"] == 0


def test_list_status_all_and_recheck_false_positive(make_client) -> None:
    # review_record 优先：rr_decision 覆盖 grade_status
    rows = [
        clue_row("C-000004", ts=4000, rr_decision="false_positive", rr_note="误报", rr_reviewer="screen", rr_reviewed_at=4444),
        clue_row("C-000003", ts=3000, rr_decision="recheck"),
        clue_row("C-000002", ts=2000, grade_status="已复核", rr_decision="confirmed", rr_note="确认", rr_reviewer="900003", rr_reviewed_at=2222),
    ]
    db = FakeDB(rows=[rows, [], [], []])
    body = make_client(db).get("/api/reviews?kind=clue&status=all").json()
    assert [(item["id"], item["status"]) for item in body["items"]] == [
        ("C-000004", "false_positive"),
        ("C-000003", "recheck"),
        ("C-000002", "confirmed"),
    ]
    fp = body["items"][0]
    assert fp["status_label"] == "误报"
    assert (fp["note"], fp["reviewer"], fp["reviewed_at"]) == ("误报", "screen", 4444)
    assert body["items"][1]["status_label"] == "待复查"
    assert body["items"][2]["status_label"] == "已确认"
    assert body["items"][2]["note"] == "确认" and body["items"][2]["reviewer"] == "900003"

    # status=false_positive 过滤命中 review_record 的误报项
    db2 = FakeDB(rows=[rows, [], []])
    body2 = make_client(db2).get("/api/reviews?kind=clue&status=false_positive").json()
    assert [item["id"] for item in body2["items"]] == ["C-000004"]
    db3 = FakeDB(rows=[rows, []])
    body3 = make_client(db3).get("/api/reviews?kind=clue&status=recheck").json()
    assert [item["id"] for item in body3["items"]] == ["C-000003"]


def test_list_pagination_offset_limit_clamp(make_client) -> None:
    emo_rows = [emotion_row(7000 + index, ts=1000 + index * 1000) for index in range(5)]
    db = FakeDB(rows=[emo_rows])
    body = make_client(db).get("/api/reviews?kind=emotion&limit=2&offset=2").json()
    assert [item["id"] for item in body["items"]] == ["7002", "7001"]
    assert body["total"] == 5 and body["limit"] == 2 and body["offset"] == 2

    db2 = FakeDB(rows=[emo_rows])
    body2 = make_client(db2).get("/api/reviews?kind=emotion&limit=500").json()
    assert body2["limit"] == 200
    assert len(body2["items"]) == 5

    db3 = FakeDB(rows=[emo_rows])
    body3 = make_client(db3).get("/api/reviews?kind=emotion&offset=10").json()
    assert body3["items"] == [] and body3["total"] == 5 and body3["offset"] == 10

    db4 = FakeDB(rows=[emo_rows])
    body4 = make_client(db4).get("/api/reviews?kind=emotion&limit=1&offset=4").json()
    assert [item["id"] for item in body4["items"]] == ["7000"]


def test_list_area_cell_inmate_time_filters_via_route(make_client) -> None:
    emo_rows = [
        emotion_row(7003, ts=3000, area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        emotion_row(7002, ts=2000, area_id="A-02", cell_id="C-02", inmate_id="P-002"),
        emotion_row(7001, ts=1000, area_id="A-01", cell_id="C-01", inmate_id="P-001"),
    ]
    for query, expected in (
        ("area_id=A-01", ["7003", "7001"]),
        ("cell_id=C-02", ["7002"]),
        ("inmate_id=P-001", ["7003", "7001"]),
        ("area_id=A-01&cell_id=C-01&inmate_id=P-001", ["7003", "7001"]),
        ("from_ms=2000&to_ms=2000", ["7002"]),
        ("from_ms=1000&to_ms=3000", ["7003", "7002", "7001"]),
        ("from_ms=3001", []),
        ("to_ms=999", []),
    ):
        db = FakeDB(rows=[emo_rows])
        body = make_client(db).get("/api/reviews?kind=emotion&" + query).json()
        assert [item["id"] for item in body["items"]] == expected, query

    # clue 的 area/cell/inmate 过滤（device -> inmate 口径）
    clue_rows = [
        clue_row("C-000010", ts=3000, area_id="A-01", cell_id="C-01", inmate_id="P-001"),
        clue_row("C-000009", ts=2000, area_id="A-02", cell_id="C-02", inmate_id="P-002"),
    ]
    db = FakeDB(rows=[clue_rows, []])
    body = make_client(db).get("/api/reviews?kind=clue&area_id=A-01").json()
    assert [item["id"] for item in body["items"]] == ["C-000010"]
    db2 = FakeDB(rows=[clue_rows, []])
    body2 = make_client(db2).get("/api/reviews?kind=clue&inmate_id=P-002").json()
    assert [item["id"] for item in body2["items"]] == ["C-000009"]


def test_list_empty_and_invalid_params_400_no_db(make_client) -> None:
    db = FakeDB(rows=[[], []])
    body = make_client(db).get("/api/reviews").json()
    assert body == {"items": [], "total": 0, "limit": 50, "offset": 0}
    assert len(db.calls) == 2

    db2 = FakeDB(rows=[[], []])
    body2 = make_client(db2).get("/api/reviews?status=confirmed").json()
    assert body2["items"] == [] and body2["total"] == 0

    bad_queries = [
        "status=bogus",
        "status=reviewed",
        "kind=bogus",
        "tag=l3",
        "tag=anxious",
        "from_ms=abc",
        "to_ms=1.5",
        "limit=0",
        "limit=-1",
        "limit=abc",
        "offset=-1",
        "offset=abc",
    ]
    for query in bad_queries:
        bad_db = FakeDB()
        resp = make_client(bad_db).get("/api/reviews?" + query)
        assert resp.status_code == 400, query
        assert _error(resp.json())[0] == "E_INVALID_PAYLOAD", query
        assert bad_db.calls == [], query



def test_legacy_review_fields_fallback_and_record_precedence(make_client) -> None:
    """兼容旧 /api/clues/{id}/review：无 review_record 时线索回退 reviewed_by/at/review_result；有记录时记录优先。"""
    legacy = clue_row("C-000826", ts=3000, level=2, grade_status="已复核", review_result="已复核", reviewed_by="screen", reviewed_at=111)
    legacy_note = clue_row("C-000827", ts=2000, level=2, grade_status="关闭", review_result="旧备注", reviewed_by="900003", reviewed_at=222)
    recorded = clue_row(
        "C-000824", ts=1000, level=2, grade_status="已复核",
        review_result="旧结果", reviewed_by="old", reviewed_at=111,
        rr_decision="confirmed", rr_note="新备注", rr_reviewer="screen", rr_reviewed_at=333,
    )
    db = FakeDB(rows=[[legacy, legacy_note, recorded], [], [], []])
    body = make_client(db).get("/api/reviews?kind=clue&status=all").json()
    by_id = {item["id"]: item for item in body["items"]}
    # 旧已复核：状态词 review_result 不当作备注；reviewer/reviewed_at 回退旧字段
    assert by_id["C-000826"]["status"] == "confirmed" and by_id["C-000826"]["status_label"] == "已确认"
    assert by_id["C-000826"]["reviewer"] == "screen"
    assert by_id["C-000826"]["reviewed_at"] == 111
    assert by_id["C-000826"]["note"] is None
    # 旧关闭 + 自定义 review_result -> note 保留
    assert by_id["C-000827"]["status"] == "false_positive"
    assert by_id["C-000827"]["note"] == "旧备注"
    assert by_id["C-000827"]["reviewer"] == "900003"
    assert by_id["C-000827"]["reviewed_at"] == 222
    # 有 review_record -> note/reviewer/reviewed_at 全部取记录（忽略旧字段）
    assert by_id["C-000824"]["note"] == "新备注"
    assert by_id["C-000824"]["reviewer"] == "screen"
    assert by_id["C-000824"]["reviewed_at"] == 333

    detail = make_client(FakeDB(rows=[[legacy], []])).get("/api/reviews/clue/C-000826").json()
    assert detail["review"] == {
        "status": "confirmed",
        "status_label": "已确认",
        "decision": None,
        "note": None,
        "reviewer": "screen",
        "reviewed_at": 111,
    }

    # 情绪项无旧字段：无 review_record 时 reviewer/note/reviewed_at 恒 null（不受关联线索旧字段影响）
    emo = linked_emotion_row(7052, linked_clue_grade_status="已复核")
    body2 = make_client(FakeDB(rows=[[emo]])).get("/api/reviews?kind=emotion&status=confirmed").json()
    assert body2["items"][0]["status"] == "confirmed"
    assert body2["items"][0]["note"] is None and body2["items"][0]["reviewer"] is None
    assert body2["items"][0]["reviewed_at"] is None


# ---------- 5. GET /api/reviews/{kind}/{id}（详情） ----------


def test_detail_clue_merged_card_full(make_client) -> None:
    """§4.2 clue 详情（合并卡）：相关消息=merged_from 成员、emotion 取偏离最高、AI/push/audio。"""
    merged_explain = make_explain(
        raw_text="流程没变，时间到了。；自然成别急着一时半会儿就在熬不住了",
        grade="L2",
        risk_dirs=["assault"],
        reason_standard="第一人称/现场直接人身威胁",
        evidence_quote="弄死他",
        context={"merged_from": ["SIM-1", "SIM-2"]},
    )
    clue = clue_row(
        "C-000704",
        ts=5000,
        level=2,
        risk_dir="assault",
        explain=merged_explain,
        audio_ref="BOX01/20261220/172540_001.wav",
        push_status="pending",
    )
    # 真实四种情绪：6479 低落 6.0；6478 亢奋 16.5（最高）；6477 亢奋 10.0；6476 正常；6475 无情绪
    related = [
        related_row(6479, ts=5000, emotion="低落", emotion_score=6.0, emotion_detail=make_emotion_detail(deviation=6.0, confidence=40.0, primary="悲伤", level="warn"), audio_clip_ref="a5.wav"),
        related_row(6478, ts=4990, emotion="亢奋", emotion_score=16.5, emotion_detail=make_emotion_detail(deviation=16.5, confidence=61.2, primary="愤怒", level="alarm"), audio_clip_ref="a4.wav"),
        related_row(6477, ts=4980, emotion="亢奋", emotion_score=10.0, audio_clip_ref=None),
        related_row(6476, ts=4970, emotion="正常", emotion_score=0.0, emotion_detail=None, audio_clip_ref="a2.wav"),
        related_row(6475, ts=4960, emotion=None, emotion_score=None, emotion_detail=None, audio_clip_ref=None),
    ]
    db = FakeDB(rows=[[clue], related])
    resp = make_client(db).get("/api/reviews/clue/C-000704")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert set(detail) == {
        "kind", "id", "ts", "room", "inmate_id", "inmate_name", "node_id",
        "transcript", "messages", "audio", "emotion", "clue", "ai", "review", "push",
    }
    assert detail["kind"] == "clue" and detail["id"] == "C-000704"
    assert detail["ts"] == 5000
    assert detail["room"] == "07监室"
    assert detail["inmate_id"] == "P-001" and detail["inmate_name"] == "张某某"
    assert detail["node_id"] == "cell-07-bed-01"
    assert detail["transcript"].startswith("流程没变，时间到了。")

    # messages：与 /api/screen/messages?clue_id= 一致（ts DESC），字段严格按 §4.2
    assert [item["message_id"] for item in detail["messages"]] == [6479, 6478, 6477, 6476, 6475]
    msg_keys = {"message_id", "ts", "text", "level", "emotion", "emotion_score", "audio_available", "audio_url"}
    for item in detail["messages"]:
        assert set(item) == msg_keys, item
    assert detail["messages"][0]["ts"] == 5000
    assert detail["messages"][0]["audio_available"] is True
    assert detail["messages"][0]["audio_url"] == "/api/screen/messages/6479/audio"
    assert detail["messages"][3]["audio_available"] is True
    assert detail["messages"][4]["audio_available"] is False
    assert detail["messages"][4]["emotion"] is None and detail["messages"][4]["emotion_score"] is None

    # audio：clue 用 /api/clues/{id}/audio；available 按 AUDIO_REF_SQL 结果；duration_ms 恒 null
    assert detail["audio"] == {
        "available": True,
        "url": "/api/clues/C-000704/audio",
        "duration_ms": None,
    }

    # emotion：关联消息中偏离最高的一条（6478 亢奋 16.5）
    assert detail["emotion"] == {
        "message_id": 6478,
        "label": "亢奋",
        "deviation": 16.5,
        "level": "alarm",
        "primary": "愤怒",
        "evidence": ["音高显著升高", "音量显著升高", "语调升高"],
        "dims": make_emotion_detail()["dims"],
        "confidence": 61.2,
        "thresholds": {"warn": 5.0, "alarm": 7.0},
    }

    # clue 块
    assert detail["clue"] == {
        "clue_id": "C-000704",
        "level": 2,
        "risk_dir": "assault",
        "risk_label": "伤人风险",
        "risk_dirs": ["assault"],
        "risk_labels": ["伤人风险"],
        "reason_standard": "第一人称/现场直接人身威胁",
        "evidence_quote": "弄死他",
        "chair_summary": "判级摘要",
        "grade_status": "待复核",
        "review_status": "pending",
        "review_status_label": "待复核",
        "push_status": "pending",
    }
    # ai 完整映射
    assert detail["ai"]["available"] is True
    assert detail["ai"]["semantic"]["label"] == "real_risk"
    assert detail["ai"]["semantic"]["label_zh"] == "实时风险"
    assert detail["ai"]["committee"]["model"] == "qwen3-4b-awq"
    assert detail["ai"]["annotation"]["status"] == "ready"
    # review / push
    assert detail["review"] == {
        "status": "pending",
        "status_label": "待复核",
        "decision": None,
        "note": None,
        "reviewer": None,
        "reviewed_at": None,
    }
    assert detail["push"] == {"status": "pending"}

    # 相关消息查询：合并卡只按 merged_from（+event_ids）解析，排除 source='clue'
    related_call = _calls(db, "fetch_all")[1]
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in related_call[1]
    assert "m.source_id = ANY(%s)" in related_call[1]
    assert "EXISTS (SELECT 1 FROM core.events e" in related_call[1]
    assert related_call[2] == [["SIM-1", "SIM-2"], ["SIM-1", "SIM-2"], 200]


def test_detail_clue_l3_and_ai_failed(make_client) -> None:
    """clue 详情允许非 suppressed 的 L3（误报后可复看）；AI 批注 failed 也如实映射。"""
    explain = linked_emotion_row()["linked_clue_explain"]
    clue = clue_row(
        "C-000827",
        ts=6000,
        level=3,
        risk_dir="danger",
        explain=explain,
        audio_ref="BOX01/20261221/160108_001.wav",
        push_status=None,
    )
    rel = related_row(
        7052,
        ts=6000,
        text="哎，这两天睡不好，什么都不想干，哎，说了也没用。",
        level=3,
        emotion="亢奋",
        emotion_score=14.36,
        emotion_detail=make_emotion_detail(),
        audio_clip_ref="BOX01/20261221/160108_001.wav",
    )
    db = FakeDB(rows=[[clue], [rel]])
    detail = make_client(db).get("/api/reviews/clue/C-000827").json()
    assert detail["clue"]["level"] == 3
    assert detail["clue"]["grade_status"] == "待复核"
    assert detail["clue"]["push_status"] is None
    assert detail["push"] is None
    assert detail["audio"]["available"] is True
    assert detail["emotion"]["message_id"] == 7052
    assert detail["emotion"]["deviation"] == 14.36
    ai = detail["ai"]
    assert ai["available"] is True
    assert ai["semantic"]["label"] == "uncertain" and ai["semantic"]["label_zh"] == "不确定"
    assert ai["committee"]["label"] == "real_risk" and ai["committee"]["label_zh"] == "实时风险"
    assert ai["annotation"] == {
        "status": "failed",
        "valid": False,
        "model": "qwen2.5-7b-instruct-awq",
        "reason": "",
        "plan": "",
        "measures": [],
        "level_hint": None,
    }

    # 无音频线索：audio.available=false，URL 仍返回；无 AI 时 ai=null（不伪造）
    no_audio = clue_row(
        "C-000704",
        level=2,
        explain={"raw_text": "流程没变", "semantic": None, "committee": None, "reason_standard": "标准", "evidence_quote": ""},
        audio_ref=None,
        push_status=None,
    )
    db2 = FakeDB(rows=[[no_audio], []])
    detail2 = make_client(db2).get("/api/reviews/clue/C-000704").json()
    assert detail2["audio"] == {"available": False, "url": "/api/clues/C-000704/audio", "duration_ms": None}
    assert detail2["ai"] is None
    assert detail2["emotion"] is None
    assert detail2["messages"] == []
    assert detail2["clue"]["evidence_quote"] == ""
    assert detail2["push"] is None


def test_detail_clue_transcript_fallbacks(make_client) -> None:
    # raw_text 空、chair_summary 有 -> 用 chair_summary
    clue = clue_row("C-000900", explain=make_explain(raw_text=""), chair_summary="判级摘要文本")
    db = FakeDB(rows=[[clue], [related_row(1, text="消息文本")]])
    detail = make_client(db).get("/api/reviews/clue/C-000900").json()
    assert detail["transcript"] == "判级摘要文本"
    assert detail["messages"][0]["text"] == "消息文本"

    # raw_text 与 chair_summary 都空 -> 用关联消息文本（最新一条）
    clue2 = clue_row("C-000901", explain=make_explain(raw_text=""), chair_summary="")
    db2 = FakeDB(rows=[[clue2], [related_row(2, ts=2000, text="最新消息"), related_row(1, ts=1000, text="更早消息")]])
    detail2 = make_client(db2).get("/api/reviews/clue/C-000901").json()
    assert detail2["transcript"] == "最新消息"

    # 都没有 -> 空串（不伪造）
    clue3 = clue_row("C-000902", explain=make_explain(raw_text=""), chair_summary="")
    db3 = FakeDB(rows=[[clue3], []])
    detail3 = make_client(db3).get("/api/reviews/clue/C-000902").json()
    assert detail3["transcript"] == ""


def test_detail_clue_404_and_invalid_kind(make_client) -> None:
    # 不存在
    db = FakeDB(rows=[[]])
    resp = make_client(db).get("/api/reviews/clue/C-999999")
    assert resp.status_code == 404
    assert _error(resp.json())[0] == "E_NOT_FOUND"
    assert len(db.calls) == 1
    # suppressed -> 404（不查询相关消息）
    db2 = FakeDB(rows=[[clue_row("C-000011", clue_status="suppressed")]])
    resp2 = make_client(db2).get("/api/reviews/clue/C-000011")
    assert resp2.status_code == 404
    assert _error(resp2.json())[0] == "E_NOT_FOUND"
    assert len(db2.calls) == 1
    # 非法 kind -> 400，不查库
    db3 = FakeDB()
    resp3 = make_client(db3).get("/api/reviews/bogus/C-000001")
    assert resp3.status_code == 400
    assert _error(resp3.json())[0] == "E_INVALID_PAYLOAD"
    assert db3.calls == []


def test_detail_emotion_no_clue(make_client) -> None:
    """§4.2 emotion 详情（无线索）：clue=null、ai=null、push=null、messages=自身。"""
    row = emotion_row(7054, ts=7000)
    db = FakeDB(rows=[[row]])
    resp = make_client(db).get("/api/reviews/emotion/7054")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert set(detail) == {
        "kind", "id", "ts", "room", "inmate_id", "inmate_name", "node_id",
        "transcript", "messages", "audio", "emotion", "clue", "ai", "review", "push",
    }
    assert detail["kind"] == "emotion" and detail["id"] == "7054"
    assert detail["ts"] == 7000
    assert detail["room"] == "07监室"
    assert detail["inmate_id"] == "P-001" and detail["inmate_name"] == "张某某"
    assert detail["node_id"] == "cell-07-bed-01"
    assert detail["transcript"] == "到了，我真没事，那我先去核名单好。"
    assert detail["messages"] == [{
        "message_id": 7054,
        "ts": 7000,
        "text": "到了，我真没事，那我先去核名单好。",
        "level": 3,
        "emotion": "亢奋",
        "emotion_score": 14.36,
        "audio_available": True,
        "audio_url": "/api/screen/messages/7054/audio",
    }]
    assert detail["audio"] == {
        "available": True,
        "url": "/api/screen/messages/7054/audio",
        "duration_ms": None,
    }
    assert detail["emotion"]["message_id"] == 7054
    assert detail["emotion"]["label"] == "亢奋"
    assert detail["emotion"]["deviation"] == 14.36
    assert detail["emotion"]["confidence"] == 58.5
    assert detail["clue"] is None
    assert detail["ai"] is None
    assert detail["review"] == {
        "status": "pending",
        "status_label": "待复核",
        "decision": None,
        "note": None,
        "reviewer": None,
        "reviewed_at": None,
    }
    assert detail["push"] is None

    # 无事件 clip：audio.available=false，messages[0].audio_available=false（不伪造）
    row2 = emotion_row(7053, ts=6000, audio_clip_ref=None, audio_duration_ms=None)
    detail2 = make_client(FakeDB(rows=[[row2]])).get("/api/reviews/emotion/7053").json()
    assert detail2["audio"]["available"] is False
    assert detail2["messages"][0]["audio_available"] is False


def test_detail_emotion_linked_l3_clue_and_ai(make_client) -> None:
    """emotion 详情关联 L3 线索：clue 块 + AI 取关联线索 explain；push 恒 null。"""
    row = linked_emotion_row(7052)
    db = FakeDB(rows=[[row]])
    resp = make_client(db).get("/api/reviews/emotion/7052")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["kind"] == "emotion" and detail["id"] == "7052"
    assert detail["transcript"] == "哎，这两天睡不好，什么都不想干，哎，说了也没用。"
    assert len(detail["messages"]) == 1 and detail["messages"][0]["message_id"] == 7052
    assert detail["audio"] == {
        "available": True,
        "url": "/api/screen/messages/7052/audio",
        "duration_ms": None,
    }
    assert detail["emotion"]["message_id"] == 7052
    assert detail["emotion"]["label"] == "亢奋"
    assert detail["emotion"]["deviation"] == 14.36
    assert detail["emotion"]["level"] == "alarm"
    assert detail["emotion"]["thresholds"] == {"warn": 5.0, "alarm": 7.0}
    assert detail["clue"] == {
        "clue_id": "C-000827",
        "level": 3,
        "risk_dir": "danger",
        "risk_label": "危险",
        "risk_dirs": ["danger"],
        "risk_labels": ["危险"],
        "reason_standard": "现场危险事件",
        "evidence_quote": "哎，这两天睡不好，什么都不想干",
        "chair_summary": "现场危险事件",
        "grade_status": "待复核",
        "review_status": "pending",
        "review_status_label": "待复核",
        "push_status": None,
    }
    # AI 取关联 L3 线索的 explain（C-000827 形态：semantic uncertain + 批注 failed）
    ai = detail["ai"]
    assert ai["available"] is True
    assert ai["semantic"]["label"] == "uncertain"
    assert ai["committee"]["label"] == "real_risk"
    assert ai["annotation"]["status"] == "failed"
    # emotion 项 push 恒 null（即使 clue 块带 push_status）
    assert detail["push"] is None
    assert detail["review"]["status"] == "pending"


def test_detail_emotion_effective_status_and_review_fields(make_client) -> None:
    # 关联 L3 线索已关闭、无 emotion review_record -> false_positive（decision 仍 null）
    closed = linked_emotion_row(linked_clue_grade_status="关闭")
    detail = make_client(FakeDB(rows=[[closed]])).get("/api/reviews/emotion/7052").json()
    assert detail["review"] == {
        "status": "false_positive",
        "status_label": "误报",
        "decision": None,
        "note": None,
        "reviewer": None,
        "reviewed_at": None,
    }
    assert detail["clue"]["grade_status"] == "关闭"
    assert detail["clue"]["review_status"] == "false_positive"
    assert detail["clue"]["review_status_label"] == "误报"

    # 关联 L3 线索已复核、无 emotion review_record -> confirmed
    reviewed = linked_emotion_row(linked_clue_grade_status="已复核")
    detail2 = make_client(FakeDB(rows=[[reviewed]])).get("/api/reviews/emotion/7052").json()
    assert detail2["review"]["status"] == "confirmed"
    assert detail2["review"]["decision"] is None
    assert detail2["clue"]["review_status"] == "confirmed"

    # 有 emotion review_record -> 覆盖；note/reviewer/reviewed_at 来自 emotion 记录
    recorded = linked_emotion_row(
        rr_decision="confirmed", rr_note="确认备注", rr_reviewer="screen", rr_reviewed_at=1234,
    )
    detail3 = make_client(FakeDB(rows=[[recorded]])).get("/api/reviews/emotion/7052").json()
    assert detail3["review"] == {
        "status": "confirmed",
        "status_label": "已确认",
        "decision": "confirmed",
        "note": "确认备注",
        "reviewer": "screen",
        "reviewed_at": 1234,
    }
    # 关联线索自身有 review_record（如 clue 级 recheck）时 clue.review_status 取线索记录
    clue_recheck = linked_emotion_row(linked_clue_rr_decision="recheck", linked_clue_grade_status="待复核")
    detail4 = make_client(FakeDB(rows=[[clue_recheck]])).get("/api/reviews/emotion/7052").json()
    assert detail4["review"]["status"] == "pending"
    assert detail4["clue"]["review_status"] == "recheck"
    assert detail4["clue"]["review_status_label"] == "待复查"


def test_detail_emotion_404_and_invalid_kind(make_client) -> None:
    def _get(row: Any, path: str = "/api/reviews/emotion/7052") -> Tuple[int, Dict[str, Any], FakeDB]:
        db = FakeDB(rows=[[row]] if row is not None else [[]])
        resp = make_client(db).get(path)
        return resp.status_code, resp.json(), db

    # 不存在
    status, body, db = _get(None)
    assert status == 404 and _error(body)[0] == "E_NOT_FOUND"
    assert len(db.calls) == 1
    # 情绪非亢奋/低落 -> 不符合 §1.2 -> 404
    for row in (
        emotion_row(7054, emotion="正常"),
        emotion_row(7054, emotion="未评估"),
        emotion_row(7054, emotion=None),
    ):
        status, body, _ = _get(row)
        assert status == 404 and _error(body)[0] == "E_NOT_FOUND"
    # 关联 L1/L2 线索 -> 由线索项覆盖，不是情绪复核项 -> 404
    for level in (1, 2):
        row = linked_emotion_row(linked_clue_level=level, linked_clue_grade_status="待复核")
        status, body, _ = _get(row)
        assert status == 404 and _error(body)[0] == "E_NOT_FOUND", level
    # 关联 suppressed 线索（含 L3 suppressed / 合并卡 suppressed 成员）-> 404
    for row in (
        linked_emotion_row(linked_clue_status="suppressed"),
        linked_emotion_row(linked_clue_level=2, linked_clue_status="suppressed"),
        emotion_row(6475, clue_id="C-000699", linked_clue_id="C-000699", linked_clue_level=2, linked_clue_status="suppressed"),
    ):
        status, body, _ = _get(row)
        assert status == 404 and _error(body)[0] == "E_NOT_FOUND"
    # 悬挂 clue_id（关联线索缺失）按无 clue 处理 -> 200
    dangling = emotion_row(7054, clue_id="C-MISSING", linked_clue_id=None)
    status, body, _ = _get(dangling, "/api/reviews/emotion/7054")
    assert status == 200 and body["clue"] is None and body["ai"] is None

    # id 非数字 / 0 -> 404，且不查库
    for bad_id in ("abc", "0", "-5", "7054.0"):
        db_bad = FakeDB()
        resp = make_client(db_bad).get("/api/reviews/emotion/" + bad_id)
        assert resp.status_code == 404, bad_id
        assert _error(resp.json())[0] == "E_NOT_FOUND"
        assert db_bad.calls == []
    # 非法 kind -> 400，不查库
    db_kind = FakeDB()
    resp = make_client(db_kind).get("/api/reviews/bogus/7054")
    assert resp.status_code == 400 and _error(resp.json())[0] == "E_INVALID_PAYLOAD"
    assert db_kind.calls == []


# ---------- 6. POST /api/reviews/{kind}/{id}/review（动作副作用） ----------


def _audit_of(db: FakeDB) -> Tuple[Tuple[str, Any], Dict[str, Any]]:
    rows = _exec_with(db, "INSERT INTO audit_log")
    assert len(rows) == 1, rows
    sql, params = rows[0]
    return (sql, params), json.loads(params[4])


def test_post_clue_confirmed_acks_pushes(make_client) -> None:
    """clue 确认：已复核 + review_result + 签收 pending 推送 + 记录/审计；等级不变。"""
    initial = clue_row("C-000824", ts=3000, level=2, push_status="pending")
    updated = clue_row(
        "C-000824", ts=3000, level=2, grade_status="已复核", push_status="acked",
        rr_decision="confirmed", rr_note="确认维持", rr_reviewer="screen", rr_reviewed_at=8888, rr_prev_level=2,
    )
    db = FakeDB(
        rows=[[initial], [{"push_id": "PUSH-1"}], [updated], []],
        ones=[None],
    )
    resp = make_client(db).post("/api/reviews/clue/C-000824/review", json={"decision": "confirmed", "note": " 确认维持 "})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"ok", "item"}
    assert body["ok"] is True
    item = body["item"]
    assert item["kind"] == "clue" and item["id"] == "C-000824"
    assert item["clue"]["grade_status"] == "已复核"
    assert item["clue"]["review_status"] == "confirmed"
    assert item["clue"]["review_status_label"] == "已确认"
    assert item["push"] == {"status": "acked"}
    assert item["review"] == {
        "status": "confirmed",
        "status_label": "已确认",
        "decision": "confirmed",
        "note": "确认维持",
        "reviewer": "screen",
        "reviewed_at": 8888,
    }
    assert item["messages"] == []

    # 1) core.clues 更新（note 去空白；等级不变，无 level 列）
    clue_updates = _exec_with(db, "UPDATE core.clues")
    assert len(clue_updates) == 1
    sql, params = clue_updates[0]
    assert "grade_status = %s" in sql and "review_result = %s" in sql
    assert "reviewed_by = %s" in sql and "reviewed_at = %s" in sql
    assert "level" not in sql
    moment = params[3]
    assert isinstance(moment, int) and moment > 0
    assert params == ("已复核", "确认维持", "screen", moment, "C-000824")

    # 2) ack_clue_pushes：pending/escalated -> core.acks + pushes acked + verdict acked
    push_queries = [c for c in _calls(db, "fetch_all") if "SELECT push_id FROM core.pushes" in c[1]]
    assert len(push_queries) == 1
    assert "status IN ('pending','escalated')" in push_queries[0][1]
    assert push_queries[0][2] == ("C-000824",)
    acks = _exec_with(db, "INSERT INTO core.acks")
    assert len(acks) == 1
    assert "action" not in acks[0][1] and acks[0][1] == ("PUSH-1", "screen", "确认维持", moment)
    assert "'accept'" in acks[0][0]
    acked = _exec_with(db, "UPDATE core.pushes SET status='acked'")
    assert len(acked) == 1 and acked[0][1] == (moment, "screen", "PUSH-1")
    verdict = _exec_with(db, "UPDATE public.verdict SET acked = TRUE")
    assert len(verdict) == 1 and verdict[0][1] == ("C-000824",)

    # 3) review_record upsert（prev_level=本次前等级 2）
    rr_rows = _exec_with(db, "INSERT INTO public.review_record")
    assert len(rr_rows) == 1
    rr_sql, rr_params = rr_rows[0]
    assert "ON CONFLICT (item_type, item_id) DO UPDATE SET" in rr_sql
    assert "created_at" in rr_sql and "prev_level" in rr_sql
    assert rr_params == ("clue", "C-000824", "confirmed", "确认维持", "screen", moment, moment, 2)

    # 4) audit_log：review.clue / target=clue_id / detail 六字段
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.clue", "C-000824")
    assert isinstance(audit_params[0], int)
    assert detail == {
        "decision": "confirmed",
        "note": "确认维持",
        "prev_level": 2,
        "new_level": 2,
        "pushes_withdrawn": 0,
        "related_messages": 0,
    }
    # 确认不降级消息 / 不撤回推送
    assert _exec_with(db, "UPDATE public.message") == []
    assert _exec_with(db, "status = 'withdrawn'") == []


def test_post_clue_confirmed_default_result_without_note(make_client) -> None:
    initial = clue_row("C-000825", ts=3000, level=2)
    updated = clue_row(
        "C-000825", ts=3000, level=2, grade_status="已复核",
        rr_decision="confirmed", rr_note=None, rr_reviewer="screen", rr_reviewed_at=10, rr_prev_level=2,
    )
    db = FakeDB(rows=[[initial], [], [updated], []])
    body = make_client(db).post("/api/reviews/clue/C-000825/review", json={"decision": "confirmed"}).json()
    assert body["ok"] is True
    assert body["item"]["review"]["note"] is None
    (_, params) = _exec_with(db, "UPDATE core.clues")[0]
    assert params[1] == "确认"
    assert _exec_with(db, "INSERT INTO public.review_record")[0][1][3] is None
    _, detail = _audit_of(db)
    assert detail["note"] is None and detail["prev_level"] == 2 and detail["new_level"] == 2


def test_post_clue_false_positive_merged_downgrades_and_withdraws(make_client) -> None:
    """clue 误报（合并卡）：关闭 + level=3 + merged_from 成员+直接触发句 level=3 + 推送 withdrawn + 记录/审计。"""
    merged_explain = make_explain(
        raw_text="流程没变，时间到了。；自然成别急着一时半会儿就在熬不住了",
        context={"merged_from": ["SIM-1", "SIM-2"]},
    )
    initial = clue_row("C-000704", ts=5000, level=2, explain=merged_explain, push_status="pending")
    updated = clue_row(
        "C-000704", ts=5000, level=3, explain=merged_explain, grade_status="关闭", push_status="withdrawn",
        rr_decision="false_positive", rr_note="误报关闭", rr_reviewer="screen", rr_reviewed_at=7777, rr_prev_level=2,
    )
    related = [related_row(6475), related_row(6476)]
    # 降级集合含直接触发句 6474（m.clue_id=C-000704，但不在 merged_from）；可见相关消息仍只有 6475/6476
    db = FakeDB(rows=[[initial], [{"message_id": 6474}, {"message_id": 6475}, {"message_id": 6476}], [updated], related])
    resp = make_client(db).post("/api/reviews/clue/C-000704/review", json={"decision": "false_positive", "note": "误报关闭"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert set(body["item"]) == {
        "kind", "id", "ts", "room", "inmate_id", "inmate_name", "node_id",
        "transcript", "messages", "audio", "emotion", "clue", "ai", "review", "push",
    }
    item = body["item"]
    assert item["clue"]["level"] == 3
    assert item["clue"]["grade_status"] == "关闭"
    assert item["clue"]["review_status"] == "false_positive"
    assert item["clue"]["review_status_label"] == "误报"
    assert item["clue"]["push_status"] == "withdrawn"
    assert item["push"] == {"status": "withdrawn"}
    assert item["review"]["status"] == "false_positive"
    assert item["review"]["decision"] == "false_positive"
    assert item["review"]["note"] == "误报关闭"
    assert [m["message_id"] for m in item["messages"]] == [6475, 6476]

    # 1) core.clues：grade_status=关闭 + review_result + level=3
    clue_updates = _exec_with(db, "UPDATE core.clues")
    assert len(clue_updates) == 1
    sql, params = clue_updates[0]
    assert "level = %s" in sql
    moment = params[3]
    assert params == ("关闭", "误报关闭", "screen", moment, 3, "C-000704")

    # 2) 相关消息 id：合并卡 = merged_from 可见消息 ∪ 全部 m.clue_id=clue_id（直接触发句 6474 + 摘要）
    id_queries = [c for c in _calls(db, "fetch_all") if "SELECT m.message_id FROM public.message m WHERE (" in c[1]]
    assert len(id_queries) == 1
    id_sql, id_params = id_queries[0][1], id_queries[0][2]
    assert "OR (m.clue_id = %s)" in id_sql
    assert "m.source = 'clue')" not in id_sql  # 不再只限 source='clue' 摘要
    assert "m.source IS DISTINCT FROM 'clue'" in id_sql
    assert "EXISTS (SELECT 1 FROM core.events e" in id_sql
    assert id_sql.count("%s") == 3
    assert id_params == [["SIM-1", "SIM-2"], ["SIM-1", "SIM-2"], "C-000704"]

    # 3) 相关消息 level=3（6474 触发句 + 6475/6476 成员）
    msg_updates = _exec_with(db, "UPDATE public.message SET level")
    assert len(msg_updates) == 1
    assert msg_updates[0][1] == (3, [6474, 6475, 6476])
    assert "message_id = ANY(%s::bigint[])" in msg_updates[0][0]

    # 4) 未签收推送 pending/escalated -> withdrawn（不写 ack）
    withdraws = _exec_with(db, "status = 'withdrawn'")
    assert len(withdraws) == 1
    assert "status IN ('pending', 'escalated')" in withdraws[0][0]
    assert withdraws[0][1] == ("C-000704",)
    assert _exec_with(db, "INSERT INTO core.acks") == []
    assert _exec_with(db, "UPDATE core.pushes SET status='acked'") == []

    # 5) review_record：prev_level=2；6) audit
    assert _exec_with(db, "INSERT INTO public.review_record")[0][1] == (
        "clue", "C-000704", "false_positive", "误报关闭", "screen", moment, moment, 2,
    )
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.clue", "C-000704")
    assert detail == {
        "decision": "false_positive",
        "note": "误报关闭",
        "prev_level": 2,
        "new_level": 3,
        "pushes_withdrawn": 1,
        "related_messages": 3,
    }


def test_post_clue_false_positive_plain_union_and_defaults(make_client) -> None:
    """clue 误报（普通线索）：相关消息并集 = _clue_related_where ∪ 全部 m.clue_id=clue_id。"""
    initial = clue_row("C-000388", ts=2000, level=1, explain=make_explain(), push_status="pending")
    updated = clue_row(
        "C-000388", ts=2000, level=3, grade_status="关闭", push_status="withdrawn",
        rr_decision="false_positive", rr_note=None, rr_reviewer="screen", rr_reviewed_at=5555, rr_prev_level=1,
    )
    db = FakeDB(rows=[[initial], [{"message_id": 5836}], [updated], []])
    body = make_client(db).post("/api/reviews/clue/C-000388/review", json={"decision": "false_positive"}).json()
    assert body["ok"] is True
    item = body["item"]
    assert item["clue"]["level"] == 3
    assert item["clue"]["grade_status"] == "关闭"
    assert item["push"] == {"status": "withdrawn"}
    assert item["review"]["note"] is None

    id_queries = [c for c in _calls(db, "fetch_all") if "SELECT m.message_id FROM public.message m WHERE (" in c[1]]
    assert len(id_queries) == 1
    id_sql, id_params = id_queries[0][1], id_queries[0][2]
    assert "OR (m.clue_id = %s)" in id_sql
    assert "m.source = 'clue')" not in id_sql
    assert id_params == ["C-000388", "C-000388"]
    assert _exec_with(db, "UPDATE public.message SET level")[0][1] == (3, [5836])
    clue_params = _exec_with(db, "UPDATE core.clues")[0][1]
    assert clue_params[0] == "关闭" and clue_params[1] == "误报" and clue_params[4] == 3 and clue_params[5] == "C-000388"
    assert _exec_with(db, "INSERT INTO public.review_record")[0][1][3] is None
    assert _exec_with(db, "status = 'withdrawn'")[0][1] == ("C-000388",)
    (_, audit_params), detail = _audit_of(db)
    assert detail == {
        "decision": "false_positive",
        "note": None,
        "prev_level": 1,
        "new_level": 3,
        "pushes_withdrawn": 1,
        "related_messages": 1,
    }


def test_post_clue_recheck_no_level_or_push_changes(make_client) -> None:
    initial = clue_row("C-000825", ts=3000, level=2, push_status="pending")
    updated = clue_row(
        "C-000825", ts=3000, level=2, grade_status="待复核", push_status="pending",
        rr_decision="recheck", rr_note="再核实", rr_reviewer="screen", rr_reviewed_at=4444, rr_prev_level=2,
    )
    db = FakeDB(rows=[[initial], [updated], []])
    body = make_client(db).post("/api/reviews/clue/C-000825/review", json={"decision": "recheck", "note": "再核实"}).json()
    assert body["ok"] is True
    item = body["item"]
    assert item["clue"]["level"] == 2
    assert item["clue"]["grade_status"] == "待复核"
    assert item["clue"]["review_status"] == "recheck"
    assert item["clue"]["review_status_label"] == "待复查"
    assert item["push"] == {"status": "pending"}
    assert item["review"]["status"] == "recheck" and item["review"]["status_label"] == "待复查"

    updates = _exec_with(db, "UPDATE core.clues")
    assert len(updates) == 1
    sql, params = updates[0]
    assert "level" not in sql
    moment = params[3]
    assert params == ("待复核", "再核实", "screen", moment, "C-000825")
    # 不改等级 / 推送 / 消息：无 ack 查询、无 pushes/message 写入
    assert [c for c in _calls(db, "fetch_all") if "SELECT push_id FROM core.pushes" in c[1]] == []
    assert _exec_with(db, "core.pushes") == []
    assert _exec_with(db, "UPDATE public.message") == []
    assert _exec_with(db, "INSERT INTO public.review_record")[0][1] == (
        "clue", "C-000825", "recheck", "再核实", "screen", moment, moment, 2,
    )
    (_, audit_params), detail = _audit_of(db)
    assert detail == {
        "decision": "recheck",
        "note": "再核实",
        "prev_level": 2,
        "new_level": 2,
        "pushes_withdrawn": 0,
        "related_messages": 0,
    }


def test_post_clue_repeat_after_false_positive_confirmed_keeps_level3(make_client) -> None:
    """误报降级后再次确认：不自动恢复等级；prev_level 记录本次前值 3。"""
    initial = clue_row(
        "C-000704", ts=5000, level=3, grade_status="关闭", push_status="withdrawn",
        rr_decision="false_positive", rr_note="误报", rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=2,
    )
    updated = clue_row(
        "C-000704", ts=5000, level=3, grade_status="已复核", push_status="withdrawn",
        rr_decision="confirmed", rr_note=None, rr_reviewer="screen", rr_reviewed_at=2, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [], [updated], []])
    body = make_client(db).post("/api/reviews/clue/C-000704/review", json={"decision": "confirmed"}).json()
    assert body["ok"] is True
    item = body["item"]
    assert item["clue"]["level"] == 3
    assert item["clue"]["grade_status"] == "已复核"
    assert item["review"]["status"] == "confirmed"
    assert item["review"]["note"] is None
    updates = _exec_with(db, "UPDATE core.clues")
    assert len(updates) == 1
    assert "level" not in updates[0][0]
    assert updates[0][1][0] == "已复核" and updates[0][1][1] == "确认"
    assert _exec_with(db, "INSERT INTO public.review_record")[0][1][7] == 3
    _, detail = _audit_of(db)
    assert detail["prev_level"] == 3 and detail["new_level"] == 3 and detail["pushes_withdrawn"] == 0
    assert _exec_with(db, "UPDATE public.message") == []


def test_post_clue_l3_non_suppressed_allowed(make_client) -> None:
    initial = clue_row("C-000827", ts=6000, level=3, risk_dir="danger", grade_status="待复核", push_status=None)
    updated = clue_row(
        "C-000827", ts=6000, level=3, risk_dir="danger", grade_status="已复核", push_status=None,
        rr_decision="confirmed", rr_note=None, rr_reviewer="screen", rr_reviewed_at=9, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [], [updated], []])
    resp = make_client(db).post("/api/reviews/clue/C-000827/review", json={"decision": "confirmed"})
    assert resp.status_code == 200, resp.text
    item = resp.json()["item"]
    assert item["clue"]["level"] == 3
    assert item["clue"]["grade_status"] == "已复核"
    assert item["push"] is None


def test_post_clue_404_400_and_note_limit(make_client) -> None:
    # 不存在 / suppressed -> 404
    for rows in ([[]], [[clue_row("C-000011", clue_status="suppressed")]]):
        db = FakeDB(rows=rows)
        resp = make_client(db).post("/api/reviews/clue/C-000011/review", json={"decision": "confirmed"})
        assert resp.status_code == 404
        assert _error(resp.json())[0] == "E_NOT_FOUND"
        assert db.executed == []

    # 非法 kind / decision / 超长 note / 缺失 decision / 非字符串 note -> 400，不写库不查库
    bad_cases = [
        ("/api/reviews/bogus/C-000824/review", {"decision": "confirmed"}),
        ("/api/reviews/clue/C-000824/review", {"decision": "closed"}),
        ("/api/reviews/clue/C-000824/review", {"decision": ""}),
        ("/api/reviews/clue/C-000824/review", {"decision": "confirmed", "note": "x" * 501}),
        ("/api/reviews/clue/C-000824/review", {"decision": "confirmed", "note": 123}),
        ("/api/reviews/clue/C-000824/review", {}),
    ]
    for path, payload in bad_cases:
        db = FakeDB()
        resp = make_client(db).post(path, json=payload)
        assert resp.status_code == 400, (path, payload)
        assert _error(resp.json())[0] == "E_INVALID_PAYLOAD"
        assert db.calls == []
    # 没有 body -> 400
    db_nobody = FakeDB()
    resp = make_client(db_nobody).post("/api/reviews/clue/C-000824/review")
    assert resp.status_code == 400
    assert db_nobody.calls == []

    # 500 字整：允许；review_result 使用备注原文
    initial = clue_row("C-000824", ts=3000, level=2)
    updated = clue_row("C-000824", ts=3000, level=2, grade_status="已复核", rr_decision="confirmed", rr_note="x" * 500, rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=2)
    db_ok = FakeDB(rows=[[initial], [], [updated], []])
    resp_ok = make_client(db_ok).post("/api/reviews/clue/C-000824/review", json={"decision": "confirmed", "note": "x" * 500})
    assert resp_ok.status_code == 200
    assert _exec_with(db_ok, "UPDATE core.clues")[0][1][1] == "x" * 500
    assert _exec_with(db_ok, "INSERT INTO public.review_record")[0][1][3] == "x" * 500



# ---------- 7. POST emotion 动作 ----------


def test_post_emotion_confirmed_linked_l3(make_client) -> None:
    """emotion 确认：写 review_record；关联 L3 线索 已复核/确认；消息等级不变。"""
    initial = linked_emotion_row(7052)
    updated = linked_emotion_row(
        7052, linked_clue_grade_status="已复核", rr_decision="confirmed", rr_note="确认",
        rr_reviewer="screen", rr_reviewed_at=6666, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [updated]])
    resp = make_client(db).post("/api/reviews/emotion/7052/review", json={"decision": "confirmed", "note": "确认"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"ok", "item"} and body["ok"] is True
    item = body["item"]
    assert item["kind"] == "emotion" and item["id"] == "7052"
    assert item["messages"][0]["level"] == 3
    assert item["review"] == {
        "status": "confirmed",
        "status_label": "已确认",
        "decision": "confirmed",
        "note": "确认",
        "reviewer": "screen",
        "reviewed_at": 6666,
    }
    assert item["clue"]["grade_status"] == "已复核"
    assert item["clue"]["review_status"] == "confirmed"
    assert item["clue"]["review_status_label"] == "已确认"
    assert item["push"] is None
    assert item["ai"] is not None and item["ai"]["available"] is True

    # 不写消息等级；更新关联 L3 线索（grade/review_result/reviewed_by/reviewed_at）；不碰推送
    assert _exec_with(db, "UPDATE public.message") == []
    clue_updates = _exec_with(db, "UPDATE core.clues")
    assert len(clue_updates) == 1
    sql, params = clue_updates[0]
    assert "level" not in sql
    moment = params[3]
    assert params == ("已复核", "确认", "screen", moment, "C-000827")
    assert _exec_with(db, "core.pushes") == []

    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    assert rr == ("emotion", "7052", "confirmed", "确认", "screen", moment, moment, 3)
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.emotion", "7052")
    assert detail == {
        "decision": "confirmed",
        "note": "确认",
        "prev_level": 3,
        "new_level": 3,
        "pushes_withdrawn": 0,
        "related_messages": 0,
    }


def test_post_emotion_confirmed_default_note_no_clue(make_client) -> None:
    initial = emotion_row(7054)
    updated = emotion_row(7054, rr_decision="confirmed", rr_note=None, rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=3)
    db = FakeDB(rows=[[initial], [updated]])
    body = make_client(db).post("/api/reviews/emotion/7054/review", json={"decision": "confirmed"}).json()
    assert body["ok"] is True
    item = body["item"]
    assert item["review"]["status"] == "confirmed" and item["review"]["note"] is None
    assert item["clue"] is None and item["ai"] is None and item["push"] is None
    assert _exec_with(db, "UPDATE public.message") == []
    assert _exec_with(db, "UPDATE core.clues") == []
    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    assert rr[:4] == ("emotion", "7054", "confirmed", None)
    assert rr[4] == "screen" and rr[7] == 3
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.emotion", "7054")
    assert detail == {
        "decision": "confirmed",
        "note": None,
        "prev_level": 3,
        "new_level": 3,
        "pushes_withdrawn": 0,
        "related_messages": 0,
    }


def test_post_emotion_false_positive_no_clue(make_client) -> None:
    """emotion 误报（无线索）：message.level=NULL、写记录/审计；不影响其他消息。"""
    initial = emotion_row(7054)
    updated = emotion_row(
        7054, level=None, rr_decision="false_positive", rr_note="情绪误报",
        rr_reviewer="screen", rr_reviewed_at=2222, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [updated]])
    resp = make_client(db).post("/api/reviews/emotion/7054/review", json={"decision": "false_positive", "note": "情绪误报"})
    assert resp.status_code == 200, resp.text
    item = resp.json()["item"]
    assert item["messages"][0]["level"] is None
    assert item["review"] == {
        "status": "false_positive",
        "status_label": "误报",
        "decision": "false_positive",
        "note": "情绪误报",
        "reviewer": "screen",
        "reviewed_at": 2222,
    }
    assert item["clue"] is None and item["ai"] is None and item["push"] is None
    assert item["emotion"]["message_id"] == 7054  # 情绪证据仍在（只移出统计）
    assert item["audio"]["available"] is True

    msg_updates = _exec_with(db, "UPDATE public.message SET level")
    assert len(msg_updates) == 1
    assert msg_updates[0][0] == "UPDATE public.message SET level = NULL WHERE message_id = %s"
    assert msg_updates[0][1] == (7054,)
    assert _exec_with(db, "UPDATE core.clues") == []
    assert _exec_with(db, "core.pushes") == []
    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    moment = rr[5]
    assert rr == ("emotion", "7054", "false_positive", "情绪误报", "screen", moment, moment, 3)
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.emotion", "7054")
    assert detail == {
        "decision": "false_positive",
        "note": "情绪误报",
        "prev_level": 3,
        "new_level": None,
        "pushes_withdrawn": 0,
        "related_messages": 1,
    }


def test_post_emotion_false_positive_linked_l3_closes_clue(make_client) -> None:
    initial = linked_emotion_row(7052)
    updated = linked_emotion_row(
        7052, level=None, linked_clue_grade_status="关闭", rr_decision="false_positive",
        rr_note=None, rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [updated]])
    item = make_client(db).post("/api/reviews/emotion/7052/review", json={"decision": "false_positive"}).json()["item"]
    assert item["messages"][0]["level"] is None
    assert item["review"]["status"] == "false_positive" and item["review"]["note"] is None
    assert item["clue"]["grade_status"] == "关闭"
    assert item["clue"]["review_status"] == "false_positive"
    assert item["clue"]["review_status_label"] == "误报"
    assert item["ai"] is not None and item["ai"]["available"] is True  # 关联线索 explain 未变
    assert item["push"] is None
    assert _exec_with(db, "UPDATE public.message SET level = NULL")[0][1] == (7052,)
    clue_updates = _exec_with(db, "UPDATE core.clues")
    assert len(clue_updates) == 1
    sql, params = clue_updates[0]
    assert "level" not in sql
    moment = params[3]
    assert params == ("关闭", "误报", "screen", moment, "C-000827")
    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    assert rr == ("emotion", "7052", "false_positive", None, "screen", moment, moment, 3)
    _, detail = _audit_of(db)
    assert detail == {
        "decision": "false_positive",
        "note": None,
        "prev_level": 3,
        "new_level": None,
        "pushes_withdrawn": 0,
        "related_messages": 1,
    }


def test_post_emotion_recheck_linked_l3(make_client) -> None:
    initial = linked_emotion_row(7052)
    updated = linked_emotion_row(
        7052, linked_clue_grade_status="待复核", rr_decision="recheck", rr_note="再听一次",
        rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=3,
    )
    db = FakeDB(rows=[[initial], [updated]])
    item = make_client(db).post("/api/reviews/emotion/7052/review", json={"decision": "recheck", "note": "再听一次"}).json()["item"]
    assert item["messages"][0]["level"] == 3
    assert item["review"] == {
        "status": "recheck",
        "status_label": "待复查",
        "decision": "recheck",
        "note": "再听一次",
        "reviewer": "screen",
        "reviewed_at": 1,
    }
    assert item["clue"]["grade_status"] == "待复核"
    # 关联 L3 线索自身无 review_record（grade=待复核）-> clue.review_status=pending；emotion 项为 recheck
    assert item["clue"]["review_status"] == "pending"
    assert item["push"] is None
    assert _exec_with(db, "UPDATE public.message") == []
    clue_updates = _exec_with(db, "UPDATE core.clues")
    assert len(clue_updates) == 1
    sql, params = clue_updates[0]
    assert "level" not in sql
    moment = params[3]
    assert params == ("待复核", "再听一次", "screen", moment, "C-000827")
    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    assert rr == ("emotion", "7052", "recheck", "再听一次", "screen", moment, moment, 3)
    (_, audit_params), detail = _audit_of(db)
    assert audit_params[1:4] == ("screen", "review.emotion", "7052")
    assert detail == {
        "decision": "recheck",
        "note": "再听一次",
        "prev_level": 3,
        "new_level": 3,
        "pushes_withdrawn": 0,
        "related_messages": 0,
    }


def test_post_emotion_repeat_false_positive_prev_level(make_client) -> None:
    """重复提交：覆盖 review_record；误报后再误报，prev_level 记录本次前值（NULL）。"""
    initial = linked_emotion_row(
        7052, level=None, linked_clue_grade_status="关闭", rr_decision="false_positive",
        rr_note="首次", rr_reviewer="screen", rr_reviewed_at=1, rr_prev_level=3,
    )
    updated = linked_emotion_row(
        7052, level=None, linked_clue_grade_status="关闭", rr_decision="false_positive",
        rr_note="二次", rr_reviewer="screen", rr_reviewed_at=2, rr_prev_level=None,
    )
    db = FakeDB(rows=[[initial], [updated]])
    item = make_client(db).post("/api/reviews/emotion/7052/review", json={"decision": "false_positive", "note": "二次"}).json()["item"]
    assert item["review"]["note"] == "二次" and item["review"]["reviewed_at"] == 2
    assert item["messages"][0]["level"] is None
    assert _exec_with(db, "UPDATE public.message SET level = NULL")[0][1] == (7052,)
    assert len(_exec_with(db, "UPDATE core.clues")) == 1
    rr = _exec_with(db, "INSERT INTO public.review_record")[0][1]
    assert rr[:4] == ("emotion", "7052", "false_positive", "二次") and rr[7] is None
    _, detail = _audit_of(db)
    assert detail == {
        "decision": "false_positive",
        "note": "二次",
        "prev_level": None,
        "new_level": None,
        "pushes_withdrawn": 0,
        "related_messages": 1,
    }


def test_post_emotion_404_400_validation(make_client) -> None:
    # 不存在 / 不符合 §1.2 -> 404，不写库
    bad_rows = [
        None,
        emotion_row(7054, emotion="正常"),
        linked_emotion_row(7052, linked_clue_level=2, linked_clue_grade_status="待复核"),
        linked_emotion_row(7052, linked_clue_status="suppressed"),
        emotion_row(6475, clue_id="C-000699", linked_clue_id="C-000699", linked_clue_level=2, linked_clue_status="suppressed"),
    ]
    for row in bad_rows:
        db = FakeDB(rows=[[]] if row is None else [[row]])
        resp = make_client(db).post("/api/reviews/emotion/7052/review", json={"decision": "confirmed"})
        assert resp.status_code == 404, row
        assert _error(resp.json())[0] == "E_NOT_FOUND"
        assert db.executed == []

    # 非数字 id -> 404，且不查库
    db_bad_id = FakeDB()
    resp = make_client(db_bad_id).post("/api/reviews/emotion/abc/review", json={"decision": "confirmed"})
    assert resp.status_code == 404 and _error(resp.json())[0] == "E_NOT_FOUND"
    assert db_bad_id.calls == []

    # 非法 kind / decision / 超长 note / 缺失 decision -> 400，不写库不查库
    bad_cases = [
        ("/api/reviews/bogus/7054/review", {"decision": "confirmed"}),
        ("/api/reviews/emotion/7054/review", {"decision": "closed"}),
        ("/api/reviews/emotion/7054/review", {"decision": "confirmed", "note": "x" * 501}),
        ("/api/reviews/emotion/7054/review", {}),
    ]
    for path, payload in bad_cases:
        db = FakeDB()
        resp = make_client(db).post(path, json=payload)
        assert resp.status_code == 400, (path, payload)
        assert _error(resp.json())[0] == "E_INVALID_PAYLOAD"
        assert db.calls == []


# ---------- 8. 权限：screen 免登录 / admin 需登录与 actor ----------


def test_admin_mode_requires_login_and_uses_police_id_actor(make_client) -> None:
    # admin 模式：未登录 GET 列表 / 详情 / POST 全部 401 E_AUTH_REQUIRED，且不查库不写库
    db = FakeDB()
    admin = make_client(db, mode="admin")
    for method, path, payload in (
        ("get", "/api/reviews", None),
        ("get", "/api/reviews/clue/C-000824", None),
        ("get", "/api/reviews/emotion/7054", None),
        ("post", "/api/reviews/clue/C-000824/review", {"decision": "confirmed"}),
        ("post", "/api/reviews/emotion/7054/review", {"decision": "confirmed"}),
    ):
        if method == "get":
            resp = admin.get(path)
        else:
            resp = admin.post(path, json=payload)
        assert resp.status_code == 401, path
        assert _error(resp.json())[0] == "E_AUTH_REQUIRED"
    assert db.calls == []
    # 非法 token -> 401
    db_bad = FakeDB()
    resp_bad = make_client(db_bad, mode="admin").get("/api/reviews", headers={"Authorization": "Bearer bad.token.here"})
    assert resp_bad.status_code == 401 and _error(resp_bad.json())[0] == "E_AUTH_REQUIRED"
    assert db_bad.calls == []

    token = core_auth.issue_token(
        {"police_id": "900003", "user_id": "U-000003", "name": "值班民警", "role": "officer", "staff_id": "900003"}
    )
    headers = {"Authorization": "Bearer " + token}

    # 带 token：列表 200
    db_list = FakeDB(rows=[[emotion_row(7054)]])
    resp_list = make_client(db_list, mode="admin").get("/api/reviews?kind=emotion", headers=headers)
    assert resp_list.status_code == 200, resp_list.text
    assert [item["id"] for item in resp_list.json()["items"]] == ["7054"]

    # 带 token：POST 的 reviewer / reviewed_by / 审计 actor = police_id（sub）
    initial = clue_row("C-000824", ts=3000, level=2)
    updated = clue_row(
        "C-000824", ts=3000, level=2, grade_status="已复核",
        rr_decision="confirmed", rr_note="管理员确认", rr_reviewer="900003", rr_reviewed_at=1, rr_prev_level=2,
    )
    db_write = FakeDB(rows=[[initial], [], [updated], []])
    resp_post = make_client(db_write, mode="admin").post(
        "/api/reviews/clue/C-000824/review",
        json={"decision": "confirmed", "note": "管理员确认"},
        headers=headers,
    )
    assert resp_post.status_code == 200, resp_post.text
    item = resp_post.json()["item"]
    assert item["review"]["reviewer"] == "900003"
    clue_params = _exec_with(db_write, "UPDATE core.clues")[0][1]
    assert clue_params[2] == "900003" and clue_params[3] > 0
    rr = _exec_with(db_write, "INSERT INTO public.review_record")[0][1]
    assert rr[4] == "900003"
    (_, audit_params), _ = _audit_of(db_write)
    assert audit_params[1] == "900003"

    # screen 模式同请求免登录，actor=screen（对比）
    db_screen = FakeDB(rows=[[initial], [], [updated], []])
    resp_screen = make_client(db_screen, mode="screen").post(
        "/api/reviews/clue/C-000824/review", json={"decision": "confirmed", "note": "屏端确认"}
    )
    assert resp_screen.status_code == 200
    assert _exec_with(db_screen, "UPDATE core.clues")[0][1][2] == "screen"
    assert _exec_with(db_screen, "INSERT INTO public.review_record")[0][1][4] == "screen"
    assert _audit_of(db_screen)[0][1][1] == "screen"



# ---------- 9. 消息 review_kind / review_id（§1.3）与 screen 集成 ----------


def _review_entry_of(row: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    item = screen._screen_message_item(row)
    return item["review_kind"], item["review_id"]


def test_screen_message_review_entry_matrix() -> None:
    """§1.3 规则逐条：clue 优先；否则 亢奋/低落 且（无 clue 或 L3 非 suppressed）；suppressed 成员 -> null。"""
    l2_clue = screen_row(7044, emotion="平静", clue_status="new", clue_level=2, linked_clue_id="C-000824", link_level=2)
    l1_clue_emo = screen_row(7044, emotion="亢奋", emotion_score=12.0, clue_id="C-000821", linked_clue_id="C-000821", clue_status="new", clue_level=1, link_level=1)
    l3_emo = screen_row(7052, level=3, emotion="亢奋", emotion_score=14.36, clue_id="C-000827", linked_clue_id="C-000827", clue_status="new", clue_level=3, link_level=3)
    l3_low = screen_row(7053, level=3, emotion="低落", emotion_score=6.2, clue_id="C-000828", linked_clue_id="C-000828", clue_status="new", clue_level=3, link_level=3)
    l3_normal = screen_row(7054, level=3, emotion="正常", score=None, emotion_score=0.0, clue_id="C-000829", linked_clue_id="C-000829", clue_status="new", clue_level=3, link_level=3)
    suppressed_l3 = screen_row(6475, level=3, emotion="亢奋", emotion_score=10.0, clue_id="C-000699", linked_clue_id="C-000699", clue_status="suppressed", clue_level=3, link_level=3)
    suppressed_l2 = screen_row(6476, level=2, emotion="亢奋", emotion_score=10.0, clue_id="C-000700", linked_clue_id="C-000700", clue_status="suppressed", clue_level=2, link_level=2)
    no_clue_high = screen_row(7054, level=3, emotion="亢奋", emotion_score=9.59, clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    no_clue_low = screen_row(7053, level=3, emotion="低落", emotion_score=6.1, clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    no_clue_normal = screen_row(7051, level=3, emotion="正常", emotion_score=0.0, clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    no_clue_none = screen_row(7050, level=None, emotion=None, emotion_score=None, clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None, link_level=None)
    dangling_high = screen_row(7099, level=3, emotion="亢奋", clue_id="C-MISSING", linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    dangling_normal = screen_row(7098, level=3, emotion="正常", clue_id="C-MISSING", linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    legacy_clue = screen_row(7097, emotion="亢奋")
    for key in ("linked_clue_id", "clue_status", "clue_level"):
        legacy_clue.pop(key)
    legacy_free = screen_row(7096, emotion="亢奋", clue_id=None)
    for key in ("linked_clue_id", "clue_status", "clue_level"):
        legacy_free.pop(key)
    no_message_id = screen_row(None, level=3, emotion="亢奋", clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None)

    cases = [
        ("L2 线索（情绪平静也归 clue）", l2_clue, ("clue", "C-000824")),
        ("L1 线索 + 亢奋（clue 优先）", l1_clue_emo, ("clue", "C-000821")),
        ("L3 非 suppressed + 亢奋", l3_emo, ("emotion", "7052")),
        ("L3 非 suppressed + 低落", l3_low, ("emotion", "7053")),
        ("L3 非 suppressed + 正常", l3_normal, (None, None)),
        ("suppressed 成员 L3 + 亢奋", suppressed_l3, (None, None)),
        ("suppressed 成员 L2 + 亢奋", suppressed_l2, (None, None)),
        ("无线索 + 亢奋", no_clue_high, ("emotion", "7054")),
        ("无线索 + 低落", no_clue_low, ("emotion", "7053")),
        ("无线索 + 正常", no_clue_normal, (None, None)),
        ("无线索 + 无情绪", no_clue_none, (None, None)),
        ("悬挂 clue_id + 亢奋（按无 clue）", dangling_high, ("emotion", "7099")),
        ("悬挂 clue_id + 正常", dangling_normal, (None, None)),
        ("旧投影（无 c.* 列）有 clue_id + 亢奋 -> 不臆测", legacy_clue, (None, None)),
        ("旧投影（无 c.* 列）无 clue_id + 亢奋 -> emotion", legacy_free, ("emotion", "7096")),
        ("无 message_id 不能出 emotion", no_message_id, (None, None)),
    ]
    for label, row, expected in cases:
        assert _review_entry_of(row) == expected, label

    # item 保留原有字段，并新增 review_kind / review_id；不改变 level/link_level/audio 口径
    item = screen._screen_message_item(l2_clue)
    assert item["review_kind"] == "clue" and item["review_id"] == "C-000824"
    assert item["link_level"] == 2
    assert item["level"] == 2
    assert item["audio_available"] is True and item["audio_duration_ms"] == 3000
    assert item["clue_id"] == "C-000824"
    # 情绪偏离消息的 link_level 仍取 COALESCE(c.level, m.level)（3），review 走 emotion
    item2 = screen._screen_message_item(l3_emo)
    assert item2["review_kind"] == "emotion" and item2["review_id"] == "7052"
    assert item2["link_level"] == 3 and item2["level"] == 3


def test_screen_sql_adds_clue_columns_for_review_entry() -> None:
    assert screen._LINK_CLUE_SELECT == (
        "c.clue_id AS linked_clue_id, c.status AS clue_status, c.level AS clue_level, "
    )
    sql = screen.SCREEN_MESSAGE_SELECT
    for piece in (
        "COALESCE(c.level, m.level) AS link_level",
        "c.clue_id AS linked_clue_id",
        "c.status AS clue_status",
        "c.level AS clue_level",
        "ev.clip_ref AS audio_clip_ref",
        "ev.duration_ms AS audio_duration_ms",
        "LEFT JOIN core.clues c ON c.clue_id = m.clue_id",
        "LEFT JOIN LATERAL (",
    ):
        assert piece in sql, piece
    # 计数 FROM 不变：不带 LATERAL / 新列，不放大行数
    assert "LATERAL" not in screen.SCREEN_MESSAGE_FROM
    assert "LEFT JOIN core.clues c ON c.clue_id = m.clue_id" in screen.SCREEN_MESSAGE_FROM


def test_screen_messages_route_emits_review_fields(make_client) -> None:
    rows = [
        screen_row(7044, ts=3000, emotion="平静", clue_id="C-000824", linked_clue_id="C-000824", clue_status="new", clue_level=2, link_level=2),
        screen_row(7052, ts=2000, level=3, emotion="亢奋", emotion_score=14.36, clue_id="C-000827", linked_clue_id="C-000827", clue_status="new", clue_level=3, link_level=3),
        screen_row(6475, ts=1000, emotion="亢奋", emotion_score=10.0, clue_id="C-000699", linked_clue_id="C-000699", clue_status="suppressed", clue_level=2, link_level=2),
    ]
    db = FakeDB(rows=[rows], ones=[{"total": 3}])
    resp = make_client(db).get("/api/screen/messages?limit=5")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [(item["message_id"], item["review_kind"], item["review_id"]) for item in items] == [
        (7044, "clue", "C-000824"),
        (7052, "emotion", "7052"),
        (6475, None, None),
    ]
    # 原有字段不变
    assert items[0]["link_level"] == 2 and items[0]["audio_available"] is True
    assert items[1]["audio_available"] is True and items[1]["audio_duration_ms"] == 3000
    # 列表 SQL 来自 SCREEN_MESSAGE_SELECT（带新列）
    list_sql = _calls(db, "fetch_all")[0][1]
    assert "c.clue_id AS linked_clue_id" in list_sql
    assert "c.status AS clue_status" in list_sql
    assert "c.level AS clue_level" in list_sql
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in list_sql


def test_screen_clue_focus_route_emits_review_fields(make_client) -> None:
    """clue_id 聚焦路径（/api/screen/messages?clue_id=）共用 _screen_message_item。"""
    rows = [
        screen_row(7044, ts=3000, emotion="平静", clue_id="C-000824", linked_clue_id="C-000824", clue_status="new", clue_level=2, link_level=2),
        screen_row(6475, ts=2000, emotion="亢奋", clue_id="C-000699", linked_clue_id="C-000699", clue_status="suppressed", clue_level=2, link_level=2),
    ]
    db = FakeDB(
        rows=[rows],
        ones=[{"clue_id": "C-000824", "event_ids": "[]", "explain": {"raw_text": "x"}}],
    )
    resp = make_client(db).get("/api/screen/messages?clue_id=C-000824")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(item["message_id"], item["review_kind"], item["review_id"]) for item in body["items"]] == [
        (7044, "clue", "C-000824"),
        (6475, None, None),
    ]
    assert body["total"] == 2 and body["has_more"] is False
    # 点卡相关消息 SQL：普通线索 m.clue_id + event_ids；排除 source='clue'
    related_sql = _calls(db, "fetch_all")[0][1]
    assert "m.source IS DISTINCT FROM 'clue'" in related_sql
    assert "m.clue_id = %s" in related_sql
    assert "c.status AS clue_status" in related_sql
    assert "ORDER BY m.ts DESC, m.message_id DESC LIMIT %s" in related_sql


def test_screen_state_route_emits_review_fields(make_client, monkeypatch) -> None:
    """/api/screen/state 的 messages[] 与 /api/screen/messages 同源带 review 入口字段。"""
    monkeypatch.setattr(screen.common, "list_inmates", lambda db: [])
    monkeypatch.setattr(
        screen.clues, "list_clues", lambda *args, **kwargs: {"items": [], "total": 0}
    )
    r1 = screen_row(7044, ts=2000, emotion="平静", clue_id="C-000824", linked_clue_id="C-000824", clue_status="new", clue_level=2, link_level=2)
    r2 = screen_row(7054, ts=1000, level=3, emotion="亢奋", emotion_score=9.59, clue_id=None, linked_clue_id=None, clue_status=None, clue_level=None, link_level=3)
    db = FakeDB(
        rows=[
            [r1, r2],  # messages
            [],  # attach_message_clues 兜底查询（r2 无 clue_id）
            [],  # verdicts
            [],  # stats
        ]
    )
    resp = make_client(db).get("/api/screen/state?limit=5")
    assert resp.status_code == 200, resp.text
    messages = resp.json()["messages"]
    assert [(item["message_id"], item["review_kind"], item["review_id"]) for item in messages] == [
        (7044, "clue", "C-000824"),
        (7054, "emotion", "7054"),
    ]
    assert messages[0]["link_level"] == 2 and messages[1]["link_level"] == 3
    # 消息查询 SQL 带新增关联线索列
    msg_sql = _calls(db, "fetch_all")[0][1]
    assert "c.clue_id AS linked_clue_id" in msg_sql
    assert "c.status AS clue_status" in msg_sql
    assert "c.level AS clue_level" in msg_sql


# ---------- 10. 线索相关消息复用 screen._clue_related_where ----------


def test_load_clue_related_rows_reuses_screen_related_where() -> None:
    normal = clue_row(
        "C-000821",
        event_ids='["SIM-1797839881752-500ae4"]',
        explain={"raw_text": "x", "context": {}},
    )
    clauses, params = screen._clue_related_where(
        "C-000821", normal["event_ids"], normal["explain"]
    )
    expected_sql = (
        screen.SCREEN_MESSAGE_SELECT
        + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    )
    expected_params = list(params) + [200]
    rows = [related_row(7038, ts=2000), related_row(7038, ts=2000), related_row(7037, ts=1000)]
    db = FakeDB(rows=[rows])
    got = reviews.load_clue_related_rows(db, normal)
    # 去重保持顺序
    assert [row["message_id"] for row in got] == [7038, 7037]
    call = _calls(db, "fetch_all")[0]
    assert call[1] == expected_sql
    assert call[2] == expected_params
    assert "m.clue_id = %s" in call[1] and "m.source IS DISTINCT FROM 'clue'" in call[1]
    assert "m.source_id = ANY" not in call[1]  # 普通线索不按 merged_from

    # 合并卡：merged_from + clue.event_ids -> source_id / 事件匹配；不并 m.clue_id
    merged = clue_row(
        "C-000704",
        event_ids='["SIM-9"]',
        explain={"raw_text": "x", "context": {"merged_from": ["SIM-1", "SIM-2"]}},
    )
    clauses2, params2 = screen._clue_related_where(
        "C-000704", merged["event_ids"], merged["explain"]
    )
    db2 = FakeDB(rows=[[related_row(6475)]])
    got2 = reviews.load_clue_related_rows(db2, merged, limit=5)
    assert [row["message_id"] for row in got2] == [6475]
    call2 = _calls(db2, "fetch_all")[0]
    assert call2[1] == (
        screen.SCREEN_MESSAGE_SELECT
        + " WHERE "
        + " AND ".join(clauses2)
        + " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    )
    assert call2[2] == list(params2) + [5]
    assert "m.source_id = ANY(%s)" in call2[1]
    assert "EXISTS (SELECT 1 FROM core.events e" in call2[1]
    assert "m.clue_id = %s" not in call2[1]  # 合并卡不并触发句 clue_id

    # 无相关消息 -> []
    db3 = FakeDB(rows=[[]])
    assert reviews.load_clue_related_rows(db3, normal) == []


def test_clue_detail_uses_same_related_messages_as_screen(make_client) -> None:
    """详情 messages 与 /api/screen/messages?clue_id= 同源：合并卡=merged_from 成员。"""
    merged = clue_row(
        "C-000704",
        ts=5000,
        level=2,
        explain=make_explain(context={"merged_from": ["SIM-1", "SIM-2"]}),
    )
    db = FakeDB(rows=[[merged], [related_row(6476, ts=2000), related_row(6475, ts=1000)]])
    detail = make_client(db).get("/api/reviews/clue/C-000704").json()
    # 顺序按 SQL 返回（ts DESC）：6476 -> 6475；messages 字段与 screen item 对齐（level=m.level）
    assert [m["message_id"] for m in detail["messages"]] == [6476, 6475]
    assert [m["level"] for m in detail["messages"]] == [2, 2]
    assert detail["messages"][0]["audio_url"] == "/api/screen/messages/6476/audio"
    assert detail["messages"][1]["audio_url"] == "/api/screen/messages/6475/audio"
    related_sql = _calls(db, "fetch_all")[1][1]
    assert "m.source_id = ANY(%s)" in related_sql
    assert "m.clue_id = %s" not in related_sql
