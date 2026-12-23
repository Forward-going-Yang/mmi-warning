#!/usr/bin/env python3
"""录音开关接口单测（不连真实边缘/板子）。

覆盖：
- GET 状态：边缘 + 板子逐台解析（data.recording / paused 两种返回）
- POST scope=edge：POST 到 /admin/recording?enabled=0|1
- POST scope=board + device_id：只控制指定设备
- POST scope=all：两边都调，任一失败 ok=false
- 超时/不可达/非 200/非 JSON -> 逐目标 error，不抛 500
- 非法 scope -> 400 E_INVALID
- 审计写入（audit 记录 action=recording.set）
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app.portal.api import recording  # noqa: E402
from app.portal.errors import PortalError  # noqa: E402


class FakeDB:
    """最小 db：fetch_all 返回设备行；execute 记录审计。"""

    def __init__(self, devices):
        self.devices = list(devices)
        self.calls = []

    def fetch_all(self, sql, params=None):
        self.calls.append(("fetch_all", sql, params))
        if "FROM device" in sql:
            if params:
                return [d for d in self.devices if d["device_id"] == params[0]]
            return list(self.devices)
        return []

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        return 1


def make_request(db):
    cfg = SimpleNamespace(edge_api="http://192.168.1.156:8765")
    portal = SimpleNamespace(db=db, config=cfg, auth=None)
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(portal=portal)))


def device(device_id="DV-008", ip="192.168.1.100", node_id="cell-07-bed-01"):
    return {
        "device_id": device_id,
        "device_sn": "XIAO-S3-001",
        "node_id": node_id,
        "ip_address": ip,
    }


class Resp:
    def __init__(self, status=200, payload=None, raise_exc=None):
        self.status_code = status
        self._payload = payload
        self._raise = raise_exc

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def patch_httpx(calls, handler):
    def fake_request(method, url, params=None, timeout=None, trust_env=None):
        calls.append((method, url, params))
        result = handler(method, url, params)
        if isinstance(result, Exception):
            raise result
        return result

    recording.httpx.request = fake_request


def main() -> int:
    failures = []
    real_request = recording.httpx.request

    def check(label, ok, detail=""):
        if ok:
            print("[PASS] %s" % label)
            return True
        print("[FAIL] %s%s" % (label, ("：" + str(detail)) if detail else ""))
        failures.append(label)
        return False

    # 1) GET 状态
    calls = []

    def handler(method, url, params):
        if url.endswith("/admin/recording"):
            return Resp(200, {"ok": True, "data": {"recording": True, "paused": False}})
        return Resp(200, {"ok": True, "recording": False})

    patch_httpx(calls, handler)
    db = FakeDB([device()])
    out = recording.get_recording_state(make_request(db), user={"sub": "900001"})
    check("GET 状态：边缘 recording=true", out["edge"]["recording"] is True, out["edge"])
    check("GET 状态：板子 recording=false", out["boards"][0]["recording"] is False, out["boards"])
    check("GET 状态：查询用 GET 且不带 enabled", calls[0][0] == "GET" and calls[0][2] is None, calls)

    # 2) POST scope=edge 关闭
    calls = []

    def handler2(method, url, params):
        return Resp(200, {"ok": True, "data": {"recording": False, "paused": True}})

    patch_httpx(calls, handler2)
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=False, scope="edge"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("POST scope=edge：ok 且 enabled=false", out["ok"] and out["enabled"] is False, out)
    check(
        "POST scope=edge：POST /admin/recording?enabled=0",
        calls and calls[0][0] == "POST" and calls[0][1].endswith("/admin/recording") and calls[0][2] == {"enabled": "0"},
        calls,
    )
    check("POST scope=edge：不控制板子", out["boards"] == [], out)

    # 3) POST scope=board 只切指定设备
    calls = []
    patch_httpx(calls, lambda m, u, p: Resp(200, {"ok": True, "recording": True}))
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=True, scope="board", device_id="DV-008"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("POST scope=board：只调一台板子", len(calls) == 1 and calls[0][1].endswith("/recording?enabled=1") or (len(calls) == 1 and calls[0][2] == {"enabled": "1"}), calls)
    check("POST scope=board：返回 ok", out["ok"] and out["boards"][0]["ok"], out)
    check("POST scope=board：边缘未被调用", out["edge"] is None, out)

    # 4) POST scope=all：板子失败 -> ok=false
    calls = []

    def handler4(method, url, params):
        if url.endswith("/admin/recording"):
            return Resp(200, {"ok": True, "data": {"recording": False}})
        return httpx.ConnectError("boom")

    patch_httpx(calls, handler4)
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=False, scope="all"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("POST scope=all：边缘成功、板子失败 -> ok=false", out["ok"] is False, out)
    check("POST scope=all：板子 error 可读", "不可达" in (out["boards"][0]["error"] or ""), out["boards"])
    check("POST scope=all：两边都调过", len(calls) == 2, calls)

    # 5) 超时翻译
    calls = []
    patch_httpx(calls, lambda m, u, p: httpx.ReadTimeout("slow"))
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=True, scope="edge"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("超时 -> error=超时", "超时" in (out["edge"]["error"] or ""), out["edge"])
    check("超时 -> ok=false", out["ok"] is False, out)

    # 6) 非 JSON
    calls = []
    patch_httpx(calls, lambda m, u, p: Resp(200, payload=ValueError("no json")))
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=True, scope="board"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("非 JSON -> error=返回非 JSON", "非 JSON" in (out["boards"][0]["error"] or ""), out["boards"])

    # 6.1) 板子 404 -> 固件未升级
    calls = []
    patch_httpx(calls, lambda m, u, p: Resp(404, {"error": "not found"}))
    out = recording.set_recording_state(
        recording.RecordingPayload(enabled=True, scope="board"),
        make_request(FakeDB([device()])),
        user={"sub": "900001"},
    )
    check("板子 404 -> 固件未升级", "固件未升级" in (out["boards"][0]["error"] or ""), out["boards"])

    # 7) 非法 scope
    try:
        recording.set_recording_state(
            recording.RecordingPayload(enabled=True, scope="xxx"),
            make_request(FakeDB([device()])),
            user={"sub": "900001"},
        )
        check("非法 scope -> 400", False, "未抛错")
    except PortalError as exc:
        check("非法 scope -> 400", exc.status == 400 and exc.code == "E_INVALID", (exc.code, exc.status))

    # 8) 审计
    db = FakeDB([device()])
    patch_httpx([], lambda m, u, p: Resp(200, {"ok": True, "data": {"recording": True}}))
    recording.set_recording_state(
        recording.RecordingPayload(enabled=True, scope="edge"),
        make_request(db),
        user={"sub": "900001"},
    )
    audited = [
        call for call in db.calls if call[0] == "execute" and "audit_log" in (call[1] or "")
    ]
    check("写审计 audit_log", len(audited) == 1, db.calls)

    recording.httpx.request = real_request
    print("\n结果：%s" % ("全部通过" if not failures else "%d 项失败：%s" % (len(failures), failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
