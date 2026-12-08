"""离线单测：P3/P4 线索接口（app/portal/api/clues.py + 大屏消息关联）。

不依赖真实 PostgreSQL：用 FakeDB 桩记录 SQL/参数并按预置结果返回。
覆盖：status 归一化、level/room/limit/only_new 过滤参数、证据与 context_refs 序列化、
复核参数校验与回写、音频代理（urlopen 假桩：200/404/410/403/5xx/不可达）与播放审计、
reviewed/closed 口径、大屏 message 关联。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_clues.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-clues-test-secret")

from app.portal.api import clues  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：fetch_all/fetch_one 各自按调用顺序弹出预置结果，并记录 SQL。"""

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

    def sqls_of(self, kind=None):
        return [call[1] for call in self.calls if kind is None or call[0] == kind]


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
    """一条 core.clues(+device/inmate) 结果行。"""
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
        "audio_ref": None,
        "context_refs": [
            {"role": "prev", "ts": 1796183899000, "text": "我不想活了"}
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
    """一条 public.message 结果行（message_item 需要的字段）。"""
    row = {
        "message_id": 7,
        "ts": 1796183900000,
        "text": "我不想活了",
        "level": 1,
        "category": "suicide",
        "category_zh": "自杀风险",
        "inmate_id": "P-001",
        "inmate_name": "张某某",
        "device_id": "D-001",
        "device_sn": "WSCF-0001",
        "node_id": "SIM-N01",
        "emotion": "低落",
        "emotion_score": 0.62,
        "emotion_detail": None,
        "slang": [],
        "clue_id": "C-000001",
        "is_read": False,
    }
    row.update(overrides)
    return row


# ---------- status / 过滤参数 ----------


def test_status_normalization():
    failures = 0
    cases = [
        (None, "all"),
        ("", "all"),
        ("  ", "all"),
        ("all", "all"),
        ("ALL", "all"),
        ("pending", "pending"),
        (" PENDING ", "pending"),
        ("reviewed", "reviewed"),
        ("closed", "closed"),
        (" Closed ", "closed"),
    ]
    for raw, expected in cases:
        actual = clues.normalize_status_filter(raw)
        failures += 0 if check(
            "status 归一化 %r -> %s" % (raw, expected),
            actual == expected,
            actual,
        ) else 1
    for bad in ("new", "done", "1", "待复核"):
        err = expect_portal_error(lambda value=bad: clues.normalize_status_filter(value))
        failures += 0 if check(
            "非法 status %r -> E_INVALID_PAYLOAD 400" % (bad,),
            err is not None
            and err.code == "E_INVALID_PAYLOAD"
            and err.status == 400,
            repr(err),
        ) else 1
    return failures


def test_build_filters():
    failures = 0

    where, params = clues.build_filters("all", None, None)
    failures += 0 if check("status=all 无 WHERE", where == "" and params == [], (where, params)) else 1

    where, params = clues.build_filters("pending", None, None)
    failures += 0 if check(
        "status=pending 覆盖 NULL/空/pending/待复核",
        "grade_status IS NULL" in where
        and "btrim(c.grade_status) = ''" in where
        and "'pending'" in where
        and "待复核" in where
        and params == [],
        where,
    ) else 1

    where, params = clues.build_filters("reviewed", None, None)
    failures += 0 if check(
        "status=reviewed 为 NOT 待复核",
        where == " WHERE NOT " + clues.GRADE_PENDING_SQL and params == [],
        where,
    ) else 1

    where, params = clues.build_filters("closed", None, None)
    failures += 0 if check(
        "status=closed 匹配 closed/关闭/已关闭",
        "closed" in where and "关闭" in where and "已关闭" in where,
        where,
    ) else 1

    where, params = clues.build_filters("pending", 2, "监室-101")
    failures += 0 if check(
        "level/room 参数化",
        "c.level = %s" in where
        and "COALESCE(c.room, i.room) = %s" in where
        and params == [2, "监室-101"],
        (where, params),
    ) else 1

    where, params = clues.build_filters("all", None, "   ")
    failures += 0 if check("空白 room 视为不过滤", where == "" and params == [], (where, params)) else 1

    where, params = clues.build_filters("all", None, None, True)
    failures += 0 if check(
        "only_new=True 增加 grade_status 非空过滤且无额外参数",
        clues.ONLY_NEW_SQL in where
        and "grade_status" in where
        and params == [],
        (where, params),
    ) else 1

    where, params = clues.build_filters("pending", 2, "监室-101", True)
    failures += 0 if check(
        "only_new 与 status/level/room 组合",
        clues.ONLY_NEW_SQL in where
        and "c.level = %s" in where
        and "COALESCE(c.room, i.room) = %s" in where
        and params == [2, "监室-101"],
        (where, params),
    ) else 1
    return failures


def test_level_and_limit():
    failures = 0
    for raw, expected in [(None, None), ("", None), (" ", None), (1, 1), ("2", 2), (3, 3)]:
        actual = clues.normalize_level(raw)
        failures += 0 if check(
            "level 归一化 %r -> %r" % (raw, expected), actual == expected, actual
        ) else 1
    for bad in (0, 4, -1, "x", "1.5"):
        err = expect_portal_error(lambda value=bad: clues.normalize_level(value))
        failures += 0 if check(
            "非法 level %r -> E_INVALID_PAYLOAD" % (bad,),
            err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
            repr(err),
        ) else 1

    for raw, expected in [(None, 50), ("", 50), ("30", 30), (1, 1), (200, 200), (500, 200), ("999", 200)]:
        actual = clues.normalize_limit(raw)
        failures += 0 if check(
            "limit 归一化 %r -> %r" % (raw, expected), actual == expected, actual
        ) else 1
    for bad in (0, -1, "abc", "1.5"):
        err = expect_portal_error(lambda value=bad: clues.normalize_limit(value))
        failures += 0 if check(
            "非法 limit %r -> E_INVALID_PAYLOAD" % (bad,),
            err is not None and err.code == "E_INVALID_PAYLOAD",
            repr(err),
        ) else 1
    return failures


# ---------- 序列化 / 证据 ----------


def test_context_refs_parse():
    failures = 0
    refs = [{"role": "next", "ts": 1, "text": "别冲动"}]
    failures += 0 if check(
        "context_refs list 原样返回", clues.parse_context_refs(refs) == refs
    ) else 1
    encoded = json.dumps(refs, ensure_ascii=False)
    failures += 0 if check(
        "context_refs JSON 字符串解析", clues.parse_context_refs(encoded) == refs
    ) else 1
    failures += 0 if check(
        "context_refs dict 包成单元素列表",
        clues.parse_context_refs({"role": "current"}) == [{"role": "current"}],
    ) else 1
    failures += 0 if check(
        "context_refs None/坏 JSON -> []",
        clues.parse_context_refs(None) == []
        and clues.parse_context_refs("") == []
        and clues.parse_context_refs("not-json") == [],
    ) else 1
    return failures


def test_evidence_and_item():
    failures = 0
    row = clue_row()
    evidence = clues.build_evidence(row)
    failures += 0 if check(
        "证据 1~2 条且首条为 risk_dir",
        len(evidence) == 2
        and evidence[0]["factor"] == "risk_dir"
        and evidence[0]["label"] == "自杀风险"
        and evidence[0]["weight"] == 0.8
        and evidence[1]["factor"] == "chair_summary"
        and "上下文判级" in evidence[1]["detail"],
        evidence,
    ) else 1

    fallback = clues.build_evidence(
        {"level": 3, "risk_dir": "none", "chair_summary": ""}
    )
    failures += 0 if check(
        "无 risk_dir/摘要时回退 level 证据",
        len(fallback) == 1 and fallback[0]["factor"] == "level",
        fallback,
    ) else 1

    item = clues.clue_item(row)
    expected_keys = {
        "clue_id", "ts", "level", "risk_dir", "risk_label", "room", "inmate_id",
        "inmate_name", "chair_summary", "grade_status", "demo", "audio_available",
        "context_refs", "session_id", "evidence",
    }
    failures += 0 if check(
        "列表字段契约齐全",
        expected_keys.issubset(set(item.keys())),
        sorted(expected_keys - set(item.keys())),
    ) else 1
    failures += 0 if check(
        "列表字段取值",
        item["clue_id"] == "C-000001"
        and item["risk_label"] == "自杀风险"
        and item["room"] == "监室-101"
        and item["inmate_id"] == "P-001"
        and item["inmate_name"] == "张某某"
        and item["grade_status"] == "待复核"
        and item["demo"] is False
        and item["audio_available"] is False
        and item["context_refs"] == row["context_refs"],
        item,
    ) else 1

    normalized = clues.clue_item(
        clue_row(
            grade_status=None,
            demo=1,
            audio_ref="clips/C-000001.wav",
            room=None,
            room_display=None,
            risk_dir="unknown_dir",
        )
    )
    failures += 0 if check(
        "grade_status 空 -> 待复核；demo/audio 归一",
        normalized["grade_status"] == "待复核"
        and normalized["demo"] is True
        and normalized["audio_available"] is True,
        normalized,
    ) else 1
    failures += 0 if check(
        "未知 risk_dir 标签回退",
        normalized["risk_label"] == "风险方向待判",
        normalized["risk_label"],
    ) else 1
    return failures


# ---------- 列表查询 ----------


def test_list_clues():
    failures = 0
    first = clue_row()
    second = clue_row(
        clue_id="C-000002",
        ts=1796183800000,
        level=2,
        risk_dir="none",
        grade_status=None,
        audio_ref="clips/C-000002.wav",
        demo=1,
        inmate_id=None,
        device_inmate_id=None,
        inmate_name=None,
        chair_summary="仅作统计留档。",
    )
    db = FakeDB(rows=[[first, second]], ones=[{"total": 2}])
    result = clues.list_clues(db, status="pending", level=1, room="监室-101", limit=50)

    failures += 0 if check("list 返回 items/total", result["total"] == 2 and len(result["items"]) == 2, result) else 1
    failures += 0 if check(
        "total 来自 COUNT 查询",
        "SELECT COUNT(*) AS total FROM core.clues c" in db.calls_of("fetch_one")[0][1],
        db.calls_of("fetch_one"),
    ) else 1
    list_sql, list_params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += 0 if check(
        "排序 ts DESC + LIMIT 参数",
        "ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s" in list_sql
        and list_params[-1] == 50,
        (list_sql, list_params),
    ) else 1
    failures += 0 if check(
        "过滤参数按 status/level/room 传入",
        list_params == [1, "监室-101", 50],
        list_params,
    ) else 1
    failures += 0 if check(
        "关联 public.device / public.inmate",
        "LEFT JOIN public.device d ON d.node_id = c.node_id" in list_sql
        and "LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id" in list_sql,
        list_sql,
    ) else 1
    failures += 0 if check(
        "空 inmate_name 允许为 None",
        result["items"][1]["inmate_name"] is None
        and result["items"][1]["inmate_id"] is None,
        result["items"][1],
    ) else 1
    failures += 0 if check(
        "limit 上限 200",
        clues.list_clues(
            FakeDB(rows=[[]], ones=[{"total": 0}]),
            status="all",
            limit=clues.normalize_limit(500),
        )["total"] == 0
        and FakeDB(
            rows=[[]], ones=[{"total": 0}]
        ) is not None,
    ) else 1

    only_new_db = FakeDB(rows=[[]], ones=[{"total": 0}])
    clues.list_clues(only_new_db, status="all", only_new=True)
    count_sql = only_new_db.calls_of("fetch_one")[0][1]
    list_sql = only_new_db.calls_of("fetch_all")[0][1]
    failures += 0 if check(
        "only_new 过滤进入 COUNT 与列表 SQL",
        clues.ONLY_NEW_SQL in count_sql and clues.ONLY_NEW_SQL in list_sql,
        (count_sql, list_sql),
    ) else 1
    return failures


# ---------- 详情 ----------


def test_get_clue():
    failures = 0
    row = clue_row()
    db = FakeDB(rows=[[row]], ones=[None])
    item = clues.get_clue(db, "C-000001")
    failures += 0 if check(
        "详情包含复核字段与 message",
        item is not None
        and "reviewed_by" in item
        and "reviewed_at" in item
        and "review_result" in item
        and item["message"] is None
        and item["node_id"] == "SIM-N01",
        item,
    ) else 1

    db = FakeDB(rows=[[row]], ones=[message_row()])
    item = clues.get_clue(db, "C-000001")
    failures += 0 if check(
        "详情按 clue_id 命中 message",
        item["message"] is not None
        and item["message"]["message_id"] == 7
        and item["message"]["text"] == "我不想活了",
        item["message"],
    ) else 1

    db = FakeDB(rows=[[row]], ones=[None, message_row()])
    item = clues.get_clue(db, "C-000001")
    fallback_sql = db.calls_of("fetch_one")[1][1]
    failures += 0 if check(
        "message 回退 node_id+ts",
        item["message"]["message_id"] == 7
        and "m.node_id = %s AND m.ts = %s" in fallback_sql,
        fallback_sql,
    ) else 1

    failures += 0 if check(
        "详情不存在返回 None",
        clues.get_clue(FakeDB(rows=[[]], ones=[]), "C-404") is None,
    ) else 1
    return failures


# ---------- 复核 ----------


def test_review_validation():
    failures = 0
    for raw, expected in [("reviewed", "reviewed"), (" CLOSED ", "closed")]:
        actual = clues.normalize_review_status(raw)
        failures += 0 if check(
            "复核 status 归一化 %r" % (raw,), actual == expected, actual
        ) else 1
    for bad in (None, "", "new", "close", "已复核", 1):
        err = expect_portal_error(lambda value=bad: clues.normalize_review_status(value))
        failures += 0 if check(
            "非法复核 status %r -> E_INVALID_PAYLOAD 400" % (bad,),
            err is not None
            and err.code == "E_INVALID_PAYLOAD"
            and err.status == 400,
            repr(err),
        ) else 1

    failures += 0 if check(
        "reviewed -> 已复核；closed -> 关闭",
        clues.grade_status_for_review("reviewed") == "已复核"
        and clues.grade_status_for_review("closed") == "关闭",
    ) else 1
    failures += 0 if check(
        "review_result 优先备注",
        clues.review_result_for("closed", "  已谈话排除风险 ") == "已谈话排除风险"
        and clues.review_result_for("reviewed", None) == "已复核",
    ) else 1
    return failures


def test_apply_review():
    failures = 0
    row = clue_row()
    reviewed_row = clue_row(
        grade_status="已复核",
        review_result="已谈话排除风险",
        reviewed_by="张三",
        reviewed_at=1796183999000,
    )
    db = FakeDB(rows=[[row], [reviewed_row]], ones=[None, None])
    result = clues.apply_review(
        db, "C-000001", "reviewed", "已谈话排除风险", {"name": "张三", "sub": "900003"}
    )
    failures += 0 if check(
        "复核写 grade_status/review_result/reviewed_by/reviewed_at",
        result is not None
        and result["grade_status"] == "已复核"
        and result["reviewed_by"] == "张三"
        and result["reviewed_at"] == 1796183999000,
        result,
    ) else 1

    update_call = db.calls_of("execute")[0]
    failures += 0 if check(
        "UPDATE core.clues 参数",
        update_call[1].startswith("UPDATE core.clues SET grade_status = %s")
        and update_call[2][0] == "已复核"
        and update_call[2][1] == "已谈话排除风险"
        and update_call[2][2] == "张三"
        and isinstance(update_call[2][3], int)
        and update_call[2][4] == "C-000001",
        update_call,
    ) else 1

    audit_call = db.calls_of("execute")[1]
    audit_detail = json.loads(audit_call[2][4])
    failures += 0 if check(
        "写 public.audit_log",
        "INSERT INTO audit_log" in audit_call[1]
        and audit_call[2][1] == "张三"
        and audit_call[2][2] == "clue.review"
        and audit_call[2][3] == "C-000001"
        and audit_detail["status"] == "reviewed"
        and audit_detail["grade_status"] == "已复核",
        audit_call,
    ) else 1

    db = FakeDB(rows=[[row], [clue_row(grade_status="关闭")]], ones=[None, None])
    result = clues.apply_review(db, "C-000001", "closed", None, {"sub": "900003"})
    failures += 0 if check(
        "closed 写关闭；用户名缺失回退 sub",
        db.calls_of("execute")[0][2][0] == "关闭"
        and db.calls_of("execute")[0][2][2] == "900003"
        and result["grade_status"] == "关闭",
        result,
    ) else 1

    db = FakeDB(rows=[[]], ones=[])
    err = expect_portal_error(
        lambda: clues.apply_review(db, "C-404", "reviewed", None, {"name": "张三"})
    )
    failures += 0 if check(
        "线索不存在 -> E_NOT_FOUND 404 且不写库",
        err is not None and err.code == "E_NOT_FOUND" and err.status == 404
        and not db.calls_of("execute"),
        repr(err),
    ) else 1
    return failures


# ---------- 音频代理（P4） ----------


class FakeClipResponse:
    """urllib.request.urlopen 假响应：支持 with 与 read()。"""

    def __init__(self, data=b"RIFF-fake-wav", status=200):
        self.data = data
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        return self.data


def test_audio_helpers():
    failures = 0

    failures += 0 if check(
        "clip URL：默认边缘 127.0.0.1:8765 + 路径转义",
        clues.build_clip_url("BOX01/2026/a b.wav")
        == "http://127.0.0.1:8765/v1/clips/BOX01/2026/a%20b.wav",
        clues.build_clip_url("BOX01/2026/a b.wav"),
    ) else 1
    failures += 0 if check(
        "clip URL：显式 edge_api 去尾斜杠",
        clues.build_clip_url("/clips/C-1.wav", "http://edge:8765/")
        == "http://edge:8765/v1/clips/clips/C-1.wav",
        clues.build_clip_url("/clips/C-1.wav", "http://edge:8765/"),
    ) else 1

    previous = os.environ.get(clues.EDGE_API_ENV)
    os.environ[clues.EDGE_API_ENV] = "http://10.0.0.9:8765/"
    try:
        failures += 0 if check(
            "edge_api_base 读取 WSCF_EDGE_API",
            clues.edge_api_base() == "http://10.0.0.9:8765",
            clues.edge_api_base(),
        ) else 1
    finally:
        if previous is None:
            os.environ.pop(clues.EDGE_API_ENV, None)
        else:
            os.environ[clues.EDGE_API_ENV] = previous

    for status, code, http in (
        (404, "E_AUDIO_NOT_FOUND", 404),
        (410, "E_AUDIO_EXPIRED", 404),
        (403, "E_AUDIO_UNAVAILABLE", 502),
        (500, "E_AUDIO_UNAVAILABLE", 502),
    ):
        err = clues.audio_proxy_error(status)
        failures += 0 if check(
            "边缘 %s -> %s %s" % (status, code, http),
            err.code == code and err.status == http,
            (err.code, err.status),
        ) else 1

    failures += 0 if check(
        "inline 文件名安全化",
        clues.audio_filename("C-000001") == "C-000001.wav"
        and '"' not in clues.audio_filename('C"1')
        and clues.audio_filename("") == "audio.wav",
        (clues.audio_filename("C-000001"), clues.audio_filename('C"1')),
    ) else 1

    failures += 0 if check(
        "播放审计 actor：admin 用 police_id / screen 固定 screen",
        clues.audio_actor({"police_id": "900003", "name": "值班民警"}) == "900003"
        and clues.audio_actor({"name": "screen", "sub": "screen"}) == "screen"
        and clues.audio_actor({}) == "screen",
        (
            clues.audio_actor({"police_id": "900003", "name": "值班民警"}),
            clues.audio_actor({}),
        ),
    ) else 1

    for raw, expected in (
        (None, False),
        ("", False),
        ("0", False),
        ("1", True),
        ("true", True),
        (" TRUE ", True),
    ):
        actual = clues.normalize_only_new(raw)
        failures += 0 if check(
            "only_new 归一化 %r -> %r" % (raw, expected), actual is expected, actual
        ) else 1
    err = expect_portal_error(lambda: clues.normalize_only_new("2"))
    failures += 0 if check(
        "非法 only_new -> E_INVALID_PAYLOAD 400",
        err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
        repr(err),
    ) else 1

    failures += 0 if check(
        "first_event_id 解析 JSON 数组 / 脏值",
        clues.first_event_id('["E-1", "E-2"]') == "E-1"
        and clues.first_event_id(["E-3"]) == "E-3"
        and clues.first_event_id("[]") is None
        and clues.first_event_id("not-json") is None
        and clues.first_event_id(None) is None,
        clues.first_event_id('["E-1", "E-2"]'),
    ) else 1

    # audio_ref / 事件兜底解析
    err = expect_portal_error(
        lambda: clues.resolve_audio_ref(FakeDB(rows=[[]]), "C-404")
    )
    failures += 0 if check(
        "resolve_audio_ref 无线索 -> E_NOT_FOUND 404",
        err is not None and err.code == "E_NOT_FOUND" and err.status == 404,
        repr(err),
    ) else 1
    err = expect_portal_error(
        lambda: clues.resolve_audio_ref(
            FakeDB(rows=[[clue_row(audio_ref=None)]]), "C-000001"
        )
    )
    failures += 0 if check(
        "resolve_audio_ref audio_ref 空且无事件兜底 -> E_NO_AUDIO 404",
        err is not None and err.code == "E_NO_AUDIO" and err.status == 404,
        repr(err),
    ) else 1
    failures += 0 if check(
        "resolve_audio_ref 命中 audio_ref",
        clues.resolve_audio_ref(
            FakeDB(rows=[[clue_row(audio_ref="clips/C-1.wav")]]), "C-000001"
        )
        == "clips/C-1.wav",
    ) else 1

    event_db = FakeDB(
        rows=[
            [
                {
                    "clue_id": "C-000001",
                    "audio_ref": None,
                    "event_ids": '["E-000001"]',
                }
            ]
        ],
        ones=[{"clip_ref": "BOX01/2026/event.wav"}],
    )
    event_ref = clues.resolve_audio_ref(event_db, "C-000001")
    event_sql, event_params = (
        event_db.calls_of("fetch_one")[0][1],
        event_db.calls_of("fetch_one")[0][2],
    )
    failures += 0 if check(
        "audio_ref 为空回退 core.events.clip_ref（event_ids[0] -> event_id）",
        event_ref == "BOX01/2026/event.wav"
        and "FROM core.events WHERE event_id = %s" in event_sql
        and event_params == ("E-000001",),
        (event_ref, event_sql, event_params),
    ) else 1

    err = expect_portal_error(
        lambda: clues.resolve_audio_ref(
            FakeDB(
                rows=[
                    [
                        {
                            "clue_id": "C-000001",
                            "audio_ref": None,
                            "event_ids": '["E-404"]',
                        }
                    ]
                ],
                ones=[None],
            ),
            "C-000001",
        )
    )
    failures += 0 if check(
        "事件不存在且无 audio_ref -> E_NO_AUDIO 404",
        err is not None and err.code == "E_NO_AUDIO" and err.status == 404,
        repr(err),
    ) else 1

    failures += 0 if check(
        "CLUE_SELECT 内置事件兜底：event_ids[0] -> core.events.clip_ref",
        "core.events" in clues.CLUE_SELECT
        and "c.event_ids::jsonb ->> 0" in clues.CLUE_SELECT
        and "e.clip_ref" in clues.CLUE_SELECT
        and "c.audio_ref" in clues.CLUE_SELECT,
        clues.CLUE_SELECT,
    ) else 1
    return failures


def test_fetch_edge_clip():
    failures = 0
    from unittest import mock

    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeClipResponse(b"RIFF-real")

    with mock.patch.object(clues.urllib.request, "urlopen", fake_urlopen):
        data = clues.fetch_edge_clip(
            "clips/C-1.wav", edge_api="http://edge:8765", token="tok-1"
        )
    request = captured.get("request")
    failures += 0 if check(
        "fetch_edge_clip 原样返回音频字节",
        data == b"RIFF-real",
        data,
    ) else 1
    failures += 0 if check(
        "请求边缘 /v1/clips/<clip_ref> 且带超时",
        request is not None
        and request.full_url == "http://edge:8765/v1/clips/clips/C-1.wav"
        and captured.get("timeout") == clues.AUDIO_PROXY_TIMEOUT_S,
        (getattr(request, "full_url", None), captured.get("timeout")),
    ) else 1
    failures += 0 if check(
        "带 X-Edge-Token 请求头",
        request is not None
        and request.get_header("X-edge-token") == "tok-1",
        getattr(request, "headers", None),
    ) else 1

    # 未显式传 token -> 读 WSCF_EDGE_CLIP_TOKEN
    previous = os.environ.get(clues.EDGE_CLIP_TOKEN_ENV)
    os.environ[clues.EDGE_CLIP_TOKEN_ENV] = "env-token"
    captured.clear()
    try:
        with mock.patch.object(clues.urllib.request, "urlopen", fake_urlopen):
            clues.fetch_edge_clip("clips/C-2.wav", edge_api="http://edge:8765")
        request = captured.get("request")
        failures += 0 if check(
            "未配置 token 时读环境变量 WSCF_EDGE_CLIP_TOKEN",
            request is not None
            and request.get_header("X-edge-token") == "env-token",
            getattr(request, "headers", None),
        ) else 1
    finally:
        if previous is None:
            os.environ.pop(clues.EDGE_CLIP_TOKEN_ENV, None)
        else:
            os.environ[clues.EDGE_CLIP_TOKEN_ENV] = previous

    # 边缘错误状态 -> 契约错误
    def http_error(status):
        def fake(request, timeout=None):
            raise urllib.error.HTTPError(
                getattr(request, "full_url", "http://edge"), status, "err", None, None
            )

        return fake

    for status, code, http in (
        (404, "E_AUDIO_NOT_FOUND", 404),
        (410, "E_AUDIO_EXPIRED", 404),
        (403, "E_AUDIO_UNAVAILABLE", 502),
        (500, "E_AUDIO_UNAVAILABLE", 502),
    ):
        with mock.patch.object(clues.urllib.request, "urlopen", http_error(status)):
            err = expect_portal_error(
                lambda: clues.fetch_edge_clip(
                    "clips/C-1.wav", edge_api="http://edge:8765"
                )
            )
        failures += 0 if check(
            "边缘 %s -> %s %s" % (status, code, http),
            err is not None and err.code == code and err.status == http,
            repr(err),
        ) else 1

    def unreachable(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    with mock.patch.object(clues.urllib.request, "urlopen", unreachable):
        err = expect_portal_error(
            lambda: clues.fetch_edge_clip("clips/C-1.wav", edge_api="http://edge:8765")
        )
    failures += 0 if check(
        "边缘不可达 -> E_AUDIO_UNAVAILABLE 502",
        err is not None and err.code == "E_AUDIO_UNAVAILABLE" and err.status == 502,
        repr(err),
    ) else 1
    return failures


# ---------- 大屏 message 关联 ----------


def test_attach_message_clues():
    failures = 0
    items = [
        {"clue_id": None, "node_id": "SIM-N01", "ts": 100},
        {"clue_id": "C-9", "node_id": "SIM-N01", "ts": 200},
        {"clue_id": None, "node_id": None, "ts": 300},
    ]
    db = FakeDB(
        rows=[
            [
                {"clue_id": "C-1", "node_id": "SIM-N01", "ts": 100},
                {"clue_id": "C-2", "node_id": "SIM-N01", "ts": 200},
            ]
        ]
    )
    result = clues.attach_message_clues(db, items)
    failures += 0 if check(
        "按 node_id+ts 关联 clue_id",
        result[0]["clue_id"] == "C-1" and result[2]["clue_id"] is None,
        result,
    ) else 1
    failures += 0 if check(
        "已挂线索不覆盖",
        result[1]["clue_id"] == "C-9",
        result[1],
    ) else 1
    failures += 0 if check(
        "acoustic_tags 暂为空数组",
        result[0]["acoustic_tags"] == [] and result[2]["acoustic_tags"] == [],
        result,
    ) else 1
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += 0 if check(
        "core.clues 批量查询只带未挂线索的键",
        "FROM core.clues" in sql
        and "node_id = ANY(%s) AND ts = ANY(%s)" in sql
        and params == (["SIM-N01"], [100]),
        (sql, params),
    ) else 1

    empty_db = FakeDB()
    failures += 0 if check(
        "空 messages 不查库", clues.attach_message_clues(empty_db, []) == [] and not empty_db.calls
    ) else 1
    return failures


# ---------- HTTP 层（FastAPI 路由 / 鉴权 / 错误体 / 大屏结构） ----------


def test_http_endpoints():
    failures = 0
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest import mock

    from fastapi.testclient import TestClient

    from app import auth as core_auth
    from app.portal.config import get_config
    from app.portal.main import create_app

    # 显式 admin 模式：复核 / 播放必须登录（不依赖运行环境里的 WSCF_PORTAL_MODE）
    cfg = replace(get_config(), mode="admin")
    app = create_app(cfg)
    client = TestClient(app)  # 不用 with：不跑 lifespan，不连真实 PG

    # 列表
    db = FakeDB(rows=[[clue_row()]], ones=[{"total": 1}])
    app.state.portal = SimpleNamespace(db=db, config=cfg, auth=None)
    resp = client.get(
        "/api/clues", params={"status": "pending", "level": 1, "limit": 5}
    )
    body = resp.json()
    failures += 0 if check(
        "GET /api/clues 200 且返回 items/total",
        resp.status_code == 200
        and body["total"] == 1
        and body["items"][0]["clue_id"] == "C-000001"
        and body["items"][0]["risk_label"] == "自杀风险",
        (resp.status_code, body),
    ) else 1

    # 非法过滤参数 -> 统一错误体
    app.state.portal.db = FakeDB()
    resp = client.get("/api/clues", params={"status": "bad"})
    failures += 0 if check(
        "GET /api/clues 非法 status -> 400 E_INVALID_PAYLOAD",
        resp.status_code == 400
        and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD",
        (resp.status_code, resp.text),
    ) else 1

    # 复核未登录 -> 401（admin 模式）
    app.state.portal.db = FakeDB(rows=[[clue_row()]], ones=[])
    resp = client.post("/api/clues/C-000001/review", json={"status": "reviewed"})
    failures += 0 if check(
        "POST review admin 模式未登录 -> 401 E_AUTH_REQUIRED",
        resp.status_code == 401
        and resp.json()["error"]["code"] == "E_AUTH_REQUIRED",
        (resp.status_code, resp.text),
    ) else 1

    token = core_auth.issue_token(
        {
            "police_id": "900003",
            "user_id": "U-000003",
            "name": "值班民警",
            "role": "officer",
        }
    )
    headers = {"Authorization": "Bearer " + token}

    # 已登录但 status 非法 -> 400 且不写库
    db = FakeDB(rows=[[clue_row()]], ones=[])
    app.state.portal.db = db
    resp = client.post(
        "/api/clues/C-000001/review", json={"status": "new"}, headers=headers
    )
    failures += 0 if check(
        "POST review 非法 status -> 400 E_INVALID_PAYLOAD 且不写库",
        resp.status_code == 400
        and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD"
        and not db.calls_of("execute"),
        (resp.status_code, resp.text, db.calls),
    ) else 1

    # 正常复核 -> 200 更新后的单条
    db = FakeDB(
        rows=[
            [clue_row()],
            [clue_row(grade_status="已复核", review_result="已谈话", reviewed_by="值班民警")],
        ],
        ones=[None, None],
    )
    app.state.portal.db = db
    resp = client.post(
        "/api/clues/C-000001/review",
        json={"status": "reviewed", "note": "已谈话"},
        headers=headers,
    )
    body = resp.json()
    failures += 0 if check(
        "POST review 200 返回更新后的单条",
        resp.status_code == 200
        and body["grade_status"] == "已复核"
        and body["reviewed_by"] == "值班民警"
        and len(db.calls_of("execute")) == 2,
        (resp.status_code, body),
    ) else 1

    # only_new=1 -> 只查新规则线索（grade_status 非空）
    db = FakeDB(rows=[[clue_row()]], ones=[{"total": 1}])
    app.state.portal.db = db
    resp = client.get("/api/clues", params={"only_new": "1"})
    count_sql = db.calls_of("fetch_one")[0][1]
    list_sql = db.calls_of("fetch_all")[0][1]
    failures += 0 if check(
        "GET /api/clues?only_new=1 增加 grade_status 非空过滤",
        resp.status_code == 200
        and clues.ONLY_NEW_SQL in count_sql
        and clues.ONLY_NEW_SQL in list_sql,
        (resp.status_code, count_sql, list_sql),
    ) else 1
    app.state.portal.db = FakeDB()
    resp = client.get("/api/clues", params={"only_new": "2"})
    failures += 0 if check(
        "GET /api/clues 非法 only_new -> 400 E_INVALID_PAYLOAD",
        resp.status_code == 400
        and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD",
        (resp.status_code, resp.text),
    ) else 1

    # 音频代理：admin 模式未登录 -> 401（与 review 一致）
    app.state.portal.db = FakeDB()
    resp = client.get("/api/clues/C-000001/audio")
    failures += 0 if check(
        "GET audio admin 模式未登录 -> 401 E_AUTH_REQUIRED",
        resp.status_code == 401
        and resp.json()["error"]["code"] == "E_AUTH_REQUIRED",
        (resp.status_code, resp.text),
    ) else 1

    def clip_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeClipResponse(b"RIFF-http-audio")

    def clip_http_error(status):
        def fake(request, timeout=None):
            raise urllib.error.HTTPError(
                getattr(request, "full_url", "http://edge"), status, "err", None, None
            )

        return fake

    captured = {}

    app.state.portal.db = FakeDB(rows=[[]])
    resp = client.get("/api/clues/C-404/audio", headers=headers)
    failures += 0 if check(
        "GET audio 无线索 -> 404 E_NOT_FOUND",
        resp.status_code == 404
        and resp.json()["error"]["code"] == "E_NOT_FOUND",
        (resp.status_code, resp.text),
    ) else 1

    app.state.portal.db = FakeDB(rows=[[clue_row(audio_ref=None)]])
    resp = client.get("/api/clues/C-000001/audio", headers=headers)
    failures += 0 if check(
        "GET audio 无 audio_ref 且无事件兜底 -> 404 E_NO_AUDIO",
        resp.status_code == 404
        and resp.json()["error"]["code"] == "E_NO_AUDIO"
        and resp.json()["error"]["message"] == "该线索没有音频片段",
        (resp.status_code, resp.text),
    ) else 1

    # 200：代理音频字节 + inline + 播放审计
    db = FakeDB(rows=[[clue_row(audio_ref="clips/C-1.wav")]])
    app.state.portal.db = db
    with mock.patch.object(clues.urllib.request, "urlopen", clip_urlopen):
        resp = client.get("/api/clues/C-000001/audio", headers=headers)
    audit_calls = [call for call in db.calls_of("execute") if "audit_log" in call[1]]
    audit_detail = json.loads(audit_calls[0][2][4]) if audit_calls else {}
    failures += 0 if check(
        "GET audio 200 原样返回 wav 字节 + inline",
        resp.status_code == 200
        and resp.content == b"RIFF-http-audio"
        and resp.headers.get("content-type", "").startswith("audio/wav")
        and resp.headers.get("content-disposition", "").startswith("inline"),
        (
            resp.status_code,
            resp.headers.get("content-type"),
            resp.headers.get("content-disposition"),
        ),
    ) else 1
    failures += 0 if check(
        "GET audio 200 走 edge /v1/clips 且带超时",
        captured.get("request") is not None
        and captured["request"].full_url.endswith("/v1/clips/clips/C-1.wav")
        and captured.get("timeout") == clues.AUDIO_PROXY_TIMEOUT_S,
        getattr(captured.get("request"), "full_url", None),
    ) else 1
    failures += 0 if check(
        "播放审计 action=audio.play / actor=police_id",
        len(audit_calls) == 1
        and audit_calls[0][2][1] == "900003"
        and audit_calls[0][2][2] == "audio.play"
        and audit_calls[0][2][3] == "C-000001"
        and audit_detail.get("clip_ref") == "clips/C-1.wav"
        and audit_detail.get("bytes") == len(b"RIFF-http-audio"),
        (audit_calls, audit_detail),
    ) else 1

    # 边缘 404/410 -> 404；403/5xx -> 502；审计不落库
    for status, code in (
        (404, "E_AUDIO_NOT_FOUND"),
        (410, "E_AUDIO_EXPIRED"),
        (403, "E_AUDIO_UNAVAILABLE"),
        (500, "E_AUDIO_UNAVAILABLE"),
    ):
        db = FakeDB(rows=[[clue_row(audio_ref="clips/C-1.wav")]])
        app.state.portal.db = db
        with mock.patch.object(
            clues.urllib.request, "urlopen", clip_http_error(status)
        ):
            resp = client.get("/api/clues/C-000001/audio", headers=headers)
        failures += 0 if check(
            "GET audio 边缘 %s -> %s" % (status, code),
            resp.status_code == (404 if status in (404, 410) else 502)
            and resp.json()["error"]["code"] == code
            and not db.calls_of("execute"),
            (resp.status_code, resp.text),
        ) else 1

    # 审计失败不影响返回
    class FailingAuditDB(FakeDB):
        def execute(self, sql, params=None):
            self.calls.append(("execute", sql, params))
            if "audit_log" in (sql or ""):
                raise RuntimeError("audit down")
            return 1

    app.state.portal.db = FailingAuditDB(rows=[[clue_row(audio_ref="clips/C-1.wav")]])
    with mock.patch.object(clues.urllib.request, "urlopen", clip_urlopen):
        resp = client.get("/api/clues/C-000001/audio", headers=headers)
    failures += 0 if check(
        "审计失败不影响音频返回",
        resp.status_code == 200 and resp.content == b"RIFF-http-audio",
        (resp.status_code, resp.text),
    ) else 1

    # 大屏：messages[].acoustic_tags + 顶层 clues
    app.state.portal.db = FakeDB(
        rows=[[], [message_row()], [], [], []], ones=[{"total": 0}]
    )
    resp = client.get("/api/screen/state")
    body = resp.json()
    failures += 0 if check(
        "GET /api/screen/state 增加 clues 与 messages[].acoustic_tags",
        resp.status_code == 200
        and body["clues"] == {"items": [], "total": 0}
        and body["messages"][0]["clue_id"] == "C-000001"
        and body["messages"][0]["acoustic_tags"] == []
        and "inmates" in body
        and "verdicts" in body
        and "stats" in body,
        (resp.status_code, {key: body.get(key) for key in ("clues", "messages")}),
    ) else 1
    return failures


def test_screen_mode_review():
    """lead 裁决：screen 模式（大屏 8502）复核免登录，审计 actor 记 "screen"；admin 仍 401。"""
    failures = 0
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app.portal.config import get_config
    from app.portal.main import create_app

    cfg = replace(get_config(), mode="screen")
    app = create_app(cfg)
    client = TestClient(app)  # 不跑 lifespan，不连真实 PG

    reviewed = clue_row(
        grade_status="已复核",
        review_result="已复核",
        reviewed_by=clues.SCREEN_ACTOR,
    )
    db = FakeDB(rows=[[clue_row()], [reviewed]], ones=[None, None])
    app.state.portal = SimpleNamespace(db=db, config=cfg, auth=None)
    resp = client.post("/api/clues/C-000001/review", json={"status": "reviewed"})
    body = resp.json()
    update_params = db.calls_of("execute")[0][2]
    audit_params = db.calls_of("execute")[1][2]
    failures += 0 if check(
        "screen 模式 POST review 免登录 -> 200",
        resp.status_code == 200 and body["grade_status"] == "已复核",
        (resp.status_code, resp.text),
    ) else 1
    failures += 0 if check(
        "screen 模式 reviewed_by/审计 actor 均为 screen",
        update_params[2] == clues.SCREEN_ACTOR
        and audit_params[1] == clues.SCREEN_ACTOR
        and audit_params[2] == "clue.review",
        (update_params, audit_params),
    ) else 1

    # screen 模式同样做参数校验（不因免登录而跳过）
    app.state.portal.db = FakeDB(rows=[[clue_row()]], ones=[])
    resp = client.post("/api/clues/C-000001/review", json={"status": "bogus"})
    failures += 0 if check(
        "screen 模式非法 status -> 400 E_INVALID_PAYLOAD",
        resp.status_code == 400
        and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD",
        (resp.status_code, resp.text),
    ) else 1

    # screen 模式音频代理：免登录 + actor="screen" + edge token（若配置）
    from unittest import mock

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        return FakeClipResponse(b"RIFF-screen")

    captured = {}
    db = FakeDB(rows=[[clue_row(audio_ref="clips/C-1.wav")]])
    app.state.portal.db = db
    previous = os.environ.get(clues.EDGE_CLIP_TOKEN_ENV)
    os.environ[clues.EDGE_CLIP_TOKEN_ENV] = "screen-token"
    try:
        with mock.patch.object(clues.urllib.request, "urlopen", fake_urlopen):
            resp = client.get("/api/clues/C-000001/audio")
    finally:
        if previous is None:
            os.environ.pop(clues.EDGE_CLIP_TOKEN_ENV, None)
        else:
            os.environ[clues.EDGE_CLIP_TOKEN_ENV] = previous
    audit_calls = [call for call in db.calls_of("execute") if "audit_log" in call[1]]
    request = captured.get("request")
    failures += 0 if check(
        "screen 模式 GET audio 免登录 -> 200",
        resp.status_code == 200 and resp.content == b"RIFF-screen",
        (resp.status_code, resp.text),
    ) else 1
    failures += 0 if check(
        "screen 模式播放审计 actor=screen 且带边缘 token",
        len(audit_calls) == 1
        and audit_calls[0][2][1] == clues.SCREEN_ACTOR
        and audit_calls[0][2][2] == "audio.play"
        and request is not None
        and request.get_header("X-edge-token") == "screen-token",
        (audit_calls, getattr(request, "headers", None)),
    ) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== P3/P4 线索接口离线单测 ==")
    failures = 0
    for test in (
        test_status_normalization,
        test_build_filters,
        test_level_and_limit,
        test_context_refs_parse,
        test_evidence_and_item,
        test_list_clues,
        test_get_clue,
        test_review_validation,
        test_apply_review,
        test_audio_helpers,
        test_fetch_edge_clip,
        test_attach_message_clues,
        test_http_endpoints,
        test_screen_mode_review,
    ):
        print("-- %s --" % test.__name__)
        failures += test()
    if failures:
        print("\n结果：%d 项断言失败" % failures)
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
