"""离线单测：P5 演示案例 / 黑话规则接口（app/portal/api/demo.py + rules.py）。

不依赖真实 PostgreSQL / 真实语料文件：
- FakeDB 桩记录 SQL/参数，验证 core.clues.demo=1 过滤、ts DESC 排序、limit 参数；
- tempfile 构造语料 JSON，验证对象 / 数组 / 缺失 / 坏 JSON 四种情况与字段归一；
- FastAPI TestClient 验证路由鉴权（admin 模式未登录 401）与响应结构。

用法（仓库根目录）：
    .venv-portal/bin/python scripts/test_portal_demo_rules.py

退出码：0 全部通过；1 有断言失败。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 固定 JWT 密钥：避免鉴权依赖在 ~/.config 下生成密钥文件（测试不出工作区）。
os.environ.setdefault("WSCF_JWT_SECRET", "wscf-portal-demo-rules-test-secret")

from app.portal.api import demo, rules  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


# ---------- 测试桩 ----------


class FakeDB:
    """最小 db 桩：按调用顺序弹出预置结果，并记录 SQL / 参数。"""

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


def demo_row(**overrides):
    """一条 core.clues(+device/inmate) 演示案例结果行。"""
    row = {
        "clue_id": "DEMO-C-0001",
        "ts": 1835000000000,
        "level": 1,
        "risk_dir": "suicide",
        "chair_summary": "案例回放：凌晨提及「不想活了」，判级 L1（即时告警）。",
        "grade_status": "待复核",
        "demo": 1,
        "context_refs": [
            {"role": "prev", "ts": 1834999990000, "text": "这两天一点盼头都没有"}
        ],
        "room_display": "监室-101",
        "inmate_name": "张某某",
    }
    row.update(overrides)
    return row


# ---------- demo 列表 ----------


def test_demo_normalize_limit():
    failures = 0
    for raw, expected in [(None, 50), ("", 50), ("20", 20), (1, 1), (500, 200)]:
        actual = demo.clues.normalize_limit(raw)
        failures += 0 if check(
            "limit 归一化 %r -> %r" % (raw, expected), actual == expected, actual
        ) else 1
    err = expect_portal_error(lambda: demo.clues.normalize_limit(0))
    failures += 0 if check(
        "limit=0 -> E_INVALID_PAYLOAD 400",
        err is not None and err.code == "E_INVALID_PAYLOAD" and err.status == 400,
        repr(err),
    ) else 1
    return failures


def test_demo_case_item():
    failures = 0
    item = demo.demo_case_item(demo_row())
    expected_keys = {
        "clue_id", "ts", "level", "risk_dir", "risk_label", "room", "inmate_name",
        "chair_summary", "context_refs", "grade_status", "demo", "evidence",
    }
    failures += 0 if check(
        "演示案例字段契约齐全",
        expected_keys.issubset(set(item.keys())),
        sorted(expected_keys - set(item.keys())),
    ) else 1
    failures += 0 if check(
        "演示案例字段取值",
        item["clue_id"] == "DEMO-C-0001"
        and item["ts"] == 1835000000000
        and item["level"] == 1
        and item["risk_dir"] == "suicide"
        and item["risk_label"] == "自杀风险"
        and item["room"] == "监室-101"
        and item["inmate_name"] == "张某某"
        and item["grade_status"] == "待复核"
        and item["demo"] is True,
        item,
    ) else 1
    failures += 0 if check(
        "evidence 复用线索口径（risk_dir + chair_summary）",
        len(item["evidence"]) == 2
        and item["evidence"][0]["factor"] == "risk_dir"
        and item["evidence"][0]["label"] == "自杀风险"
        and item["evidence"][0]["weight"] == 0.8
        and item["evidence"][1]["factor"] == "chair_summary",
        item["evidence"],
    ) else 1

    normalized = demo.demo_case_item(
        demo_row(
            grade_status=None,
            room_display=None,
            room="监室-202",
            context_refs=json.dumps([{"role": "next", "text": "别冲动"}]),
            risk_dir=None,
        )
    )
    failures += 0 if check(
        "grade_status 空 -> 待复核；room 回退；context_refs JSON 字符串解析",
        normalized["grade_status"] == "待复核"
        and normalized["room"] == "监室-202"
        and normalized["context_refs"] == [{"role": "next", "text": "别冲动"}],
        normalized,
    ) else 1
    failures += 0 if check(
        "risk_dir 空 -> none / 无风险指向（与 clues.py 口径一致）",
        normalized["risk_dir"] == "none"
        and normalized["risk_label"] == "无风险指向",
        (normalized["risk_dir"], normalized["risk_label"]),
    ) else 1
    escape_case = demo.demo_case_item(demo_row(risk_dir="escape"))
    failures += 0 if check(
        "演示案例 risk_dir=escape -> 逃跑风险（演示口径可读）",
        escape_case["risk_label"] == "逃跑风险",
        escape_case["risk_label"],
    ) else 1
    unknown = demo.demo_case_item(demo_row(risk_dir="mystery"))
    failures += 0 if check(
        "未知 risk_dir -> 风险方向待判",
        unknown["risk_label"] == "风险方向待判",
        unknown["risk_label"],
    ) else 1
    return failures


def test_demo_list():
    failures = 0
    first = demo_row()
    second = demo_row(
        clue_id="DEMO-C-0002",
        ts=1834990000000,
        level=2,
        risk_dir="escape",
        grade_status=None,
        room_display=None,
        inmate_name=None,
        context_refs=None,
        chair_summary="案例回放：春节「回家」+ 门/看守语境（逃跑暗语）。",
    )
    db = FakeDB(rows=[[first, second]], ones=[{"total": 7}])
    result = demo.list_demo_cases(db, limit=20)

    count_sql = db.calls_of("fetch_one")[0][1]
    list_sql, list_params = db.calls_of("fetch_all")[0][1], db.calls_of("fetch_all")[0][2]
    failures += 0 if check(
        "COUNT 只统计 core.clues.demo=1",
        "SELECT COUNT(*) AS total FROM core.clues c" in count_sql
        and "c.demo = 1" in count_sql,
        count_sql,
    ) else 1
    failures += 0 if check(
        "列表过滤 demo=1 且 ts DESC 稳定排序",
        "WHERE c.demo = 1" in list_sql
        and "ORDER BY c.ts DESC, c.clue_id DESC LIMIT %s" in list_sql,
        list_sql,
    ) else 1
    failures += 0 if check(
        "join 方式与 clues.py 一致（device 软删排除 / inmate 姓名）",
        "LEFT JOIN public.device d ON d.node_id = c.node_id AND d.deleted_at IS NULL"
        in list_sql
        and "LEFT JOIN public.inmate i ON i.inmate_id = d.inmate_id" in list_sql,
        list_sql,
    ) else 1
    failures += 0 if check(
        "limit 参数化传入",
        list_params == [20],
        list_params,
    ) else 1
    failures += 0 if check(
        "返回 items/total 且逐行序列化",
        result["total"] == 7
        and len(result["items"]) == 2
        and result["items"][0]["clue_id"] == "DEMO-C-0001"
        and result["items"][1]["clue_id"] == "DEMO-C-0002"
        and result["items"][1]["grade_status"] == "待复核"
        and result["items"][1]["inmate_name"] is None
        and result["items"][1]["context_refs"] == [],
        result,
    ) else 1

    empty_db = FakeDB(rows=[[]], ones=[{"total": 0}])
    empty = demo.list_demo_cases(empty_db)
    failures += 0 if check(
        "空结果 -> items=[] / total=0，默认 limit=50",
        empty == {"items": [], "total": 0}
        and empty_db.calls_of("fetch_all")[0][2] == [50],
        (empty, empty_db.calls_of("fetch_all")),
    ) else 1
    failures += 0 if check(
        "COUNT 缺失防御为 0",
        demo.list_demo_cases(FakeDB(rows=[[]], ones=[None]))["total"] == 0,
    ) else 1
    return failures


# ---------- 黑话语料读取 ----------


def write_json(path: Path, payload) -> Path:
    """写临时 JSON 文件（ensure_ascii=False，保留中文）。"""
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_rules_object_shape():
    failures = 0
    payload = {
        "festivals": {
            "spring_festival": ["2027-02-06"],
            "mid_autumn": ["2026-09-25"],
        },
        "terms": [
            {
                "id": "slang-0001",
                "term": "回家",
                "aliases": ["回老家", "回家过年"],
                "category": "escape",
                "severity": "medium",
                "weight": 8,
                "conditions": {
                    "months": [1, 2, 12],
                    "festivals": [
                        {"name": "spring_festival", "offset_days": [-10, 20]}
                    ],
                    "time_windows": ["21:00-06:00"],
                    "rooms": ["监室", "禁闭"],
                    "required_context": ["看守", "门"],
                    "exclude_context": ["想家"],
                },
                "season_note": "春节前后常被用作逃跑暗语",
                "source": "现场访谈",
                "enabled": True,
            },
            {
                "term": "月饼",
                "aliases": "月饼到了",
                "category": "contraband",
                "severity": "low",
                "weight": "5",
                "conditions": "bad-shape",
                "source": "现场访谈",
                "enabled": "false",
            },
            {"id": "slang-bad", "source": "缺少 term"},
            "not-a-dict",
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_terms.json", payload)
        result = rules.load_slang(str(path))

        failures += 0 if check(
            "对象形状：path/updated_at/festivals/terms/warnings 齐全",
            set(result.keys()) == {"path", "updated_at", "festivals", "terms", "warnings"}
            and result["path"] == str(path)
            and isinstance(result["updated_at"], str)
            and result["festivals"]
            == {"spring_festival": ["2027-02-06"], "mid_autumn": ["2026-09-25"]},
            result,
        ) else 1
        try:
            parsed_at = datetime.fromisoformat(result["updated_at"])
            iso_ok = parsed_at.tzinfo is not None
        except (TypeError, ValueError):
            iso_ok = False
        failures += 0 if check(
            "updated_at 为带时区的 ISO 时间（文件 mtime）", iso_ok, result["updated_at"]
        ) else 1

        terms = result["terms"]
        failures += 0 if check(
            "合法术语保留全部契约字段",
            len(terms) == 2
            and set(terms[0].keys())
            == {
                "id", "term", "aliases", "category", "severity", "weight",
                "conditions", "season_note", "source", "enabled",
            }
            and terms[0]["id"] == "slang-0001"
            and terms[0]["aliases"] == ["回老家", "回家过年"]
            and terms[0]["weight"] == 8
            and terms[0]["enabled"] is True
            and terms[0]["conditions"]["months"] == [1, 2, 12]
            and terms[0]["conditions"]["festivals"][0]["name"] == "spring_festival"
            and terms[0]["conditions"]["required_context"] == ["看守", "门"]
            and terms[0]["conditions"]["exclude_context"] == ["想家"]
            and terms[0]["season_note"] == "春节前后常被用作逃跑暗语",
            terms[:1],
        ) else 1
        failures += 0 if check(
            "缺 id 自动生成；字符串 aliases/weight/enabled 归一；坏 conditions -> {}",
            terms[1]["id"] == "slang-0002"
            and terms[1]["aliases"] == ["月饼到了"]
            and terms[1]["weight"] == 5
            and terms[1]["conditions"] == {}
            and terms[1]["enabled"] is False,
            terms[1],
        ) else 1
        failures += 0 if check(
            "非法条目被跳过并写 warnings",
            len(terms) == 2
            and any("缺少 id" in item for item in result["warnings"])
            and any("缺少 term" in item for item in result["warnings"])
            and any("不是对象" in item for item in result["warnings"]),
            result["warnings"],
        ) else 1
    return failures


def test_rules_array_shape():
    failures = 0
    payload = [
        {
            "id": "slang-1001",
            "term": "查房",
            "aliases": [],
            "category": "lookout",
            "severity": "medium",
            "weight": 6,
            "conditions": {"time_windows": ["00:00-05:00"]},
            "season_note": "",
            "source": "现场访谈",
            "enabled": True,
        }
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "slang_array.json", payload)
        result = rules.load_slang(str(path))
    failures += 0 if check(
        "数组顶层：terms=数组且 festivals={}",
        len(result["terms"]) == 1
        and result["terms"][0]["term"] == "查房"
        and result["festivals"] == {}
        and result["warnings"] == [],
        result,
    ) else 1
    return failures


def test_rules_missing_and_broken():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        missing = str(Path(tmp) / "nope.json")
        result = rules.load_slang(missing)
        failures += 0 if check(
            "文件缺失：terms=[] / festivals={} / updated_at=None + warning（不抛异常）",
            result["terms"] == []
            and result["festivals"] == {}
            and result["updated_at"] is None
            and result["path"] == missing
            and len(result["warnings"]) == 1
            and "语料文件不存在" in result["warnings"][0],
            result,
        ) else 1

        broken = Path(tmp) / "broken.json"
        broken.write_text('{"terms": [不合法 JSON', encoding="utf-8")
        result = rules.load_slang(str(broken))
        failures += 0 if check(
            "坏 JSON：terms=[] + 解析失败 warning（不抛异常）",
            result["terms"] == []
            and result["festivals"] == {}
            and any("解析失败" in item for item in result["warnings"]),
            result,
        ) else 1

        wrong_top = write_json(Path(tmp) / "wrong_top.json", "just-a-string")
        result = rules.load_slang(str(wrong_top))
        failures += 0 if check(
            "顶层非对象/数组：terms=[] + warning",
            result["terms"] == [] and any("顶层" in item for item in result["warnings"]),
            result,
        ) else 1

        bad_terms = write_json(
            Path(tmp) / "bad_terms.json", {"festivals": "bad", "terms": "bad"}
        )
        result = rules.load_slang(str(bad_terms))
        failures += 0 if check(
            "terms 非数组 / festivals 非对象：各写 warning 且不 500",
            result["terms"] == []
            and result["festivals"] == {}
            and any("terms 字段不是数组" in item for item in result["warnings"])
            and any("festivals 字段不是对象" in item for item in result["warnings"]),
            result,
        ) else 1

        empty_object = write_json(Path(tmp) / "empty.json", {})
        result = rules.load_slang(str(empty_object))
        failures += 0 if check(
            "空对象：terms=[] + 缺少 terms warning",
            result["terms"] == []
            and any("缺少 terms" in item for item in result["warnings"]),
            result,
        ) else 1
    return failures


def test_rules_env_override():
    failures = 0
    previous = os.environ.get(rules.SLANG_PATH_ENV)
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(Path(tmp) / "custom_slang.json", {"terms": []})
        os.environ[rules.SLANG_PATH_ENV] = "  " + str(path) + "  "
        try:
            failures += 0 if check(
                "WSCF_SLANG_PATH 覆盖默认路径（去空白 + 绝对路径）",
                rules.resolve_slang_path() == str(path),
                rules.resolve_slang_path(),
            ) else 1
            failures += 0 if check(
                "route 读取环境变量指向的语料",
                rules.load_slang()["path"] == str(path),
                rules.load_slang()["path"],
            ) else 1
        finally:
            if previous is None:
                os.environ.pop(rules.SLANG_PATH_ENV, None)
            else:
                os.environ[rules.SLANG_PATH_ENV] = previous
    failures += 0 if check(
        "未设置环境变量时默认 config/slang_terms.json",
        rules.resolve_slang_path().endswith(os.path.join("config", "slang_terms.json")),
        rules.resolve_slang_path(),
    ) else 1
    return failures


# ---------- HTTP 层（路由 / 鉴权 / 降级） ----------


def test_http_endpoints():
    failures = 0
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    from app import auth as core_auth
    from app.portal.config import get_config
    from app.portal.main import create_app

    app = create_app(replace(get_config(), mode="admin"))
    client = TestClient(app)  # 不跑 lifespan，不连真实 PG
    paths = set(app.openapi().get("paths", {}))
    failures += 0 if check(
        "main.py 已注册 /api/demo/cases 与 /api/rules/slang",
        "/api/demo/cases" in paths and "/api/rules/slang" in paths,
        sorted(paths),
    ) else 1

    # 未登录 -> 401（与其它 admin 接口一致）
    app.state.portal = SimpleNamespace(db=FakeDB(), config=app.state.portal_config, auth=None)
    for path in ("/api/demo/cases", "/api/rules/slang"):
        resp = client.get(path)
        failures += 0 if check(
            "GET %s 未登录 -> 401 E_AUTH_REQUIRED" % path,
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

    # 演示案例：200 + limit 参数落到 SQL
    db = FakeDB(rows=[[demo_row()]], ones=[{"total": 1}])
    app.state.portal = SimpleNamespace(db=db, config=app.state.portal_config, auth=None)
    resp = client.get("/api/demo/cases", params={"limit": 5}, headers=headers)
    body = resp.json()
    failures += 0 if check(
        "GET /api/demo/cases 已登录 -> 200 items/total",
        resp.status_code == 200
        and body["total"] == 1
        and body["items"][0]["clue_id"] == "DEMO-C-0001"
        and body["items"][0]["demo"] is True
        and body["items"][0]["evidence"],
        (resp.status_code, body),
    ) else 1
    failures += 0 if check(
        "路由 limit=5 透传到 SQL 参数",
        db.calls_of("fetch_all")[0][2] == [5],
        db.calls_of("fetch_all"),
    ) else 1

    resp = client.get("/api/demo/cases", params={"limit": 0}, headers=headers)
    failures += 0 if check(
        "GET /api/demo/cases 非法 limit -> 400 E_INVALID_PAYLOAD",
        resp.status_code == 400
        and resp.json()["error"]["code"] == "E_INVALID_PAYLOAD",
        (resp.status_code, resp.text),
    ) else 1

    # 黑话规则：正常语料 -> 200；坏 JSON -> 200 + warnings
    with tempfile.TemporaryDirectory() as tmp:
        good = write_json(
            Path(tmp) / "slang.json",
            {
                "festivals": {"spring_festival": ["2027-02-06"]},
                "terms": [
                    {
                        "id": "slang-0001",
                        "term": "回家",
                        "aliases": ["回老家"],
                        "category": "escape",
                        "severity": "medium",
                        "weight": 8,
                        "conditions": {"months": [2]},
                        "season_note": "春节前后",
                        "source": "现场访谈",
                        "enabled": True,
                    }
                ],
            },
        )
        previous = os.environ.get(rules.SLANG_PATH_ENV)
        os.environ[rules.SLANG_PATH_ENV] = str(good)
        try:
            resp = client.get("/api/rules/slang", headers=headers)
        finally:
            if previous is None:
                os.environ.pop(rules.SLANG_PATH_ENV, None)
            else:
                os.environ[rules.SLANG_PATH_ENV] = previous
        body = resp.json()
        failures += 0 if check(
            "GET /api/rules/slang -> 200 path/festivals/terms",
            resp.status_code == 200
            and body["path"] == str(good)
            and body["terms"][0]["term"] == "回家"
            and body["festivals"] == {"spring_festival": ["2027-02-06"]}
            and body["warnings"] == [],
            (resp.status_code, body),
        ) else 1

        broken = Path(tmp) / "broken.json"
        broken.write_text("{oops", encoding="utf-8")
        previous = os.environ.get(rules.SLANG_PATH_ENV)
        os.environ[rules.SLANG_PATH_ENV] = str(broken)
        try:
            resp = client.get("/api/rules/slang", headers=headers)
        finally:
            if previous is None:
                os.environ.pop(rules.SLANG_PATH_ENV, None)
            else:
                os.environ[rules.SLANG_PATH_ENV] = previous
        body = resp.json()
        failures += 0 if check(
            "GET /api/rules/slang 坏 JSON -> 200 terms=[] + warnings（不 500）",
            resp.status_code == 200
            and body["terms"] == []
            and body["warnings"],
            (resp.status_code, body),
        ) else 1
    return failures


# ---------- 入口 ----------


def main():
    print("== P5 演示案例 / 黑话规则离线单测 ==")
    failures = 0
    for test in (
        test_demo_normalize_limit,
        test_demo_case_item,
        test_demo_list,
        test_rules_object_shape,
        test_rules_array_shape,
        test_rules_missing_and_broken,
        test_rules_env_override,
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
