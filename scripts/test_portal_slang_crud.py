"""离线单测：黑话 CRUD（app/portal/api/rules.py 的 P6 增删改 + meaning 字段）。

不依赖真实 PostgreSQL：FakeDB 桩记录 SQL（写接口只用于 audit_log），语料写在临时目录。
覆盖：
- normalize_term 的 meaning 字段：语料有则返回、历史语料没有则省略（兼容旧响应形状）；
- term 校验（空/超长/控制字符 -> 400 E_INVALID_PAYLOAD）、id 生成/查重/改号查重；
- 临时文件上的真实增删改：原子写（无残留 *.tmp）、写前 .bak、未提供字段与未知字段原样保留、
  conditions 原样落盘、重复 term 409 E_DUPLICATE_TERM、不存在 404、坏 JSON 拒绝写入；
- audit_log（rules.slang.create/update/delete）与写权限（未登录 401 / officer 403 / root 200）。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_slang_crud.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-slang-crud-test-secret")

from app.portal.api import rules  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：写接口只用 execute（audit_log），这里记录 SQL / 参数。"""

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

    def audits(self):
        return [call for call in self.calls_of("execute") if "audit_log" in call[1]]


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


def corpus_payload():
    """两条既有语料（第一条带 meaning，第二条为历史条目不解释；含未知扩展字段）。"""
    return {
        "festivals": {"spring_festival": ["2026-02-17"]},
        "terms": [
            {
                "id": "slang-0001",
                "term": "回家",
                "meaning": "逃跑暗语",
                "aliases": ["回老家"],
                "asr_variants": ["回加"],
                "category": "escape",
                "risk_dir": "escape",
                "severity": "medium",
                "weight": 8,
                "match": {"mode": "substring", "case_sensitive": False},
                "conditions": {
                    "months": [1, 2, 12],
                    "festivals": [
                        {"name": "spring_festival", "offset_days": [-10, 20]}
                    ],
                },
                "season_note": "春节前后",
                "source": "现场访谈",
                "enabled": True,
                "updated_at": "2026-12-06",
                "custom_field": {"keep": "me"},
            },
            {
                "id": "slang-0002",
                "term": "月饼",
                "category": "contraband",
                "severity": "low",
                "weight": 5,
                "conditions": {},
                "enabled": True,
            },
        ],
    }


# ---------- meaning / term 归一 ----------


def test_normalize_meaning():
    failures = 0
    item = rules.normalize_term({"term": "回家", "meaning": "逃跑暗语"}, 0, [])
    failures += 0 if check(
        "有 meaning：GET 条目带 meaning 字段",
        item is not None and item["meaning"] == "逃跑暗语" and "meaning" in item,
        item,
    ) else 1
    legacy = rules.normalize_term({"term": "月饼"}, 1, [])
    failures += 0 if check(
        "历史语料无 meaning：省略该字段（保持旧响应形状）",
        legacy is not None and "meaning" not in legacy,
        legacy,
    ) else 1
    empty = rules.normalize_term({"term": "查房", "meaning": None}, 2, [])
    failures += 0 if check(
        "meaning 显式 null -> 空串",
        empty is not None and empty.get("meaning") == "",
        empty,
    ) else 1
    return failures


def test_validate_term():
    failures = 0
    for bad in (None, "", "   "):
        err = expect_portal_error(lambda value=bad: rules.validate_term(value))
        failures += 0 if check(
            "非法 term %r -> E_INVALID_PAYLOAD 400" % (bad,),
            err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
            repr(err),
        ) else 1
    err = expect_portal_error(lambda: rules.validate_term("长" * (rules.MAX_TERM_LEN + 1)))
    failures += 0 if check(
        "超长 term -> 400",
        err is not None and err.code == "E_INVALID_PAYLOAD",
        repr(err),
    ) else 1
    err = expect_portal_error(lambda: rules.validate_term("回\n家"))
    failures += 0 if check(
        "控制字符 term -> 400",
        err is not None and err.code == "E_INVALID_PAYLOAD",
        repr(err),
    ) else 1
    failures += 0 if check(
        "合法 term 去首尾空白且保留中文",
        rules.validate_term("  回家  ") == "回家"
        and rules.validate_term("长" * rules.MAX_TERM_LEN) == "长" * rules.MAX_TERM_LEN,
    ) else 1
    return failures


def test_id_and_duplicate_helpers():
    failures = 0
    failures += 0 if check(
        "next_term_id 从 slang-0001 起",
        rules.next_term_id([]) == "slang-0001"
        and rules.next_term_id([{"id": "slang-0001"}, {"id": "slang-0003"}])
        == "slang-0004"
        and rules.next_term_id([{"id": "other-id"}]) == "slang-0001",
        (
            rules.next_term_id([]),
            rules.next_term_id([{"id": "slang-0001"}, {"id": "slang-0003"}]),
        ),
    ) else 1
    failures += 0 if check(
        "term_entry_id 缺 id 时按序号生成（与 GET 同口径）",
        rules.term_entry_id({}, 0) == "slang-0001"
        and rules.term_entry_id({"id": " slang-0009 "}, 3) == "slang-0009",
        (rules.term_entry_id({}, 0), rules.term_entry_id({"id": " slang-0009 "}, 3)),
    ) else 1
    terms = [{"id": "slang-0001", "term": "回家"}, {"term": "月饼"}]
    failures += 0 if check(
        "find_entry_index 支持生成 id",
        rules.find_entry_index(terms, "slang-0002") == 1
        and rules.find_entry_index(terms, "slang-404") is None,
        (rules.find_entry_index(terms, "slang-0002"),),
    ) else 1
    failures += 0 if check(
        "term 查重忽略空白与大小写，可跳过自身",
        rules.find_term_index(terms, " 回家 ") == 0
        and rules.find_term_index(
            [{"term": "ABC"}, {"term": "abc"}], "Abc", skip_index=0
        ) == 1,
        rules.find_term_index([{"term": "ABC"}, {"term": "abc"}], "Abc"),
    ) else 1
    return failures


# ---------- 文件增删改 ----------


def test_create_term_file():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        original = read_json(path)
        db = FakeDB()
        result = rules.create_term(
            db,
            rules.SlangTermIn(
                term="  新词  ",
                meaning="新解释",
                category="escape",
                severity="medium",
                weight="7",
                conditions={"months": [1], "custom_key": "x"},
                aliases=["新词了"],
                enabled="true",
            ),
            {"police_id": "900001", "sub": "900001"},
            path=path,
        )
        document = read_json(path)
        new_entry = document["terms"][-1]
        failures += 0 if check(
            "POST 追加到语料末尾并返回 ok/item",
            result.get("ok") is True
            and result.get("item", {}).get("id") == "slang-0003"
            and result["item"]["meaning"] == "新解释"
            and len(document["terms"]) == 3,
            result,
        ) else 1
        failures += 0 if check(
            "新条目字段：term 去空白 / meaning / weight 数值 / conditions 原样 / match 默认",
            new_entry["term"] == "新词"
            and new_entry["meaning"] == "新解释"
            and new_entry["weight"] == 7
            and new_entry["conditions"] == {"months": [1], "custom_key": "x"}
            and new_entry["match"] == {"mode": "substring", "case_sensitive": False}
            and new_entry["aliases"] == ["新词了"]
            and new_entry["enabled"] is True
            and new_entry["source"] == rules.DEFAULT_SOURCE
            and isinstance(new_entry["updated_at"], str),
            new_entry,
        ) else 1
        failures += 0 if check(
            "既有条目与 festivals 原样保留（含未知字段）",
            document["festivals"] == original["festivals"]
            and document["terms"][0] == original["terms"][0]
            and document["terms"][1] == original["terms"][1],
            (document.get("festivals"), document["terms"][:2]),
        ) else 1
        backup = Path(str(path) + rules.BACKUP_SUFFIX)
        failures += 0 if check(
            "写前备份 .bak 为上一次内容",
            backup.is_file() and json.loads(backup.read_text(encoding="utf-8")) == original,
            str(backup),
        ) else 1
        leftovers = [name for name in os.listdir(tmp) if name.endswith(".tmp")]
        failures += 0 if check(
            "原子写无残留 tmp 文件",
            leftovers == [] and sorted(os.listdir(tmp)) == sorted(
                ["slang_terms.json", "slang_terms.json.bak"]
            ),
            (leftovers, sorted(os.listdir(tmp))),
        ) else 1
        audits = db.audits()
        detail = json.loads(audits[0][2][4]) if audits else {}
        failures += 0 if check(
            "写 public.audit_log(action=rules.slang.create, actor=警号)",
            len(audits) == 1
            and audits[0][2][1] == "900001"
            and audits[0][2][2] == "rules.slang.create"
            and audits[0][2][3] == "slang-0003"
            and detail.get("term") == "新词",
            (audits, detail),
        ) else 1
    return failures


def test_create_duplicate_and_empty():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        before = Path(path).read_text(encoding="utf-8")
        db = FakeDB()
        for label, payload in (
            ("重复 term", {"term": "回家"}),
            ("重复 term（空白/大小写归一）", {"term": "  回家  "}),
        ):
            err = expect_portal_error(
                lambda body=payload: rules.create_term(
                    db, rules.SlangTermIn(**body), {"police_id": "900001"}, path=path
                )
            )
            failures += 0 if check(
                "%s -> 409 E_DUPLICATE_TERM" % label,
                err is not None and err.code == "E_DUPLICATE_TERM" and err.status == 409,
                repr(err),
            ) else 1
        err = expect_portal_error(
            lambda: rules.create_term(db, rules.SlangTermIn(term="   "), {}, path=path)
        )
        failures += 0 if check(
            "空 term -> 400 E_INVALID_PAYLOAD",
            err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
            repr(err),
        ) else 1
        err = expect_portal_error(
            lambda: rules.create_term(db, rules.SlangTermIn(meaning="无 term"), {}, path=path)
        )
        failures += 0 if check(
            "缺 term -> 400",
            err is not None and err.code == "E_INVALID_PAYLOAD",
            repr(err),
        ) else 1
        failures += 0 if check(
            "失败写入不动原文件、不写审计",
            Path(path).read_text(encoding="utf-8") == before and not db.audits(),
            (Path(path).read_text(encoding="utf-8") == before, db.audits()),
        ) else 1
    return failures


def test_update_term_file():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        db = FakeDB()
        result = rules.update_term(
            db,
            "slang-0001",
            rules.SlangTermIn(meaning="更新后的解释", severity="high"),
            {"police_id": "900001"},
            path=path,
        )
        document = read_json(path)
        updated = document["terms"][0]
        failures += 0 if check(
            "PUT 只改提供的字段，其余（aliases/conditions/未知字段）原样保留",
            result.get("ok") is True
            and updated["meaning"] == "更新后的解释"
            and updated["severity"] == "high"
            and updated["term"] == "回家"
            and updated["aliases"] == ["回老家"]
            and updated["weight"] == 8
            and updated["conditions"] == corpus_payload()["terms"][0]["conditions"]
            and updated["custom_field"] == {"keep": "me"},
            updated,
        ) else 1
        audits = db.audits()
        detail = json.loads(audits[0][2][4]) if audits else {}
        failures += 0 if check(
            "PUT 审计 action=rules.slang.update 且记录改动字段",
            len(audits) == 1
            and audits[0][2][2] == "rules.slang.update"
            and detail.get("fields") == ["meaning", "severity"],
            (audits, detail),
        ) else 1
        failures += 0 if check(
            "第二个条目保持无 meaning（不被顺带写字段）",
            "meaning" not in document["terms"][1],
            document["terms"][1],
        ) else 1
        before = Path(path).read_text(encoding="utf-8")
        err = expect_portal_error(
            lambda: rules.update_term(
                db,
                "slang-0002",
                rules.SlangTermIn(term="回家"),
                {"police_id": "900001"},
                path=path,
            )
        )
        failures += 0 if check(
            "PUT 改名撞已有 term -> 409 且文件不变",
            err is not None
            and err.code == "E_DUPLICATE_TERM"
            and Path(path).read_text(encoding="utf-8") == before,
            repr(err),
        ) else 1
        err = expect_portal_error(
            lambda: rules.update_term(
                db, "slang-404", rules.SlangTermIn(meaning="x"), {}, path=path
            )
        )
        failures += 0 if check(
            "PUT 不存在 id -> 404 E_NOT_FOUND",
            err is not None and err.code == "E_NOT_FOUND" and err.status == 404,
            repr(err),
        ) else 1
        err = expect_portal_error(
            lambda: rules.update_term(
                db,
                "slang-0001",
                rules.SlangTermIn(term="新名字"),
                {},
                path=path,
            )
        )
        failures += 0 if check(
            "PUT 改名（不重复）成功",
            err is None and read_json(path)["terms"][0]["term"] == "新名字",
            read_json(path)["terms"][0],
        ) else 1
    return failures


def test_delete_term_file():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        db = FakeDB()
        result = rules.delete_term(db, "slang-0002", {"police_id": "900001"}, path=path)
        document = read_json(path)
        failures += 0 if check(
            "DELETE 移除条目并返回 ok/deleted",
            result.get("ok") is True
            and result.get("deleted") is True
            and result.get("id") == "slang-0002"
            and [item["id"] for item in document["terms"]] == ["slang-0001"],
            (result, document["terms"]),
        ) else 1
        audits = db.audits()
        failures += 0 if check(
            "DELETE 审计 action=rules.slang.delete",
            len(audits) == 1
            and audits[0][2][2] == "rules.slang.delete"
            and audits[0][2][3] == "slang-0002",
            audits,
        ) else 1
        err = expect_portal_error(
            lambda: rules.delete_term(db, "slang-0002", {}, path=path)
        )
        failures += 0 if check(
            "重复删除 -> 404",
            err is not None and err.code == "E_NOT_FOUND" and err.status == 404,
            repr(err),
        ) else 1
    return failures


def test_broken_corpus_refused():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "slang_terms.json"
        path.write_text("{not json", encoding="utf-8")
        db = FakeDB()
        err = expect_portal_error(
            lambda: rules.create_term(
                db, rules.SlangTermIn(term="新词"), {}, path=str(path)
            )
        )
        failures += 0 if check(
            "坏 JSON -> 500 E_CORPUS_INVALID 且不覆盖原文件",
            err is not None
            and err.code == rules.CORPUS_INVALID_CODE
            and err.status == 500
            and path.read_text(encoding="utf-8") == "{not json"
            and not db.audits(),
            repr(err),
        ) else 1
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "slang_terms.json"
        path.write_text('{"terms": "not-array"}', encoding="utf-8")
        err = expect_portal_error(
            lambda: rules.delete_term(FakeDB(), "slang-0001", {}, path=str(path))
        )
        failures += 0 if check(
            "terms 非数组 -> 拒绝写入 E_CORPUS_INVALID",
            err is not None and err.code == rules.CORPUS_INVALID_CODE,
            repr(err),
        ) else 1
    return failures


def test_missing_file_created():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "slang_terms.json"
        result = rules.create_term(
            FakeDB(), rules.SlangTermIn(term="首个词", meaning="解释"), {}, path=str(path)
        )
        document = read_json(path)
        failures += 0 if check(
            "语料文件不存在时新建（无 .bak）",
            result.get("ok") is True
            and document["terms"][0]["term"] == "首个词"
            and document["terms"][0]["id"] == "slang-0001"
            and not (Path(tmp) / "slang_terms.json.bak").exists(),
            (result, document),
        ) else 1
        failures += 0 if check(
            "新建语料顶层为对象且含 terms 数组",
            isinstance(document, dict) and isinstance(document.get("terms"), list),
            document,
        ) else 1
    return failures


# ---------- HTTP 层（权限 / 错误体 / 审计） ----------


def test_http_endpoints():
    failures = 0
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app import auth as core_auth
    from app.portal.config import get_config
    from app.portal.main import create_app

    cfg = replace(get_config(), mode="admin")
    app = create_app(cfg)
    client = TestClient(app)  # 不跑 lifespan，不连真实 PG

    root_token = core_auth.issue_token(
        {
            "police_id": "900001",
            "user_id": "U-000001",
            "name": "系统管理员",
            "role": "root",
        }
    )
    officer_token = core_auth.issue_token(
        {
            "police_id": "900003",
            "user_id": "U-000003",
            "name": "值班民警",
            "role": "officer",
        }
    )
    root_headers = {"Authorization": "Bearer " + root_token}
    officer_headers = {"Authorization": "Bearer " + officer_token}

    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", corpus_payload())
        previous = os.environ.get(rules.SLANG_PATH_ENV)
        os.environ[rules.SLANG_PATH_ENV] = path
        try:
            db = FakeDB()
            app.state.portal = SimpleNamespace(db=db, config=cfg, auth=None)

            resp = client.post("/api/rules/slang", json={"term": "新词"})
            failures += 0 if check(
                "POST 未登录 -> 401 E_AUTH_REQUIRED",
                resp.status_code == 401
                and resp.json()["error"]["code"] == "E_AUTH_REQUIRED",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.post(
                "/api/rules/slang", json={"term": "新词"}, headers=officer_headers
            )
            failures += 0 if check(
                "POST officer -> 403 E_FORBIDDEN（仅 root）",
                resp.status_code == 403
                and resp.json()["error"]["code"] == "E_FORBIDDEN",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.post(
                "/api/rules/slang",
                json={"term": "新词", "meaning": "HTTP 新增"},
                headers=root_headers,
            )
            body = resp.json()
            failures += 0 if check(
                "POST root 200 返回 {ok,item,path,updated_at}",
                resp.status_code == 200
                and body.get("ok") is True
                and body["item"]["term"] == "新词"
                and body["item"]["meaning"] == "HTTP 新增"
                and body["path"] == path
                and isinstance(body["updated_at"], str),
                (resp.status_code, body),
            ) else 1

            resp = client.post(
                "/api/rules/slang", json={"term": "回家"}, headers=root_headers
            )
            failures += 0 if check(
                "POST 重复 term -> 409 E_DUPLICATE_TERM",
                resp.status_code == 409
                and resp.json()["error"]["code"] == "E_DUPLICATE_TERM",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.post(
                "/api/rules/slang", json={"term": "  "}, headers=root_headers
            )
            failures += 0 if check(
                "POST 空 term -> 400 E_INVALID_PAYLOAD",
                resp.status_code == 400
                and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.put(
                "/api/rules/slang/slang-0001",
                json={"meaning": "HTTP 更新"},
                headers=root_headers,
            )
            failures += 0 if check(
                "PUT root 200 部分字段更新",
                resp.status_code == 200
                and resp.json()["item"]["meaning"] == "HTTP 更新"
                and read_json(path)["terms"][0]["term"] == "回家",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.put(
                "/api/rules/slang/slang-404",
                json={"meaning": "x"},
                headers=root_headers,
            )
            failures += 0 if check(
                "PUT 不存在 -> 404 E_NOT_FOUND",
                resp.status_code == 404
                and resp.json()["error"]["code"] == "E_NOT_FOUND",
                (resp.status_code, resp.text),
            ) else 1

            resp = client.delete(
                "/api/rules/slang/slang-0002", headers=root_headers
            )
            failures += 0 if check(
                "DELETE root 200",
                resp.status_code == 200
                and resp.json().get("ok") is True
                and resp.json().get("deleted") is True,
                (resp.status_code, resp.text),
            ) else 1

            resp = client.get("/api/rules/slang", headers=officer_headers)
            payload = resp.json()
            first = (payload.get("terms") or [{}])[0]
            actions = [call[2][2] for call in db.audits()]
            failures += 0 if check(
                "GET 返回 meaning 字段（含更新后的值）",
                resp.status_code == 200
                and first.get("meaning") == "HTTP 更新"
                and "meaning" in first,
                (resp.status_code, first),
            ) else 1
            failures += 0 if check(
                "GET 返回 path/updated_at/festivals/terms/warnings 结构",
                set(payload.keys())
                == {"path", "updated_at", "festivals", "terms", "warnings"}
                and payload["path"] == path,
                payload.keys(),
            ) else 1
            failures += 0 if check(
                "三次写操作都写 audit_log（create/update/delete）",
                sorted(actions)
                == ["rules.slang.create", "rules.slang.delete", "rules.slang.update"],
                actions,
            ) else 1
        finally:
            if previous is None:
                os.environ.pop(rules.SLANG_PATH_ENV, None)
            else:
                os.environ[rules.SLANG_PATH_ENV] = previous
    return failures


# ---------- pipeline 语料 mtime 热加载 ----------


def _install_langgraph_stub():
    """本机 .venv-portal 未装 langgraph 时注入最小桩（只为 import app.pipeline）。"""
    try:
        import langgraph.graph  # noqa: F401

        return
    except ImportError:
        pass
    import types

    class _Compiled:
        def invoke(self, state):
            return state

    class _Builder:
        def __init__(self, *args, **kwargs):
            return None

        def add_node(self, *args, **kwargs):
            return None

        def add_edge(self, *args, **kwargs):
            return None

        def compile(self):
            return _Compiled()

    package = types.ModuleType("langgraph")
    graph = types.ModuleType("langgraph.graph")
    graph.StateGraph = _Builder
    graph.START = "__start__"
    graph.END = "__end__"
    package.graph = graph
    sys.modules.setdefault("langgraph", package)
    sys.modules.setdefault("langgraph.graph", graph)


def test_pipeline_hot_reload():
    """语料 mtime 变化 -> _load_slang_corpus 自动 reload（不重启 wscf-api）。"""
    failures = 0
    from types import SimpleNamespace
    from unittest import mock

    _install_langgraph_stub()
    from app import pipeline as pipeline_module

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "slang_terms.json")
        write_json(path, {"terms": [{"id": "slang-0001", "term": "回家"}]})

        mtime = pipeline_module._corpus_mtime(path)
        failures += 0 if check(
            "_corpus_mtime 返回文件 mtime；缺失文件返回 None",
            isinstance(mtime, float)
            and pipeline_module._corpus_mtime(os.path.join(tmp, "none.json")) is None,
            mtime,
        ) else 1

        holder = SimpleNamespace(
            _slang_corpus=[], _slang_corpus_loaded=False, _slang_corpus_mtime=None
        )
        holder._grading_cfg = lambda: SimpleNamespace(slang_path=path)
        holder._slang_path = lambda: path  # 实例属性覆盖方法（无需构造完整 pipeline）
        calls = {"n": 0}
        original = pipeline_module.load_slang_corpus

        def counting_loader(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        with mock.patch.object(
            pipeline_module, "load_slang_corpus", counting_loader
        ):
            first = pipeline_module.CenterPipeline._load_slang_corpus(holder)
            failures += 0 if check(
                "首次加载语料并记录 mtime",
                [item.get("term") for item in first] == ["回家"]
                and calls["n"] == 1
                and holder._slang_corpus_mtime == mtime,
                (first, calls["n"], holder._slang_corpus_mtime),
            ) else 1

            again = pipeline_module.CenterPipeline._load_slang_corpus(holder)
            failures += 0 if check(
                "mtime 未变 -> 命中缓存，不重读文件",
                again is first and calls["n"] == 1,
                (again is first, calls["n"]),
            ) else 1

            write_json(path, {"terms": [{"id": "slang-0001", "term": "月饼"}]})
            future = os.stat(path).st_mtime + 5
            os.utime(path, (future, future))
            reloaded = pipeline_module.CenterPipeline._load_slang_corpus(holder)
            failures += 0 if check(
                "mtime 变化 -> 自动 reload 新语料（无需重启）",
                [item.get("term") for item in reloaded] == ["月饼"]
                and calls["n"] == 2
                and holder._slang_corpus_mtime == future,
                (reloaded, calls["n"]),
            ) else 1

            Path(path).write_text("{bad json", encoding="utf-8")
            broken_at = os.stat(path).st_mtime + 5
            os.utime(path, (broken_at, broken_at))
            broken = pipeline_module.CenterPipeline._load_slang_corpus(holder)
            cached_broken = pipeline_module.CenterPipeline._load_slang_corpus(holder)
            failures += 0 if check(
                "坏语料降级为空 + 记录 mtime，未变化时不重复重读",
                broken == []
                and cached_broken == []
                and calls["n"] == 3
                and holder._slang_corpus_mtime == broken_at,
                (broken, calls["n"], holder._slang_corpus_mtime),
            ) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== 黑话 CRUD（P6）离线单测 ==")
    failures = 0
    for test in (
        test_normalize_meaning,
        test_validate_term,
        test_id_and_duplicate_helpers,
        test_create_term_file,
        test_create_duplicate_and_empty,
        test_update_term_file,
        test_delete_term_file,
        test_broken_corpus_refused,
        test_missing_file_created,
        test_http_endpoints,
        test_pipeline_hot_reload,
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
