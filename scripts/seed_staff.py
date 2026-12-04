"""初始化分级推送的 5 个角色人员（占位），后续按真实名单替换。

角色（与 docs/push-design.md §3 一致）：
  duty_officer    值班民警    L1 强提醒 + L2 静默
  shift_leader    带班领导    L1 强提醒，未签收时接收升级
  command_center  指挥中心    升级末端
  medical         医护岗      体征异常且无语音时接收
  maintenance     设备维护岗  防拆事件时接收

用法（在开发机或中心执行均可）：
    python3 scripts/seed_staff.py                       # 写入 5 个占位人员（在岗）
    python3 scripts/seed_staff.py --url http://192.168.1.142:8080
    python3 scripts/seed_staff.py --list                # 只看当前人员
    python3 scripts/seed_staff.py --off-duty            # 写占位但置为不在岗

注意：staff_id 是唯一键，重复执行会更新而不是重复插入（幂等）。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "http://192.168.1.142:8080"

PLACEHOLDERS = [
    ("duty_01", "值班民警（占位）", "duty_officer"),
    ("shift_01", "带班领导（占位）", "shift_leader"),
    ("cmd_01", "指挥中心（占位）", "command_center"),
    ("med_01", "医护岗（占位）", "medical"),
    ("maint_01", "设备维护岗（占位）", "maintenance"),
]

ROLE_LABELS = {
    "duty_officer": "值班民警",
    "shift_leader": "带班领导",
    "command_center": "指挥中心",
    "medical": "医护岗",
    "maintenance": "设备维护岗",
}


def call(url: str, method: str, payload: dict | None = None) -> dict:
    """发一个 JSON 请求，失败时打印排查建议并退出。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit("请求失败 HTTP %d：%s\n提示：检查字段名是否与 /v1/staff 契约一致" % (exc.code, detail[:300]))
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SystemExit(
            "连不上中心：%s\n"
            "排查：1) ssh xb 'systemctl status wscf-api'  2) curl %s/v1/health  "
            "3) 防火墙是否放行 8080" % (exc, url.rsplit("/v1", 1)[0])
        )
    if not body.get("ok"):
        err = body.get("error") or {}
        raise SystemExit("接口返回错误：%s %s" % (err.get("code"), err.get("message")))
    return body.get("data") or {}


def list_staff(base: str) -> None:
    """打印当前人员列表。"""
    data = call(base + "/v1/staff", "GET")
    items = data.get("items") or []
    if not items:
        print("当前没有任何人员登记。先跑一次不带 --list 的命令初始化。")
        return
    print("%-12s %-18s %-16s %-6s" % ("staff_id", "姓名", "角色", "在岗"))
    print("-" * 60)
    for item in items:
        print("%-12s %-18s %-16s %-6s" % (
            item.get("staff_id"),
            item.get("name"),
            ROLE_LABELS.get(str(item.get("role")), item.get("role")),
            "是" if item.get("on_duty") else "否",
        ))


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description="初始化分级推送角色人员")
    ap.add_argument("--url", default=DEFAULT_URL, help="中心地址，默认 %s" % DEFAULT_URL)
    ap.add_argument("--list", action="store_true", help="只列出当前人员")
    ap.add_argument("--off-duty", action="store_true", help="占位人员置为不在岗")
    args = ap.parse_args()
    base = args.url.rstrip("/")

    if args.list:
        list_staff(base)
        return 0

    print("写入中心：%s" % base)
    for staff_id, name, role in PLACEHOLDERS:
        record = call(
            base + "/v1/staff",
            "POST",
            {
                "staff_id": staff_id,
                "name": name,
                "role": role,
                "on_duty": not args.off_duty,
            },
        )
        print("  [OK] %-10s %-18s %-16s 在岗=%s" % (
            record.get("staff_id"),
            record.get("name"),
            ROLE_LABELS.get(str(record.get("role")), record.get("role")),
            "是" if record.get("on_duty") else "否",
        ))

    print("\n完成。接下来：")
    print("  1. 把占位人员换成真实名单：修改 staff_id / name 后重跑（幂等）")
    print("  2. 手机 App 用 staff_id 注册设备：POST /v1/devices/register")
    print("  3. 查当前人员：python3 scripts/seed_staff.py --list")
    return 0


if __name__ == "__main__":
    sys.exit(main())
