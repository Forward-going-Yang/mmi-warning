"""离线单测：黑话 PG 单一真相源 + JSON 迁移（be-slang-pg，2026-12-09）。

不依赖真实 PostgreSQL：FakeDB 记录 SQL/参数并按预置结果返回；JSON 语料写临时目录。
覆盖：
- slang_store：load_terms / read_terms_state（ok/missing/unavailable）、行<->条目归一、
  INSERT/UPSERT/DELETE 的 SQL 与参数（含 %s::jsonb 与 lower(term) 唯一冲突映射）、
  next_term_id（slang-0001 形态）、load_corpus 兼容旧 JSON（数组 / {terms:[...]} / 坏文件）；
- rules API：GET PG 优先、表不存在/空表回退 JSON、PG 不可用回退并告警；
  POST/PUT/DELETE 写 PG + 写后原子导出 JSON 备份（.bak / 无 tmp 残留 / 扩展字段保留）；
  空表首次写入用 JSON 语料幂等初始化 PG；坏 JSON 拒绝写入；root/审计逻辑未变；
- 迁移脚本：JSON -> PG 幂等计划（新增/更新/未变/跳过）、不删除 PG 独有条目、
  --dry-run 零写入、参数化 UPSERT；
- py_compile：规则/存储/迁移脚本可编译。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_slang_pg.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-slang-pg-test-secret")

from app.portal import slang_store  # noqa: E402
from app.portal.api import rules  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class UndefinedTable(Exception):
    """模拟 psycopg.errors.UndefinedTable（按类名识别，无需真实连接）。"""


class OperationalError(Exception):
    """模拟 psycopg.OperationalError（按类名识别，触发 JSON 回退）。"""


class UniqueViolation(Exception):
    """模拟 psycopg.errors.UniqueViolation（按类名识别）；diag.constraint_name 用于映射。"""

    def __init__(self, constraint="uq_slang_terms_term_lower"):
        super().__init__("duplicate key value violates unique constraint")
        self.diag = type("Diag", (), {"constraint_name": constraint})()


class FakeDB:
    """最小 db 桩：按调用顺序弹出预置结果（异常实例会被抛出），并记录 SQL/参数。"""

    def __init__(self, rows=None, ones=None, exec_results=None):
        self._rows = list(rows or [])
        self._ones = list(ones or [])
        self._exec = list(exec_results or [])
        self.calls = []  # [(kind, sql, params)]

    def _pop(self, values, default):
        if not values:
            return default
        value = values.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    def fetch_all(self, sql, params=None):
        self.calls.append(("fetch_all", sql, params))
        return self._pop(self._rows, [])

    def fetch_one(self, sql, params=None):
        self.calls.append(("fetch_one", sql, params))
        return self._pop(self._ones, None)

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        return self._pop(self._exec, 1)

    def calls_of(self, kind):
        return [call for call in self.calls if call[0] == kind]

    def sqls_of(self, kind=None):
        return [call[1] for call in self.calls if kind is None or call[0] == kind]

    def audits(self):
        return [call for call in self.calls_of("execute") if "audit_log" in call[1]]

    def writes_of(self, marker):
        return [call for call in self.calls_of("execute") if marker in call[1]]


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


def write_json(path, payload):
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return str(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _json_field(value, default):
    """JSONB 桩：允许直接传 JSON 字符串（模拟 psycopg 返回字符串的兼容场景）。"""
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (list, tuple)):
        return list(value)
    return default


def pg_row(
    slang_id="slang-0001",
    term="回家",
    meaning="PG 解释",
    aliases=None,
    category="escape",
    severity="medium",
    weight=8.0,
    conditions=None,
    season_note="春节前后",
    source="现场访谈",
    enabled=True,
    created_at=1765000000000,
    updated_at=1765000000000,
):
    """构造一条 PG slang_terms 行（JSONB 字段用 Python 对象，模拟 psycopg 返回）。"""
    return {
        "slang_id": slang_id,
        "term": term,
        "meaning": meaning,
        "aliases": _json_field(aliases, []),
        "category": category,
        "severity": severity,
        "weight": weight,
        "conditions": _json_field(conditions, {}),
        "season_note": season_note,
        "source": source,
        "enabled": enabled,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def corpus_payload():
    """两条历史语料：第一条带扩展字段（写入 PG 后仍应保留在 JSON 备份里）。"""
    return {
        "festivals": {"spring_festival": ["2026-02-17"]},
        "terms": [
            {
                "id": "slang-0001",
                "term": "回家",
                "meaning": "旧解释",
                "aliases": ["回老家"],
                "asr_variants": ["回加"],
                "category": "escape",
                "risk_dir": "escape",
                "severity": "medium",
                "weight": 8,
                "match": {"mode": "substring", "case_sensitive": False},
                "conditions": {"months": [1, 2, 12]},
                "season_note": "春节前后",
                "source": "现场访谈",
                "enabled": True,
                "custom_field": {"keep": "me"},
            },
            {
                "id": "slang-0002",
                "term": "月饼",
                "meaning": "旧月饼解释",
                "aliases": [],
                "category": "contraband",
                "severity": "low",
                "weight": 5,
                "conditions": {},
                "season_note": "",
                "source": "现场访谈",
                "enabled": True,
            },
        ],
    }


# ---------- slang_store：读 / 归一 / 状态 ----------


def test_store_read_terms():
    failures = 0
    db = FakeDB(
        rows=[
            [
                pg_row(
                    aliases='["回老家"]',
                    conditions='{"months": [1, 2, 12]}',
                    weight=8.0,
                )
            ]
        ]
    )
    items = slang_store.load_terms(db)
    item = items[0] if items else {}
    failures += 0 if check(
        "load_terms 读 PG 并归一 JSONB/权重",
        len(items) == 1
        and item.get("id") == "slang-0001"
        and item.get("term") == "回家"
        and item.get("aliases") == ["回老家"]
        and item.get("conditions") == {"months": [1, 2, 12]}
        and item.get("weight") == 8
        and item.get("enabled") is True,
        item,
    ) else 1
    sql = db.sqls_of("fetch_all")[0]
    failures += 0 if check(
        "SELECT 使用 slang_terms 显式列 + 稳定排序",
        "FROM slang_terms" in sql and "ORDER BY slang_id" in sql and "SELECT *" not in sql,
        sql,
    ) else 1

    failures += 0 if check(
        "空表 -> ([]，status=ok)",
        slang_store.read_terms_state(FakeDB(rows=[[]])) == ([], "ok"),
    ) else 1
    failures += 0 if check(
        "表不存在 -> status=missing 且 load_terms=[]",
        slang_store.read_terms_state(FakeDB(rows=[UndefinedTable("no table")]))
        == ([], "missing")
        and slang_store.load_terms(FakeDB(rows=[UndefinedTable("x")])) == [],
    ) else 1
    failures += 0 if check(
        "DB 不可用 -> status=unavailable",
        slang_store.read_terms_state(FakeDB(rows=[OperationalError("down")]))
        == ([], "unavailable"),
    ) else 1

    latest_db = FakeDB(ones=[{"latest": 1765000000000}])
    failures += 0 if check(
        "latest_updated_at 解析毫秒时间戳",
        slang_store.latest_updated_at(latest_db) == 1765000000000
        and "MAX(updated_at)" in latest_db.sqls_of("fetch_one")[0],
        slang_store.latest_updated_at(FakeDB(ones=[{"latest": None}])),
    ) else 1
    return failures


def test_store_id_and_corpus():
    failures = 0
    failures += 0 if check(
        "next_term_id 生成 slang-0001 形态",
        slang_store.next_term_id([]) == "slang-0001"
        and slang_store.next_term_id(
            [{"id": "slang-0001"}, {"id": "slang-0007"}, {"id": "other"}]
        )
        == "slang-0008",
        (
            slang_store.next_term_id([]),
            slang_store.next_term_id([{"id": "slang-0001"}, {"id": "slang-0007"}]),
        ),
    ) else 1
    failures += 0 if check(
        "term_key = 去空白 + casefold（lower(term) 口径）",
        slang_store.term_key("  ABC ") == "abc"
        and slang_store.term_key("回家") == "回家"
        and slang_store.term_key(None) == "",
    ) else 1

    with tempfile.TemporaryDirectory() as tmp:
        array_path = Path(tmp) / "array.json"
        write_json(
            array_path,
            [{"term": "上路", "aliases": "上路了"}, {"term": "见红"}],
        )
        corpus = slang_store.load_corpus(str(array_path))
        failures += 0 if check(
            "load_corpus 兼容顶层数组 + 字符串别名",
            [item["term"] for item in corpus] == ["上路", "见红"]
            and corpus[0]["id"] == "slang-0001"
            and corpus[0]["aliases"] == ["上路了"],
            corpus,
        ) else 1

        document_path = Path(tmp) / "document.json"
        write_json(
            document_path,
            {
                "festivals": {"mid_autumn": ["2026-09-25"]},
                "custom_top": {"keep": True},
                "terms": [{"id": "slang-0002", "term": "月饼"}],
            },
        )
        document = slang_store.load_document(str(document_path))
        failures += 0 if check(
            "load_document 保留 festivals / 未知顶层字段",
            document.get("festivals") == {"mid_autumn": ["2026-09-25"]}
            and document.get("custom_top") == {"keep": True}
            and len(document.get("terms") or []) == 1,
            document,
        ) else 1

        broken_path = Path(tmp) / "broken.json"
        broken_path.write_text("{not json", encoding="utf-8")
        failures += 0 if check(
            "坏 JSON：load_corpus 降级 []、read_document 抛 E_CORPUS_INVALID",
            slang_store.load_corpus(str(broken_path)) == []
            and (
                expect_portal_error(
                    lambda: slang_store.read_document(str(broken_path))
                )
                or PortalError("x", "", 0)
            ).code
            == slang_store.CORPUS_INVALID_CODE,
        ) else 1
    return failures


def test_store_write_sql():
    failures = 0
    entry = {
        "id": "slang-0009",
        "term": "新词",
        "meaning": "解释",
        "aliases": ["别名"],
        "category": "escape",
        "severity": "medium",
        "weight": 7,
        "conditions": {"months": [3]},
        "season_note": "",
        "source": "后台录入",
        "enabled": True,
        "updated_at": "2026-12-09",
    }
    db = FakeDB()
    slang_store.create_term(db, entry)
    call = db.calls[-1]
    params = call[2]
    failures += 0 if check(
        "create_term 走 INSERT，参数与 COLUMNS 对齐（JSONB 显式 cast）",
        call[1].startswith("INSERT INTO slang_terms")
        and len(params) == len(slang_store.COLUMNS)
        and params[0] == "slang-0009"
        and params[1] == "新词"
        and params[2] == "解释"
        and json.loads(params[3]) == ["别名"]
        and "%s::jsonb" in call[1]
        and params[6] == 7.0
        and json.loads(params[7]) == {"months": [3]}
        and params[10] is True
        and isinstance(params[11], int)
        and isinstance(params[12], int),
        (call,),
    ) else 1

    db = FakeDB()
    slang_store.update_term(db, entry)
    failures += 0 if check(
        "update_term 走 UPSERT（ON CONFLICT slang_id）",
        "ON CONFLICT (slang_id) DO UPDATE" in db.calls[-1][1]
        and "created_at = EXCLUDED.created_at" not in db.calls[-1][1],
        db.calls[-1][1],
    ) else 1

    db = FakeDB()
    slang_store.delete_term(db, " slang-0001 ")
    failures += 0 if check(
        "delete_term 参数化按 slang_id 删除",
        db.calls[-1][1].startswith("DELETE FROM slang_terms")
        and db.calls[-1][2] == ("slang-0001",),
        db.calls[-1],
    ) else 1

    db = FakeDB()
    stats = slang_store.upsert_terms(
        db, [entry, {"term": "无 id 词", "meaning": ""}]
    )
    failures += 0 if check(
        "upsert_terms 兼容无 id 旧条目（按序号补 id）且计数",
        stats == {"written": 2, "skipped": 0}
        and db.calls[-1][2][0] == "slang-0002"
        and all(
            "ON CONFLICT (slang_id) DO UPDATE" in sql
            for sql in db.sqls_of("execute")
        ),
        (stats, [call[2][0] for call in db.calls_of("execute")]),
    ) else 1

    dup = slang_store.duplicate_error(
        UniqueViolation("uq_slang_terms_term_lower"), "回家"
    )
    pkey = slang_store.duplicate_error(UniqueViolation("slang_terms_pkey"))
    other = slang_store.duplicate_error(ValueError("x"))
    failures += 0 if check(
        "唯一冲突映射：term 重复 -> E_DUPLICATE_TERM 409，主键/其它 -> E_DUPLICATE",
        dup is not None
        and dup.code == "E_DUPLICATE_TERM"
        and dup.status == 409
        and pkey is not None
        and pkey.code == "E_DUPLICATE"
        and other is None,
        (dup, pkey, other),
    ) else 1
    return failures


# ---------- rules：GET PG 优先 / JSON 回退 ----------


def test_rules_get_prefers_pg():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        db = FakeDB(
            rows=[[pg_row(term="回家", meaning="PG 解释")]],
            ones=[{"latest": 1765000000000}],
        )
        result = rules.load_slang_from_db(db, path)
        failures += 0 if check(
            "GET PG 优先：terms 来自 slang_terms，festivals 来自 JSON 备份",
            [item["term"] for item in result["terms"]] == ["回家"]
            and result["terms"][0]["meaning"] == "PG 解释"
            and result["festivals"] == {"spring_festival": ["2026-02-17"]}
            and result["path"] == path
            and isinstance(result["updated_at"], str)
            and result["warnings"] == [],
            result,
        ) else 1

        empty = rules.load_slang_from_db(FakeDB(rows=[[]]), path)
        failures += 0 if check(
            "PG 空表 -> 回退 JSON（两条历史语料）",
            len(empty["terms"]) == 2
            and empty["terms"][0]["term"] == "回家"
            and empty["terms"][0]["meaning"] == "旧解释",
            empty["terms"],
        ) else 1

        missing = rules.load_slang_from_db(
            FakeDB(rows=[UndefinedTable("no table")]), path
        )
        failures += 0 if check(
            "表不存在 -> 回退 JSON（不 500）",
            len(missing["terms"]) == 2 and missing["warnings"] == [],
            missing,
        ) else 1

        down = rules.load_slang_from_db(FakeDB(rows=[OperationalError("down")]), path)
        failures += 0 if check(
            "PG 不可用 -> 回退 JSON 且带告警",
            len(down["terms"]) == 2
            and down["warnings"]
            and "PostgreSQL 暂不可用" in down["warnings"][0],
            down["warnings"],
        ) else 1

        broken = Path(tmp) / "broken.json"
        broken.write_text("{bad json", encoding="utf-8")
        tolerant = rules.load_slang_from_db(
            FakeDB(rows=[[pg_row(term="回家")]]), str(broken)
        )
        failures += 0 if check(
            "PG 有数据 + JSON 备份损坏：仍返回 PG terms 并告警",
            [item["term"] for item in tolerant["terms"]] == ["回家"]
            and any("JSON 备份" in warning for warning in tolerant["warnings"]),
            tolerant,
        ) else 1
    return failures


# ---------- rules：写 PG + JSON 导出备份 ----------


def test_rules_create_pg_authoritative():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        original = read_json(path)
        db = FakeDB(
            rows=[
                [
                    pg_row("slang-0001", "回家", meaning="PG 解释"),
                    pg_row("slang-0002", "月饼", meaning="旧月饼解释"),
                ]
            ]
        )
        result = rules.create_term(
            db,
            rules.SlangTermIn(
                term="  新词  ",
                meaning="新解释",
                category="escape",
                weight="7",
                conditions={"months": [3]},
                aliases=["新词了"],
            ),
            {"police_id": "900001"},
            path=path,
        )
        document = read_json(path)
        inserts = db.writes_of("INSERT INTO slang_terms")
        new_entry = document["terms"][-1] if document.get("terms") else {}
        failures += 0 if check(
            "POST PG 模式：INSERT slang_terms + 返回 slang-0003",
            result.get("ok") is True
            and result.get("item", {}).get("id") == "slang-0003"
            and result["item"]["meaning"] == "新解释"
            and len(inserts) == 1
            and inserts[0][2][0] == "slang-0003"
            and inserts[0][2][1] == "新词",
            (result, inserts),
        ) else 1
        failures += 0 if check(
            "写后 JSON 备份：新条目落盘 + 既有条目扩展字段保留",
            len(document["terms"]) == 3
            and new_entry.get("term") == "新词"
            and new_entry.get("match") == {"mode": "substring", "case_sensitive": False}
            and document["terms"][0].get("custom_field") == {"keep": "me"}
            and document["terms"][0].get("asr_variants") == ["回加"]
            and document["terms"][0].get("meaning") == "PG 解释"
            and document.get("festivals") == original["festivals"],
            document,
        ) else 1
        backup = Path(str(path) + rules.BACKUP_SUFFIX)
        leftovers = [name for name in os.listdir(tmp) if name.endswith(".tmp")]
        failures += 0 if check(
            "原子写：.bak 为上一次内容、无 tmp 残留",
            backup.is_file()
            and json.loads(backup.read_text(encoding="utf-8")) == original
            and leftovers == [],
            (str(backup), leftovers),
        ) else 1
        audits = db.audits()
        failures += 0 if check(
            "POST 审计 action=rules.slang.create（actor=警号）",
            len(audits) == 1
            and audits[0][2][1] == "900001"
            and audits[0][2][2] == "rules.slang.create"
            and audits[0][2][3] == "slang-0003",
            audits,
        ) else 1
    return failures


def test_rules_create_seeds_empty_pg():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        db = FakeDB(rows=[[]])  # 表存在但为空
        result = rules.create_term(
            db, rules.SlangTermIn(term="新词", meaning="新解释"), {}, path=path
        )
        upserts = db.writes_of("ON CONFLICT (slang_id) DO UPDATE")
        inserts = db.writes_of("INSERT INTO slang_terms")
        failures += 0 if check(
            "空表首次写入：先用 JSON 语料幂等初始化 PG（2 条）再 INSERT 新条目",
            len(upserts) == 2
            and [call[2][0] for call in upserts] == ["slang-0001", "slang-0002"]
            and len([call for call in inserts if "ON CONFLICT" not in call[1]]) == 1
            and result.get("item", {}).get("id") == "slang-0003",
            (upserts, inserts, result),
        ) else 1
        document = read_json(path)
        failures += 0 if check(
            "空表初始化后 JSON 备份仍为 3 条且保留扩展字段",
            len(document["terms"]) == 3
            and document["terms"][0].get("custom_field") == {"keep": "me"}
            and document["terms"][2]["term"] == "新词",
            document["terms"],
        ) else 1
    return failures


def test_rules_update_delete_pg():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        db = FakeDB(
            rows=[
                [
                    pg_row("slang-0001", "回家", meaning="旧解释"),
                    pg_row("slang-0002", "月饼", meaning="旧月饼解释"),
                ]
            ]
        )
        result = rules.update_term(
            db,
            "slang-0001",
            rules.SlangTermIn(meaning="更新后的解释", severity="high"),
            {"police_id": "900001"},
            path=path,
        )
        upserts = db.writes_of("ON CONFLICT (slang_id) DO UPDATE")
        document = read_json(path)
        updated = document["terms"][0]
        failures += 0 if check(
            "PUT PG 模式：UPSERT 更新 + JSON 备份同步（扩展字段保留）",
            result.get("ok") is True
            and result["item"]["meaning"] == "更新后的解释"
            and len(upserts) == 1
            and upserts[0][2][0] == "slang-0001"
            and upserts[0][2][2] == "更新后的解释"
            and updated.get("meaning") == "更新后的解释"
            and updated.get("severity") == "high"
            and updated.get("custom_field") == {"keep": "me"},
            (result, upserts, updated),
        ) else 1
        audits = db.audits()
        failures += 0 if check(
            "PUT 审计 action=rules.slang.update 且记录改动字段",
            len(audits) == 1
            and audits[0][2][2] == "rules.slang.update"
            and json.loads(audits[0][2][4]).get("fields") == ["meaning", "severity"],
            audits,
        ) else 1

        db = FakeDB(rows=[[pg_row("slang-0001", "回家"), pg_row("slang-0002", "月饼")]])
        result = rules.delete_term(db, "slang-0002", {"police_id": "900001"}, path=path)
        deletes = db.writes_of("DELETE FROM slang_terms")
        document = read_json(path)
        failures += 0 if check(
            "DELETE PG 模式：DELETE +=1 + JSON 备份移除条目",
            result.get("ok") is True
            and result.get("deleted") is True
            and len(deletes) == 1
            and deletes[0][2] == ("slang-0002",)
            and [item["id"] for item in document["terms"]] == ["slang-0001"],
            (result, deletes, document["terms"]),
        ) else 1

        db = FakeDB(rows=[[]])
        err = expect_portal_error(
            lambda: rules.update_term(
                db, "slang-404", rules.SlangTermIn(meaning="x"), {}, path=path
            )
        )
        failures += 0 if check(
            "PUT 不存在 -> 404 E_NOT_FOUND（不写 PG）",
            err is not None
            and err.code == "E_NOT_FOUND"
            and err.status == 404
            and not db.writes_of("ON CONFLICT"),
            repr(err),
        ) else 1
    return failures


def test_rules_duplicate_and_guards():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        before = Path(path).read_text(encoding="utf-8")
        db = FakeDB(rows=[[pg_row("slang-0001", "回家")]])
        err = expect_portal_error(
            lambda: rules.create_term(db, rules.SlangTermIn(term=" 回家 "), {}, path=path)
        )
        failures += 0 if check(
            "PG 中已有 term -> 409 E_DUPLICATE_TERM，不 INSERT、不写文件",
            err is not None
            and err.code == "E_DUPLICATE_TERM"
            and err.status == 409
            and not db.writes_of("INSERT INTO slang_terms")
            and Path(path).read_text(encoding="utf-8") == before,
            (repr(err), db.calls),
        ) else 1

        bad_path = Path(tmp) / "broken.json"
        bad_path.write_text("{not json", encoding="utf-8")
        err = expect_portal_error(
            lambda: rules.create_term(
                FakeDB(rows=[[pg_row()]]),
                rules.SlangTermIn(term="新词"),
                {},
                path=str(bad_path),
            )
        )
        failures += 0 if check(
            "坏 JSON -> 500 E_CORPUS_INVALID（即使 PG 有数据也拒绝覆盖坏文件）",
            err is not None
            and err.code == rules.CORPUS_INVALID_CODE
            and bad_path.read_text(encoding="utf-8") == "{not json",
            repr(err),
        ) else 1

        err = expect_portal_error(
            lambda: rules.create_term(
                FakeDB(rows=[OperationalError("down")]),
                rules.SlangTermIn(term="新词"),
                {},
                path=path,
            )
        )
        failures += 0 if check(
            "写路径 DB 不可用 -> 503 E_DB_UNAVAILABLE（不静默降级 JSON）",
            err is not None
            and err.code == "E_DB_UNAVAILABLE"
            and err.status == 503,
            repr(err),
        ) else 1
    return failures


# ---------- 迁移脚本 ----------


def load_migration_module():
    script = ROOT / "scripts" / "migrate_slang_to_pg.py"
    spec = importlib.util.spec_from_file_location("migrate_slang_to_pg", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def normalized(raw, index):
    item = slang_store.normalize_entry(raw, index)
    assert item is not None
    return item


def test_migration_plan_and_apply():
    failures = 0
    migrate = load_migration_module()
    same_raw = {
        "id": "slang-0001",
        "term": "回家",
        "meaning": "解释",
        "aliases": ["回老家"],
        "category": "escape",
        "severity": "medium",
        "weight": 8,
        "conditions": {"months": [1]},
        "season_note": "春节",
        "source": "访谈",
        "enabled": True,
    }
    update_raw = dict(same_raw, id="slang-0002", term="月饼", meaning="新解释")
    insert_raw = dict(same_raw, id="slang-0003", term="查房")
    entries = [
        normalized(same_raw, 0),
        normalized(update_raw, 1),
        normalized(insert_raw, 2),
    ]
    existing_rows = [
        pg_row(
            "slang-0001",
            "回家",
            meaning="解释",
            aliases=["回老家"],
            category="escape",
            severity="medium",
            weight=8.0,
            conditions={"months": [1]},
            season_note="春节",
            source="访谈",
        ),
        pg_row(
            "slang-0002",
            "月饼",
            meaning="旧解释",
            aliases=["回老家"],
            category="escape",
            severity="medium",
            weight=8.0,
            conditions={"months": [1]},
            season_note="春节",
            source="访谈",
        ),
        pg_row("slang-9999", "PG 独有", meaning="不应被删除"),
    ]
    plan = migrate.plan_changes(entries, existing_rows)
    stats = plan["stats"]
    failures += 0 if check(
        "迁移计划：新增/更新/未变/跳过 统计正确，且不生成删除",
        stats == {"inserted": 1, "updated": 1, "unchanged": 1, "skipped": 0}
        and [item["id"] for item in plan["insert"]] == ["slang-0003"]
        and [item["id"] for item in plan["update"]] == ["slang-0002"]
        and [item["id"] for item in plan["unchanged"]] == ["slang-0001"]
        and not plan.get("delete"),
        plan,
    ) else 1

    db = FakeDB()
    written = migrate.apply_plan(db, plan)
    execute_calls = db.calls_of("execute")
    failures += 0 if check(
        "迁移执行：只 UPSERT 新增+更新，参数化且不删除 PG 独有条目",
        written == 2
        and len(execute_calls) == 2
        and all(
            "ON CONFLICT (slang_id) DO UPDATE" in call[1] for call in execute_calls
        )
        and [call[2][0] for call in execute_calls] == ["slang-0003", "slang-0002"]
        and not any("DELETE" in call[1].upper() for call in execute_calls),
        (written, execute_calls),
    ) else 1

    dry_db = FakeDB()
    failures += 0 if check(
        "--dry-run：apply_plan 不执行任何 SQL",
        migrate.apply_plan(dry_db, plan, dry_run=True) == 2
        and dry_db.calls == [],
        dry_db.calls,
    ) else 1

    repeat = migrate.plan_changes(
        entries,
        [row for row in existing_rows if row["slang_id"] != "slang-9999"]
        + [
            pg_row(
                "slang-0002",
                "月饼",
                meaning="新解释",
                aliases=["回老家"],
                category="escape",
                severity="medium",
                weight=8.0,
                conditions={"months": [1]},
                season_note="春节",
                source="访谈",
            ),
            pg_row(
                "slang-0003",
                "查房",
                meaning="解释",
                aliases=["回老家"],
                category="escape",
                severity="medium",
                weight=8.0,
                conditions={"months": [1]},
                season_note="春节",
                source="访谈",
            ),
        ],
    )
    failures += 0 if check(
        "幂等：第二次迁移 0 新增 0 更新（全部未变）",
        repeat["stats"] == {"inserted": 0, "updated": 0, "unchanged": 3, "skipped": 0},
        repeat["stats"],
    ) else 1
    return failures


def test_migration_skips_and_json_loading():
    failures = 0
    migrate = load_migration_module()
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(
            Path(tmp) / "slang_terms.json",
            {
                "festivals": {"spring_festival": ["2026-02-17"]},
                "terms": [
                    {"id": "slang-0001", "term": "回家", "aliases": ["回老家"]},
                    {"id": "slang-0002", "term": " 回家 "},
                    {"id": "slang-0003", "term": ""},
                    "not-an-object",
                ],
            },
        )
        entries, warnings = migrate.load_json_entries(path)
        failures += 0 if check(
            "迁移读 JSON：坏条目跳过并告警",
            [item["term"] for item in entries] == ["回家", "回家"]
            and len(warnings) == 2,
            (entries, warnings),
        ) else 1

        plan = migrate.plan_changes(entries, [])
        failures += 0 if check(
            "JSON 内 lower(term) 重复：保留首条，其余跳过",
            plan["stats"]["inserted"] == 1
            and plan["stats"]["skipped"] == 1
            and "JSON 内 term 重复" in plan["skipped"][0]["reason"],
            plan,
        ) else 1

        conflict = migrate.plan_changes(
            [normalized({"id": "slang-0009", "term": "回家"}, 0)],
            [pg_row("slang-0001", "回家")],
        )
        failures += 0 if check(
            "与 PG 既有同 term 不同 id 冲突：跳过避免唯一索引报错",
            conflict["stats"]["inserted"] == 0
            and conflict["stats"]["skipped"] == 1
            and "PG 已有同 term" in conflict["skipped"][0]["reason"],
            conflict,
        ) else 1

        broken = Path(tmp) / "broken.json"
        broken.write_text("{bad", encoding="utf-8")
        err = expect_portal_error(lambda: migrate.load_json_entries(str(broken)))
        failures += 0 if check(
            "迁移读坏 JSON -> E_CORPUS_INVALID（不写库）",
            err is not None and err.code == slang_store.CORPUS_INVALID_CODE,
            repr(err),
        ) else 1

    parser = migrate.build_parser()
    args = parser.parse_args(["--json", "x.json", "--dsn", "postgresql://u:p@h/db", "--dry-run"])
    failures += 0 if check(
        "CLI 支持 --json/--dsn/--dry-run",
        args.json == "x.json"
        and args.dsn == "postgresql://u:p@h/db"
        and args.dry_run is True,
        args,
    ) else 1
    defaults = parser.parse_args(["--dsn", "postgresql://u:p@h/db"])
    failures += 0 if check(
        "CLI 默认语料 config/slang_terms.json 且 dry_run 默认 False",
        defaults.json.endswith(os.path.join("config", "slang_terms.json"))
        and defaults.dry_run is False,
        defaults,
    ) else 1
    return failures


# ---------- py_compile ----------


def test_py_compile():
    failures = 0
    targets = [
        ROOT / "app" / "portal" / "slang_store.py",
        ROOT / "app" / "portal" / "api" / "rules.py",
        ROOT / "scripts" / "migrate_slang_to_pg.py",
        Path(__file__),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for target in targets:
            pyc = Path(tmp) / (target.stem + ".pyc")
            try:
                py_compile.compile(str(target), cfile=str(pyc), doraise=True)
                ok = True
                detail = ""
            except py_compile.PyCompileError as exc:
                ok = False
                detail = str(exc)
            failures += 0 if check("py_compile %s" % target.name, ok, detail) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== 黑话 PG 真相源 + JSON 迁移 离线单测 ==")
    failures = 0
    for test in (
        test_store_read_terms,
        test_store_id_and_corpus,
        test_store_write_sql,
        test_rules_get_prefers_pg,
        test_rules_create_pg_authoritative,
        test_rules_create_seeds_empty_pg,
        test_rules_update_delete_pg,
        test_rules_duplicate_and_guards,
        test_migration_plan_and_apply,
        test_migration_skips_and_json_loading,
        test_py_compile,
    ):
        print("-- %s --" % test.__name__)
        try:
            failures += test()
        except Exception as exc:  # 单个用例异常也计入失败，便于定位
            failures += 1
            print(
                "[FAIL] %s 抛出未预期异常：%s: %s"
                % (test.__name__, type(exc).__name__, exc)
            )
    if failures:
        print("\n结果：%d 项断言失败" % failures)
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
