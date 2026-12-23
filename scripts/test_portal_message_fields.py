"""离线单测：消息字段 acoustic_tags / slang 的落库与 API 投影（v5）。

不依赖真实 PostgreSQL：FakeDB 记录 SQL/参数并按预置结果返回；ingest worker 用
FakeDB 替换 self.pg，模拟旧库缺 message.acoustic_tags 列（psycopg UndefinedColumn）。

覆盖：
- common.message_item：acoustic_tags 默认 []、JSONB list/JSON 字符串、None/坏值降级，
  slang 保持数组；
- common.MESSAGE_SELECT / list_inmate_messages：SQL 带 m.acoustic_tags 且透传；
- GET /api/screen/state（TestClient）：messages 直接带 acoustic_tags，缺字段为空数组；
- ingest message INSERT：显式列清单带 acoustic_tags（参数 Jsonb([])）；
- 旧库降级：首条去掉该列重试并记忆，后续不再写该列、不阻断同步；
  非 acoustic_tags 的 UndefinedColumn 照常抛出；
- clue 合成消息 INSERT 同样带 / 降级不写 acoustic_tags。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_message_fields.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-message-fields-test-secret")

import psycopg  # noqa: E402

from app.portal import ingest  # noqa: E402
from app.portal.api import common  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：按调用顺序弹出预置结果 / 异常，并记录 SQL 与参数。"""

    def __init__(self, rows=None, ones=None, exec_results=None):
        self._rows = list(rows or [])
        self._ones = list(ones or [])
        self._exec = list(exec_results or [])
        self.calls = []  # [(kind, sql, params)]

    def fetch_all(self, sql, params=None):
        self.calls.append(("fetch_all", sql, params))
        return self._rows.pop(0) if self._rows else []

    def fetch_one(self, sql, params=None):
        self.calls.append(("fetch_one", sql, params))
        return self._ones.pop(0) if self._ones else None

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        if self._exec:
            item = self._exec.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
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


def jsonb_value(param):
    """取 psycopg Jsonb 包装的原始值（普通值原样返回）。"""
    return getattr(param, "obj", param)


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
        "acoustic_tags": [],
        "clue_id": "C-000001",
        "is_read": False,
    }
    row.update(overrides)
    return row


def transcript_row(**overrides):
    """一条 core.transcripts 行（_insert_transcript 读取的字段）。"""
    row = {
        "id": 101,
        "node_id": "SIM-N01",
        "ts": 1796183900000,
        "text": "别过来",
        "emotion_label": "亢奋",
        "emotion_score": 0.8,
        "emotion_detail": None,
    }
    row.update(overrides)
    return row


DEVICES = {"SIM-N01": {"device_id": "D-001", "inmate_id": "P-001"}}


def make_worker(**kwargs):
    """构造 IngestWorker 并把 pg 换成 FakeDB（不连真实 PG）。"""
    from app.portal.config import PortalConfig

    worker = ingest.IngestWorker(
        PortalConfig(dsn="postgresql://stub/stub"), source="sqlite", core_dsn=""
    )
    worker.pg = FakeDB(**kwargs)
    return worker


# ---------- common.message_item ----------


def test_message_item_fields():
    failures = 0
    item = common.message_item(
        message_row(
            acoustic_tags=["glass_break", "shout"],
            slang=[{"term": "跑路", "meaning": "逃跑"}],
        )
    )
    failures += 0 if check(
        "message_item 透传 acoustic_tags（JSONB 数组）",
        item["acoustic_tags"] == ["glass_break", "shout"],
        item,
    ) else 1
    failures += 0 if check(
        "message_item slang 保持数组",
        item["slang"] == [{"term": "跑路", "meaning": "逃跑"}]
        and isinstance(item["slang"], list),
        item.get("slang"),
    ) else 1

    missing = message_row()
    del missing["acoustic_tags"]
    item = common.message_item(missing)
    failures += 0 if check(
        "缺 acoustic_tags 字段 -> []（不崩）",
        item["acoustic_tags"] == [],
        item,
    ) else 1

    cases = [
        (None, [], "None -> []"),
        ("", [], "空字符串 -> []"),
        ("not-json", [], "坏 JSON 字符串 -> []"),
        ('{"x": 1}', [], "JSON 对象 -> []"),
        ("[\"a\", \"b\"]", ["a", "b"], "JSON 字符串数组 -> 解析"),
    ]
    for raw, expected, label in cases:
        item = common.message_item(message_row(acoustic_tags=raw, slang=None))
        failures += 0 if check(
            "acoustic_tags %s" % label,
            item["acoustic_tags"] == expected and item["slang"] == [],
            (item["acoustic_tags"], item["slang"]),
        ) else 1

    mixed = [1, {"label": "slam"}, "shout"]
    item = common.message_item(message_row(acoustic_tags=mixed))
    failures += 0 if check(
        "acoustic_tags 混合元素原样保留",
        item["acoustic_tags"] == mixed,
        item["acoustic_tags"],
    ) else 1
    return failures


def test_message_select_projection():
    failures = 0
    failures += 0 if check(
        "MESSAGE_SELECT 投影带 m.acoustic_tags",
        "m.acoustic_tags" in common.MESSAGE_SELECT
        and "m.slang" in common.MESSAGE_SELECT,
        common.MESSAGE_SELECT,
    ) else 1

    db = FakeDB(rows=[[message_row(acoustic_tags=["shout"])]])
    items = common.list_inmate_messages(db, "P-001", limit=5)
    sql, params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += 0 if check(
        "list_inmate_messages 走 MESSAGE_SELECT 且透传 acoustic_tags",
        len(items) == 1
        and items[0]["acoustic_tags"] == ["shout"]
        and "m.acoustic_tags" in sql
        and params == ("P-001", 5),
        (items, sql, params),
    ) else 1
    return failures


# ---------- /api/screen/state ----------


def test_screen_state_messages():
    failures = 0
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.portal.config import get_config
    from app.portal.main import create_app

    cfg = replace(get_config(), mode="screen")
    app = create_app(cfg)
    client = TestClient(app)  # 不用 with：不跑 lifespan，不连真实 PG

    # rows 顺序：list_inmates -> messages -> verdicts -> stats -> clues
    db = FakeDB(
        rows=[
            [],
            [
                message_row(message_id=7, acoustic_tags=["glass_break", "shout"]),
                message_row(message_id=8),  # 缺字段（旧库/FakeDB 行）
            ],
            [],
            [],
            [],
        ],
        ones=[{"total": 0}],
    )
    from types import SimpleNamespace

    app.state.portal = SimpleNamespace(db=db, config=cfg, auth=None)
    resp = client.get("/api/screen/state")
    body = resp.json()
    failures += 0 if check(
        "GET /api/screen/state messages 直接带 acoustic_tags",
        resp.status_code == 200
        and body["messages"][0]["acoustic_tags"] == ["glass_break", "shout"],
        (resp.status_code, body.get("messages")),
    ) else 1
    failures += 0 if check(
        "screen/state 缺 acoustic_tags 时为空数组",
        body["messages"][1]["acoustic_tags"] == [],
        body["messages"][1],
    ) else 1
    return failures


# ---------- ingest message INSERT ----------


def _assert_sql_params_consistent(label, sql, params):
    count = sql.count("%s")
    return check(
        label + "（占位符 %d == 参数 %d）" % (count, len(params)),
        count == len(params),
        (sql, params),
    )


def test_ingest_transcript_insert_with_tags():
    failures = 0
    worker = make_worker()
    db = worker.pg
    inserted = worker._insert_transcript(transcript_row(), DEVICES)
    calls = db.calls_of("execute")
    sql, params = calls[0][1], calls[0][2]
    failures += 0 if check(
        "transcript INSERT 显式列清单带 acoustic_tags",
        inserted == 1
        and len(calls) == 1
        and "acoustic_tags" in sql
        and "ON CONFLICT (source, source_id) DO NOTHING" in sql,
        (inserted, sql),
    ) else 1
    failures += 0 if check(
        "transcript INSERT acoustic_tags 参数默认 []",
        jsonb_value(params[13]) == [],
        params,
    ) else 1
    failures += 0 if _assert_sql_params_consistent(
        "transcript INSERT 占位符与参数一致", sql, params
    ) else 1
    return failures


def test_ingest_old_db_degrades():
    failures = 0
    error = psycopg.errors.UndefinedColumn('column "acoustic_tags" does not exist')
    worker = make_worker(exec_results=[error, 1])
    db = worker.pg
    inserted = worker._insert_transcript(transcript_row(), DEVICES)
    calls = db.calls_of("execute")
    failures += 0 if check(
        "旧库缺列：去掉 acoustic_tags 重试成功（不阻断同步）",
        inserted == 1
        and len(calls) == 2
        and "acoustic_tags" in calls[0][1]
        and "acoustic_tags" not in calls[1][1]
        and worker._message_acoustic_tags_supported is False,
        (inserted, [call[1] for call in calls]),
    ) else 1
    failures += 0 if check(
        "降级 SQL 仍是显式列清单且参数匹配",
        calls[1][1].startswith("INSERT INTO message (")
        and "emotion_detail, slang, clue_id" in calls[1][1]
        and calls[1][1].count("%s") == len(calls[1][2]),
        calls[1],
    ) else 1

    # 记忆降级：后续消息不再带 acoustic_tags，也不会再先失败一次
    before = len(db.calls_of("execute"))
    worker._insert_transcript(transcript_row(id=102), DEVICES)
    later = db.calls_of("execute")[before:]
    failures += 0 if check(
        "降级状态记忆：后续 INSERT 直接不带 acoustic_tags",
        len(later) == 1 and "acoustic_tags" not in later[0][1],
        [call[1] for call in later],
    ) else 1

    # 非 acoustic_tags 的缺列错误不应被吞掉
    other = psycopg.errors.UndefinedColumn('column "emotion_detail" does not exist')
    worker2 = make_worker(exec_results=[other])
    raised = False
    try:
        worker2._insert_transcript(transcript_row(), DEVICES)
    except psycopg.errors.UndefinedColumn:
        raised = True
    failures += 0 if check(
        "非 acoustic_tags 的 UndefinedColumn 照常抛出",
        raised
        and worker2._message_acoustic_tags_supported is True
        and len(worker2.pg.calls_of("execute")) == 1,
        (raised, worker2.pg.calls_of("execute")),
    ) else 1
    return failures


def test_ingest_clue_synthetic_insert():
    failures = 0
    worker = make_worker(ones=[None, None])
    worker._attach_clue_message(
        "C-000001",
        "SIM-N01",
        {"device_id": "D-001", "inmate_id": "P-001"},
        1796183900000,
        3,
        "emotion",
        "声学偏离",
        "声学偏离：检测到持续高声",
    )
    calls = worker.pg.calls_of("execute")
    sql, params = calls[0][1], calls[0][2]
    failures += 0 if check(
        "clue 合成消息 INSERT 带 acoustic_tags 且参数默认 []",
        len(calls) == 1
        and "acoustic_tags" in sql
        and jsonb_value(params[10]) == []
        and sql.count("%s") == len(params),
        (sql, params),
    ) else 1

    worker2 = make_worker(ones=[None, None])
    worker2._message_acoustic_tags_supported = False
    worker2._attach_clue_message(
        "C-000002",
        "SIM-N01",
        {"device_id": "D-001", "inmate_id": "P-001"},
        1796183901000,
        1,
        "suicide",
        "自杀风险",
        "线索：自杀风险",
    )
    calls2 = worker2.pg.calls_of("execute")
    sql2, params2 = calls2[0][1], calls2[0][2]
    failures += 0 if check(
        "旧库降级后 clue 合成消息不写 acoustic_tags",
        len(calls2) == 1
        and "acoustic_tags" not in sql2
        and sql2.count("%s") == len(params2),
        (sql2, params2),
    ) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== 消息字段（acoustic_tags / slang）离线单测 ==")
    failures = 0
    for test in (
        test_message_item_fields,
        test_message_select_projection,
        test_screen_state_messages,
        test_ingest_transcript_insert_with_tags,
        test_ingest_old_db_degrades,
        test_ingest_clue_synthetic_insert,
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
