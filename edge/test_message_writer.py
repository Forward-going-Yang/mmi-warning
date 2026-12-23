"""自测：边缘直写实时消息（edge/message_writer.py）。

运行（开发机需 numpy/PyYAML；无需 PG、无需 psycopg、不连生产库）：
    python -m edge.test_message_writer
或：
    python edge/test_message_writer.py

覆盖：
1. 配置：默认关闭（message_write.enabled=false）、YAML 键生效、非法值启动期拒绝；
2. DSN：WSCF_EDGE_DSN 优先于 message_write.dsn；日志脱敏不泄漏口令；
3. 情绪三字段：只有 usable + 亢奋/低落才写标签与偏离分，正常/脏数据不误标；
4. 声学标签：四类映射中文（尖叫/撞击/玻璃破碎/金属摩擦），保留 event/conf；
5. 黑话：term/aliases 中文/大小写/全角/标点归一匹配，输出 [{id,term,meaning}]；
6. 语料：JSON 回退（对象/数组根节点、坏文件容错）、PG 行归一（tuple/dict）；
7. 落库（FakeDB）：public.message + core.transcripts 参数正确、ON CONFLICT 幂等、
   重复事件只写 message 不写 transcripts、失败只记日志不抛异常；
8. 降级：关闭/缺 DSN/缺 psycopg/连不上库时安全 no-op；
9. 集成：EdgeService 在 NodeEvent 构造后、上报前调用 write_event；report=False 不写。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402

from edge import message_writer as mw  # noqa: E402
from edge.aed import AedHit  # noqa: E402
from edge.config import EdgeConfig, MessageWriteConfig, _validate, load_config  # noqa: E402
from edge.main import EdgeService  # noqa: E402
from edge.trigger import Segment  # noqa: E402


# ---------------------------------------------------------------------------
# FakeDB：模拟 psycopg 连接/游标，记录 SQL 与参数，不连真实 PG
# ---------------------------------------------------------------------------


class FakeCursor:
    """最小游标：识别本模块用到的 SQL，返回预置行。"""

    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self._row: Any = None
        self._rows: List[Any] = []
        self.closed = False

    def execute(self, sql: str, params: Any = None) -> None:
        normalized = " ".join(str(sql).split())
        self.db.executed.append((normalized, params))
        self._row = None
        self._rows = []
        if "FROM public.device" in normalized:
            self.db.owner_selects += 1
            self._row = self.db.device_row or None
            self._rows = [self.db.device_row] if self.db.device_row else []
        elif normalized.startswith("SELECT slang_id"):
            self.db.slang_selects += 1
            if self.db.slang_error:
                raise RuntimeError('relation "public.slang_terms" does not exist')
            self._rows = list(self.db.slang_rows)
        elif "INSERT INTO public.message" in normalized:
            if self.db.insert_error:
                raise RuntimeError("server closed the connection unexpectedly")
            self._row = None if self.db.duplicate else (self.db.next_message_id,)
            self.db.next_message_id += 1
        elif "INSERT INTO core.transcripts" in normalized:
            self.db.transcript_inserts += 1
        return None

    def fetchone(self) -> Any:
        return self._row

    def fetchall(self) -> List[Any]:
        return list(self._rows)

    def close(self) -> None:
        self.closed = True


class FakeConn:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.db)

    def commit(self) -> None:
        self.db.commits += 1

    def rollback(self) -> None:
        self.db.rollbacks += 1

    def close(self) -> None:
        self.db.closed += 1


class FakeDB:
    """连接成功/失败、重复事件、语料缺失等场景都可注入。"""

    def __init__(
        self,
        *,
        duplicate: bool = False,
        slang_rows: Optional[List[Any]] = None,
        slang_error: bool = False,
        connect_error: bool = False,
        insert_error: bool = False,
        device_row: Optional[Tuple[Any, ...]] = None,
    ) -> None:
        self.duplicate = duplicate
        self.device_row = device_row
        self.slang_rows = list(slang_rows or [])
        self.slang_error = slang_error
        self.connect_error = connect_error
        self.insert_error = insert_error
        self.executed: List[Tuple[str, Any]] = []
        self.connects: List[Tuple[str, float]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.slang_selects = 0
        self.owner_selects = 0
        self.transcript_inserts = 0
        self.next_message_id = 1

    def connect(self, dsn: str, timeout_s: float) -> FakeConn:
        self.connects.append((dsn, timeout_s))
        if self.connect_error:
            raise ConnectionError("could not connect to server: Connection refused")
        return FakeConn(self)

    def find(self, needle: str) -> List[Tuple[str, Any]]:
        return [(sql, params) for sql, params in self.executed if needle in sql]


def make_writer(db: FakeDB, **config_overrides: Any) -> mw.MessageWriter:
    """开启状态 + FakeDB 的 writer；默认语料 TTL=0（每次重读，便于断言）。"""
    options: Dict[str, Any] = {
        "enabled": True,
        "dsn": "postgresql://wscf:topsecret@127.0.0.1:5432/wscf_portal",
        "slang_refresh_s": 0.0,
        "connect_timeout_s": 2.0,
    }
    options.update(config_overrides)
    config = MessageWriteConfig(**options)
    return mw.MessageWriter(
        config,
        connect=db.connect,
        env={},
        clock=lambda: 100.0,
        now_ms=lambda: 1700000000000,
    )


def sample_event(
    text: str = "明天回家过年",
    event_id: str = "BOX01-1732514046000-0001",
    emotion: Optional[Dict[str, Any]] = None,
    aed: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "event_id": event_id,
        "ts": 1732514046000,
        "node_id": "cell-07-bed-01",
        "box_id": "BOX01",
        "type": "keyword",
        "trigger": "回家",
        "score": 0.91,
        "audio": {"clip_ref": "BOX01/20261206/134512_001.wav", "duration_ms": 4000, "energy_db": -24.5},
        "text": text,
        "emotion": emotion
        if emotion is not None
        else {
            "usable": True,
            "label": "亢奋",
            "deviation": 3.456,
            "direction": 3.1,
            "level": "alarm",
            "emotion_detail": {"primary": "angry", "confidence": 0.88},
            "source": "edge",
        },
        "aed": aed if aed is not None else [{"event": "scream", "conf": 0.8123}],
    }


# ---------------------------------------------------------------------------
# 1~2. 配置 / DSN
# ---------------------------------------------------------------------------


def test_config_defaults_and_validation() -> str:
    """默认关闭；YAML 新节约能读取；非法值在启动期被拒绝。"""
    cfg = EdgeConfig()
    section = cfg.message_write
    assert section.enabled is False, "message_write 必须默认关闭（生产行为不变）"
    assert section.dsn == ""
    assert section.slang_path.endswith("slang_terms.json")
    assert section.slang_refresh_s == 60.0
    assert section.connect_timeout_s == 3.0

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "edge.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "center_url: http://127.0.0.1:8080\n"
                "node_id: cell-yaml\n"
                "box_id: BOXYAML\n"
                "audio:\n  source: none\n"
                "cache:\n  dir: %s\n"
                "crypto:\n  key_env: WSCF_CACHE_KEY\n"
                "message_write:\n"
                "  enabled: true\n"
                "  dsn: postgresql://u:p@127.0.0.1:5432/wscf_portal\n"
                "  slang_refresh_s: 5.0\n"
                "  connect_timeout_s: 4.0\n" % tmp
            )
        loaded = load_config(path)
        assert loaded.message_write.enabled is True
        assert loaded.message_write.dsn.startswith("postgresql://")
        assert loaded.message_write.slang_refresh_s == 5.0
        assert loaded.message_write.connect_timeout_s == 4.0
        # 相对路径按启动目录展开，避免配置放子目录时误读
        assert os.path.isabs(loaded.message_write.slang_path)
        # to_dict 用于 DEBUG 日志/自检输出：DSN 必须脱敏
        dumped = loaded.to_dict()["message_write"]
        assert dumped["dsn"] == "***", dumped

    rejected = 0
    for field, value in (
        ("enabled", "yes"),
        ("dsn", 123),
        ("slang_path", "  "),
        ("connect_timeout_s", 0.1),
        ("connect_timeout_s", 120.0),
        ("slang_refresh_s", -1.0),
        ("slang_refresh_s", 90000.0),
    ):
        broken = EdgeConfig()
        setattr(broken.message_write, field, value)
        try:
            _validate(broken)
        except ValueError:
            rejected += 1
    assert rejected == 7, "非法 message_write 配置应全部拒绝，实际 %d/7" % rejected
    return "默认关；YAML 4 键生效；7 组非法值均拒绝"


def test_dsn_resolution_and_masking() -> str:
    """WSCF_EDGE_DSN 优先；无环境变量回退配置；日志脱敏不泄漏口令。"""
    class Cfg:
        dsn = "postgresql://cfg:pw-cfg@127.0.0.1/db"

    assert mw.resolve_dsn(Cfg(), env={}) == "postgresql://cfg:pw-cfg@127.0.0.1/db"
    assert (
        mw.resolve_dsn(Cfg(), env={mw.ENV_DSN: "postgresql://env:pw-env@127.0.0.1/db"})
        == "postgresql://env:pw-env@127.0.0.1/db"
    ), "环境变量应优先于配置文件"
    assert mw.resolve_dsn(Cfg(), env={mw.ENV_DSN: "   "}) == Cfg.dsn
    assert mw.resolve_dsn(None, env={}) == ""

    masked = mw.mask_dsn("postgresql://wscf:topsecret@127.0.0.1:5432/wscf_portal")
    assert "topsecret" not in masked and "***" in masked, masked
    masked_kv = mw.mask_dsn("host=127.0.0.1 user=wscf password=abc123 dbname=x")
    assert "abc123" not in masked_kv and "password=***" in masked_kv, masked_kv
    return "env > config；URL/key=value 两种 DSN 均脱敏"


# ---------------------------------------------------------------------------
# 3~6. 纯函数：情绪 / 声学 / 黑话 / 语料
# ---------------------------------------------------------------------------


def test_emotion_fields() -> str:
    """与中心同口径：只有 usable + 亢奋/低落才写标签与偏离分。"""
    assert mw.emotion_fields(None) == ("", 0.0, None)
    assert mw.emotion_fields({}) == ("", 0.0, None)
    detail = {"primary": "angry", "confidence": 0.9}
    normal = mw.emotion_fields(
        {"usable": True, "label": "正常", "deviation": 4.2, "level": "alarm", "emotion_detail": detail}
    )
    assert normal == ("正常", 0.0, detail), "「正常」给大屏写标签、分 0.0，不构成证据"
    high = mw.emotion_fields(
        {"usable": True, "label": "亢奋", "deviation": 3.456, "level": "alarm", "emotion_detail": detail}
    )
    assert high == ("亢奋", 3.46, detail), high
    low = mw.emotion_fields(
        {"usable": True, "label": "低落", "deviation": "2.239", "level": "warn"}
    )
    assert low == ("低落", 2.24, None), low
    assert mw.emotion_fields(
        {"usable": False, "label": "亢奋", "deviation": 3.0}
    ) == ("", 0.0, None), "不可用评估不能写偏离标签"
    # 脏数据不崩、不误标
    assert mw.emotion_fields({"usable": "yes", "label": 123, "deviation": "abc"}) == (
        "",
        0.0,
        None,
    )
    assert mw.emotion_fields({"label": "亢奋"}) == ("", 0.0, None), "缺 usable/deviation 不标"
    return "正常/亢奋/低落/不可用/脏数据 5 种输入口径正确"


def test_acoustic_tags() -> str:
    """aed[] -> 中文标签，保留 event/conf，未知类跳过、同类取最大置信度。"""
    tags = mw.acoustic_tags(
        [
            {"event": "scream", "conf": 0.8123},
            {"event": "impact", "conf": 0.5},
            {"event": "glass_break"},
            {"event": "metal_scrape", "conf": 1.8},
            {"event": "speech", "conf": 0.99},
            {"event": ""},
            "bad",
            {"event": "scream", "conf": 0.93},
        ]
    )
    assert [tag["event"] for tag in tags] == ["scream", "impact", "glass_break", "metal_scrape"], tags
    assert [tag["label"] for tag in tags] == ["尖叫", "撞击", "玻璃破碎", "金属摩擦"], tags
    assert tags[0]["conf"] == 0.93, "同类应取最大置信度"
    assert tags[1]["conf"] == 0.5
    assert "conf" not in tags[2], "conf 缺失时不应写 None"
    assert tags[3]["conf"] == 1.0, "conf 应裁剪到 0~1"
    assert mw.acoustic_tags(None) == [] and mw.acoustic_tags([]) == []
    assert mw.acoustic_tags("x") == []
    return "四类中文标签；保留 event/conf；未知类/坏值安全跳过"


def test_match_slang() -> str:
    """term/aliases 归一匹配（中文/大小写/全角/标点），输出 [{id,term,meaning}]。"""
    terms = [
        {"id": "s1", "term": "回家", "meaning": "逃跑暗语", "aliases": ["回老家", "回家过年"]},
        {"id": "s2", "term": "Escape", "meaning": "英文暗语", "aliases": []},
        {"id": "s3", "term": "", "meaning": "空词应跳过"},
        {"id": "s4", "term": "过年", "meaning": "节日", "aliases": []},
    ]
    hits = mw.match_slang("他说明天回老家过年，然后ＥＳＣＡＰＥ。", terms)
    assert [item["id"] for item in hits] == ["s1", "s4", "s2"], hits
    assert hits[0] == {"id": "s1", "term": "回家", "meaning": "逃跑暗语"}, "命中别名时输出规范 term"
    assert set(hits[0]) == {"id", "term", "meaning"}
    assert mw.match_slang("", terms) == []
    assert mw.match_slang("。，！？", terms) == []
    assert mw.match_slang("完全无关的一句", terms) == []
    # 同一 id 重复条目只输出一次
    dup = mw.match_slang("回家", [terms[0], dict(terms[0])])
    assert len(dup) == 1, dup
    # 英文大小写：语料小写、ASR 大写也能命中
    lower = [{"id": "e1", "term": "escape", "meaning": "m", "aliases": ["break out"]}]
    assert mw.match_slang("HE TRIED TO BREAK OUT", lower)[0]["id"] == "e1"
    return "中文/别名/全角/大小写/标点/重复 id 6 种场景正确"


def test_load_slang_json_and_db_rows() -> str:
    """JSON 回退容错（对象/数组根节点、坏文件、禁用项）+ PG 行归一。"""
    with tempfile.TemporaryDirectory() as tmp:
        obj_path = Path(tmp) / "slang_obj.json"
        obj_path.write_text(
            json.dumps(
                {
                    "festivals": {},
                    "terms": [
                        {"id": "slang-0001", "term": "回家", "meaning": "逃跑", "aliases": ["回老家"]},
                        {"id": "slang-0002", "term": "停用词", "enabled": False},
                        {"term": "无id但有效", "meaning": "m"},
                        "bad",
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        entries = mw.load_slang_json(obj_path)
        assert [entry["term"] for entry in entries] == ["回家", "无id但有效"], entries
        assert entries[0]["aliases"] == ["回老家"]
        assert entries[1]["id"] == "无id但有效", "缺 id 时用 term 兜底"
        assert entries[0]["meaning"] == "逃跑"

        arr_path = Path(tmp) / "slang_arr.json"
        arr_path.write_text(json.dumps([{"term": "过年", "aliases": []}]), encoding="utf-8")
        assert mw.load_slang_json(arr_path)[0]["term"] == "过年"

        bad_path = Path(tmp) / "slang_bad.json"
        bad_path.write_text("{not json", encoding="utf-8")
        assert mw.load_slang_json(bad_path) == []
        assert mw.load_slang_json(Path(tmp) / "missing.json") == []

    # PG 行：tuple / dict / aliases JSONB 字符串或 list / 坏行
    rows = [
        ("slang-0001", "回家", "逃跑暗语", '["回老家","回家过年"]'),
        {"slang_id": "slang-0002", "term": "Escape", "meaning": "英文", "aliases": ["break out"]},
        ("slang-0003", "带洞的值", "", None),
        (None, "", "空 term 应跳过", []),
    ]
    entries = mw.terms_from_db_rows(rows)
    assert [entry["id"] for entry in entries] == ["slang-0001", "slang-0002", "slang-0003"], entries
    assert entries[0]["aliases"] == ["回老家", "回家过年"]
    assert entries[1]["aliases"] == ["break out"]
    assert entries[2]["aliases"] == [] and entries[2]["meaning"] == ""
    return "JSON 对象/数组/坏文件/缺 id/禁用项；PG tuple/dict/坏行均正确"


# ---------------------------------------------------------------------------
# 7~8. 落库 / 幂等 / 降级（FakeDB）
# ---------------------------------------------------------------------------


def test_write_event_writes_both_tables() -> str:
    """正常事件：public.message 参数正确（source=edge/幂等），core.transcripts 同事务写入。"""
    db = FakeDB(
        slang_rows=[("slang-0001", "回家", "逃跑暗语", '["回老家"]')],
        device_row=("DV-008", "P-001"),
    )
    writer = make_writer(db)
    event = sample_event()
    status = writer.write_event(event)
    assert status == mw.STATUS_WRITTEN, status

    message = db.find("INSERT INTO public.message")
    assert len(message) == 1, message
    sql, params = message[0]
    assert "'edge'" in sql, "source 必须是 SQL 常量 'edge'"
    assert "ON CONFLICT (source, source_id) DO NOTHING" in sql
    assert "RETURNING message_id" in sql
    assert "public.message" in sql and "core.transcripts" not in sql
    assert params[0] == event["event_id"], "source_id 必须是 event_id"
    assert params[1] == "cell-07-bed-01"
    assert params[2] == "DV-008", "按 node_id 反查到的 device_id 必须写入"
    assert params[3] == "P-001", "按 node_id 反查到的 inmate_id 必须写入"
    assert params[4] == event["ts"]
    assert params[5] == "明天回家过年"
    assert params[6] == "亢奋"
    assert params[7] == 3.46
    detail = json.loads(params[8])
    assert detail["primary"] == "angry" and detail["confidence"] == 0.88
    slang = json.loads(params[9])
    assert slang == [{"id": "slang-0001", "term": "回家", "meaning": "逃跑暗语"}], slang
    tags = json.loads(params[10])
    assert tags == [{"event": "scream", "label": "尖叫", "conf": 0.812}], tags
    assert params[11] == 1700000000000, "created_at 应为注入的毫秒时间戳"

    transcript = db.find("INSERT INTO core.transcripts")
    assert len(transcript) == 1, transcript
    tsql, tparams = transcript[0]
    assert "core.transcripts" in tsql
    assert tparams[0] == "cell-07-bed-01"
    assert tparams[1] == event["ts"]
    assert tparams[2] == "明天回家过年"
    assert tparams[3] == "亢奋"
    assert tparams[4] == 3.46
    assert json.loads(tparams[5])["primary"] == "angry", "transcripts.emotion_detail 是 JSON 文本"
    assert tparams[6] == 1700000000000
    assert db.commits == 1, "两表应同一事务提交"
    assert db.transcript_inserts == 1
    assert db.owner_selects == 1, "设备归属应只查 1 次（之后走 60s 缓存）"
    assert writer.stats["written"] == 1 and writer.stats["errors"] == 0
    return "message 12 参数（含设备/犯人归属）+ transcript 7 参数正确；同事务提交 1 次"


def test_write_event_duplicate_skips_transcript() -> str:
    """重复事件（ON CONFLICT 命中）：返回 duplicate，不再写 core.transcripts。"""
    db = FakeDB(duplicate=True, slang_rows=[("s1", "回家", "m", [])])
    writer = make_writer(db)
    status = writer.write_event(sample_event())
    assert status == mw.STATUS_DUPLICATE, status
    assert len(db.find("INSERT INTO public.message")) == 1
    assert db.transcript_inserts == 0, "幂等重试不应重复写转写"
    assert db.commits == 1
    assert writer.stats["duplicate"] == 1 and writer.stats["written"] == 0
    return "返回 duplicate；transcripts 不重复写；事务正常提交"


def test_write_event_skips_without_text() -> str:
    """无转写文本（边缘 ASR 关闭）不写库、不建连接；非对象事件安全跳过。"""
    db = FakeDB()
    writer = make_writer(db)
    event = sample_event()
    event.pop("text")
    assert writer.write_event(event) == mw.STATUS_SKIPPED
    assert writer.write_event({"event_id": "x", "ts": 1, "text": "   "}) == mw.STATUS_SKIPPED
    assert writer.write_event("not-a-dict") == mw.STATUS_SKIPPED  # type: ignore[arg-type]
    assert db.connects == [], "跳过路径不应建立数据库连接"
    assert writer.stats["skipped"] == 3
    return "缺 text/空 text/非对象 3 种跳过，均不连库"


def test_write_event_failures_are_swallowed() -> str:
    """连不上库 / 写库异常：只记日志 + 冷却重连，绝不向上抛异常。"""
    db = FakeDB(connect_error=True)
    writer = make_writer(db)
    assert writer.write_event(sample_event()) == mw.STATUS_ERROR
    assert len(db.connects) == 1 and writer.stats["connect_errors"] == 1
    # 冷却期内不重连，避免数据库宕机时每条消息都阻塞识别
    assert writer.write_event(sample_event()) == mw.STATUS_ERROR
    assert len(db.connects) == 1, "冷却期内不应重复建连"
    assert writer.stats["errors"] == 2

    # 建连成功但 INSERT 抛错：回滚 + 丢弃连接，异常不外泄
    db2 = FakeDB(insert_error=True)
    writer2 = make_writer(db2)
    assert writer2.write_event(sample_event()) == mw.STATUS_ERROR
    assert db2.rollbacks == 1 and db2.closed == 1
    assert writer2.stats["errors"] == 1
    assert writer2.last_error and "server closed" in writer2.last_error
    return "连接失败冷却不重试；INSERT 异常回滚+关连接且不外抛"


def test_slang_pg_priority_and_json_fallback() -> str:
    """PG 有数据时优先；PG 不可用/空表回退 JSON，仍能正常写消息。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "slang_terms.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {"terms": [{"id": "json-1", "term": "回家", "meaning": "JSON 解释", "aliases": []}]},
                handle,
                ensure_ascii=False,
            )

        # 1) PG 优先
        db = FakeDB(slang_rows=[("pg-1", "回家", "PG 解释", [])])
        writer = make_writer(db, slang_path=path)
        assert writer.write_event(sample_event()) == mw.STATUS_WRITTEN
        params = db.find("INSERT INTO public.message")[0][1]
        assert json.loads(params[9]) == [{"id": "pg-1", "term": "回家", "meaning": "PG 解释"}]
        assert writer.health()["slang_source"] == "pg"

        # 2) PG 不可用（表缺失）-> JSON 回退；查询失败后事务已回滚，INSERT 仍成功
        db2 = FakeDB(slang_error=True)
        writer2 = make_writer(db2, slang_path=path)
        assert writer2.write_event(sample_event()) == mw.STATUS_WRITTEN
        params2 = db2.find("INSERT INTO public.message")[0][1]
        assert json.loads(params2[9]) == [{"id": "json-1", "term": "回家", "meaning": "JSON 解释"}]
        assert writer2.health()["slang_source"] == "json"
        assert db2.rollbacks >= 1, "黑话查询失败后应先回滚，避免事务 aborted"
        assert db2.commits == 1

        # 3) PG 空表 -> 也回退 JSON
        db3 = FakeDB(slang_rows=[])
        writer3 = make_writer(db3, slang_path=path)
        assert writer3.write_event(sample_event()) == mw.STATUS_WRITTEN
        assert writer3.health()["slang_source"] == "json"

        # 4) PG 空 + JSON 缺失 -> slang=[]，消息照写
        db4 = FakeDB(slang_rows=[])
        writer4 = make_writer(db4, slang_path=os.path.join(tmp, "missing.json"))
        assert writer4.write_event(sample_event()) == mw.STATUS_WRITTEN
        params4 = db4.find("INSERT INTO public.message")[0][1]
        assert json.loads(params4[9]) == []
        assert writer4.health()["slang_source"] == "none"
    return "PG 优先 / 表缺失回退 / 空表回退 / 全不可用 4 种路径正确"


def test_slang_cache_ttl() -> str:
    """语料按 slang_refresh_s 缓存：TTL 内多条消息只查一次 PG。"""
    db = FakeDB(slang_rows=[("s1", "回家", "m", [])])
    writer = make_writer(db, slang_refresh_s=3600.0)
    assert writer.write_event(sample_event()) == mw.STATUS_WRITTEN
    assert writer.write_event(sample_event(event_id="BOX01-1732514046000-0002")) == mw.STATUS_WRITTEN
    assert db.slang_selects == 1, "TTL 内应复用缓存，实际查询 %d 次" % db.slang_selects
    assert len(db.find("INSERT INTO public.message")) == 2
    return "TTL=3600s 内 2 条消息只查 1 次语料"


def test_disabled_noop() -> str:
    """默认关闭：write_event 直接返回 disabled，不建连接、不碰库。"""
    db = FakeDB()
    writer = mw.MessageWriter(MessageWriteConfig(), connect=db.connect, env={})
    assert writer.enabled is False
    assert writer.write_event(sample_event()) == mw.STATUS_DISABLED
    assert db.connects == []
    # build_message_writer 对默认 EdgeConfig 也必须安全
    built = mw.build_message_writer(EdgeConfig())
    assert built.enabled is False
    assert built.write_event(sample_event()) == mw.STATUS_DISABLED
    return "disabled/默认 EdgeConfig 均 no-op"


def test_missing_dependency_and_dsn_degrade() -> str:
    """缺 psycopg / 缺 DSN 时只告警并自动停用，构造与写入都不崩。"""
    original = mw._psycopg_available
    try:
        mw._psycopg_available = lambda: False  # type: ignore[assignment]
        config = MessageWriteConfig(enabled=True, dsn="postgresql://u:p@127.0.0.1/db")
        writer = mw.MessageWriter(config, connect=None, env={})
        assert writer.enabled is False
        assert writer.disabled_reason == "no_psycopg"
        assert writer.write_event(sample_event()) == mw.STATUS_DISABLED
        health = writer.health()
        assert health["enabled"] is False and health["disabled_reason"] == "no_psycopg"
    finally:
        mw._psycopg_available = original  # type: ignore[assignment]

    # 缺 DSN：即使 psycopg 可用也不启用到写库
    writer2 = mw.MessageWriter(
        MessageWriteConfig(enabled=True, dsn=""), connect=lambda dsn, timeout: None, env={}
    )
    assert writer2.enabled is False and writer2.disabled_reason == "no_dsn"
    assert writer2.write_event(sample_event()) == mw.STATUS_DISABLED
    return "no_psycopg / no_dsn 均降级 no-op，无异常"


def test_health_has_no_secret() -> str:
    """健康快照含开关/计数/语料来源，但绝不包含 DSN 口令。"""
    db = FakeDB(slang_rows=[("s1", "回家", "m", [])])
    writer = make_writer(db)
    writer.write_event(sample_event())
    health = writer.health()
    assert health["enabled"] is True and health["dsn_configured"] is True
    assert health["written"] == 1 and health["slang_source"] == "pg"
    payload = json.dumps(health, ensure_ascii=False)
    assert "topsecret" not in payload and "postgresql://" not in payload, payload
    return "health 字段齐全且不泄漏 DSN"


# ---------------------------------------------------------------------------
# 9. 集成：EdgeService 在 NodeEvent 构造后、上报前写
# ---------------------------------------------------------------------------


class FakeKws:
    def process(self, samples: Any) -> List[Any]:
        return []


class FakeAed:
    last_speech_prob = 0.9

    def process(self, samples: Any) -> List[Any]:
        return [AedHit(event="scream", conf=0.8, offset_ms=300)]


class FakeCache:
    outbox_count = 0

    def save_clip(self, samples: Any, sample_rate: int, box_id: str, ts_ms: int) -> Any:
        class Clip:
            clip_ref = "BOX01/20261206/134512_001.wav"

        return Clip()


class FakeReporter:
    failed = 0

    def __init__(self, order: List[str]) -> None:
        self.order = order
        self.events: List[Dict[str, Any]] = []

    def send(self, event: Dict[str, Any]) -> bool:
        self.order.append("report")
        self.events.append(event)
        return True

    def maybe_flush(self) -> int:
        return 0

    def flush_outbox(self) -> int:
        return 0


class FakeAsr:
    def transcribe(self, samples: Any, sample_rate: int) -> str:
        return "他说明天回家"


class FakeEmotion:
    def assess(self, samples: Any, sample_rate: int) -> Dict[str, Any]:
        return {
            "usable": True,
            "label": "亢奋",
            "deviation": 3.2,
            "direction": 3.1,
            "level": "alarm",
            "source": "edge",
        }


class FakeWriter:
    def __init__(self, order: List[str], status: str = "written") -> None:
        self.order = order
        self.status = status
        self.events: List[Dict[str, Any]] = []
        self.closed = 0

    def write_event(self, event: Dict[str, Any]) -> str:
        self.order.append("write")
        self.events.append(event)
        return self.status

    def close(self) -> None:
        self.closed += 1


def make_segment() -> Segment:
    return Segment(
        samples=np.zeros(16000, dtype=np.float32),
        start_ms=1732514045000,
        trigger_ms=1732514046000,
        duration_ms=1000,
        energy_db=-24.0,
        noise_floor_db=-60.0,
        extended=False,
        truncated=False,
        frame_db=-24.0,
    )


def build_service(
    order: List[str],
    *,
    configured: bool = False,
    write_status: str = "written",
    replace_writer: bool = True,
) -> Tuple[EdgeService, FakeReporter]:
    cfg = EdgeConfig()
    cfg.ingest.report_all = True  # 演示模式：无 KWS 命中也会构造 segment 事件
    cfg.message_write.enabled = configured
    reporter = FakeReporter(order)
    service = EdgeService(cfg, FakeCache(), reporter, FakeKws(), FakeAed())
    service.asr = FakeAsr()  # 绕过真实 SenseVoice 模型
    service.emotion = FakeEmotion()
    if replace_writer:
        service.message_writer = FakeWriter(order, status=write_status)
    return service, reporter


def test_service_writes_after_event_before_report() -> str:
    """整句识别完成、NodeEvent 构造后立即写库，且写库在中心上报之前。"""
    order: List[str] = []
    service, reporter = build_service(order)
    service.handle_segment(make_segment(), source_label="test")
    writer = service.message_writer
    assert len(writer.events) == 1, "整句应触发 1 次直写"
    event = writer.events[0]
    assert event["event_id"].startswith("BOX01-"), event["event_id"]
    assert event["node_id"] == "cell-07-bed-01"
    assert event["text"] == "他说明天回家"
    assert event["aed"] == [{"event": "scream", "conf": 0.8}]
    assert event["emotion"]["label"] == "亢奋"
    assert order == ["write", "report"], "写库必须在 NodeEvent 构造后、上报前：%s" % order
    assert len(reporter.events) == 1 and service.counters["events"] == 1
    return "写库 1 次且在 report 前；事件携带 text/emotion/aed"


def test_service_deferred_report_does_not_write() -> str:
    """两级回传首传（report=False）：只识别不写消息，等续传合并后再写。"""
    order: List[str] = []
    service, _reporter = build_service(order)
    service.handle_segment(make_segment(), source_label="test", report=False)
    assert service.message_writer.events == [], "report=False 的中间结果不应写库"
    assert order == [], "首传不应写库也不应上报"
    assert service.counters["events"] == 0
    return "report=False 中间结果不写库、不上报"


def run_service_once(configured: bool, write_status: str) -> Tuple[EdgeService, FakeReporter, List[str]]:
    """跑一条完整整句，返回 service/reporter/调用顺序。"""
    order: List[str] = []
    service, reporter = build_service(order, configured=configured, write_status=write_status)
    service.handle_segment(make_segment(), source_label="test")
    return service, reporter, order


def test_service_meta_message_written_signal() -> str:
    """meta.message_written 反映真实写入结果，中心可据此在单条失败时兜底。"""
    # written / duplicate -> true，中心据此停写 transcripts
    for status in ("written", "duplicate"):
        _service, reporter, _order = run_service_once(True, status)
        event = reporter.events[0]
        assert event["meta"]["message_written"] is True, (status, event["meta"])
    # skipped / disabled / error -> false，中心据此兜底写 transcripts
    for status in ("skipped", "disabled", "error"):
        _service, reporter, _order = run_service_once(True, status)
        event = reporter.events[0]
        assert event["meta"]["message_written"] is False, (status, event["meta"])
    # 默认关闭（真实 MessageWriter 是 disabled）：信号为 false，中心可兜底
    order: List[str] = []
    service, reporter = build_service(order, configured=False, replace_writer=False)
    assert service.message_writer.enabled is False
    service.handle_segment(make_segment(), source_label="test")
    assert reporter.events[0]["meta"]["message_written"] is False
    # 信号写进实际发给中心的 event（reporter 收到的就是同一对象）
    return "written/duplicate=true；skipped/disabled/error=false；默认关=disabled→false"


TESTS = [
    test_config_defaults_and_validation,
    test_dsn_resolution_and_masking,
    test_emotion_fields,
    test_acoustic_tags,
    test_match_slang,
    test_load_slang_json_and_db_rows,
    test_write_event_writes_both_tables,
    test_write_event_duplicate_skips_transcript,
    test_write_event_skips_without_text,
    test_write_event_failures_are_swallowed,
    test_slang_pg_priority_and_json_fallback,
    test_slang_cache_ttl,
    test_disabled_noop,
    test_missing_dependency_and_dsn_degrade,
    test_health_has_no_secret,
    test_service_writes_after_event_before_report,
    test_service_deferred_report_does_not_write,
    test_service_meta_message_written_signal,
]


def main() -> int:
    """逐项运行并打印 PASS/FAIL；返回退出码。"""
    failures = 0
    started = time.monotonic()
    print("== wscf edge message-writer tests ==")
    for test in TESTS:
        try:
            detail = test()
            print("[PASS] %-46s %s" % (test.__name__, detail))
        except Exception as exc:  # 单测失败不影响其余项
            failures += 1
            print("[FAIL] %-46s %s: %s" % (test.__name__, type(exc).__name__, exc))
    print(
        "RESULT %s（%d 项失败，耗时 %.2fs）"
        % ("PASS" if failures == 0 else "FAIL", failures, time.monotonic() - started)
    )
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
