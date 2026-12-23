"""离线单测：线索相关消息/解释接口（app/portal/api/clues_related.py，契约 §D）。

不依赖真实 PostgreSQL：FakeDB 桩按调用顺序返回预置结果并记录 SQL / 参数。
覆盖：
- event_ids / context_refs 解析，context_trace 证据拆因子，无证据时摘要回退；
- evidence 转写引文与消息文本匹配；
- messages 只含触发/证据消息（不含上下文句），role 归类、ts 升序、去重、ingest 口径兜底；
- GET /api/clues/{id}/related 的查询链路（core.clues -> event_ids -> core.evidence ->
  core.events -> public.message）、clue/factors/messages/context_refs/audio_url 契约字段、
  无音频标 false、线索不存在 404（HTTP 错误体）。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_clue_related.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-clue-related-test-secret")

from app.portal.api import clues_related  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：fetch_all / fetch_one 各自按调用顺序弹出预置结果，并记录 SQL。"""

    def __init__(self, rows=None, ones=None):
        self._rows = list(rows or [])
        self._ones = list(ones or [])
        self.calls = []  # [(kind, sql, params)]

    def fetch_all(self, sql, params=None):
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql, params=None):
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        return 1

    def calls_of(self, kind):
        return [call for call in self.calls if call[0] == kind]


def check(label, ok, detail=""):
    """打印一条断言结果并返回是否通过。"""
    if ok:
        print("[PASS] %s" % label)
        return True
    print("[FAIL] %s%s" % (label, ("：" + str(detail)) if detail else ""))
    return False


def expect_portal_error(fn):
    """执行 fn，返回捕获到的 PortalError；未抛异常返回 None。"""
    try:
        fn()
    except PortalError as exc:
        return exc
    return None


def clue_row(**overrides):
    """一条 core.clues(+device/inmate) 结果行（clues.clue_item 需要的字段）。"""
    row = {
        "clue_id": "C-000001",
        "ts": 1796183900000,
        "level": 1,
        "risk_dir": "suicide",
        "room": "监室-101",
        "node_id": "SIM-N01",
        "chair_summary": "上下文判级：语义=实时风险，证据分 70/100，等级 L1。",
        "grade_status": "待复核",
        "demo": 0,
        "audio_ref": "clips/C-000001.wav",
        "context_refs": [
            {"role": "prev", "ts": 1796183899000, "text": "我不想活了"},
            {"role": "next", "ts": 1796183901000, "text": "别冲动"},
        ],
        "session_id": "SIM-N01",
        "review_result": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "room_display": "监室-101",
        "device_inmate_id": "P-001",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
    }
    row.update(overrides)
    return row


def message_row(**overrides):
    """一条 public.message 结果行（related 只取 message_id/ts/text/node_id/clue_id）。"""
    row = {
        "message_id": 2,
        "ts": 1796183900000,
        "text": "我不想活了",
        "node_id": "SIM-N01",
        "clue_id": None,
    }
    row.update(overrides)
    return row


# ---------- 解析 ----------


def test_parse_event_ids():
    failures = 0
    cases = (
        ('["E-1", "E-2"]', ["E-1", "E-2"]),
        ('[" E-1 ", "", "E-1"]', ["E-1"]),
        (["E-1", "E-2", None], ["E-1", "E-2"]),
        ("", []),
        (None, []),
        ("not-json", []),
        ('{"a": 1}', []),
        (123, []),
    )
    for raw, expected in cases:
        actual = clues_related.parse_event_ids(raw)
        failures += 0 if check(
            "event_ids 解析 %r -> %r" % (raw, expected), actual == expected, actual
        ) else 1
    return failures


def test_parse_context_refs():
    failures = 0
    refs = clues_related.parse_context_refs(
        [
            {"role": "prev", "ts": 1, "text": "上一句"},
            {"role": "next", "ts": 2, "text": "  下一句  "},
            {"ts": 3, "text": "缺 role"},
            {"role": "current", "ts": 4, "text": ""},
            "bad-item",
            {"role": "prev", "ts": None, "text": ""},
        ]
    )
    failures += 0 if check(
        "context_refs 归一为 {role,ts,text} 并跳过坏条目/空条目",
        refs
        == [
            {"role": "prev", "ts": 1, "text": "上一句"},
            {"role": "next", "ts": 2, "text": "下一句"},
            {"role": "context", "ts": 3, "text": "缺 role"},
            {"role": "current", "ts": 4, "text": ""},
        ],
        refs,
    ) else 1
    failures += 0 if check(
        "context_refs 兼容 JSON 字符串 / dict / 坏 JSON",
        clues_related.parse_context_refs(
            json.dumps([{"role": "prev", "ts": 1, "text": "x"}], ensure_ascii=False)
        )
        == [{"role": "prev", "ts": 1, "text": "x"}]
        and clues_related.parse_context_refs({"role": "current", "ts": 5, "text": "本句"})
        == [{"role": "current", "ts": 5, "text": "本句"}]
        and clues_related.parse_context_refs("not-json") == [],
    ) else 1
    capped = clues_related.parse_context_refs(
        [{"role": "prev", "ts": index, "text": "第%d句" % index} for index in range(30)]
    )
    failures += 0 if check(
        "context_refs 最多 %d 条" % clues_related.MAX_CONTEXT_REFS,
        len(capped) == clues_related.MAX_CONTEXT_REFS,
        len(capped),
    ) else 1
    return failures


# ---------- 因子 ----------


def test_trace_factors():
    failures = 0
    factors = clues_related.trace_factors(
        "证据分 65/100（语义=实时风险40 + 硬信号25）；封顶：无；等级：L1。"
    )
    failures += 0 if check(
        "context_trace 拆成逐项因子（weight=分值/100）",
        [item["factor"] for item in factors] == ["semantic", "hard_signal"]
        and factors[0]["label"] == "语义=实时风险"
        and factors[0]["weight"] == 0.4
        and factors[1]["label"] == "硬信号"
        and factors[1]["weight"] == 0.25
        and all(item["detail"].startswith("证据分 65/100") for item in factors),
        factors,
    ) else 1
    failures += 0 if check(
        "context_trace 兼容中文逗号分隔",
        [item["factor"] for item in clues_related.trace_factors(
            "证据分 45/100（语义=不确定15，硬信号25 + 软风险词5）；封顶：无；等级：L2。"
        )]
        == ["semantic", "hard_signal", "soft_word"],
        clues_related.trace_factors(
            "证据分 45/100（语义=不确定15，硬信号25 + 软风险词5）；封顶：无；等级：L2。"
        ),
    ) else 1
    failures += 0 if check(
        "无法解析的 context_trace -> []；未知标签 -> context_trace 键",
        clues_related.trace_factors("没有分数信息") == []
        and clues_related.trace_factor_key("语义=实时风险") == "semantic"
        and clues_related.trace_factor_key("未知因子") == "context_trace",
        (
            clues_related.trace_factors("没有分数信息"),
            clues_related.trace_factor_key("未知因子"),
        ),
    ) else 1
    return failures


def test_build_factors():
    failures = 0
    evidence = [
        {
            "etype": "transcript",
            "proposition": "整句转写：「我不想活了」",
            "reliability": 0.92,
            "audio_seg": "clips/C-1.wav",
        },
        {
            "etype": "context_trace",
            "proposition": "证据分 65/100（语义=实时风险40 + 硬信号25）；封顶：无；等级：L1。",
            "reliability": 0.7,
            "audio_seg": None,
        },
    ]
    factors = clues_related.build_factors(evidence, clue_row())
    failures += 0 if check(
        "证据行 -> factor/label/weight/detail；context_trace 展开",
        [item["factor"] for item in factors]
        == ["transcript", "semantic", "hard_signal"]
        and factors[0]["weight"] == 0.92
        and factors[0]["detail"] == "整句转写：「我不想活了」"
        and factors[2]["weight"] == 0.25,
        factors,
    ) else 1
    fallback = clues_related.build_factors([], clue_row())
    failures += 0 if check(
        "无 evidence -> 回退 risk_dir/chair_summary 摘要因子（与线索列表同口径）",
        len(fallback) == 2
        and fallback[0]["factor"] == "risk_dir"
        and fallback[0]["label"] == "自杀风险"
        and fallback[0]["weight"] == 0.8
        and fallback[1]["factor"] == "chair_summary",
        fallback,
    ) else 1
    many = clues_related.build_factors(
        [
            {"etype": "acoustic_%d" % index, "proposition": "证据%d" % index, "reliability": 0.5}
            for index in range(12)
        ],
        clue_row(),
    )
    failures += 0 if check(
        "因子最多 %d 条" % clues_related.MAX_FACTORS,
        len(many) == clues_related.MAX_FACTORS,
        len(many),
    ) else 1
    return failures


def test_quotes():
    failures = 0
    quotes = clues_related.extract_quotes(
        [
            {"proposition": "整句转写：「我不想活了」"},
            {"proposition": "「别过来」与「我怕」"},
            {"proposition": "无引文"},
            {"proposition": "「x」"},  # 单字符引文丢弃
        ]
    )
    failures += 0 if check(
        "evidence 引文提取并去重/丢弃单字",
        quotes == ["我不想活了", "别过来", "我怕"],
        quotes,
    ) else 1
    failures += 0 if check(
        "消息文本命中引文（双向包含，容忍截断/多余语气词）",
        clues_related.text_matches_quotes("我不想活了", quotes)
        and clues_related.text_matches_quotes("我不想活了啊啊", quotes)
        and clues_related.text_matches_quotes("我不想活", quotes)
        and not clues_related.text_matches_quotes("今天食堂吃什么", quotes)
        and not clues_related.text_matches_quotes("", quotes)
        # 2 字短句不按截断匹配（避免「别过」误挂到「别过来」）
        and not clues_related.text_matches_quotes("别过", quotes),
    ) else 1
    return failures


# ---------- 消息归类 ----------


def test_build_message_items():
    failures = 0
    clue = clue_row(ts=10000)
    trigger_pairs = {("SIM-N01", 12000)}
    evidence_pairs = {("SIM-N01", 15000)}
    candidates = [
        message_row(message_id=1, ts=9000, text="早上吃什么"),
        message_row(message_id=2, ts=12000, text="我不想活了"),
        message_row(message_id=3, ts=15000, text="刀我藏好了"),
        message_row(message_id=4, ts=14000, text="别过来啊"),
        message_row(message_id=5, ts=13000, text="另起一句", clue_id="C-000001"),
        message_row(message_id=6, ts=11000, text="别的节点消息", node_id="N-2"),
        message_row(message_id=2, ts=12000, text="我不想活了"),  # 重复行应去重
    ]
    items = clues_related.build_message_items(
        clue,
        candidates,
        trigger_pairs,
        evidence_pairs,
        ["别过来"],
        "C-000001",
        "/api/clues/C-000001/audio",
        True,
    )
    failures += 0 if check(
        "messages 只含 trigger/evidence，按 ts 升序且去重（上下文句被排除）",
        [item["message_id"] for item in items] == [2, 5, 4, 3]
        and [item["role"] for item in items]
        == ["trigger", "trigger", "evidence", "evidence"],
        [(item["message_id"], item["role"], item["ts"]) for item in items],
    ) else 1
    failures += 0 if check(
        "messages 字段契约：message_id/ts/text/node_id/role/audio_available/audio_url",
        set(items[0].keys())
        == {
            "message_id",
            "ts",
            "text",
            "node_id",
            "role",
            "audio_available",
            "audio_url",
        }
        and items[0]["audio_available"] is True
        and items[0]["audio_url"] == "/api/clues/C-000001/audio",
        items[0],
    ) else 1

    fallback = clues_related.build_message_items(
        clue,
        [
            message_row(message_id=11, ts=10600, text="之后的句子"),
            message_row(message_id=12, ts=9000, text="之后的另一句"),
        ],
        set(),
        set(),
        [],
        "C-000001",
        None,
        False,
    )
    failures += 0 if check(
        "无 trigger 映射时兜底取同 node±120s 之前最近一条（与 ingest 同序）",
        [item["message_id"] for item in fallback] == [12]
        and fallback[0]["role"] == "trigger"
        and fallback[0]["audio_available"] is False
        and fallback[0]["audio_url"] is None,
        fallback,
    ) else 1
    empty = clues_related.build_message_items(
        clue, [], set(), set(), [], "C-000001", None, False
    )
    failures += 0 if check("无候选消息 -> []", empty == [], empty) else 1
    return failures


# ---------- 完整响应 ----------


def related_fixture():
    """一条 v3 线索的完整结果序列（按 build_related 的查询顺序排列）。"""
    clue = clue_row()
    evidence = [
        {
            "etype": "transcript",
            "proposition": "整句转写：「我不想活了」",
            "reliability": 0.9,
            "audio_seg": "clips/C-000001.wav",
        },
        {
            "etype": "context_trace",
            "proposition": "证据分 65/100（语义=实时风险40 + 硬信号25）；封顶：无；等级：L1。",
            "reliability": 0.7,
            "audio_seg": None,
        },
    ]
    event = {
        "event_id": "E-000001",
        "node_id": "SIM-N01",
        "ts": 1796183900000,
        "clip_ref": "clips/C-000001.wav",
    }
    messages = [
        message_row(message_id=2, ts=1796183900000, text="我不想活了"),
        message_row(message_id=3, ts=1796183850000, text="早上食堂吃什么"),
    ]
    return clue, evidence, event, messages


def test_build_related():
    failures = 0
    clue, evidence, event, messages = related_fixture()
    db = FakeDB(
        rows=[[clue], evidence, [event], [event], messages],
        ones=[{"event_ids": '["E-000001"]'}],
    )
    result = clues_related.build_related(db, "C-000001")

    failures += 0 if check(
        "响应顶层字段：clue/factors/messages/context_refs/audio_url",
        set(result.keys())
        == {"clue", "factors", "messages", "context_refs", "audio_url"},
        result.keys(),
    ) else 1
    failures += 0 if check(
        "clue 子字段契约完整",
        set(result["clue"].keys())
        == {
            "clue_id",
            "level",
            "risk_dir",
            "risk_label",
            "room",
            "inmate_id",
            "inmate_name",
            "ts",
            "grade_status",
            "demo",
            "audio_available",
        }
        and result["clue"]["clue_id"] == "C-000001"
        and result["clue"]["risk_label"] == "自杀风险"
        and result["clue"]["room"] == "监室-101"
        and result["clue"]["inmate_name"] == "张某某"
        and result["clue"]["grade_status"] == "待复核"
        and result["clue"]["demo"] is False
        and result["clue"]["audio_available"] is True,
        result["clue"],
    ) else 1
    failures += 0 if check(
        "factors：evidence + context_trace 展开",
        [item["factor"] for item in result["factors"]]
        == ["transcript", "semantic", "hard_signal"]
        and result["factors"][0]["weight"] == 0.9,
        result["factors"],
    ) else 1
    failures += 0 if check(
        "messages 只有触发消息（上下文句不进入）",
        len(result["messages"]) == 1
        and result["messages"][0]["message_id"] == 2
        and result["messages"][0]["role"] == "trigger"
        and "早上食堂吃什么" not in [item["text"] for item in result["messages"]],
        result["messages"],
    ) else 1
    failures += 0 if check(
        "context_refs 归一（上下文只放这里）",
        result["context_refs"]
        == [
            {"role": "prev", "ts": 1796183899000, "text": "我不想活了"},
            {"role": "next", "ts": 1796183901000, "text": "别冲动"},
        ],
        result["context_refs"],
    ) else 1
    failures += 0 if check(
        "audio_url 统一走 /api/clues/{id}/audio",
        result["audio_url"] == "/api/clues/C-000001/audio",
        result["audio_url"],
    ) else 1

    sqls = db.calls_of("fetch_all")
    event_ids_sql = db.calls_of("fetch_one")[0][1]
    failures += 0 if check(
        "查询链路：event_ids -> core.evidence -> core.events -> public.message",
        "SELECT event_ids FROM core.clues WHERE clue_id = %s" in event_ids_sql
        and "FROM core.evidence WHERE clue_id = %s" in sqls[1][1]
        and "FROM core.events WHERE event_id = ANY(%s)" in sqls[2][1]
        and "FROM core.events WHERE clip_ref = ANY(%s)" in sqls[3][1]
        and "FROM message m" in sqls[4][1]
        and "m.clue_id = %s" in sqls[4][1]
        and "m.node_id = ANY(%s)" in sqls[4][1]
        and "BETWEEN %s AND %s" in sqls[4][1]
        and sqls[4][2][0] == "C-000001"
        and sqls[4][2][1] == ["SIM-N01"]
        and sqls[4][2][2] == 1796183900000 - clues_related.RELATED_WINDOW_MS
        and sqls[4][2][3] == 1796183900000 + clues_related.RELATED_WINDOW_MS,
        [(call[0], call[1], call[2]) for call in db.calls],
    ) else 1
    return failures


def test_build_related_without_audio_and_missing():
    failures = 0
    clue, evidence, event, messages = related_fixture()
    clue_no_audio = dict(clue, audio_ref=None)
    db = FakeDB(
        rows=[[clue_no_audio], evidence, [event], [event], messages],
        ones=[{"event_ids": '["E-000001"]'}],
    )
    result = clues_related.build_related(db, "C-000001")
    failures += 0 if check(
        "无音频：clue/messages 的 audio_available=false，url 仍统一",
        result["clue"]["audio_available"] is False
        and all(item["audio_available"] is False for item in result["messages"])
        and result["audio_url"] == "/api/clues/C-000001/audio",
        (result["clue"], result["messages"]),
    ) else 1

    missing_db = FakeDB(rows=[[]])
    err = expect_portal_error(lambda: clues_related.build_related(missing_db, "C-404"))
    failures += 0 if check(
        "线索不存在 -> 404 E_NOT_FOUND 且只查一次",
        err is not None
        and err.code == "E_NOT_FOUND"
        and err.status == 404
        and len(missing_db.calls) == 1,
        (repr(err), missing_db.calls),
    ) else 1

    # event_ids 为空 + 无 evidence：不查 core.events，只查 clue/evidence/message
    clue_plain = clue_row(audio_ref=None, context_refs=[])
    plain_db = FakeDB(rows=[[clue_plain], [], []], ones=[{"event_ids": None}])
    plain = clues_related.build_related(plain_db, "C-000001")
    failures += 0 if check(
        "无 event_ids/evidence 时不查 core.events；factors 回退摘要",
        len(plain["messages"]) == 0
        and plain["context_refs"] == []
        and [item["factor"] for item in plain["factors"]]
        == ["risk_dir", "chair_summary"]
        and not any(
            "FROM core.events WHERE event_id = ANY" in call[1]
            or "FROM core.events WHERE clip_ref = ANY" in call[1]
            for call in plain_db.calls
        ),
        (plain["factors"], plain_db.calls),
    ) else 1
    return failures


# ---------- HTTP 层 ----------


def test_http_endpoints():
    failures = 0
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(clues_related.router, prefix="/api")

    @app.exception_handler(PortalError)
    async def _portal_error_handler(request, exc):  # noqa: ANN001
        return JSONResponse(exc.payload(), status_code=exc.status)

    clue, evidence, event, messages = related_fixture()
    db = FakeDB(
        rows=[[clue], evidence, [event], [event], messages],
        ones=[{"event_ids": '["E-000001"]'}],
    )
    app.state.portal = SimpleNamespace(db=db, config=None, auth=None)
    client = TestClient(app)

    resp = client.get("/api/clues/C-000001/related")
    body = resp.json()
    failures += 0 if check(
        "GET /api/clues/{id}/related 200（大屏免登录）",
        resp.status_code == 200
        and body["clue"]["clue_id"] == "C-000001"
        and body["messages"][0]["role"] == "trigger"
        and body["context_refs"][0]["role"] == "prev"
        and body["audio_url"] == "/api/clues/C-000001/audio",
        (resp.status_code, body),
    ) else 1

    app.state.portal = SimpleNamespace(db=FakeDB(rows=[[]]), config=None, auth=None)
    resp = client.get("/api/clues/C-404/related")
    failures += 0 if check(
        "GET related 线索不存在 -> 404 E_NOT_FOUND 错误体",
        resp.status_code == 404
        and resp.json()["error"]["code"] == "E_NOT_FOUND",
        (resp.status_code, resp.text),
    ) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== 线索相关消息/解释（契约 §D）离线单测 ==")
    failures = 0
    for test in (
        test_parse_event_ids,
        test_parse_context_refs,
        test_trace_factors,
        test_build_factors,
        test_quotes,
        test_build_message_items,
        test_build_related,
        test_build_related_without_audio_and_missing,
        test_http_endpoints,
    ):
        print("-- %s --" % test.__name__)
        try:
            failures += test()
        except Exception as exc:  # 单个用例异常也计入失败，便于定位
            failures += 1
            print("[FAIL] %s 抛出未预期异常：%s: %s" % (test.__name__, type(exc).__name__, exc))
    if failures:
        print("\n结果：%d 项断言失败" % failures)
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
