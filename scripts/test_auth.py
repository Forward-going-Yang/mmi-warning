"""鉴权测试：3 个账号登录、角色权限、错误密码。

用法（中心机）：
    python scripts/test_auth.py [http://127.0.0.1:8080]
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("WSCF_API_BASE", "http://127.0.0.1:8080")).rstrip("/")
FAILS = 0


def check(label, ok, detail=""):
    """记录断言。"""
    global FAILS
    print("[%s] %s%s" % ("PASS" if ok else "FAIL", label, ("：" + detail) if detail and not ok else ""))
    if not ok:
        FAILS += 1


def call(method, path, payload=None, token=None, status_ok=200, service=False):
    """发请求，返回 (状态码, JSON)。"""
    data = None
    headers = {}
    if service:
        headers["X-Service-Token"] = os.environ.get("WSCF_SERVICE_TOKEN", "wscf-service-local")
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer %s" % token
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}


def login(police_id, password):
    """登录并返回 token。"""
    code, body = call("POST", "/v1/auth/login", {"police_id": police_id, "password": password})
    return code, (body.get("data") or {}).get("token")


def main() -> int:
    """入口。"""
    code, token = login("900001", "123456")
    check("root 登录成功", code == 200 and bool(token), str(code))
    code, _ = login("900001", "wrong")
    check("错误密码返回 401", code == 401, str(code))
    code, leader_token = login("900002", "123456")
    check("leader 登录成功", code == 200 and bool(leader_token), str(code))
    code, officer_token = login("900003", "123456")
    check("officer 登录成功", code == 200 and bool(officer_token), str(code))

    code, body = call("GET", "/v1/auth/me", token=officer_token)
    check("me 返回角色 officer", code == 200 and (body.get("data") or {}).get("role") == "officer", str(body))
    check("未登录访问线索返回 401", call("GET", "/v1/clues")[0] == 401)

    check("officer 可看线索", call("GET", "/v1/clues?limit=1", token=officer_token)[0] == 200)
    check("officer 不能看台账", call("GET", "/v1/ledger?limit=1", token=officer_token)[0] == 403)
    check("leader 可看台账", call("GET", "/v1/ledger?limit=1", token=leader_token)[0] == 200)
    check("officer 不能看账号", call("GET", "/v1/users", token=officer_token)[0] == 403)
    check("leader 不能看账号", call("GET", "/v1/users", token=leader_token)[0] == 403)
    code, body = call("GET", "/v1/users", token=token)
    check("root 可看账号且 3 个", code == 200 and len((body.get("data") or {}).get("items") or []) == 3, str(body)[:120])
    check("officer 不能改规则", call("POST", "/v1/rules", {"version": "t", "kind": "threshold", "content": {}, "activate": False}, token=officer_token)[0] == 403)
    check("root 可改规则", call("POST", "/v1/rules", {"version": "auth-test", "kind": "threshold", "content": {}, "activate": False}, token=token)[0] in (200, 201))

    # 监区隔离 + 签收身份（2026-11-28 修复验证）
    ts = int(time.time() * 1000)
    for node, tag in (("cell-07-bed-01", "scope-in"), ("cell-99-bed-01", "scope-out")):
        payload = {
            "event_id": "%s-%d" % (tag, ts),
            "ts": ts,
            "node_id": node,
            "box_id": "BOX01",
            "type": "keyword",
            "trigger": "救命",
            "score": 0.9,
            "audio": {"clip_ref": "", "duration_ms": 8000, "energy_db": -30},
            "kws": [{"word": "救命", "conf": 0.9}],
        }
        call("POST", "/v1/events", payload, service=True)
    time.sleep(1)
    code, body = call("GET", "/v1/clues?limit=100", token=officer_token)
    nodes = [item.get("node_id") for item in (body.get("data") or {}).get("items") or []]
    check("officer 线索仅本监区", code == 200 and all(str(n).startswith("cell-07") for n in nodes), str(nodes[:5]))
    code, body = call("GET", "/v1/clues?limit=100", token=leader_token)
    nodes_leader = [item.get("node_id") for item in (body.get("data") or {}).get("items") or []]
    check("leader 可看其他监区", any(str(n).startswith("cell-99") for n in nodes_leader), str(nodes_leader[:5]))

    # 设备注册：必须绑定登录身份，不能替他人注册
    code, body = call("GET", "/v1/staff", token=leader_token)
    staff_ids = [item.get("staff_id") for item in (body.get("data") or {}).get("items") or []]
    leader_staff = next((s for s in staff_ids if s and s != "900003"), "shift_01")
    code, _ = call(
        "POST", "/v1/devices/register",
        {"staff_id": leader_staff, "platform": "android", "device_name": "越权测试"},
        token=officer_token,
    )
    check("officer 不能替他人注册设备", code == 403, str(code))
    code, _ = call(
        "POST", "/v1/devices/register",
        {"staff_id": "900003", "platform": "android", "device_name": "本人设备"},
        token=officer_token,
    )
    check("officer 可注册本人设备", code == 200, str(code))

    # 推送签收：用登录身份（officer）签收 duty_officer 的 L1 推送
    code, body = call("GET", "/v1/push?status=pending&limit=50", token=officer_token)
    pushes = (body.get("data") or {}).get("items") or []
    mine = [p for p in pushes if str(p.get("target")) == "duty_officer" and p.get("clue_id")]
    if mine:
        push_id = mine[0]["push_id"]
        code, body = call("POST", "/v1/push/%s/ack" % push_id, {"staff_id": "", "action": "accept"}, token=officer_token)
        check("officer 登录态可签收 duty_officer 推送", code in (200, 201), str(body)[:120])
    else:
        check("存在待签收推送", False, "未找到 duty_officer 待签收推送")

    print()
    if FAILS:
        print("鉴权测试失败 %d 项" % FAILS)
        return 1
    print("鉴权测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
