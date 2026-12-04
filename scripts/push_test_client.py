"""安卓客户端模拟器：注册设备 -> 连 WS 收推送 -> 自动签收（--no-ack 可验证升级）。

用法示例：
    python scripts/push_test_client.py --url http://127.0.0.1:8080 \
        --staff-id duty-001 --role duty_officer --wait 30
    python scripts/push_test_client.py --no-ack --wait 90    # 不签收，观察 60s 升级

依赖：标准库 + websockets（中心机 ~/wscf/.venv 已安装）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_STAFF_ID = "duty-001"
DEFAULT_ROLE = "duty_officer"
DEFAULT_WAIT_S = 30.0


def http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """发送 JSON 请求并返回解析后的响应体，HTTP 错误转成 RuntimeError。"""
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError("%s %s -> HTTP %s: %s" % (method, url, exc.code, detail)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("%s %s 不可达: %s" % (method, url, exc.reason)) from exc
    try:
        return json.loads(body or "{}")
    except ValueError as exc:
        raise RuntimeError("%s %s 返回非 JSON: %s" % (method, url, body[:200])) from exc


def unwrap(response: Dict[str, Any]) -> Any:
    """校验统一 {ok,data,error} 包装并返回 data。"""
    if not response.get("ok"):
        raise RuntimeError("接口返回失败: %s" % json.dumps(response.get("error"), ensure_ascii=False))
    return response.get("data")


def register(
    base_url: str,
    staff_id: str,
    role: str,
    name: Optional[str],
    platform: str,
    device_name: Optional[str],
) -> Dict[str, Any]:
    """登记人员并注册设备，返回含 token 的设备记录。"""
    unwrap(
        http_json(
            "POST",
            base_url + "/v1/staff",
            {
                "staff_id": staff_id,
                "name": name or staff_id,
                "role": role,
                "on_duty": True,
            },
        )
    )
    return unwrap(
        http_json(
            "POST",
            base_url + "/v1/devices/register",
            {
                "staff_id": staff_id,
                "platform": platform,
                "device_name": device_name or staff_id,
            },
        )
    )


def ack_push(base_url: str, push_id: str, staff_id: str, note: str, action: str = "accept") -> Dict[str, Any]:
    """调用 /v1/push/{push_id}/ack 完成签收。"""
    url = "%s/v1/push/%s/ack" % (base_url, urllib.parse.quote(str(push_id)))
    return unwrap(http_json("POST", url, {"staff_id": staff_id, "action": action, "note": note}))


def build_ws_url(base_url: str, token: str) -> str:
    """把 HTTP 基址与令牌拼成 WebSocket 连接地址。"""
    parsed = urllib.parse.urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = (parsed.path or "").rstrip("/")
    query = urllib.parse.urlencode({"token": token})
    return "%s://%s%s/v1/push/stream?%s" % (scheme, parsed.netloc, path, query)


def print_stats(base_url: str) -> None:
    """打印中心推送统计，便于核对签收/升级结果。"""
    try:
        stats = unwrap(http_json("GET", base_url + "/v1/push/stats"))
        print("推送统计: %s" % json.dumps(stats, ensure_ascii=False))
    except Exception as exc:
        print("读取推送统计失败: %s" % exc)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="WSCF 安卓客户端模拟器：注册设备 -> 连 WS 收推送 -> 自动签收"
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="中心服务地址，默认 %(default)s")
    parser.add_argument("--staff-id", default=DEFAULT_STAFF_ID, help="人员编号，默认 %(default)s")
    parser.add_argument(
        "--role",
        default=DEFAULT_ROLE,
        help="岗位角色（duty_officer/shift_leader/command_center/medical/maintenance），默认 %(default)s",
    )
    parser.add_argument("--name", default=None, help="人员姓名，默认与 --staff-id 相同")
    parser.add_argument("--platform", default="android", help="设备平台，默认 %(default)s")
    parser.add_argument("--device-name", default=None, help="设备名称，默认与 --staff-id 相同")
    parser.add_argument(
        "--no-ack", action="store_true", help="收到推送后不自动签收（用于验证 60s 升级链）"
    )
    parser.add_argument(
        "--wait", type=float, default=DEFAULT_WAIT_S, help="等待推送的秒数，默认 %(default)s"
    )
    parser.add_argument(
        "--note", default="android-test-client", help="签收备注，默认 %(default)s"
    )
    return parser


async def run(args: argparse.Namespace) -> int:
    """执行完整客户端流程：注册 -> 连 WS -> 收推送 -> 签收 -> 打印统计。"""
    try:
        import websockets
    except ImportError:
        print("缺少 websockets 库：请在中心机用 ~/wscf/.venv/bin/python 运行本脚本")
        return 1

    base = str(args.url).rstrip("/")
    try:
        device = await asyncio.to_thread(
            register,
            base,
            args.staff_id,
            args.role,
            args.name,
            args.platform,
            args.device_name,
        )
    except Exception as exc:
        print("注册失败: %s" % exc)
        return 1
    token = str(device.get("token") or "")
    if not token:
        print("注册失败: 响应中没有 token: %s" % json.dumps(device, ensure_ascii=False))
        return 1
    print(
        "设备注册成功 staff_id=%s role=%s device_id=%s token=%s…"
        % (args.staff_id, args.role, device.get("device_id"), token[:12])
    )

    url = build_ws_url(base, token)
    received = 0
    acked = 0
    try:
        async with websockets.connect(
            url, ping_interval=20, ping_timeout=20, open_timeout=10
        ) as websocket:
            print("WebSocket 已连接: %s" % url.split("?")[0])
            deadline = time.monotonic() + max(1.0, float(args.wait))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(websocket.recv(), timeout=min(remaining, 5.0))
                except asyncio.TimeoutError:
                    continue
                except Exception as exc:
                    print("WebSocket 已关闭: %r" % (exc,))
                    break
                text = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
                try:
                    message = json.loads(text)
                except ValueError:
                    print("收到非 JSON 消息: %s" % text[:200])
                    continue
                received += 1
                print("\n<< 收到推送 #%d" % received)
                print(json.dumps(message, ensure_ascii=False, indent=2))
                if args.no_ack:
                    print(">> --no-ack：不签收 push=%s（等待服务端 60s 升级）" % message.get("push_id"))
                    continue
                if message.get("type") == "clue.push" and message.get("push_id"):
                    push_id = str(message.get("push_id"))
                    try:
                        ack = await asyncio.to_thread(
                            ack_push, base, push_id, args.staff_id, args.note
                        )
                        acked += 1
                        print(
                            ">> 已签收 push=%s status=%s acked_by=%s"
                            % (push_id, ack.get("status"), ack.get("acked_by"))
                        )
                    except Exception as exc:
                        print(">> 签收失败 push=%s: %s" % (push_id, exc))
    except Exception as exc:
        print("WebSocket 连接失败: %s" % exc)
        return 1

    print("\n本轮收到推送 %d 条，自动签收 %d 条" % (received, acked))
    print_stats(base)
    if received == 0:
        print("警告：等待 %.0fs 没有收到任何推送（检查线索是否生成、岗位是否在岗）" % float(args.wait))
        return 3
    return 0


def main(argv: Optional[list] = None) -> int:
    """脚本入口：解析参数并运行客户端（强制行缓冲，nohup 后台运行时日志即时可见）。"""
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
