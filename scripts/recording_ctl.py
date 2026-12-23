#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""录音开关 · 交互式命令行工具（不依赖页面，直接在终端用）。

用法：
    python scripts/recording_ctl.py                 # 进入交互菜单
    python scripts/recording_ctl.py --status        # 只看状态
    python scripts/recording_ctl.py --off --scope edge   # 关边缘收集
    python scripts/recording_ctl.py --on  --scope all    # 全开（边缘 + 板子）
    python scripts/recording_ctl.py --off --scope board --device DV-008

可选参数：
    --url      门户地址，默认 http://192.168.1.156:8501
    --user     警号，默认 900001（可用环境变量 WSCF_USER）
    --password 密码，默认 123456（可用环境变量 WSCF_PASSWORD）
    --json     只输出原始 JSON（脚本化用）

说明：
- 交互菜单：1 查状态 / 2 边缘开关 / 3 板子开关 / 4 全部开关 / 5 刷新 / q 退出；
- 板子录音需要固件支持 /recording（旧固件会显示“固件未升级/不可达”）；
- 只用 Python 标准库，不需要装任何依赖。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = os.environ.get("WSCF_PORTAL_URL", "http://192.168.1.156:8501")
DEFAULT_USER = os.environ.get("WSCF_USER", "900001")
DEFAULT_PASSWORD = os.environ.get("WSCF_PASSWORD", "123456")


class PortalError(RuntimeError):
    """门户返回的业务错误。"""


class Client:
    def __init__(self, base_url: str, user: str, password: str) -> None:
        self.base = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.token = ""
        self.name = ""

    # ---------- HTTP ----------

    def _request(self, method: str, path: str, body=None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "ignore")
            try:
                payload = json.loads(raw or "{}")
            except ValueError:
                payload = {}
            error = payload.get("error") or {}
            raise PortalError(
                "HTTP %s：%s" % (exc.code, error.get("message") or raw[:120] or "请求失败")
            ) from exc
        except urllib.error.URLError as exc:
            raise PortalError("连不上门户 %s：%s" % (self.base, exc.reason)) from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise PortalError(str(payload["error"].get("message") or payload["error"]))
        return payload if isinstance(payload, dict) else {}

    # ---------- 业务 ----------

    def login(self) -> None:
        payload = self._request(
            "POST", "/api/auth/login", {"police_id": self.user, "password": self.password}
        )
        token = str(payload.get("token") or "")
        if not token:
            raise PortalError("登录失败：返回里没有 token")
        self.token = token
        self.name = str(payload.get("name") or payload.get("role") or self.user)

    def state(self) -> dict:
        return self._request("GET", "/api/recording")

    def set_recording(
        self, enabled: bool, scope: str, device_id: str | None = None
    ) -> dict:
        body = {"enabled": bool(enabled), "scope": scope}
        if device_id:
            body["device_id"] = device_id
        return self._request("POST", "/api/recording", body)


# ---------- 展示 ----------

SCOPE_LABEL = {"edge": "边缘收集", "board": "板子录音", "all": "边缘+板子"}


def _onoff(value) -> str:
    if value is True:
        return "开"
    if value is False:
        return "关"
    return "-"


def print_state(state: dict) -> None:
    edge = state.get("edge") or {}
    print("  边缘收集：%s %s" % (_onoff(edge.get("recording")), ("（" + edge["error"] + "）") if edge.get("error") else ""))
    boards = state.get("boards") or []
    if not boards:
        print("  板子录音：无设备")
        return
    print("  板子录音：")
    for item in boards:
        name = item.get("device_sn") or item.get("device_id") or "?"
        ip = item.get("ip") or "-"
        if item.get("ok"):
            detail = _onoff(item.get("recording"))
        else:
            detail = "不可用（%s）" % (item.get("error") or "未知")
        print("    - %-12s %-16s %s" % (name, ip, detail))


def print_result(result: dict, action: str) -> None:
    ok = bool(result.get("ok"))
    print(("✓ " if ok else "! ") + action + ("成功" if ok else "部分失败"))
    edge = result.get("edge")
    if edge is not None:
        print("    边缘：%s" % ("成功" if edge.get("ok") else "失败（%s）" % (edge.get("error") or "未知")))
    for item in result.get("boards") or []:
        name = item.get("device_sn") or item.get("device_id") or "?"
        print(
            "    板子 %s：%s"
            % (name, "成功" if item.get("ok") else "失败（%s）" % (item.get("error") or "未知"))
        )


# ---------- 交互菜单 ----------


def ask(prompt: str, default: str = "") -> str:
    try:
        value = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(0)
    return value or default


def ask_scope(default: str = "all") -> str:
    print("    范围：1 边缘收集  2 板子录音  3 两者一起")
    choice = ask("    选择 [1/2/3，默认 3]：", "3")
    return {"1": "edge", "2": "board", "3": "all"}.get(choice, default)


def menu(client: Client) -> int:
    print("=" * 60)
    print(" 录音开关控制台")
    print(" 门户：%s    账号：%s" % (client.base, client.name or client.user))
    print("=" * 60)
    while True:
        print()
        print("  1) 查看状态       2) 开/关 边缘收集")
        print("  3) 开关 板子录音   4) 全部开/关")
        print("  r) 刷新状态       q) 退出")
        choice = ask(" 选择：", "").lower()

        try:
            if choice in ("1", "r", ""):
                print_state(client.state())
            elif choice == "2":
                enable = ask(" 开启还是关闭？(o=开 / c=关) [默认 c]：", "c").lower()
                enabled = enable != "c"
                print_result(client.set_recording(enabled, "edge"), "边缘收集" + ("开启" if enabled else "关闭"))
            elif choice == "3":
                devices = (client.state().get("boards") or [])
                print("    设备：")
                for index, item in enumerate(devices, start=1):
                    print("      %d) %s (%s)" % (index, item.get("device_sn") or item.get("device_id"), item.get("ip")))
                print("      0) 全部设备")
                raw = ask("    选择设备编号 [默认 0=全部]：", "0")
                device_id = None
                if raw not in ("", "0"):
                    try:
                        device_id = devices[int(raw) - 1].get("device_id")
                    except (ValueError, IndexError):
                        print("    编号无效")
                        continue
                enable = ask(" 开启还是关闭？(o=开 / c=关) [默认 c]：", "c").lower()
                enabled = enable != "c"
                print_result(
                    client.set_recording(enabled, "board", device_id),
                    "板子录音" + ("开启" if enabled else "关闭"),
                )
            elif choice == "4":
                enable = ask(" 开启还是关闭？(o=开 / c=关) [默认 c]：", "c").lower()
                enabled = enable != "c"
                print_result(client.set_recording(enabled, "all"), "全部" + ("开启" if enabled else "关闭"))
            elif choice in ("q", "quit", "exit"):
                print(" 再见。")
                return 0
            else:
                print(" 未知选择。")
        except PortalError as exc:
            print(" ✗ %s" % exc)


# ---------- 入口 ----------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="录音开关交互工具（边缘收集 / 板子录音）")
    parser.add_argument("--url", default=DEFAULT_URL, help="门户地址（默认 %s）" % DEFAULT_URL)
    parser.add_argument("--user", default=DEFAULT_USER, help="警号")
    parser.add_argument("--password", default=DEFAULT_PASSWORD, help="密码")
    parser.add_argument("--status", action="store_true", help="只查看状态")
    parser.add_argument("--on", action="store_true", help="开启")
    parser.add_argument("--off", action="store_true", help="关闭")
    parser.add_argument("--scope", default="all", choices=["edge", "board", "all"], help="控制范围")
    parser.add_argument("--device", default=None, help="scope=board 时只控制该 device_id")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    args = parser.parse_args(argv)

    client = Client(args.url, args.user, args.password)
    try:
        client.login()
    except PortalError as exc:
        print("✗ 登录失败：%s" % exc, file=sys.stderr)
        return 2

    try:
        if args.status or (not args.on and not args.off):
            state = client.state()
            if args.json:
                print(json.dumps(state, ensure_ascii=False, indent=2))
            else:
                print("当前状态：")
                print_state(state)
            if not args.status and not args.on and not args.off:
                return menu(client)
            return 0

        enabled = bool(args.on)
        result = client.set_recording(enabled, args.scope, args.device)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_result(result, SCOPE_LABEL.get(args.scope, args.scope) + ("开启" if enabled else "关闭"))
        return 0 if result.get("ok") else 1
    except PortalError as exc:
        print("✗ %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
