# -*- coding: utf-8 -*-
"""值班历史记录接口（plan/大屏去规则化与历史记录-需求-2026-12-15.md §3）单测。

不连真实 PostgreSQL：FakeDB 按调用顺序返回预置结果并记录 SQL/参数，覆盖：
- 三个 tab 共用筛选（from_ms/to_ms、监区、监室、犯人姓名模糊、等级多选、风险方向、复核状态）；
- 线索 join device/inmate、消息排除 source='clue'、规则从 explain 聚合；
- 分页 page/page_size、顶部 summary、旧线索（explain 为空）降级不崩；
- CSV 导出 UTF-8 BOM / 上限 5000 行 / 错误码。
- 多风险（总计划 §1.1）：筛选主/次任一命中、item risk_dirs/risk_labels、CSV 双列，旧线索单方向兼容。
"""

from __future__ import annotations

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

from app.portal.api import clues as clues_api  # noqa: E402
from app.portal.api import history  # noqa: E402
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
        self.calls: List[Any] = []

    def fetch_all(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql: str, params: Any = None) -> Optional[Dict[str, Any]]:
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def calls_of(self, kind: str) -> List[Any]:
        return [call for call in self.calls if call[0] == kind]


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
    """构造只挂 history 路由的最小 app（不跑 lifespan、不连真实 PG）。"""

    def _make(db: FakeDB) -> TestClient:
        app = FastAPI()
        app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
        app.add_exception_handler(PortalError, _portal_error_handler)
        app.add_exception_handler(RequestValidationError, _validation_handler)
        app.include_router(history.router, prefix="/api")
        return TestClient(app)

    return _make


def explain_v2(**overrides: Any) -> Dict[str, Any]:
    """一份典型的判级 v2 ExplainV1 片段（可直接落 explain JSONB）。"""
    explain: Dict[str, Any] = {
        "schema": "explain.v1",
        "standard_version": "v2",
        "grade": "L2",
        "factors": {"hard_signal": {"rule_id": "direct_threat"}},
        "guards": {"quotation": True, "past": False},
        "corrections": {"capped_to": "L2", "floor_l2": False},
        "scene": {"state": "in_scope"},
        "fast_path": {"evidence_source": "transcript"},
        "confidence_strength": "high",
        "confidence": 0.9,
        "reason_standard": "明确自我伤害意图",
        "reason_model": "模型补充：想死 + 今晚 + 上吊",
        "semantic": {"reason": "7B=实时风险"},
        "committee": {
            "model_4b": "qwen3-4b",
            "label": "real_risk",
            "reason": "4B 结论一致",
            "confidence": 0.8,
            "latency_ms": 120,
            "disagreement": False,
        },
        "ai_review": {
            "status": "ready",
            "role": "review",
            "semantic": "real_risk",
            "risk_dir": "suicide",
            "confidence": 0.7,
            "reason": "异步复核一致",
            "latency_ms": 200,
            "model": "qwen2.5-7b",
        },
        "dialog_annotation": {
            "schema": "dialog.annotation.v1",
            "status": "ready",
            "valid": True,
            "window": {"start_ts": 1_797_000_000_000, "end_ts": 1_797_000_060_000},
            "lines": [
                {
                    "idx": 1,
                    "text": "我想死，今晚就上吊",
                    "risk": "suicide",
                    "evidence": "今晚就上吊",
                    "annotation": "明确自杀风险",
                }
            ],
            "summary": {"risk_types": ["suicide"], "level_hint": "L2", "reason": "表达自杀意愿"},
            "model": {"name": "qwen2.5-7b-instruct", "latency_ms": 300},
        },
        "measures": {"text": "人工复核"},
    }
    explain.update(overrides)
    return explain


def clue_row(**overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "clue_id": "C-0001",
        "ts": 1_797_000_000_000,
        "level": 1,
        "risk_dir": "suicide",
        "room": "07监室",
        "node_id": "cell-07-bed-01",
        "chair_summary": "我想死，今晚就上吊",
        "suggested_action": "立即处置",
        "grade_status": "待复核",
        "session_id": "S-1",
        "review_result": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "context_refs": None,
        "explain": explain_v2(),
        "audio_ref": None,
        "room_display": "07监室",
        "device_id": "DV-001",
        "device_inmate_id": "P-001",
        "inmate_id": "P-001",
        "inmate_no": "2024001",
        "inmate_name": "张某某",
        "area_id": "A-01",
        "cell_id": "C-07",
        "area_name": "一监区",
        "cell_name": "07监室",
    }
    row.update(overrides)
    return row


def legacy_clue_row(**overrides: Any) -> Dict[str, Any]:
    row = clue_row(
        clue_id="C-LEGACY",
        level=3,
        grade_status="",
        explain=None,
        suggested_action="留档观察",
        chair_summary="旧规则线索",
    )
    row.update(overrides)
    return row


def message_row(**overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "message_id": 101,
        "ts": 1_797_000_000_100,
        "source": "transcript",
        "text": "我想死",
        "level": 2,
        "clue_id": "C-0001",
        "link_level": 1,
        "emotion": "亢奋",
        "emotion_score": 12.3,
        "emotion_detail": None,
        "acoustic_tags": ["尖叫", "哭泣"],
        "inmate_id": "P-001",
        "inmate_no": "2024001",
        "inmate_name": "张某某",
        "area_id": "A-01",
        "cell_id": "C-07",
        "room": "07监室",
        "area_name": "一监区",
        "cell_name": "07监室",
        "device_sn": "XIAO-S3-001",
        "is_read": False,
    }
    row.update(overrides)
    return row


# ---------- 纯函数：参数归一 / 筛选 / 聚合 / CSV ----------


def test_normalize_ms_and_range() -> None:
    assert history.normalize_ms(None) is None
    assert history.normalize_ms("") is None
    assert history.normalize_ms("1234") == 1234
    assert history.normalize_ms(1234.9) == 1234
    with pytest.raises(PortalError) as exc:
        history.normalize_ms("abc", "from_ms")
    assert exc.value.status == 400
    with pytest.raises(PortalError):
        history.normalize_ms("-1")
    with pytest.raises(PortalError):
        history.validate_range(20, 10)
    history.validate_range(10, 10)


def test_page_and_export_type_normalization() -> None:
    assert history.normalize_page(None) == 1
    assert history.normalize_page("2") == 2
    assert history.normalize_page_size(None) == history.DEFAULT_PAGE_SIZE
    assert history.normalize_page_size("50") == 50
    assert history.normalize_page_size(str(history.MAX_PAGE_SIZE + 100)) == history.MAX_PAGE_SIZE
    for bad in ("0", "-3", "x"):
        with pytest.raises(PortalError):
            history.normalize_page(bad)
        with pytest.raises(PortalError):
            history.normalize_page_size(bad)
    assert history.normalize_export_type(None) == "clues"
    assert history.normalize_export_type("messages") == "messages"
    with pytest.raises(PortalError):
        history.normalize_export_type("pdf")


def test_build_history_filters_combined() -> None:
    """三个 tab 共用筛选：日期 + 监区 + 监室 + 姓名模糊 + 等级多选 + 风险 + 复核状态。"""
    where, params = history.build_history_filters(
        from_ms=1000,
        to_ms=2000,
        area_id="A-01",
        cell_id="C-07",
        inmate_name="张",
        levels=[1, 2],
        risk_dirs=["suicide", "assault"],
        status="pending",
    )
    assert "c.ts >= %s" in where and "c.ts <= %s" in where
    assert "c.grade_status" in where
    assert "c.level = ANY(%s)" in where
    assert "c.risk_dir = ANY(%s)" in where
    # 多风险：次方向 explain.risk_dirs 也参与命中（主/次任一）
    assert "jsonb_array_elements_text" in where
    assert "c.explain->'risk_dirs'" in where
    assert "suicide" not in where and "assault" not in where
    assert "i.name ILIKE %s" in where
    assert "i.area_id = %s" in where
    assert "i.cell_id = %s" in where
    # 方向数组只进参数，主/次两处 %s 各传一份同一数组
    assert params == [
        1000,
        2000,
        [1, 2],
        ["suicide", "assault"],
        ["suicide", "assault"],
        "%张%",
        "A-01",
        "C-07",
    ]


def test_history_risk_filter_sql_reuses_contract_fragment() -> None:
    """多风险 SQL 直接复用 clues 合约片段（避免两处漂移），方向值全参数化。"""
    where, params = history.build_history_filters(risk_dirs=["suicide", "assault"])
    assert where == " WHERE " + clues_api.RISK_DIRS_FILTER_SQL
    assert params == [["suicide", "assault"], ["suicide", "assault"]]
    assert where.count("%s") == 2
    assert "suicide" not in where and "assault" not in where
    # 未选风险方向时不加该条件（旧客户端行为不变）
    empty_where, empty_params = history.build_history_filters()
    assert "risk_dir" not in empty_where
    assert empty_params == []


def test_clue_history_item_multi_risk_fields() -> None:
    """item 多风险：主方向固定首位、去重、最多 3；旧线索 explain=None 回退单方向。"""
    item = history.clue_history_item(
        clue_row(explain=explain_v2(risk_dirs=["assault", "suicide", "escape", "danger"]))
    )
    assert item["risk_dir"] == "suicide" and item["risk_label"] == "自杀风险"
    assert item["risk_dirs"] == ["suicide", "assault", "escape"]
    assert item["risk_labels"] == ["自杀风险", "伤人风险", "越狱风险"]
    legacy = history.clue_history_item(legacy_clue_row())
    assert legacy["risk_dir"] == "suicide"
    assert legacy["risk_dirs"] == ["suicide"]
    assert legacy["risk_labels"] == ["自杀风险"]


def test_filter_aliases_chinese_and_all() -> None:
    """前端下拉可能直接传中文标签；「全部/所有」等价于不筛。"""
    assert history.normalize_status_value("待复核") == "pending"
    assert history.normalize_status_value("已复核") == "reviewed"
    assert history.normalize_status_value("已关闭") == "closed"
    assert history.normalize_status_value("全部") == "all"
    assert history.normalize_status_value(None) == "all"
    assert history.normalize_risk_filter("自杀") == ["suicide"]
    assert history.normalize_risk_filter(["自杀风险", "越狱"]) == ["suicide", "escape"]
    assert history.normalize_risk_filter("全部") is None
    assert history.normalize_levels_filter("全部") is None
    assert history.normalize_levels_filter(["1", "2"]) == [1, 2]


def test_message_where_excludes_clue_source() -> None:
    where, params = history.message_where(" WHERE m.ts >= %s", [1000])
    assert where.endswith("COALESCE(m.source, '') <> %s")
    assert params == [1000, "clue"]
    empty_where, empty_params = history.message_where("", [])
    assert "COALESCE(m.source, '') <> %s" in empty_where
    assert empty_params == ["clue"]


def test_extract_rule_hits_and_legacy() -> None:
    assert history.extract_rule_hits(None) == []
    assert history.extract_rule_hits("") == []
    hits = history.extract_rule_hits(
        explain_v2(
            guards={"negation": True, "quotation": True, "past": False},
            corrections={
                "capped_to": "L2",
                "floor_l2": True,
                "merged": True,
                "kws_review": True,
                "rule_fallback": True,
            },
            scene={"state": "excluded"},
            fast_path={"evidence_source": "kws_only"},
            confidence_strength="low",
        )
    )
    for key in (
        "hard_signal",
        "guard_negation",
        "guard_quotation",
        "cap",
        "floor_l2",
        "rule_fallback",
        "merged",
        "scene_gate",
        "kws_only",
        "low_confidence",
    ):
        assert key in hits
    assert "guard_past" not in hits
    # 旧线索：explain 为空不崩、不产生命中
    assert history.extract_rule_hits(None) == []
    # pipeline 无硬信号时也写 {"rule_id": "", "matched": [], ...}：不算命中
    empty_hard = history.extract_rule_hits(
        explain_v2(factors={"hard_signal": {"rule_id": "", "matched": [], "risk_dir": "danger"}})
    )
    assert "hard_signal" not in empty_hard
    # 置信度 low/unknown 均算「置信度不足」（与判级口径一致）
    assert "low_confidence" in history.extract_rule_hits(
        explain_v2(confidence_strength="unknown")
    )


def test_review_status_and_source_version() -> None:
    assert history.review_status_fields(None)["review_status"] == "pending"
    assert history.review_status_fields("待复核")["review_status_label"] == "待复核"
    assert history.review_status_fields("已复核")["review_status"] == "reviewed"
    assert history.review_status_fields("关闭")["review_status"] == "closed"
    assert history.source_version(explain_v2(), "待复核") == "v2"
    assert (
        history.source_version(
            explain_v2(regraded_at=1_797_000_000_000, regrade={"semantic": "real_risk"}),
            "待复核",
        )
        == "历史重跑"
    )
    assert history.source_version({"guards": {}}, "待复核") == "历史重跑"
    assert history.source_version(None, "") == "旧 v1"
    assert history.source_version(None, "待复核") == "历史重跑"


def test_aggregate_rules_counts_recent_and_trend() -> None:
    rows = [
        clue_row(clue_id="C-3", ts=3_000, level=2, explain=explain_v2()),
        legacy_clue_row(clue_id="C-LEGACY", ts=2_500),
        clue_row(
            clue_id="C-1",
            ts=1_000,
            level=1,
            explain=explain_v2(
                guards={"negation": True},
                corrections={"capped_to": None, "floor_l2": True},
            ),
        ),
    ]
    payload = history.aggregate_rules(rows, now_ms=5_000)
    summary = payload["summary"]
    assert summary["total"] == 3
    assert summary["l1"] == 1 and summary["l2"] == 1 and summary["l3"] == 1
    assert len(payload["items"]) == len(history.RULE_ORDER)
    by_key = {item["key"]: item for item in payload["items"]}
    assert by_key["hard_signal"]["count"] == 2
    assert by_key["guard_negation"]["count"] == 1
    assert by_key["floor_l2"]["count"] == 1
    assert by_key["cap"]["count"] == 1
    assert by_key["hard_signal"]["recent"][0]["clue_id"] == "C-3"
    assert len(by_key["hard_signal"]["recent"]) <= history.RECENT_PER_RULE
    assert by_key["hard_signal"]["last_ts"] == 3_000
    assert len(payload["trend"]) == history.TREND_DAYS
    assert len(by_key["hard_signal"]["trend"]) == history.TREND_DAYS
    assert sum(point["count"] for point in payload["trend"]) == summary["rule_hits"]
    # 占比 = 命中数 / 筛选后线索总数（含旧线索）
    assert by_key["hard_signal"]["ratio"] == round(2 / 3, 4)


def test_aggregate_rules_rule_key_filter() -> None:
    payload = history.aggregate_rules(
        [clue_row()], now_ms=5_000, rule_key="guard_quotation"
    )
    assert [item["key"] for item in payload["items"]] == ["guard_quotation"]
    assert payload["summary"]["rule_hits"] == len(history.extract_rule_hits(clue_row()["explain"]))


def test_csv_bom_headers_and_rows() -> None:
    text = history.build_csv(
        history.CLUE_CSV_HEADERS,
        history.clue_csv_rows(
            [
                {
                    "ts": 1_797_000_000_000,
                    "area_name": "一监区",
                    "cell_name": "07监室",
                    "inmate_name": "张某某",
                    "level": 1,
                    "risk_label": "自杀风险",
                    "summary": "摘要",
                    "source_version": "v2",
                    "review_status_label": "待复核",
                }
            ]
        ),
    )
    assert text.startswith(history.UTF8_BOM)
    body = text[len(history.UTF8_BOM) :]
    lines = body.split("\r\n")
    assert lines[0] == (
        "时间,监区,监室,犯人,等级,风险方向,风险方向列表,摘要,来源版本,复核状态"
    )
    cells = lines[1].split(",")
    assert cells[3] == "张某某" and cells[4] == "L1"
    # 只有 risk_label 的裸 item：风险方向=单标签，风险方向列表=空串（旧行为不变）
    assert cells[5] == "自杀风险" and cells[6] == ""
    assert cells[7] == "摘要"
    rule_text = history.build_csv(
        history.RULE_CSV_HEADERS,
        history.rule_csv_rows(
            [{"key": "hard_signal", "label": "硬信号", "block": "factors", "count": 3, "ratio": 0.25, "last_ts": None}]
        ),
    )
    assert rule_text.startswith(history.UTF8_BOM)
    assert "硬信号,factors,3,25.0%" in rule_text


def test_clue_csv_rows_multi_risk_and_dirty_rows() -> None:
    """CSV 双列：主/次中文标签、英文 key 均 "/" 拼接；脏行空串不抛异常。"""
    rows = history.clue_csv_rows(
        [
            {
                "ts": 1_797_000_000_000,
                "level": 2,
                "risk_dir": "suicide",
                "risk_label": "自杀风险",
                "risk_dirs": ["suicide", "assault"],
                "risk_labels": ["自杀风险", "伤人风险"],
            },
            {"risk_dir": "suicide", "risk_label": "自杀风险"},
            {},
        ]
    )
    assert rows[0][5] == "自杀风险/伤人风险"
    assert rows[0][6] == "suicide/assault"
    # 旧数据（只有单值字段）与原来完全一致
    assert rows[1][5] == "自杀风险"
    assert rows[1][6] == "suicide"
    # 脏行：无 risk_dirs/risk_dir -> 空串，不抛异常
    assert rows[2][5] == "" and rows[2][6] == ""


# ---------- /api/history/clues ----------


def test_history_clues_endpoint_summary_filters_pagination(make_client) -> None:
    summary_rows = [
        {"level": 1, "explain": explain_v2()},
        {"level": 2, "explain": explain_v2(guards={"negation": True})},
        {"level": 3, "explain": None},
    ]
    page_rows = [clue_row(), legacy_clue_row(clue_id="C-LEGACY2")]
    db = FakeDB(rows=[summary_rows, page_rows, []])
    client = make_client(db)
    response = client.get(
        "/api/history/clues",
        params={
            "from_ms": "1000",
            "to_ms": "2000",
            "area_id": "A-01",
            "cell_id": "C-07",
            "inmate_name": "张",
            "levels": "1,2",
            "risk_dir": "suicide",
            "status": "pending",
            "page": "2",
            "page_size": "20",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 3
    assert body["page"] == 2 and body["page_size"] == 20
    assert body["summary"] == {
        "total": 3,
        "l1": 1,
        "l2": 1,
        "l3": 1,
        "rule_hits": 6,
    }
    assert body["filters"]["inmate_name"] == "张"
    assert body["filters"]["levels"] == [1, 2]
    assert body["filters"]["risk_dirs"] == ["suicide"]
    assert len(body["items"]) == 2
    first = body["items"][0]
    assert first["clue_id"] == "C-0001"
    assert first["area_name"] == "一监区"
    assert first["cell_name"] == "07监室"
    assert first["inmate_name"] == "张某某"
    assert first["source_version"] == "v2"
    assert first["review_status"] == "pending"
    assert first["review_status_label"] == "待复核"
    assert first["reason"] == "7B=实时风险"
    assert first["suggested_action"] == "人工复核"
    assert first["evidence"]
    assert first["risk_label"] == "自杀风险"
    # 多风险字段：旧线索无 explain.risk_dirs 时回退 [risk_dir]（主方向）
    assert first["risk_dir"] == "suicide"
    assert first["risk_dirs"] == ["suicide"]
    assert first["risk_labels"] == ["自杀风险"]
    # AI 判级 / 标准理由 / 对话批注透传（前端线索展开的「AI 判级」「对话批注」块）
    assert first["reason_standard"] == "明确自我伤害意图"
    assert first["reason_model"] == "模型补充：想死 + 今晚 + 上吊"
    assert first["semantic"]["reason"] == "7B=实时风险"
    assert first["committee"]["label"] == "real_risk"
    assert first["ai_review"]["status"] == "ready"
    assert first["dialog_annotation"]["status"] == "ready"
    assert first["dialog_annotation"]["lines"][0]["risk"] == "suicide"
    assert first["confidence"] == 0.9
    assert first["confidence_strength"] == "high"

    # SQL 口径：线索表 join 设备/犯人/监室；分页 LIMIT/OFFSET 参数化
    calls = db.calls_of("fetch_all")
    assert len(calls) == 3
    assert calls[0][1].startswith("SELECT c.level, c.explain FROM core.clues c")
    assert "LEFT JOIN public.device d" in calls[1][1]
    assert "LEFT JOIN public.inmate i" in calls[1][1]
    assert calls[1][2][-2:] == [20, 20]
    assert "%张%" in calls[1][2]
    assert "C-07" in calls[1][2]
    # 风险方向参数化：主/次两处 %s 各传一份方向数组
    assert "jsonb_array_elements_text" in calls[1][1]
    assert calls[1][2].count(["suicide"]) == 2
    assert "core.evidence" in calls[2][1]


def test_history_clues_legacy_row_degrades(make_client) -> None:
    db = FakeDB(rows=[[{"level": 3, "explain": None}], [legacy_clue_row()], []])
    client = make_client(db)
    response = client.get("/api/history/clues")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"]["rule_hits"] == 0
    item = body["items"][0]
    assert item["source_version"] == "旧 v1"
    assert item["rule_version"] == "legacy"
    assert item["grade_status"] == "待复核"
    assert item["review_status"] == "pending"
    # 旧线索无 explain：AI/批注字段按 None 降级，不崩
    assert item["semantic"] is None
    assert item["committee"] is None
    assert item["ai_review"] is None
    assert item["dialog_annotation"] is None
    assert item["reason_standard"] is None
    # 旧线索无 explain.risk_dirs：多风险字段回退 [risk_dir]，不崩
    assert item["risk_dir"] == "suicide"
    assert item["risk_dirs"] == ["suicide"]
    assert item["risk_labels"] == ["自杀风险"]
    # 2026-12-20 §2.5：无 audio_ref -> audio_available=false（旧线索不崩）
    assert item["audio_available"] is False


def test_history_clue_audio_available_and_sql_fallback(make_client) -> None:
    """历史线索行 audio_available（2026-12-20 §2.5）：audio_ref 或首个事件 clip_ref。

    SQL 复用 clues.AUDIO_REF_SQL：audio_ref -> event_ids[0] -> 合并卡 merged_from[0]
    的事件 clip_ref；合并卡回听（如 C-000704/C-000458）也由它兜底。
    """
    with_audio = clue_row(
        clue_id="C-AUDIO", audio_ref="BOX01/20261220/172540_001.wav"
    )
    merged_audio = clue_row(
        clue_id="C-MERGED",
        audio_ref=None,
        explain=explain_v2(
            context={"merged_from": ["SIM-1797758740023-ea8651"]}
        ),
    )
    legacy = legacy_clue_row()
    db = FakeDB(
        rows=[
            [{"level": 1, "explain": with_audio["explain"]}],
            [with_audio, merged_audio, legacy],
            [],
        ]
    )
    response = make_client(db).get("/api/history/clues")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["audio_available"] for item in items] == [True, False, False]

    # 列表 SQL 必须带 AUDIO_REF_SQL（clue.audio_ref -> event_ids[0] -> merged_from[0]）
    page_sql = db.calls_of("fetch_all")[1][1]
    assert clues_api.AUDIO_REF_SQL in page_sql
    assert "AS audio_ref" in page_sql
    assert "merged_from" in page_sql
    assert "event_ids" in page_sql

    # 直接构造行：audio_ref 为空但 SQL 已解析出合并卡 clip_ref -> true
    item = history.clue_history_item(
        clue_row(
            audio_ref="BOX01/20261219/093256_001.wav",
            explain=explain_v2(context={"merged_from": ["SIM-old"]}),
        )
    )
    assert item["audio_available"] is True


def test_history_clues_endpoint_multi_risk_item_and_filters_echo(make_client) -> None:
    """线索 tab：多风险 item（主方向在前）+ filters echo 归一不变。"""
    multi = clue_row(
        clue_id="C-MULTI",
        risk_dir="suicide",
        explain=explain_v2(risk_dirs=["suicide", "assault"]),
    )
    db = FakeDB(
        rows=[
            [{"level": 1, "explain": multi["explain"]}, {"level": 3, "explain": None}],
            [multi, legacy_clue_row()],
            [],
        ]
    )
    client = make_client(db)
    response = client.get("/api/history/clues", params={"risk_dir": "自杀,伤人"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filters"] == {
        "from_ms": None,
        "to_ms": None,
        "area_id": None,
        "cell_id": None,
        "inmate_name": None,
        "levels": None,
        "risk_dirs": ["suicide", "assault"],
        "status": "all",
    }
    first, second = body["items"]
    assert first["risk_dirs"] == ["suicide", "assault"]
    assert first["risk_labels"] == ["自杀风险", "伤人风险"]
    assert first["risk_dir"] == "suicide" and first["risk_label"] == "自杀风险"
    assert second["risk_dirs"] == ["suicide"]
    assert second["risk_labels"] == ["自杀风险"]
    page_call = db.calls_of("fetch_all")[1]
    assert "jsonb_array_elements_text" in page_call[1]
    assert page_call[2].count(["suicide", "assault"]) == 2
    assert "suicide" not in page_call[1] and "assault" not in page_call[1]


def test_history_clues_multi_risk_main_or_secondary_hit(make_client) -> None:
    """同一多风险 WHERE 下：主方向命中的行与次方向命中的行都能返回。"""
    main_hit = clue_row(clue_id="C-MAIN", risk_dir="assault", explain=explain_v2())
    secondary_hit = clue_row(
        clue_id="C-SECOND",
        risk_dir="danger",
        explain=explain_v2(risk_dirs=["assault"]),
    )
    db = FakeDB(
        rows=[
            [
                {"level": 1, "explain": main_hit["explain"]},
                {"level": 2, "explain": secondary_hit["explain"]},
            ],
            [main_hit, secondary_hit],
            [],
        ]
    )
    client = make_client(db)
    response = client.get("/api/history/clues", params={"risk_dir": "assault"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    first, second = body["items"]
    # 主方向命中：risk_dir 即 assault
    assert first["risk_dir"] == "assault"
    assert first["risk_dirs"] == ["assault"]
    # 次方向命中：core.clues.risk_dir 仍是主方向，次方向排在后面
    assert second["risk_dir"] == "danger"
    assert second["risk_dirs"] == ["danger", "assault"]
    assert second["risk_labels"] == ["危险", "伤人风险"]
    # 同一份 SQL/参数（主/次任一命中）
    page_call = db.calls_of("fetch_all")[1]
    assert "c.risk_dir = ANY(%s)" in page_call[1]
    assert "jsonb_array_elements_text" in page_call[1]
    assert page_call[2].count(["assault"]) == 2


def test_history_clues_invalid_page_and_range(make_client) -> None:
    db = FakeDB()
    client = make_client(db)
    assert client.get("/api/history/clues", params={"page": "0"}).status_code == 400
    assert client.get("/api/history/clues", params={"page_size": "-1"}).status_code == 400
    response = client.get(
        "/api/history/clues", params={"from_ms": "20", "to_ms": "10"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


# ---------- /api/history/messages ----------


def test_history_messages_excludes_clue_source_and_maps_fields(make_client) -> None:
    rows = [
        message_row(),
        message_row(message_id=102, ts=1_797_000_000_200, emotion="未评估", acoustic_tags=[]),
    ]
    db = FakeDB(
        ones=[{"total": 2}],
        rows=[[{"clue_id": "C-0001", "level": 1, "explain": explain_v2()}], rows],
    )
    client = make_client(db)
    response = client.get(
        "/api/history/messages",
        params={
            "from_ms": "1000",
            "to_ms": "2000",
            "area_id": "A-01",
            "inmate_name": "张",
            "levels": "1",
            "risk_dir": "suicide",
            "status": "pending",
            "page": "1",
            "page_size": "50",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert body["summary"] == {
        "total": 1,
        "l1": 1,
        "l2": 0,
        "l3": 0,
        "rule_hits": 3,
        "messages": 2,
    }
    first = body["items"][0]
    assert first["text"] == "我想死"
    assert first["emotion_label"] == "亢奋"
    assert first["acoustic_tags"] == ["尖叫", "哭泣"]
    assert first["clue_id"] == "C-0001"
    assert first["area_name"] == "一监区"
    assert first["cell_name"] == "07监室"
    assert first["inmate_name"] == "张某某"
    assert first["is_read"] is False
    # 未评估/旧标签统一按「正常」展示（与前端 deviationOf 口径一致）
    assert body["items"][1]["emotion_label"] == "正常"

    count_call = db.calls_of("fetch_one")[0]
    assert "FROM public.message m" in count_call[1]
    assert "COALESCE(m.source, '') <> %s" in count_call[1]
    assert "c.clue_id IS NOT NULL" in count_call[1]
    assert "%张%" in count_call[2] and "A-01" in count_call[2]
    assert count_call[2][-1] == "clue"
    # 消息 tab 的风险筛选与线索 tab 同口径（主/次任一命中、参数化）
    assert "jsonb_array_elements_text" in count_call[1]
    assert count_call[2].count(["suicide"]) == 2
    assert "suicide" not in count_call[1]
    page_call = db.calls_of("fetch_all")[1]
    assert "ORDER BY m.ts DESC" in page_call[1]
    assert "COALESCE(c.level, m.level)" in page_call[1]
    assert page_call[2][-1] == 50
    assert "clue" in page_call[2]
    summary_call = db.calls_of("fetch_all")[0]
    assert "c.clue_id IS NOT NULL" in summary_call[1]


def test_history_endpoint_invalid_filter_values(make_client) -> None:
    db = FakeDB()
    client = make_client(db)
    for params in (
        {"levels": "9"},
        {"risk_dir": "not-a-risk"},
        {"status": "nope"},
        {"from_ms": "x"},
    ):
        response = client.get("/api/history/clues", params=params)
        assert response.status_code == 400, (params, response.text)
        assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


# ---------- /api/history/rules ----------


def test_history_rules_endpoint_aggregates_and_filters(make_client) -> None:
    rows = [
        clue_row(clue_id="C-3", ts=3_000, level=2),
        legacy_clue_row(clue_id="C-L", ts=2_500),
        clue_row(
            clue_id="C-1",
            ts=1_000,
            level=1,
            explain=explain_v2(guards={"negation": True}, corrections={"floor_l2": True}),
        ),
    ]
    db = FakeDB(rows=[rows])
    client = make_client(db)
    response = client.get(
        "/api/history/rules",
        params={
            "from_ms": "1000",
            "to_ms": "5000",
            "area_id": "A-01",
            "inmate_name": "张",
            "levels": "1,2",
            "risk_dir": "suicide",
            "status": "pending",
            "rule": "hard_signal",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["trend_days"] == history.TREND_DAYS
    assert len(payload["trend"]) == history.TREND_DAYS
    assert payload["summary"]["total"] == 3
    assert payload["summary"]["rule_hits"] >= 3
    assert payload["total_hits"] == payload["summary"]["rule_hits"]
    assert [item["key"] for item in payload["items"]] == ["hard_signal"]
    item = payload["items"][0]
    assert item["label"] == "硬信号"
    assert item["block"] == "factors"
    assert item["count"] == 2
    assert item["recent"][0]["clue_id"] == "C-3"
    assert len(item["trend"]) == history.TREND_DAYS

    call = db.calls_of("fetch_all")[0]
    assert "ORDER BY c.ts DESC" in call[1]
    assert "%张%" in call[2]
    assert [1, 2] in call[2]
    # 规则 tab 的风险筛选同样走多风险 SQL（主/次任一命中、方向值只在参数里）
    assert "c.risk_dir = ANY(%s)" in call[1]
    assert "jsonb_array_elements_text" in call[1]
    assert call[2].count(["suicide"]) == 2
    assert "suicide" not in call[1]


def test_history_rules_invalid_rule_key(make_client) -> None:
    db = FakeDB()
    client = make_client(db)
    response = client.get("/api/history/rules", params={"rule": "nope"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []


def test_history_rules_all_legacy_no_crash(make_client) -> None:
    """筛选结果全是旧 v1 线索（explain 为空）：统计全 0，不崩。"""
    db = FakeDB(rows=[[legacy_clue_row(), legacy_clue_row(clue_id="C-LEGACY-B")]])
    client = make_client(db)
    response = client.get("/api/history/rules")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["summary"] == {
        "total": 2,
        "l1": 0,
        "l2": 0,
        "l3": 2,
        "rule_hits": 0,
    }
    assert len(payload["items"]) == len(history.RULE_ORDER)
    assert all(item["count"] == 0 for item in payload["items"])
    assert len(payload["trend"]) == history.TREND_DAYS


def test_history_messages_and_rules_risk_filter_multi_risk_sql(make_client) -> None:
    """消息 / 规则 tab 风险筛选与线索 tab 同口径（主/次任一命中、参数化）。"""
    message_db = FakeDB(ones=[{"total": 0}], rows=[[], []])
    message_client = make_client(message_db)
    response = message_client.get("/api/history/messages", params={"risk_dir": "伤人"})
    assert response.status_code == 200, response.text
    count_call = message_db.calls_of("fetch_one")[0]
    assert "c.risk_dir = ANY(%s)" in count_call[1]
    assert "jsonb_array_elements_text" in count_call[1]
    assert count_call[2].count(["assault"]) == 2
    assert "assault" not in count_call[1]
    summary_call = message_db.calls_of("fetch_all")[0]
    assert "jsonb_array_elements_text" in summary_call[1]
    assert summary_call[2].count(["assault"]) == 2

    rule_db = FakeDB(rows=[[]])
    rule_client = make_client(rule_db)
    response = rule_client.get("/api/history/rules", params={"risk_dir": "assault"})
    assert response.status_code == 200, response.text
    rule_call = rule_db.calls_of("fetch_all")[0]
    assert "c.risk_dir = ANY(%s)" in rule_call[1]
    assert "jsonb_array_elements_text" in rule_call[1]
    assert rule_call[2].count(["assault"]) == 2
    assert "assault" not in rule_call[1]


# ---------- /api/history/export ----------


def _assert_csv_response(response: Any, kind: str, header: str) -> str:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    disposition = response.headers["content-disposition"]
    assert "attachment" in disposition and ("history_%s_" % kind) in disposition
    text = response.text
    assert text.startswith(history.UTF8_BOM)
    body = text[len(history.UTF8_BOM) :]
    assert body.split("\r\n")[0] == header
    return body


def test_export_clues_csv(make_client) -> None:
    db = FakeDB(rows=[[clue_row()]])
    client = make_client(db)
    response = client.get(
        "/api/history/export", params={"type": "clues", "area_id": "A-01"}
    )
    body = _assert_csv_response(
        response,
        "clues",
        "时间,监区,监室,犯人,等级,风险方向,风险方向列表,摘要,来源版本,复核状态",
    )
    assert "一监区" in body and "07监室" in body and "张某某" in body
    assert "L1" in body and "自杀风险" in body and "v2" in body and "待复核" in body
    # 旧数据单方向：「风险方向」与原来一致，「风险方向列表」是单个英文 key
    assert "L1,自杀风险,suicide," in body
    # 导出不查证据表（with_evidence=False）
    assert len(db.calls_of("fetch_all")) == 1
    assert "core.evidence" not in db.calls_of("fetch_all")[0][1]


def test_export_clues_csv_multi_risk_columns(make_client) -> None:
    """导出多风险行：「风险方向」= 中文标签拼接，「风险方向列表」= 英文 key 拼接。"""
    multi = clue_row(
        clue_id="C-MULTI",
        risk_dir="suicide",
        explain=explain_v2(risk_dirs=["suicide", "assault"]),
    )
    db = FakeDB(rows=[[multi, legacy_clue_row()]])
    client = make_client(db)
    response = client.get("/api/history/export", params={"type": "clues"})
    body = _assert_csv_response(
        response,
        "clues",
        "时间,监区,监室,犯人,等级,风险方向,风险方向列表,摘要,来源版本,复核状态",
    )
    lines = [line for line in body.split("\r\n") if line]
    assert len(lines) == 3
    multi_cells = lines[1].split(",")
    assert multi_cells[5] == "自杀风险/伤人风险"
    assert multi_cells[6] == "suicide/assault"
    legacy_cells = lines[2].split(",")
    assert legacy_cells[5] == "自杀风险"
    assert legacy_cells[6] == "suicide"


def test_export_messages_csv(make_client) -> None:
    db = FakeDB(rows=[[message_row()]])
    client = make_client(db)
    response = client.get(
        "/api/history/export",
        params={"type": "messages", "area_id": "A-01", "from_ms": "1000"},
    )
    body = _assert_csv_response(
        response,
        "messages",
        "时间,监区,监室,犯人,原文,情绪,声学标签,关联线索",
    )
    assert "我想死" in body and "亢奋" in body
    assert "尖叫、哭泣" in body and "C-0001" in body
    export_params = db.calls_of("fetch_all")[0][2]
    assert "clue" in export_params
    assert export_params[-1] == history.EXPORT_LIMIT + 1
    # 消息导出的时间过滤走 m.ts（与消息列表同口径），不是线索 c.ts
    assert "m.ts >= %s" in db.calls_of("fetch_all")[0][1]


def test_export_rules_csv(make_client) -> None:
    db = FakeDB(rows=[[clue_row()]])
    client = make_client(db)
    response = client.get(
        "/api/history/export", params={"type": "rules", "to_ms": "5000"}
    )
    body = _assert_csv_response(
        response,
        "rules",
        "规则,分类,命中次数,占比,最近命中时间",
    )
    assert "硬信号,factors" in body


def test_export_limit_rejects_too_many_rows(make_client) -> None:
    rows = [clue_row(clue_id="C-%d" % index) for index in range(history.EXPORT_LIMIT + 1)]
    db = FakeDB(rows=[rows])
    client = make_client(db)
    response = client.get("/api/history/export", params={"type": "clues"})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "E_EXPORT_TOO_LARGE"
    assert "5000" in error["message"]


def test_export_messages_limit_rejects_too_many_rows(make_client) -> None:
    rows = [message_row(message_id=index) for index in range(history.EXPORT_LIMIT + 1)]
    db = FakeDB(rows=[rows])
    client = make_client(db)
    response = client.get("/api/history/export", params={"type": "messages"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_EXPORT_TOO_LARGE"


def test_export_invalid_type(make_client) -> None:
    db = FakeDB()
    client = make_client(db)
    response = client.get("/api/history/export", params={"type": "pdf"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "E_INVALID_PAYLOAD"
    assert db.calls == []
