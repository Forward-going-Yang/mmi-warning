#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WSCF 演示端到端验收（8501 后台 / 8502 大屏，无浏览器）。

覆盖：
  1. 8501/8502 页面 200；
  2. /api/health、/api/tree、/api/cells、/api/clues、/api/screen/state
     （含 ETag/304）、/api/clues/{id}/related、/api/rules/slang（root token）；
  3. 登录 900001/123456 取 token；900002 非 root 脱敏校验；
  4. SSE /api/screen/stream 收 system.status / screen.changed；失败或超时提示降级轮询；
  5. 结果表格 + 退出码（0 通过 / 1 失败）。

数据安全：除 POST /api/auth/login（只签发 JWT，不改业务数据）外全部为只读 GET，
不写库、不删数据、不触发复核/已读，可反复运行。

用法：
    python3 scripts/verify_demo.py
    python3 scripts/verify_demo.py --admin http://192.168.1.156:8501 \\
        --screen http://192.168.1.156:8502
    python3 scripts/verify_demo.py --json-out /tmp/wscf-verify.json

退出码：
    0  无 FAIL（SSE 降级为 WARN，已提示，不影响退出码）
    1  存在 FAIL（或加 --strict-sse 且 SSE 项 WARN）
    2  参数用法错误
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import socket
import ssl
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlsplit

DEFAULT_ADMIN = os.environ.get("WSCF_VERIFY_ADMIN", "http://192.168.1.156:8501")
DEFAULT_SCREEN = os.environ.get("WSCF_VERIFY_SCREEN", "http://192.168.1.156:8502")
ROOT_POLICE_ID = os.environ.get("WSCF_VERIFY_ROOT_ID", "900001")
LEADER_POLICE_ID = os.environ.get("WSCF_VERIFY_LEADER_ID", "900002")
PASSWORD = os.environ.get("WSCF_VERIFY_PASSWORD", "123456")
SSE_PATH = "/api/screen/stream"
SSE_EVENTS = ("system.status", "screen.changed")
SSE_ROW_NAME = "8502 SSE /api/screen/stream"
USER_AGENT = "wscf-verify-demo/1.0 (stdlib)"

COLORS = {
    "PASS": "\033[32m",
    "FAIL": "\033[31m",
    "WARN": "\033[33m",
    "SKIP": "\033[90m",
    "BOLD": "\033[1m",
    "RESET": "\033[0m",
}


class CheckError(Exception):
    """断言失败（该检查项判 FAIL）。"""


@dataclass
class HttpResult:
    status: int = 0
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    elapsed_ms: float = 0.0
    error: str = ""

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.text())

    def content_type(self) -> str:
        return self.headers.get("content-type", "")


@dataclass
class Row:
    name: str
    status: str
    detail: str
    ms: float = 0.0


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 5.0,
    retries: int = 1,
) -> HttpResult:
    """发一个 HTTP 请求，4xx/5xx 不抛异常，返回统一 HttpResult。

    只对传输层错误 / 502•503•504 做有限重试（幂等只读调用）。
    """
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    attempts = max(1, int(retries) + 1)
    last = HttpResult()
    for attempt in range(attempts):
        started = time.monotonic()
        req = urlrequest.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                return HttpResult(
                    status=resp.status,
                    headers={str(k).lower(): str(v) for k, v in resp.headers.items()},
                    body=data,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                )
        except urlerror.HTTPError as exc:
            try:
                data = exc.read() if exc.fp is not None else b""
            except Exception:  # noqa: BLE001 - 读错误体失败不应中断
                data = b""
            last = HttpResult(
                status=int(exc.code or 0),
                headers={str(k).lower(): str(v) for k, v in (exc.headers or {}).items()},
                body=data,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
                error="",
            )
            if attempt < attempts - 1 and last.status in (502, 503, 504):
                time.sleep(0.2)
                continue
            return last
        except (urlerror.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            last = HttpResult(
                elapsed_ms=(time.monotonic() - started) * 1000.0,
                error="%s: %s" % (type(exc).__name__, reason),
            )
            if attempt < attempts - 1:
                time.sleep(0.2)
                continue
            return last
    return last


def _width(text: str) -> int:
    """按终端显示宽度计算（CJK 全角算 2 列）。"""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _truncate(text: str, width: int) -> str:
    if _width(text) <= width:
        return text
    out, used = "", 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > max(1, width - 1):
            break
        out += ch
        used += w
    return out + "…"


def _pad(text: str, width: int, align: str = "left") -> str:
    text = _truncate(text, width)
    gap = max(0, width - _width(text))
    if align == "right":
        return " " * gap + text
    if align == "center":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


class Verifier:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.admin = args.admin.rstrip("/")
        self.screen = args.screen.rstrip("/")
        self.rows: List[Row] = []
        self.root_token: Optional[str] = None
        self.leader_token: Optional[str] = None
        self.clue_id: Optional[str] = None
        self.sse_degraded = False
        self.sse_hint = ""
        self.root_staff: Dict[str, Dict[str, Any]] = {}

    # ---------- 基础设施 ----------

    def get(self, url: str, headers: Optional[Dict[str, str]] = None) -> HttpResult:
        return http_request(
            url,
            timeout=self.args.timeout,
            retries=self.args.retries,
            headers=headers,
        )

    def auth_headers(self, token: Optional[str]) -> Dict[str, str]:
        return {"Authorization": "Bearer %s" % token} if token else {}

    def login(self, police_id: str) -> HttpResult:
        body = json.dumps({"police_id": police_id, "password": PASSWORD}).encode("utf-8")
        return http_request(
            self.admin + "/api/auth/login",
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            body=body,
            timeout=self.args.timeout,
            retries=self.args.retries,
        )

    @staticmethod
    def require(cond: Any, message: str) -> None:
        if not cond:
            raise CheckError(message)

    def _run(self, name: str, fn: Callable[[], Any]) -> None:
        started = time.monotonic()
        try:
            result = fn()
            if isinstance(result, tuple):
                status, detail = result
            else:
                status, detail = "PASS", str(result)
        except CheckError as exc:
            status, detail = "FAIL", str(exc)
        except Exception as exc:  # noqa: BLE001 - 单项异常不应中断整套验收
            status, detail = "FAIL", "未预期异常 %s: %s" % (type(exc).__name__, exc)
        elapsed = (time.monotonic() - started) * 1000.0
        self.rows.append(Row(name=name, status=status, detail=detail, ms=elapsed))
        if self.args.verbose:
            print("  [%s] %s — %s" % (status, name, detail))

    # ---------- 1. 页面 ----------

    def check_pages(self) -> None:
        def page(url: str) -> str:
            res = self.get(url)
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            self.require(
                "text/html" in res.content_type(),
                "Content-Type=%r，期望 text/html" % res.content_type(),
            )
            text = res.text().lower()
            self.require("<html" in text, "响应不是完整 HTML")
            self.require("</html>" in text, "HTML 未闭合")
            self.require('id="root"' in text, "缺少 SPA 挂载点 id=root")
            return "HTTP 200, text/html, %.1f KB" % (len(res.body) / 1024.0)

        self._run("8501 页面 GET /", lambda: page(self.admin + "/"))
        self._run("8502 页面 GET /", lambda: page(self.screen + "/"))

    # ---------- 2. 公开只读接口 ----------

    def check_health(self) -> None:
        def health(url: str, label: str) -> str:
            res = self.get(url + "/api/health")
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            self.require("application/json" in res.content_type(), "非 JSON 响应")
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            self.require(payload.get("ok") is True, "ok!=true")
            self.require(payload.get("db") is True, "db!=true（PostgreSQL 不可用）")
            return "%s ok=true db=true version=%s" % (label, payload.get("version") or "?")

        self._run("8501 /api/health", lambda: health(self.admin, "8501"))
        self._run("8502 /api/health", lambda: health(self.screen, "8502"))

    def check_tree(self) -> None:
        def tree(url: str, label: str) -> str:
            res = self.get(url + "/api/tree")
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, list), "响应不是数组")
            self.require(len(payload) > 0, "监区树为空")
            cells = 0
            inmates = 0
            for area in payload:
                self.require(isinstance(area, dict), "监区项不是对象")
                self.require(bool(area.get("area_id")), "监区缺 area_id")
                area_cells = area.get("cells")
                self.require(isinstance(area_cells, list), "监区 cells 不是数组")
                for cell in area_cells:
                    self.require(bool(cell.get("cell_id")), "监室缺 cell_id")
                    area_inmates = cell.get("inmates")
                    self.require(isinstance(area_inmates, list), "监室 inmates 不是数组")
                    cells += 1
                    inmates += len(area_inmates)
            self.require(cells > 0, "监室数为 0，演示数据未就绪")
            return "%s 监区=%d 监室=%d 犯人=%d" % (label, len(payload), cells, inmates)

        self._run("8501 /api/tree", lambda: tree(self.admin, "8501"))
        self._run("8502 /api/tree", lambda: tree(self.screen, "8502"))

    def check_cells(self) -> None:
        def cells() -> str:
            res = self.get(self.admin + "/api/cells")
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            items = payload.get("items")
            self.require(isinstance(items, list), "items 不是数组")
            self.require(isinstance(payload.get("total"), int), "total 不是整数")
            self.require(len(items) > 0, "监室列表为空")
            first = items[0]
            for key in ("cell_id", "area_id", "name", "inmate_count"):
                self.require(key in first, "监室项缺字段 %s" % key)
            return "监室=%d (total=%d)，样本 %s/%s 在押 %s 人" % (
                len(items),
                payload.get("total"),
                first.get("area_name") or first.get("area_id"),
                first.get("name"),
                first.get("inmate_count"),
            )

        self._run("8501 /api/cells", cells)

    def check_clues(self) -> None:
        def clues() -> str:
            res = self.get(self.admin + "/api/clues")
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            items = payload.get("items")
            self.require(isinstance(items, list), "items 不是数组")
            self.require(isinstance(payload.get("total"), int), "total 不是整数")
            if items:
                first = items[0]
                for key in ("clue_id", "level", "risk_label", "inmate_name"):
                    self.require(key in first, "线索项缺字段 %s" % key)
                self.require(bool(first.get("clue_id")), "线索 clue_id 为空")
                self.clue_id = str(first.get("clue_id"))
                return "线索 total=%d 本页=%d，样本 %s（L%s %s）" % (
                    payload.get("total"),
                    len(items),
                    self.clue_id,
                    first.get("level"),
                    first.get("risk_label"),
                )
            return ("WARN", "线索列表为空（total=%s），跳过 related 检查" % payload.get("total"))

        self._run("8501 /api/clues", clues)

    def check_screen_state(self) -> None:
        def state(url: str, label: str) -> str:
            res = self.get(url + "/api/screen/state")
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            self.require(bool(res.headers.get("etag")), "缺少 ETag 响应头")
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            for key in ("inmates", "messages", "verdicts", "stats"):
                self.require(key in payload, "缺字段 %s" % key)
            stats = payload.get("stats")
            self.require(isinstance(stats, dict), "stats 不是对象")
            for key in ("l1", "l2", "l3", "total"):
                self.require(key in stats, "stats 缺字段 %s" % key)
            self.require(isinstance(payload.get("messages"), list), "messages 不是数组")
            clues_block = payload.get("clues")
            if isinstance(clues_block, dict):
                self.require(
                    isinstance(clues_block.get("items"), list), "clues.items 不是数组"
                )
                clue_count = len(clues_block.get("items") or [])
            else:
                self.require(
                    isinstance(clues_block, list),
                    "clues 既不是数组也不是 {items,total}",
                )
                clue_count = len(clues_block)
            return "%s 犯人=%d 消息=%d 线索=%d 判断=%d stats=%s ETag=%s" % (
                label,
                len(payload.get("inmates") or []),
                len(payload.get("messages") or []),
                clue_count,
                len(payload.get("verdicts") or []),
                stats,
                res.headers.get("etag"),
            )

        self._run("8501 /api/screen/state", lambda: state(self.admin, "8501"))
        self._run("8502 /api/screen/state", lambda: state(self.screen, "8502"))

    def check_etag(self) -> None:
        """ETag 条件请求：两次之间实时库可能写入，304 非硬性要求。"""

        def etag() -> str:
            first = self.get(self.admin + "/api/screen/state")
            self.require(not first.error, "首次请求失败：%s" % first.error)
            self.require(first.status == 200, "首次 HTTP %s" % first.status)
            tag = first.headers.get("etag", "")
            self.require(bool(tag), "缺少 ETag")
            second = self.get(
                self.admin + "/api/screen/state", headers={"If-None-Match": tag}
            )
            self.require(not second.error, "条件请求失败：%s" % second.error)
            if second.status == 304:
                return "If-None-Match 命中 304（ETag=%s）" % tag
            self.require(second.status == 200, "条件请求 HTTP %s" % second.status)
            return "WARN", (
                "条件请求返回 200（两次请求间有实时写入，ETag 已变化；不影响验收）"
            )

        self._run("8501 /api/screen/state ETag/304", etag)

    def check_related(self) -> None:
        def related(url: str, label: str) -> str:
            if not self.clue_id:
                return "SKIP", "无可用 clue_id，跳过"
            res = self.get(url + "/api/clues/%s/related" % self.clue_id)
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            for key in ("clue", "factors", "messages", "context_refs"):
                self.require(key in payload, "缺字段 %s" % key)
            clue = payload.get("clue")
            self.require(isinstance(clue, dict), "clue 不是对象")
            self.require(
                str(clue.get("clue_id")) == self.clue_id,
                "clue_id 不一致：%s != %s" % (clue.get("clue_id"), self.clue_id),
            )
            self.require(isinstance(payload.get("factors"), list), "factors 不是数组")
            self.require(isinstance(payload.get("messages"), list), "messages 不是数组")
            return "%s 线索=%s factors=%d 相关消息=%d 上下文=%d audio=%s" % (
                label,
                self.clue_id,
                len(payload.get("factors") or []),
                len(payload.get("messages") or []),
                len(payload.get("context_refs") or []),
                payload.get("audio_url") or "-",
            )

        self._run("8501 /api/clues/{id}/related", lambda: related(self.admin, "8501"))
        self._run("8502 /api/clues/{id}/related", lambda: related(self.screen, "8502"))

    # ---------- 3. 登录、鉴权、脱敏 ----------

    def check_login(self) -> None:
        def login() -> str:
            res = self.login(ROOT_POLICE_ID)
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            token = payload.get("token")
            self.require(isinstance(token, str) and len(token) > 20, "token 缺失或过短")
            user = payload.get("user") or {}
            self.require(user.get("role") == "root", "root 账号角色=%r" % user.get("role"))
            self.require(
                str(user.get("police_id")) == ROOT_POLICE_ID,
                "police_id=%r" % user.get("police_id"),
            )
            self.root_token = token
            return "登录成功 role=root police_id=%s token=%d 字符" % (
                user.get("police_id"),
                len(token),
            )

        self._run("POST /api/auth/login %s" % ROOT_POLICE_ID, login)

    def check_me(self) -> None:
        def me() -> str:
            if not self.root_token:
                return "SKIP", "root 登录失败，跳过"
            res = self.get(
                self.admin + "/api/auth/me", headers=self.auth_headers(self.root_token)
            )
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            self.require(
                str(payload.get("police_id")) == ROOT_POLICE_ID,
                "police_id=%r" % payload.get("police_id"),
            )
            self.require(payload.get("role") == "root", "role=%r" % payload.get("role"))
            return "GET /api/auth/me 200，police_id=%s role=root" % payload.get("police_id")

        self._run("GET /api/auth/me（root token）", me)

    def check_slang(self) -> None:
        def slang() -> str:
            if not self.root_token:
                return "SKIP", "root 登录失败，跳过"
            anon = self.get(self.admin + "/api/rules/slang")
            self.require(not anon.error, "匿名请求失败：%s" % anon.error)
            self.require(
                anon.status == 401,
                "无 token 访问返回 HTTP %s，期望 401（鉴权未生效？）" % anon.status,
            )
            res = self.get(
                self.admin + "/api/rules/slang",
                headers=self.auth_headers(self.root_token),
            )
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            self.require(isinstance(payload, dict), "响应不是对象")
            for key in ("path", "terms", "festivals"):
                self.require(key in payload, "缺字段 %s" % key)
            terms = payload.get("terms")
            self.require(isinstance(terms, list), "terms 不是数组")
            self.require(len(terms) > 0, "黑话词表为空")
            for term in terms:
                self.require(
                    isinstance(term, dict) and bool(term.get("term")),
                    "黑话项缺 term",
                )
            return "GET /api/rules/slang 200（匿名请求 401），词条=%d 节日=%d updated_at=%s" % (
                len(terms),
                len(payload.get("festivals") or {}),
                payload.get("updated_at"),
            )

        self._run("GET /api/rules/slang（root token）", slang)

    def check_masking(self) -> None:
        def root_staff() -> str:
            if not self.root_token:
                return "SKIP", "root 登录失败，跳过"
            res = self.get(
                self.admin + "/api/staff", headers=self.auth_headers(self.root_token)
            )
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            items = (res.json() or {}).get("items")
            self.require(isinstance(items, list) and items, "root 狱警列表为空")
            for item in items:
                self.require(
                    item.get("masked") is False,
                    "root 条目 masked!=false（staff_id=%s）" % item.get("staff_id"),
                )
                police_no = str(item.get("police_no") or "")
                self.require(
                    "*" not in police_no,
                    "root 警号仍被脱敏：%r" % police_no,
                )
                self.root_staff[str(item.get("staff_id"))] = item
            sample = items[0]
            return "root 视角全量：%d 人，样本 %s / %s / %s" % (
                len(items),
                sample.get("name"),
                sample.get("police_no"),
                sample.get("phone"),
            )

        def leader_login() -> str:
            res = self.login(LEADER_POLICE_ID)
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            payload = res.json()
            token = payload.get("token")
            self.require(isinstance(token, str) and len(token) > 20, "token 缺失")
            user = payload.get("user") or {}
            self.require(
                user.get("role") == "leader",
                "期望 leader 角色，实际 %r" % user.get("role"),
            )
            self.leader_token = token
            return "登录成功 role=leader police_id=%s" % user.get("police_id")

        def leader_staff() -> str:
            if not self.leader_token:
                return "SKIP", "leader 登录失败，跳过"
            res = self.get(
                self.admin + "/api/staff",
                headers=self.auth_headers(self.leader_token),
            )
            self.require(not res.error, "请求失败：%s" % res.error)
            self.require(res.status == 200, "HTTP %s，期望 200" % res.status)
            items = (res.json() or {}).get("items")
            self.require(isinstance(items, list) and items, "非 root 狱警列表为空")
            masked_count = 0
            compared = 0
            for item in items:
                self.require(
                    item.get("masked") is True,
                    "非 root 条目 masked!=true（staff_id=%s）" % item.get("staff_id"),
                )
                self.require(
                    str(item.get("name") or "").find("*") >= 0,
                    "姓名未脱敏：%r" % item.get("name"),
                )
                self.require(
                    str(item.get("police_no") or "").find("*") >= 0,
                    "警号未脱敏：%r" % item.get("police_no"),
                )
                masked_count += 1
                root_item = self.root_staff.get(str(item.get("staff_id")))
                if not root_item:
                    continue
                compared += 1
                for field in ("name", "police_no", "phone"):
                    original = str(root_item.get(field) or "")
                    masked = str(item.get(field) or "")
                    if not original:
                        continue
                    self.require(
                        masked != original,
                        "%s 与 root 一致，未脱敏：%r" % (field, masked),
                    )
                    if field in ("name", "police_no"):
                        self.require(
                            "*" in masked,
                            "%s 未含掩码星号：%r" % (field, masked),
                        )
            sample = items[0]
            return "非 root 视角已脱敏：%d 人 masked=true（与 root 对比 %d 人），样本 %s / %s / %s" % (
                masked_count,
                compared,
                sample.get("name"),
                sample.get("police_no"),
                sample.get("phone"),
            )

        self._run("GET /api/staff（root 全量对照）", root_staff)
        self._run("POST /api/auth/login %s" % LEADER_POLICE_ID, leader_login)
        self._run("GET /api/staff（900002 脱敏）", leader_staff)

    # ---------- 4. SSE ----------

    def probe_sse(self, base: str) -> Dict[str, Any]:
        """连 SSE：解析到首个 system.status/screen.changed 或超时为止。"""
        started = time.monotonic()
        result: Dict[str, Any] = {
            "status": 0,
            "content_type": "",
            "events": [],
            "error": "",
            "body": "",
        }
        parts = urlsplit(base)
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if scheme == "https" else 80)
        path = (parts.path or "").rstrip("/") + SSE_PATH
        connect_timeout = max(1.0, min(self.args.timeout, self.args.sse_timeout))
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=connect_timeout, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
        deadline = started + max(1.0, self.args.sse_timeout)
        current_event: Optional[str] = None
        data_lines: List[str] = []
        try:
            conn.request(
                "GET",
                path,
                headers={
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "User-Agent": USER_AGENT,
                },
            )
            resp = conn.getresponse()
            result["status"] = resp.status
            result["content_type"] = resp.getheader("Content-Type") or ""
            if resp.status != 200:
                result["body"] = resp.read(4096).decode("utf-8", "replace")
                return result
            if conn.sock is not None:
                conn.sock.settimeout(max(1.0, min(self.args.timeout, self.args.sse_timeout)))
            events: List[Dict[str, str]] = result["events"]
            while time.monotonic() < deadline:
                try:
                    raw = resp.readline()
                except (socket.timeout, TimeoutError):
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if current_event is not None or data_lines:
                        events.append(
                            {"event": current_event or "message", "data": "\n".join(data_lines)}
                        )
                        if (current_event or "") in SSE_EVENTS:
                            break
                        current_event, data_lines = None, []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data_lines.append(line.split(":", 1)[1].lstrip())
                # retry: / id: 等无需解析
            return result
        except (socket.timeout, TimeoutError) as exc:
            result["error"] = "连接/读超时（%ss）：%s" % (self.args.sse_timeout, exc)
            return result
        except (ConnectionError, OSError, http.client.HTTPException) as exc:
            result["error"] = "%s: %s" % (type(exc).__name__, exc)
            return result
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            result["elapsed_ms"] = (time.monotonic() - started) * 1000.0

    @staticmethod
    def _sse_error_detail(body: str) -> str:
        try:
            payload = json.loads(body)
        except Exception:  # noqa: BLE001
            return body[:160]
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict):
            return "%s: %s" % (err.get("code") or "E_SSE", err.get("message") or "")
        if isinstance(payload, dict) and payload.get("code"):
            return "%s: %s" % (payload.get("code"), payload.get("message") or "")
        return body[:160]

    def check_sse(self) -> None:
        def sse() -> Any:
            res = self.probe_sse(self.screen)
            events = res.get("events") or []
            names = [str(e.get("event")) for e in events]
            accepted = [e for e in events if str(e.get("event")) in SSE_EVENTS]
            elapsed = res.get("elapsed_ms") or 0.0
            if res.get("error"):
                self.sse_degraded = True
                self.sse_hint = (
                    "SSE 连接失败：%s。大屏将自动降级为 1s 轮询 /api/screen/state；"
                    "请检查 WSCF_CENTER_API 与中心 /v1/stream（.142:8080）" % res["error"]
                )
                return "WARN", self.sse_hint
            if res.get("status") != 200:
                self.sse_degraded = True
                detail = self._sse_error_detail(res.get("body") or "")
                self.sse_hint = (
                    "SSE 返回 HTTP %s（%s），大屏降级为 1s 轮询 /api/screen/state；"
                    "请检查 portal 的 WSCF_CENTER_API 与中心 /v1/stream"
                    % (res.get("status"), detail)
                )
                return "WARN", self.sse_hint
            ctype = str(res.get("content_type") or "")
            if "text/event-stream" not in ctype:
                self.sse_degraded = True
                self.sse_hint = (
                    "SSE Content-Type=%r，非 text/event-stream；大屏将降级为 1s 轮询 "
                    "/api/screen/state，请检查 portal 的 SSE 反代/网关配置" % ctype
                )
                return "WARN", self.sse_hint
            if accepted:
                first = accepted[0]
                data = (first.get("data") or "").strip().replace("\n", " ")
                if len(data) > 100:
                    data = data[:100] + "…"
                status_note = ""
                try:
                    parsed = json.loads(first.get("data") or "{}")
                    if isinstance(parsed, dict) and any(
                        key in parsed
                        for key in ("llm", "asr", "emotion", "vector", "edge")
                    ):
                        status_note = "，data 为 system.status flags（portal 统一改写事件名为 screen.changed）"
                except Exception:  # noqa: BLE001
                    pass
                return "PASS", "event=%s 已收到（%d ms，事件=%s）%s data=%s" % (
                    first.get("event"),
                    elapsed,
                    ",".join(names) or "-",
                    status_note,
                    data or "-",
                )
            if "screen.error" in names:
                self.sse_degraded = True
                data = ""
                for event in events:
                    if event.get("event") == "screen.error":
                        data = event.get("data") or ""
                        break
                self.sse_hint = (
                    "SSE 收到 screen.error（%s），大屏已降级为 1s 轮询；"
                    "请检查中心 .142:8080 /v1/stream" % data[:160]
                )
                return "WARN", self.sse_hint
            if events:
                self.sse_degraded = True
                self.sse_hint = (
                    "收到非预期 SSE 事件 %s，未命中 system.status/screen.changed；"
                    "大屏将降级为 1s 轮询 /api/screen/state" % (",".join(names),)
                )
                return "WARN", self.sse_hint
            self.sse_degraded = True
            self.sse_hint = (
                "%.1fs 内未收到事件（连接已建立但无推送），大屏将降级为 1s 轮询 "
                "/api/screen/state；请检查中心 .142:8080 /v1/stream 是否在推送"
                % self.args.sse_timeout
            )
            return "WARN", self.sse_hint

        self._run(SSE_ROW_NAME, sse)

    def check_poll_fallback(self) -> None:
        def fallback() -> Any:
            if not self.sse_degraded:
                return "SKIP", "SSE 正常，无需降级轮询"
            details: List[str] = []
            last_etag = ""
            for index in range(2):
                res = self.get(self.screen + "/api/screen/state")
                self.require(not res.error, "轮询失败：%s" % res.error)
                self.require(res.status == 200, "轮询 HTTP %s" % res.status)
                payload = res.json()
                self.require(isinstance(payload, dict), "轮询响应不是对象")
                stats = payload.get("stats")
                self.require(isinstance(stats, dict), "轮询响应缺 stats")
                last_etag = res.headers.get("etag", "")
                details.append("第%d次 200" % (index + 1))
                if index == 0:
                    time.sleep(0.4)
            return "PASS", "SSE 降级后轮询可用：%s（间隔 0.4s，ETag=%s）" % (
                " / ".join(details),
                last_etag or "-",
            )

        self._run("8502 轮询降级 /api/screen/state", fallback)

    # ---------- 输出 ----------

    def summary(self) -> Dict[str, int]:
        counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
        for row in self.rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        return counts

    def _sse_warned(self) -> bool:
        """SSE 项是否为 WARN（--strict-sse 只升级这一项）。"""
        return any(
            row.status == "WARN" and row.name == SSE_ROW_NAME for row in self.rows
        )

    def _exit_code(self) -> int:
        has_fail = any(row.status == "FAIL" for row in self.rows)
        return 1 if has_fail or (self.args.strict_sse and self._sse_warned()) else 0

    def print_table(self) -> None:
        interactive = sys.stdout.isatty() and not self.args.no_color
        counts = self.summary()
        term_width = shutil.get_terminal_size((120, 24)).columns
        name_width = min(
            max([_width("检查项")] + [_width(r.name) for r in self.rows] + [12]), 34
        )
        detail_width = max(40, min(term_width - name_width - 20, 96))
        header = (
            _pad("#", 3)
            + "  "
            + _pad("检查项", name_width)
            + "  "
            + _pad("结果", 4)
            + "  "
            + _pad("耗时", 7, "right")
            + "  "
            + _pad("说明", detail_width)
        )
        line = "-" * min(term_width, _width(header))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        print("=" * min(term_width, _width(header)))
        print("WSCF 演示端到端验收  %s" % stamp)
        print("后台 8501：%s" % self.admin)
        print("大屏 8502：%s" % self.screen)
        print(line)
        print(header)
        print(line)
        for index, row in enumerate(self.rows, 1):
            status = row.status
            if interactive:
                colored = COLORS.get(status, "") + status + COLORS["RESET"]
            else:
                colored = status
            pad = max(0, 4 - len(status))
            print(
                _pad(str(index), 3)
                + "  "
                + _pad(row.name, name_width)
                + "  "
                + colored
                + " " * pad
                + "  "
                + _pad("%.0fms" % row.ms, 7, "right")
                + "  "
                + _pad(row.detail, detail_width)
            )
        print(line)
        total_ms = sum(row.ms for row in self.rows)
        print(
            "汇总：PASS %d  WARN %d  SKIP %d  FAIL %d  用时 %.2fs"
            % (counts.get("PASS", 0), counts.get("WARN", 0), counts.get("SKIP", 0), counts.get("FAIL", 0), total_ms / 1000.0)
        )
        failures = [row for row in self.rows if row.status == "FAIL"]
        warnings = [row for row in self.rows if row.status == "WARN"]
        strict_sse_fail = self.args.strict_sse and self._sse_warned()
        if failures:
            print("结论：存在 FAIL（%d 项），退出码 1" % len(failures))
        elif strict_sse_fail:
            print("结论：SSE 降级 WARN 且启用 --strict-sse，退出码 1")
        elif warnings:
            print("结论：通过（SSE/缓存降级 WARN 已提示，不影响退出码；严格模式加 --strict-sse）")
        else:
            print("结论：全部通过，退出码 0")
        if self.sse_hint:
            print("SSE 提示：%s" % self.sse_hint)
        if failures or strict_sse_fail:
            print(line)
            print("失败/WARN 明细：")
            for row in failures + warnings:
                print("  - [%s] %s" % (row.status, row.name))
                print("      %s" % row.detail)

    def json_report(self) -> Dict[str, Any]:
        counts = self.summary()
        exit_code = self._exit_code()
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "targets": {"admin": self.admin, "screen": self.screen},
            "strict_sse": bool(self.args.strict_sse),
            "summary": counts,
            "sse_degraded": bool(self.sse_degraded),
            "sse_hint": self.sse_hint,
            "exit_code": exit_code,
            "checks": [
                {
                    "name": row.name,
                    "status": row.status,
                    "detail": row.detail,
                    "elapsed_ms": round(row.ms, 1),
                }
                for row in self.rows
            ],
        }

    def run(self) -> int:
        started = time.monotonic()
        self.check_pages()
        self.check_health()
        self.check_tree()
        self.check_cells()
        self.check_clues()
        self.check_screen_state()
        self.check_etag()
        self.check_related()
        self.check_login()
        self.check_me()
        self.check_slang()
        self.check_masking()
        self.check_sse()
        self.check_poll_fallback()
        self.elapsed_s = time.monotonic() - started
        self.print_table()
        exit_code = self._exit_code()
        if self.args.json_out:
            report = self.json_report()
            try:
                with open(self.args.json_out, "w", encoding="utf-8") as handle:
                    json.dump(report, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                print("JSON 报告：%s" % self.args.json_out)
            except OSError as exc:
                print(
                    "警告：JSON 报告写入失败 %s（%s）" % (self.args.json_out, exc),
                    file=sys.stderr,
                )
        if self.args.verbose:
            print("总耗时：%.2fs" % self.elapsed_s)
        return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="WSCF 8501/8502 演示端到端验收（只读 GET + 登录，无浏览器）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--admin", default=DEFAULT_ADMIN, help="后台 8501 基地址")
    parser.add_argument("--screen", default=DEFAULT_SCREEN, help="大屏 8502 基地址")
    parser.add_argument(
        "--timeout", type=float, default=5.0, help="单次 HTTP 超时（秒）"
    )
    parser.add_argument(
        "--sse-timeout",
        type=float,
        default=10.0,
        help="SSE 等待首个事件的最长时间（秒）",
    )
    parser.add_argument(
        "--retries", type=int, default=1, help="传输错误/502-504 的重试次数"
    )
    parser.add_argument(
        "--strict-sse",
        action="store_true",
        help="SSE 降级 WARN 也按失败处理（退出码 1）",
    )
    parser.add_argument("--json-out", default="", help="把结果写入 JSON 报告文件")
    parser.add_argument("--no-color", action="store_true", help="禁用 ANSI 颜色")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每项检查详情")
    parser.add_argument("--version", action="version", version="verify_demo 1.0")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.timeout <= 0 or args.sse_timeout <= 0:
        print("参数错误：--timeout/--sse-timeout 必须大于 0", file=sys.stderr)
        return 2
    if args.retries < 0:
        print("参数错误：--retries 不能为负", file=sys.stderr)
        return 2
    try:
        return Verifier(args).run()
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
