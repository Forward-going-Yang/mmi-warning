"""中心 API 契约测试：覆盖全部对外接口、权限边界与关键新功能。

用法（在中心机执行，服务需已启动）：
    python scripts/test_api_contract.py
    python scripts/test_api_contract.py --base http://127.0.0.1:8080

覆盖：
  1. 健康检查与线索查询
  2. 人员 / 设备注册 / 推送统计（分级推送链路）
  3. 词库读取与 slang_entries（黑话词库是否暴露当前生效条目）
  4. **写接口权限**：本机 POST /v1/rules 允许，局域网 IP 返回 403
  5. 事件校验：非法 type 返回 400 E_INVALID_PAYLOAD
  6. 快速注入：文本 ingest 生成线索

退出码：0 全部通过；1 有失败。
"""
from __future__ import annotations

import argparse
import json
import socket
import os
import sys
import urllib.error
import urllib.request

FAILURES = 0


def _url(base: str, path: str) -> str:
    """拼接地址。"""
    return base.rstrip("/") + path


def request(base: str, method: str, path: str, payload=None, timeout: float = 20.0):
    """发请求，返回 (状态码, JSON)；网络错误返回 (0, {"error": msg})。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-Service-Token": os.environ.get("WSCF_SERVICE_TOKEN", "wscf-service-local")}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_url(base, path), data=data, headers=headers, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body[:200]}
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        return 0, {"error": str(exc)}


def check(label: str, ok: bool, detail: str = "") -> None:
    """记录并打印一条断言。"""
    global FAILURES
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILURES += 1


def lan_ip(default: str = "") -> str:
    """取本机局域网 IP（用于验证写接口的权限边界）。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except OSError:
        return default


def main() -> int:
    """入口。"""
    parser = argparse.ArgumentParser(description="中心 API 契约测试")
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    base = args.base

    print("== WSCF 中心 API 契约测试 ==")
    print("目标:", base)
    print()

    # 1. 健康与查询
    code, body = request(base, "GET", "/v1/health")
    data = (body or {}).get("data") or {}
    check("GET /v1/health 返回 200 且 ready", code == 200 and bool(data.get("ready")), "code=%s" % code)

    code, body = request(base, "GET", "/v1/clues?limit=3")
    items = ((body or {}).get("data") or {}).get("items") or []
    check("GET /v1/clues 返回列表", code == 200 and isinstance(items, list))
    if items:
        clue_id = items[0].get("clue_id")
        code, body = request(base, "GET", "/v1/clues/%s" % clue_id)
        check("GET /v1/clues/{id} 详情", code == 200 and bool((body.get("data") or {}).get("clue_id")))

    # 2. 人员 / 设备 / 推送
    staff_payload = {"staff_id": "api-test-01", "name": "接口测试员", "role": "duty_officer", "on_duty": True}
    code, body = request(base, "POST", "/v1/staff", staff_payload)
    check("POST /v1/staff 登记人员", code == 200 and (body.get("data") or {}).get("staff_id") == "api-test-01")

    code, body = request(base, "GET", "/v1/staff")
    staff = ((body or {}).get("data") or {}).get("items") or []
    check("GET /v1/staff 列表包含测试人员", any(s.get("staff_id") == "api-test-01" for s in staff))

    code, body = request(base, "POST", "/v1/devices/register", {"staff_id": "api-test-01", "platform": "android", "device_name": "pytest"})
    token = (body.get("data") or {}).get("token") if isinstance(body, dict) else None
    check("POST /v1/devices/register 返回令牌", code == 200 and bool(token))

    code, body = request(base, "GET", "/v1/push/stats")
    stats = (body.get("data") or {}) if isinstance(body, dict) else {}
    check("GET /v1/push/stats 返回统计", code == 200 and "pending" in stats)

    # 3. 词库与黑话条目
    code, body = request(base, "GET", "/v1/rules")
    rule_data = (body.get("data") or {}) if isinstance(body, dict) else {}
    slang_entries = rule_data.get("slang_entries") or []
    check("GET /v1/rules 返回 slang_entries", code == 200 and isinstance(slang_entries, list))
    check("slang_entries 非空（内置词库已暴露）", len(slang_entries) > 0, "实际 %d 条" % len(slang_entries))

    # 回归断言（审查 P1-1）：slang_entries 必须与 rules 表中生效的 slang 规则一致，
    # 否则说明又退回去读索引内存了——索引一旦失效，前端提交就会覆盖已落库的词条。
    active_slang = (rule_data.get("active") or {}).get("slang") or {}
    rule_content = active_slang.get("content") or {}
    rule_entries = rule_content.get("entries") if isinstance(rule_content, dict) else rule_content
    if isinstance(rule_entries, list) and rule_entries:
        rule_terms = sorted(str(x.get("term")) for x in rule_entries if isinstance(x, dict))
        api_terms = sorted(str(x.get("term")) for x in slang_entries if isinstance(x, dict))
        check(
            "slang_entries 与 rules 表一致（P1-1 回归）",
            rule_terms == api_terms,
            "rules=%d 条, api=%d 条" % (len(rule_terms), len(api_terms)),
        )
    else:
        # 正常部署启动时会 seed_rules 写入 v1-builtin-slang；缺失说明现场库异常
        # （老库升级未补写 / 规则被停用 / content 写坏），这里明确报失败而不是静默跳过。
        detail = (
            "rules 表无生效 slang 规则（正常部署应有 v1-builtin-slang）；"
            "API 回退返回 %d 条" % len(slang_entries)
        )
        check("rules 表存在默认 slang 规则（P1-1 权威源可校验）", False, detail)
        try:
            from app.adapters.vector import DEFAULT_SLANG as _BUILTIN

            builtin_terms = sorted(str(x.get("term")) for x in _BUILTIN if isinstance(x, dict))
            api_terms2 = sorted(str(x.get("term")) for x in slang_entries if isinstance(x, dict))
            check(
                "无规则时 API 回退到内置词",
                api_terms2 == builtin_terms,
                "api=%d 内置=%d" % (len(api_terms2), len(builtin_terms)),
            )
        except Exception as exc:  # 导入失败时只保留上面的失败项
            print("[WARN] 无法导入内置词表校验回退：%s" % exc)

    # 4. 写接口权限：本机允许，局域网 IP 拒绝
    payload = {"version": "api-test-%d" % int(__import__("time").time()), "kind": "threshold", "content": {}, "activate": False}
    code, body = request(base, "POST", "/v1/rules", payload)
    check("本机 POST /v1/rules 允许", code == 200, "code=%s body=%s" % (code, str(body)[:120]))

    ip = lan_ip()
    if ip and ip != "127.0.0.1":
        lan_base = base.replace("127.0.0.1", ip).replace("localhost", ip)
        code, body = request(lan_base, "POST", "/v1/rules", payload)
        err = (body.get("error") or {}) if isinstance(body, dict) else {}
        check(
            "局域网 POST /v1/rules 被拒（403 E_FORBIDDEN）",
            code == 403 and err.get("code") == "E_FORBIDDEN",
            "code=%s body=%s" % (code, str(body)[:120]),
        )
        code, _ = request(lan_base, "GET", "/v1/rules")
        check("局域网 GET /v1/rules 仍可读", code == 200)
    else:
        print("[SKIP] 无法确定局域网 IP，跳过权限边界测试")

    # 4.5 黑话留档
    code, body = request(base, "GET", "/v1/suppressed?limit=5")
    archive = (body.get("data") or {}) if isinstance(body, dict) else {}
    check(
        "GET /v1/suppressed 返回留档",
        code == 200 and isinstance(archive.get("items"), list),
        "code=%s" % code,
    )
    check(
        "留档带按词统计",
        isinstance(archive.get("counts_by_term"), dict),
    )

    # 4.6 作息表
    code, body = request(base, "GET", "/v1/schedule")
    sched = (body.get("data") or {}) if isinstance(body, dict) else {}
    check(
        "GET /v1/schedule 返回作息",
        code == 200 and isinstance((sched.get("schedule") or {}).get("default"), dict),
        "code=%s" % code,
    )
    payload = {
        "default": {"lights_out": "21:00", "wake": "06:00"},
        "rooms": {"接口测试监室": {"lights_out": "22:00", "wake": "06:30"}},
        "note": "api-test",
    }
    code, body = request(base, "POST", "/v1/schedule", payload)
    check("本机 POST /v1/schedule 允许", code == 200, "code=%s body=%s" % (code, str(body)[:100]))

    ip2 = lan_ip()
    if ip2 and ip2 != "127.0.0.1":
        lan_base2 = base.replace("127.0.0.1", ip2).replace("localhost", ip2)
        code, _ = request(lan_base2, "POST", "/v1/schedule", payload)
        check("局域网 POST /v1/schedule 被拒", code == 403, "code=%s" % code)

    # 5. 事件校验
    bad_event = {"event_id": "bad-1", "ts": 1, "node_id": "n1", "box_id": "b1",
                 "type": "not_a_type", "trigger": "kws", "score": 0.5,
                 "audio": {"clip_ref": "", "duration_ms": 0}}
    code, body = request(base, "POST", "/v1/events", bad_event)
    check("非法 type 返回 400", code == 400, "code=%s" % code)

    # 6. 快速注入
    # 用二级关键词触发线索（演示模式普通文本只转写不出线索，见 docs/demo-mode.md）
    # 用显式危险词触发线索（演示模式普通文本只转写不出线索，见 docs/demo-mode.md）
    code, body = request(base, "POST", "/v1/ingest", {"type": "text", "text": "我不想活了", "node_id": "api-test"}, timeout=120)
    ingest = (body.get("data") or {}) if isinstance(body, dict) else {}
    # 新建资源返回 201 Created 也属正常
    check("POST /v1/ingest 生成线索", code in (200, 201) and bool(ingest.get("clue_id")), "code=%s" % code)

    print()
    if FAILURES:
        print("共 %d 项失败" % FAILURES)
        return 1
    print("API 契约测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
