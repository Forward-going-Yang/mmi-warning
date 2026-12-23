#!/usr/bin/env python3
"""WSCF 服务底座统一命令行入口（AI-1-B / AI-1 演示规则命令）。

用途
----
按《服务拆分-接口合同》§6 展示/控制拆分后的 8 个服务与 2 个常开门户，并提供
演示用规则包/合并开关命令（走 grading 管理 API，不改服务状态、不重启）：

    wscfctl status [--json]
    wscfctl start <svc|all> [--no-wait] [--timeout SEC] [--json]
    wscfctl stop  <svc|all> [--no-wait] [--timeout SEC] [--json]
    wscfctl preset small|standard|big|custom [--services a,b,c] [--json]
    wscfctl doctor [--json]
    wscfctl job <job_id> [--json]
    wscfctl rules status [--json]
    wscfctl rules use prod|demo_bug|demo_fixed [--json]
    wscfctl merge status [--json]
    wscfctl merge on|off [--json]

本脚本只做参数解析、管理 API 调用与输出渲染：注册表加载、状态探测、期望状态写盘、
启停 job、doctor 检查全部委托给 ``app.service_registry``（不复制探测/落盘/套餐
逻辑，也不自己拼 systemctl 命令）；规则包/合并开关只调用 grading 的
``GET/POST /v1/admin/grading-state``，绝不执行 systemctl/ssh/sudo，也不重启服务。
退出码只有 0/1，错误统一输出到 stderr：``error <code>: <message>``。

安装
----
在仓库根执行（软链，二选一）：

    sudo ln -sf "$(pwd)/scripts/wscfctl.py" /usr/local/bin/wscfctl
    ln -sf "$(pwd)/scripts/wscfctl.py" ~/.local/bin/wscfctl

环境变量覆盖（部署/测试用；均在各次调用时读取，非 import 时固化）
------------------------------------------------------------------
    WSCF_SERVICE_REGISTRY   注册表 YAML 路径（默认 config/service_registry.yaml）
    WSCF_SERVICE_EXPECTED   期望状态 YAML 路径（默认 config/service_expected.yaml）
    WSCF_SERVICE_MODE       legacy|split（默认 split）
    WSCFCTL_SYSTEMCTL       systemctl 可执行文件（默认 systemctl；测试可指向假脚本）
    WSCFCTL_SSH             ssh 可执行文件（默认 ssh）
    WSCFCTL_SUDO            sudo 前缀，按 shlex 拆分（如 "sudo -n"，默认空）
    WSCF_GRADING_ADMIN_URL  grading 管理 API 基址（默认按注册表 grading 服务推导）
    WSCF_ADMIN_TOKEN        grading 管理 token（优先于 token 文件）
    WSCF_ADMIN_TOKEN_FILE   指定 token 文件（默认查 ~/.config/wscf/admin.token、config/admin.token）
    WSCF_ADMIN_TIMEOUT_S    管理 API 超时秒数（默认 3）
    WSCF_HOST_ALIASES       host 别名覆盖，逗号分隔，如 "xb=192.168.1.142"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

__all__ = ["main"]

# 直接运行 scripts/wscfctl.py 时把仓库根插入 sys.path，再 import 公共底座模块。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service_registry as registry  # noqa: E402  （须在插入仓库根之后 import）

# ---------- 演示规则包/合并开关（grading 管理 API，不改服务状态、不重启） ----------

ADMIN_STATE_PATH = "/v1/admin/grading-state"
ADMIN_TOKEN_HEADER = "X-WSCF-Admin-Token"
RULE_PACKS = ("prod", "demo_bug", "demo_fixed")
DEFAULT_ADMIN_TIMEOUT_S = 3.0
STATE_FIELDS = ("rule_pack", "merge_enabled", "guards", "reported_max_level")
# 注册表里的中心机别名（config/service_registry.yaml 用 xb 指判断机）。
HOST_ALIASES = {"xb": "192.168.1.142", "wscf": "192.168.1.156"}

E_GRADING_CONFIG = "E_GRADING_CONFIG"
E_GRADING_URL = "E_GRADING_URL"
E_ADMIN_TOKEN_MISSING = "E_ADMIN_TOKEN_MISSING"
E_GRADING_TIMEOUT = "E_GRADING_TIMEOUT"
E_GRADING_UNREACHABLE = "E_GRADING_UNREACHABLE"
E_GRADING_RESPONSE = "E_GRADING_RESPONSE"
E_ADMIN_AUTH = "E_ADMIN_AUTH"
E_ADMIN_BAD_REQUEST = "E_ADMIN_BAD_REQUEST"
E_ADMIN_REJECTED = "E_ADMIN_REJECTED"
E_GRADING_HTTP = "E_GRADING_HTTP"


class AdminApiError(Exception):
    """grading 管理 API 调用失败：带机器可读 code 与中文 message（main 统一打印）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _admin_timeout() -> float:
    """管理 API 超时：WSCF_ADMIN_TIMEOUT_S 覆盖，默认 3 秒（合同 §1.4）。"""
    raw = os.environ.get("WSCF_ADMIN_TIMEOUT_S", "").strip()
    if not raw:
        return DEFAULT_ADMIN_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        raise AdminApiError(
            E_GRADING_CONFIG, f"WSCF_ADMIN_TIMEOUT_S 非法：{raw!r}（应为正数秒）"
        ) from None
    if value <= 0:
        raise AdminApiError(E_GRADING_CONFIG, f"WSCF_ADMIN_TIMEOUT_S 必须为正数：{raw!r}")
    return value


def _host_aliases() -> dict[str, str]:
    """内置 host 别名 + WSCF_HOST_ALIASES（如 "xb=192.168.1.142,wscf=192.168.1.156"）覆盖。"""
    aliases = dict(HOST_ALIASES)
    raw = os.environ.get("WSCF_HOST_ALIASES", "").strip()
    for part in raw.split(","):
        name, separator, target = part.partition("=")
        name, target = name.strip(), target.strip()
        if separator and name and target:
            aliases[name] = target
    return aliases


def _resolve_grading_host(host: str) -> str:
    """注册表 host -> 可连地址：本机别名转 127.0.0.1，xb/wscf 转内网 IP。"""
    value = (host or "").strip()
    if not value:
        return ""
    if registry.is_local_host(value):
        return "127.0.0.1"
    return _host_aliases().get(value, value)


def _grading_base_url() -> str:
    """grading 管理 API 基址：WSCF_GRADING_ADMIN_URL 优先，否则由注册表 grading 服务推导。"""
    override = os.environ.get("WSCF_GRADING_ADMIN_URL", "").strip()
    if override:
        base = override.rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise AdminApiError(
                E_GRADING_URL,
                f"WSCF_GRADING_ADMIN_URL 必须以 http:// 或 https:// 开头：{override!r}",
            )
        return base
    service = registry.get_service("grading")
    host = _resolve_grading_host(service.host)
    if not host:
        raise AdminApiError(E_GRADING_URL, "service_registry 中 grading.host 为空，无法推导管理 API 地址")
    return f"http://{host}:{int(service.port)}"


def _admin_token_file_candidates() -> list[Path]:
    """管理 token 文件候选：WSCF_ADMIN_TOKEN_FILE > ~/.config/... > 仓库 config/admin.token。"""
    candidates: list[Path] = []
    explicit = os.environ.get("WSCF_ADMIN_TOKEN_FILE", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.append(Path("~/.config/wscf/admin.token").expanduser())
    candidates.append(ROOT / "config" / "admin.token")
    return candidates


def _admin_token() -> str:
    """管理 token：WSCF_ADMIN_TOKEN 优先，其次 token 文件首个非空行；找不到即报错。"""
    token = os.environ.get("WSCF_ADMIN_TOKEN", "").strip()
    if token:
        return token
    for path in _admin_token_file_candidates():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    raise AdminApiError(
        E_ADMIN_TOKEN_MISSING,
        "未找到 grading 管理 token：请设置 WSCF_ADMIN_TOKEN，"
        "或写入 ~/.config/wscf/admin.token / config/admin.token（也可用 WSCF_ADMIN_TOKEN_FILE 指定）",
    )


def _extract_error(raw: bytes) -> tuple[str, str]:
    """从错误响应里尽力取 (code, message)，兼容 {"ok":false,"error":{...}} 与 {"detail":...}。"""
    if not raw:
        return "", ""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return "", raw.decode("utf-8", "replace").strip()[:200]
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            return str(error.get("code") or ""), str(error.get("message") or "")
        if isinstance(error, str):
            return "", error
        for key in ("detail", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return "", value.strip()
    return "", ""


def _http_error(status: int, raw: bytes, url: str) -> AdminApiError:
    """HTTP 错误码 -> 可读 CLI 错误（401/400 单独提示，其余带服务端原因）。"""
    server_code, server_message = _extract_error(raw)
    detail = ""
    if server_code or server_message:
        detail = f"（{server_code or 'server'}: {server_message or '无原因'}）"
    if status == 401:
        return AdminApiError(
            E_ADMIN_AUTH,
            f"管理 token 无效或缺失（HTTP 401）{detail}；请检查 WSCF_ADMIN_TOKEN 或 token 文件",
        )
    if status == 400:
        return AdminApiError(E_ADMIN_BAD_REQUEST, f"grading 拒绝请求（HTTP 400）{detail}")
    return AdminApiError(E_GRADING_HTTP, f"grading 管理接口返回 HTTP {status}{detail}：{url}")


def _normalize_state(data: object, url: str) -> dict[str, object]:
    """校验并规范化 grading 状态；字段缺失/类型不符 -> E_GRADING_RESPONSE。"""
    if not isinstance(data, Mapping):
        raise AdminApiError(E_GRADING_RESPONSE, f"grading 管理接口响应不是 JSON 对象：{url}")
    missing = [field for field in STATE_FIELDS if field not in data]
    if missing:
        raise AdminApiError(
            E_GRADING_RESPONSE,
            f"grading 管理接口响应缺少字段 {','.join(missing)}：{url}",
        )
    rule_pack = data["rule_pack"]
    merge_enabled = data["merge_enabled"]
    guards = data["guards"]
    reported_max_level = data["reported_max_level"]
    if not isinstance(rule_pack, str) or not rule_pack:
        raise AdminApiError(E_GRADING_RESPONSE, f"grading 状态 rule_pack 非法：{rule_pack!r}")
    if not isinstance(merge_enabled, bool):
        raise AdminApiError(E_GRADING_RESPONSE, f"grading 状态 merge_enabled 非法：{merge_enabled!r}")
    if not isinstance(guards, Mapping):
        raise AdminApiError(E_GRADING_RESPONSE, f"grading 状态 guards 非法：{guards!r}")
    normalized_guards: dict[str, bool] = {}
    for name, value in guards.items():
        if not isinstance(value, bool):
            raise AdminApiError(E_GRADING_RESPONSE, f"grading 状态 guards.{name} 非法：{value!r}")
        normalized_guards[str(name)] = value
    if isinstance(reported_max_level, bool) or not isinstance(reported_max_level, int):
        raise AdminApiError(
            E_GRADING_RESPONSE, f"grading 状态 reported_max_level 非法：{reported_max_level!r}"
        )
    state: dict[str, object] = {
        "rule_pack": rule_pack,
        "merge_enabled": merge_enabled,
        "guards": dict(sorted(normalized_guards.items())),
        "reported_max_level": reported_max_level,
    }
    updated_at = data.get("updated_at")
    if isinstance(updated_at, str) and updated_at:
        state["updated_at"] = updated_at
    return state


def _parse_state(raw: bytes, url: str) -> dict[str, object]:
    """解析 200 响应：兼容裸状态 JSON 与 {"ok":true,"data":{...}} 两种外壳。"""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AdminApiError(E_GRADING_RESPONSE, f"grading 管理接口返回非法 JSON：{url}") from None
    data: object = payload
    if isinstance(payload, Mapping) and "ok" in payload:
        if payload.get("ok") is False:
            server_code, server_message = _extract_error(raw)
            raise AdminApiError(
                E_ADMIN_REJECTED,
                f"grading 拒绝请求（{server_code or 'E_ADMIN_REJECTED'}：{server_message or '未提供原因'}）",
            )
        data = payload.get("data")
    return _normalize_state(data, url)


def _network_error(reason: object, url: str, timeout: float) -> AdminApiError:
    """网络层异常 -> 可读错误：超时与连不上分开提示。"""
    if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
        return AdminApiError(E_GRADING_TIMEOUT, f"请求 grading 管理接口超时（{timeout:g}s）：{url}")
    return AdminApiError(E_GRADING_UNREACHABLE, f"无法连接 grading 管理接口 {url}：{reason}")


def _admin_request(method: str, payload: Mapping[str, object] | None = None) -> dict[str, object]:
    """调用 grading 管理 API（GET/POST JSON），返回规范化后的当前状态。"""
    base = _grading_base_url()
    token = _admin_token()
    url = base + ADMIN_STATE_PATH
    timeout = _admin_timeout()
    headers = {"Accept": "application/json", ADMIN_TOKEN_HEADER: token}
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
    except urllib.error.HTTPError as exc:
        raise _http_error(int(exc.code), exc.read(), url) from None
    except urllib.error.URLError as exc:
        raise _network_error(exc.reason, url, timeout) from None
    except TimeoutError:
        raise AdminApiError(
            E_GRADING_TIMEOUT, f"请求 grading 管理接口超时（{timeout:g}s）：{url}"
        ) from None
    except ValueError as exc:
        raise AdminApiError(E_GRADING_URL, f"grading 管理接口请求非法：{url}（{exc}）") from None
    except OSError as exc:
        raise AdminApiError(E_GRADING_UNREACHABLE, f"无法连接 grading 管理接口 {url}：{exc}") from None
    return _parse_state(raw, url)


def _json_dump(value: object) -> None:
    """把任意可 JSON 序列化的值打印到 stdout（中文不转义，便于人读）。"""
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _json_flag(parser: argparse.ArgumentParser) -> None:
    """给子命令统一挂 --json。"""
    parser.add_argument("--json", action="store_true", help="以 JSON 输出原始数据")


def _parse_services(raw: str | None) -> list[str] | None:
    """解析 --services a,b,c；未提供返回 None（交给 preset_states 判定）。"""
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _healthy_text(healthy: bool) -> str:
    """healthy 字段输出为 true/false。"""
    return "true" if healthy else "false"


def _backend_text(backend: str) -> str:
    """backend 未配置时输出 "-"。"""
    return backend or "-"


def _job_header(snapshot: dict) -> str:
    """start/stop 首行：job_id=<id> action=<start|stop> services=<逗号列表>。"""
    services = ",".join(snapshot["services"])
    return f"job_id={snapshot['job_id']} action={snapshot['action']} services={services}"


def _cmd_status(args: argparse.Namespace) -> int:
    """status：8 个服务 + 2 个常开门户，每行 id state host:port healthy backend。"""
    rows = registry.collect_status(include_portal=True)
    if args.json:
        _json_dump(rows)
        return 0
    for row in rows:
        print(
            f"{row['id']} {row['state']} {row['host']}:{row['port']} "
            f"{_healthy_text(row['healthy'])} {_backend_text(row['backend'])}"
        )
    return 0


def _cmd_action(args: argparse.Namespace) -> int:
    """start/stop：提交 job（默认等待），首行打印 job_id/action/services。"""
    service_ids = None if args.target == "all" else [args.target]
    job = registry.run_action(
        args.action,
        service_ids,
        wait=not args.no_wait,
        timeout=args.timeout,
    )
    snapshot = job.snapshot()
    if args.json:
        _json_dump(snapshot)
        return 0 if (args.no_wait or snapshot["state"] == "succeeded") else 1
    print(_job_header(snapshot))
    if args.no_wait:
        return 0
    for line in snapshot["output"]:
        print(line)
    print(f"job {snapshot['job_id']} state={snapshot['state']}")
    return 0 if snapshot["state"] == "succeeded" else 1


def _cmd_preset(args: argparse.Namespace) -> int:
    """preset：只写期望状态文件，绝不触发启停。"""
    services = _parse_services(args.services)
    result = registry.apply_preset(args.preset, services)
    if args.json:
        _json_dump(result)
        return 0
    print(f"preset={result['preset']} expected={result['file']}")
    print(f"on={','.join(result['on'])}")
    print(f"off={','.join(result['off'])}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """doctor：逐行 [level] name: detail，末尾汇总；errors>0 退出 1。"""
    report = registry.doctor()
    if args.json:
        _json_dump(report)
        return 0 if report["ok"] else 1
    for check in report["checks"]:
        print(f"[{check['level']}] {check['name']}: {check['detail']}")
    summary = "ok" if report["ok"] else "failed"
    print(f"doctor: {summary} errors={report['errors']} warnings={report['warnings']}")
    return 0 if report["ok"] else 1


def _cmd_job(args: argparse.Namespace) -> int:
    """job：查看单个启停 job 的终态与输出；未知 job 报 E_JOB_UNKNOWN。"""
    snapshot = registry.get_job(args.job_id)
    if snapshot is None:
        raise registry.RegistryError("E_JOB_UNKNOWN", f"未知 job: {args.job_id}")
    if args.json:
        _json_dump(snapshot)
        return 0 if snapshot["state"] != "failed" else 1
    print(
        f"job_id={snapshot['job_id']} action={snapshot['action']} "
        f"state={snapshot['state']}"
    )
    for line in snapshot["output"]:
        print(line)
    return 0 if snapshot["state"] != "failed" else 1


def _bool_text(value: bool) -> str:
    """布尔值输出 true/false（与合同 JSON 保持一致）。"""
    return "true" if value else "false"


def _state_lines(state: Mapping[str, object]) -> list[str]:
    """状态 -> 人读行（key=value，便于 grep/验收脚本断言）。"""
    guards = state.get("guards")
    guard_items = guards.items() if isinstance(guards, Mapping) else ()
    guards_text = ",".join(
        f"{name}:{_bool_text(bool(value))}" for name, value in guard_items
    ) or "-"
    lines = [
        f"rule_pack={state['rule_pack']}",
        f"merge_enabled={_bool_text(bool(state['merge_enabled']))}",
        f"guards={guards_text}",
        f"reported_max_level={state['reported_max_level']}",
    ]
    updated_at = state.get("updated_at")
    if updated_at:
        lines.append(f"updated_at={updated_at}")
    return lines


def _emit_state(args: argparse.Namespace, state: Mapping[str, object]) -> int:
    """按 --json / 人读输出状态；成功恒返回 0。"""
    if args.json:
        _json_dump(state)
    else:
        for line in _state_lines(state):
            print(line)
    return 0


def _cmd_rules_status(args: argparse.Namespace) -> int:
    """rules status：GET 当前规则包/护栏/合并开关/转述封顶（不改服务状态）。"""
    return _emit_state(args, _admin_request("GET"))


def _cmd_rules_use(args: argparse.Namespace) -> int:
    """rules use <pack>：POST rule_pack 热切换，不重启 grading。"""
    return _emit_state(args, _admin_request("POST", {"rule_pack": args.pack}))


def _cmd_merge_status(args: argparse.Namespace) -> int:
    """merge status：GET 当前合并开关（不改服务状态）。"""
    return _emit_state(args, _admin_request("GET"))


def _cmd_merge_toggle(args: argparse.Namespace) -> int:
    """merge on|off：POST merge_enabled 热切换，不重启 grading。"""
    return _emit_state(args, _admin_request("POST", {"merge_enabled": bool(args.merge_enabled)}))


def _build_parser() -> argparse.ArgumentParser:
    """构造 argparse 解析器（服务底座六命令 + 演示 rules/merge 四命令）。"""
    parser = argparse.ArgumentParser(
        prog="wscfctl",
        description=(
            "WSCF 服务底座统一命令行：状态查看、依赖序启停、套餐期望状态、自检；"
            "以及演示用规则包/合并开关（走 grading 管理 API，不重启服务）。"
        ),
        epilog=(
            "环境变量：WSCF_SERVICE_REGISTRY / WSCF_SERVICE_EXPECTED / WSCF_SERVICE_MODE / "
            "WSCFCTL_SYSTEMCTL / WSCFCTL_SSH / WSCFCTL_SUDO / WSCF_GRADING_ADMIN_URL / "
            "WSCF_ADMIN_TOKEN / WSCF_ADMIN_TOKEN_FILE / WSCF_ADMIN_TIMEOUT_S / WSCF_HOST_ALIASES"
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="{status,start,stop,preset,doctor,job,rules,merge}",
    )

    status_parser = subparsers.add_parser("status", help="查看 8 个服务 + 2 个门户的状态")
    _json_flag(status_parser)
    status_parser.set_defaults(func=_cmd_status)

    for action in ("start", "stop"):
        verb = "启动" if action == "start" else "停止"
        action_parser = subparsers.add_parser(action, help=f"{verb}服务（按依赖顺序）")
        action_parser.add_argument("target", metavar="<svc|all>", help="服务 id 或 all")
        action_parser.add_argument(
            "--no-wait",
            action="store_true",
            help="只提交 job 并打印首行，不等待执行结果",
        )
        action_parser.add_argument(
            "--timeout",
            type=float,
            default=60.0,
            metavar="SEC",
            help="等待 job 结束的最长秒数（默认 60）",
        )
        _json_flag(action_parser)
        action_parser.set_defaults(func=_cmd_action, action=action)

    preset_parser = subparsers.add_parser("preset", help="写期望状态文件（只写，不启停）")
    preset_parser.add_argument(
        "preset",
        choices=registry.PRESET_NAMES,
        metavar="{small,standard,big,custom}",
    )
    preset_parser.add_argument(
        "--services",
        default=None,
        metavar="a,b,c",
        help="custom 套餐的服务列表（逗号分隔）",
    )
    _json_flag(preset_parser)
    preset_parser.set_defaults(func=_cmd_preset)

    doctor_parser = subparsers.add_parser("doctor", help="注册表/模式/期望/unit/依赖/健康自检")
    _json_flag(doctor_parser)
    doctor_parser.set_defaults(func=_cmd_doctor)

    job_parser = subparsers.add_parser("job", help="查看启停 job 的状态与输出")
    job_parser.add_argument("job_id", metavar="<job_id>")
    _json_flag(job_parser)
    job_parser.set_defaults(func=_cmd_job)

    rules_parser = subparsers.add_parser(
        "rules", help="演示规则包：status / use <pack>（走 grading 管理 API，不重启）"
    )
    rules_subparsers = rules_parser.add_subparsers(
        dest="rules_command", required=True, metavar="{status,use}"
    )
    rules_status_parser = rules_subparsers.add_parser(
        "status", help="查看当前规则包/护栏/合并开关/转述封顶"
    )
    _json_flag(rules_status_parser)
    rules_status_parser.set_defaults(func=_cmd_rules_status)
    rules_use_parser = rules_subparsers.add_parser("use", help="热切换规则包（不重启 grading）")
    rules_use_parser.add_argument("pack", choices=RULE_PACKS, metavar="{prod,demo_bug,demo_fixed}")
    _json_flag(rules_use_parser)
    rules_use_parser.set_defaults(func=_cmd_rules_use)

    merge_parser = subparsers.add_parser(
        "merge", help="演示合并开关：status / on / off（走 grading 管理 API，不重启）"
    )
    merge_subparsers = merge_parser.add_subparsers(
        dest="merge_command", required=True, metavar="{status,on,off}"
    )
    merge_status_parser = merge_subparsers.add_parser("status", help="查看当前合并开关状态")
    _json_flag(merge_status_parser)
    merge_status_parser.set_defaults(func=_cmd_merge_status)
    for merge_action, merge_enabled in (("on", True), ("off", False)):
        merge_toggle_parser = merge_subparsers.add_parser(
            merge_action, help=f"热{'开启' if merge_enabled else '关闭'}合并（不重启 grading）"
        )
        _json_flag(merge_toggle_parser)
        merge_toggle_parser.set_defaults(func=_cmd_merge_toggle, merge_enabled=merge_enabled)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：返回进程退出码（只允许 0/1）。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse：--help 抛 0（保留成功）；参数错误抛 2（按合同转成 1）。
        return 0 if exc.code == 0 else 1
    try:
        return int(args.func(args))
    except (registry.RegistryError, AdminApiError) as exc:
        print(f"error {exc.code}: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
