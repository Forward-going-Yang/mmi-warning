"""中心 REST 服务：事件接入、演示注入、线索查询/复核、证据、台账、规则、健康与 SSE。"""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import hmac
import json
import logging
import os
import pathlib
import threading
import time
import uuid
import wave
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import Body, FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import __version__, auth, grading
from app.adapters.asr import get_asr
from app.config import AppConfig, get_config
from app.db import CLUE_STATUSES, Database, now_ms, open_database
from app.pipeline import CenterPipeline, get_pipeline, resolve_audio_path
from app.push import (
    ROLES as PUSH_ROLES,
    PushService,
    ack_allowed,
    replay_on_connect,
)

logger = logging.getLogger(__name__)

# segment：演示模式全量上报的无命中片段
EVENT_TYPES = ("keyword", "acoustic", "segment")  # 传感器类事件（help/tamper/fall/heart）已于 2026-12-05 删除
AED_EVENTS = ("scream", "impact", "glass_break", "metal_scrape")
RULE_KINDS = ("keyword", "slang", "threshold", "schedule")


# ---------- 错误与响应 ----------


class ApiError(Exception):
    """携带契约错误码的业务异常。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def ok(data: Any, status_code: int = 200) -> JSONResponse:
    """契约 §2 成功响应。"""
    return JSONResponse({"ok": True, "data": data, "error": None}, status_code=status_code)


def fail(code: str, message: str, status_code: int = 400) -> JSONResponse:
    """契约 §2 失败响应。"""
    return JSONResponse(
        {"ok": False, "data": None, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


# ---------- 请求模型 ----------


class AudioIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    clip_ref: str = ""
    duration_ms: int = 0
    energy_db: Optional[float] = None


class KwsIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    word: str
    conf: float = Field(ge=0.0, le=1.0)
    offset_ms: int = 0


class AedIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    event: str
    conf: float = Field(ge=0.0, le=1.0)

    @field_validator("event")
    @classmethod
    def _check_event(cls, value: str) -> str:
        if value not in AED_EVENTS:
            raise ValueError("unsupported aed event: %s" % value)
        return value


class EventIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    event_id: str = Field(min_length=1)
    ts: int = Field(ge=0)
    node_id: str = Field(min_length=1)
    box_id: str = Field(min_length=1)
    type: str
    trigger: str
    score: float = Field(ge=0.0, le=1.0)
    audio: AudioIn
    kws: List[KwsIn] = Field(default_factory=list)
    aed: List[AedIn] = Field(default_factory=list)
    meta: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("type")
    @classmethod
    def _check_type(cls, value: str) -> str:
        if value not in EVENT_TYPES:
            raise ValueError("unsupported event type: %s" % value)
        return value


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    result: str = Field(min_length=1)
    reviewed_by: str = "duty-officer"
    status: Optional[str] = None
    note: Optional[str] = None

    @field_validator("status")
    @classmethod
    def _check_status(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in CLUE_STATUSES:
            raise ValueError("invalid status: %s" % value)
        return value


class AnalyzeIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    clue_id: str = Field(min_length=1)


class RulesIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    version: str = Field(min_length=1)
    kind: str
    content: Any
    note: Optional[str] = None
    activate: bool = True

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if value not in RULE_KINDS:
            raise ValueError("unsupported rule kind: %s" % value)
        return value


class StaffIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    staff_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    role: str
    phone: Optional[str] = None
    on_duty: bool = True

    @field_validator("role")
    @classmethod
    def _check_role(cls, value: str) -> str:
        """校验岗位取值符合 push-design §5 的角色枚举。"""
        if value not in PUSH_ROLES:
            raise ValueError("unsupported role: %s" % value)
        return value


class DeviceRegisterIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    staff_id: str = Field(min_length=1)
    platform: str = "android"
    device_name: Optional[str] = None

    @field_validator("platform")
    @classmethod
    def _check_platform(cls, value: str) -> str:
        """校验设备平台取值（android / web）。"""
        normalized = str(value or "android").strip().lower()
        if normalized not in ("android", "web"):
            raise ValueError("unsupported platform: %s" % value)
        return normalized


class PushAckIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    # 登录态签收时可不填：服务端用 JWT 里的 staff_id 覆盖
    staff_id: str = Field(default="", min_length=0)
    action: str = "accept"
    note: Optional[str] = None

    @field_validator("action")
    @classmethod
    def _check_action(cls, value: str) -> str:
        """校验签收动作取值（accept / dismiss）。"""
        normalized = str(value or "accept").strip().lower()
        if normalized not in ("accept", "dismiss"):
            raise ValueError("unsupported action: %s" % value)
        return normalized


# ---------- SSE 总线 ----------


class EventBus:
    """进程内 SSE 广播；同步 handler 通过事件循环线程安全投递。"""

    def __init__(self) -> None:
        self._subscribers: List[asyncio.Queue] = []
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            if queue in self._subscribers:
                self._subscribers.remove(queue)

    def publish(self, event: str, data: Any) -> None:
        if self._loop is None or self._closed:
            return
        payload = "event: %s\ndata: %s\n\n" % (
            event,
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        )
        try:
            self._loop.call_soon_threadsafe(self._deliver, payload)
        except RuntimeError:  # 事件循环已关闭
            self._closed = True

    def _deliver(self, payload: str) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for queue in subscribers:
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                logger.warning("SSE 订阅队列已满，丢弃一条事件")


class RateLimiter:
    """滑动窗口限流，仅用于事件接入与演示注入。"""

    def __init__(self, limit_per_minute: int = 120) -> None:
        self.limit = max(0, int(limit_per_minute))
        self._hits: List[float] = []
        self._lock = threading.Lock()

    def check(self) -> None:
        if self.limit <= 0:
            return
        now = time.time()
        with self._lock:
            cutoff = now - 60.0
            self._hits = [item for item in self._hits if item >= cutoff]
            if len(self._hits) >= self.limit:
                raise ApiError("E_RATE_LIMITED", "超过注入频率上限", 429)
            self._hits.append(now)


# ---------- 服务状态 ----------


class ServiceState:
    """应用级单例：配置、数据库、流水线、SSE 总线与就绪缓存。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.db = open_database(
            config.db.path,
            backend=getattr(config.db, "backend", "sqlite"),
            dsn=getattr(config.db, "dsn", ""),
            schema=getattr(config.db, "schema", "core"),
            dual_write=bool(getattr(config.db, "dual_write", False)),
        )
        self.db.seed_rules(grading.default_rule_items(config))
        self.pipeline: CenterPipeline = get_pipeline(config, self.db)
        self.push = PushService(config, self.db)
        self.pipeline.push_hook = self.push.notify_clue
        # 慢路径线索（后台线程）也要走 SSE/告警总线，否则大屏红闪/声音告警收不到
        self.pipeline.bus_hook = lambda clue: _publish_clue(self, clue)
        self.bus = EventBus()
        self.limiter = RateLimiter(config.server.ingest_rate_limit)
        self.started_at = now_ms()
        self._ready_cache: Optional[Dict[str, Any]] = None
        self._ready_at = 0.0
        self._ready_lock = threading.Lock()

    def readiness(self) -> Dict[str, Any]:
        """各模型就绪状态，5 秒缓存，避免健康检查频繁探测。"""
        now = time.time()
        with self._ready_lock:
            if self._ready_cache is not None and now - self._ready_at < 5.0:
                return dict(self._ready_cache)
            llm_ready = bool(self.pipeline.llm.is_ready(timeout=1.5))
            if self.pipeline.llm_secondary is not None:
                llm_ready = llm_ready and bool(self.pipeline.llm_secondary.is_ready(timeout=1.5))
            asr_ready = bool(get_asr(self.config).is_ready())
            # baseline 模式不加载旧 emotion2vec（pipeline.emotion=None），属正常就绪。
            emotion_ready = (
                bool(self.pipeline.emotion.is_ready())
                if self.pipeline.emotion is not None
                else True
            )
            vector_ready = bool(self.pipeline.vector.is_ready())
            db_ready = bool(self.db.health())
            data = {
                "llm": llm_ready,
                "asr": asr_ready,
                "emotion": emotion_ready,
                "vector": vector_ready,
                "edge": True,  # 中心 HTTP 接入通道可用
                "db": db_ready,
                "ready": bool(llm_ready and asr_ready and emotion_ready and vector_ready and db_ready),
                "ts": now_ms(),
                "version": __version__,
                "uptime_s": int((now_ms() - self.started_at) / 1000),
            }
            self._ready_cache = data
            self._ready_at = now
            return dict(data)

    def status_payload(self) -> Dict[str, bool]:
        data = self.readiness()
        return {
            "llm": bool(data.get("llm")),
            "asr": bool(data.get("asr")),
            "emotion": bool(data.get("emotion")),
            "vector": bool(data.get("vector")),
            "edge": bool(data.get("edge")),
        }


# ---------- 应用与生命周期 ----------


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = get_config(os.environ.get("WSCF_CONFIG") or None)
    state = ServiceState(config)
    loop = asyncio.get_running_loop()
    state.bus.bind_loop(loop)
    state.push.bind_loop(loop)
    app.state.wscf = state
    # 黑话词条的权威来源是 rules 表：先预置给向量索引，
    # 这样持久化索引丢失/损坏时重建用的是库里的词，而不是只留内置 16 条。
    try:
        db_slang = _slang_entries_from_rules(state.db.list_rules())
        if db_slang:
            state.pipeline.vector.prime(db_slang)
    except Exception as exc:  # 启动阶段失败不阻塞服务
        logger.warning("启动时预置黑话词条失败: %s", exc)
    await state.push.start()
    logger.info(
        "中心服务启动 config=%s db=%s media=%s llm=%s",
        config.source_path, config.db.path, config.media.root, config.llm.base_url,
    )
    try:
        yield
    finally:
        state.bus._closed = True
        await state.push.stop()


app = FastAPI(
    title="监所多模态预警中心服务",
    version=__version__,
    description="只出线索不出结论：所有线索 is_conclusion 恒为 false。",
    lifespan=lifespan,
)
# 大屏接口 gzip：/demo/api/state 单次 payload 20~40KB（实测压缩 9~10 倍）。
# 只对 /demo 生效，避免影响 SSE(/v1/stream) 等流式接口的 flush 语义。
try:
    from starlette.middleware.gzip import GZipMiddleware as _GZipMiddleware

    class _DemoOnlyGZipMiddleware(_GZipMiddleware):
        """仅压缩 /demo 路径的 GZip 中间件。"""

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http" and str(scope.get("path") or "").startswith("/demo"):
                await super().__call__(scope, receive, send)
            else:
                await self.app(scope, receive, send)

    app.add_middleware(_DemoOnlyGZipMiddleware, minimum_size=1024, compresslevel=5)
except Exception as exc:  # gzip 不可用不影响主服务
    logging.getLogger("wscf.demo").warning("大屏 gzip 未启用: %s", exc)

# 演示三栏大屏挂到中心已放行的 8080 端口（/demo），无需额外开防火墙端口
try:
    from app.demo_console import router as demo_router

    app.include_router(demo_router, prefix="/demo")
except Exception as exc:  # 大屏不可用不影响中心主服务
    logging.getLogger("wscf.demo").warning("演示大屏挂载失败: %s", exc)


class LoginIn(BaseModel):
    police_id: str = Field(min_length=1)
    password: str = Field(min_length=1)


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """鉴权中间件：公开路径放行；其余按角色校验 JWT；服务令牌供边缘/脚本调用。"""
    if os.environ.get("WSCF_AUTH_DISABLED") == "1":
        return await call_next(request)
    service_token = os.environ.get("WSCF_SERVICE_TOKEN") or "wscf-service-local"
    header_token = request.headers.get("x-service-token") or ""
    if header_token and hmac.compare_digest(header_token, service_token):
        return await call_next(request)
    perm = auth.required_permission(request.method, request.url.path)
    if perm is None:
        return await call_next(request)
    user = auth.decode_token(auth.bearer_token(request.headers))
    if not user:
        return fail("E_AUTH_REQUIRED", "未登录或登录已过期", 401)
    if not auth.has_perm(str(user.get("role") or ""), perm):
        return fail("E_FORBIDDEN", "当前账号无权限：%s" % perm, 403)
    request.state.user = user
    return await call_next(request)


@app.post("/v1/auth/login")
def post_login(request: Request, body: LoginIn) -> JSONResponse:
    """警号 + 密码登录，返回 JWT（8 小时有效）。"""
    state = _state(request)
    user = state.db.get_user_by_police_id(body.police_id)
    ok_pwd = bool(user) and bool(int(user.get("status") or 0)) and auth.verify_password(
        body.password, str(user.get("password_hash") or "")
    )
    if not ok_pwd:
        raise ApiError("E_AUTH_FAILED", "警号或密码错误", 401)
    state.db.touch_user_login(str(user["user_id"]))
    token = auth.issue_token(user)
    return ok(
        {
            "token": token,
            "user": {
                "user_id": user["user_id"],
                "police_id": user["police_id"],
                "name": user["name"],
                "role": user["role"],
                "role_label": auth.ROLE_LABELS.get(user["role"], user["role"]),
                "staff_id": user.get("staff_id") or user["police_id"],
                "room_scope": user.get("room_scope") or "",
            },
        }
    )


@app.get("/v1/auth/me")
def get_me(request: Request) -> JSONResponse:
    """当前登录账号信息（由中间件保证已登录）。"""
    payload = getattr(request.state, "user", {}) or {}
    return ok(
        {
            "police_id": payload.get("sub"),
            "name": payload.get("name"),
            "role": payload.get("role"),
            "role_label": auth.ROLE_LABELS.get(str(payload.get("role") or ""), ""),
        }
    )


@app.get("/v1/users")
def list_users(request: Request) -> JSONResponse:
    """账号列表（仅 root；中间件已按 manage_users 权限拦截）。"""
    rows = _state(request).db.list_users()
    return ok({"items": rows, "total": len(rows)})


def _current_user(request: Request) -> Dict[str, Any]:
    """中间件写入的登录用户（服务令牌调用时为空）。"""
    return getattr(request.state, "user", {}) or {}


def _visible_clue(clue: Dict[str, Any], user: Dict[str, Any]) -> bool:
    """按登录账号的监区范围过滤线索；root/leader 无范围限制。"""
    scope = str(user.get("room_scope") or "").strip()
    if not scope:
        return True
    room = str(clue.get("room") or "")
    node = str(clue.get("node_id") or "")
    return room.startswith(scope) or node.startswith(scope)


def _state(request: Request) -> ServiceState:
    return request.app.state.wscf


def _validate_node(state: ServiceState, node_id: str) -> None:
    known = list(state.config.server.known_nodes or [])
    if known and node_id not in known:
        raise ApiError("E_UNKNOWN_NODE", "未注册节点: %s" % node_id, 400)


def _clue_brief(clue: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not clue:
        return {"accepted": True, "clue_id": None, "is_conclusion": False}
    brief = {
        "accepted": True,
        "clue_id": clue.get("clue_id"),
        "level": clue.get("level"),
        "confidence": clue.get("confidence"),
        "risk_dir": clue.get("risk_dir"),
        "is_conclusion": False,
    }
    if clue.get("suppressed"):
        brief["suppressed"] = True
        brief["reason"] = clue.get("suppressed_reason") or "黑话命中但语义正常，未生成线索"
    return brief


def _publish_clue(state: ServiceState, clue: Dict[str, Any]) -> None:
    state.bus.publish("clue.created", clue)
    level = int(clue.get("level") or 3)
    if level == 1 and state.config.alarm.enabled:
        state.bus.publish("alarm.triggered", {"clue_id": clue.get("clue_id"), "level": 1})
        state.db.add_ledger(
            str(clue.get("clue_id")),
            level,
            "pushed",
            "alarm",
            "SSE 告警推送（声光+弹窗）",
            ts=int(clue.get("ts") or now_ms()),
        )


# ---------- 事件归一化 ----------


_SAVE_LOCK = threading.Lock()


def _wav_duration_ms(data: bytes) -> int:
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            frames = handle.getnframes()
            rate = handle.getframerate() or 16000
            return int(frames * 1000 / rate)
    except Exception:
        return 0


def _save_clip(state: ServiceState, audio_payload: Dict[str, Any], box_id: str, ts: int) -> Dict[str, Any]:
    """把注入音频落到 media.root，返回 clip_ref 与时长。"""
    encoded = str(audio_payload.get("data_b64") or "")
    if not encoded:
        raise ApiError("E_INVALID_PAYLOAD", "missing field: audio.data_b64", 400)
    try:
        raw = base64.b64decode(encoded)
    except (binascii.Error, ValueError) as exc:
        raise ApiError("E_INVALID_PAYLOAD", "invalid audio.data_b64: %s" % exc, 400)
    filename = str(audio_payload.get("filename") or "clip.wav")
    suffix = pathlib.Path(filename).suffix.lower()
    if suffix not in (".wav", ".mp3", ".flac", ".ogg", ".m4a"):
        suffix = ".wav"
    moment = datetime.fromtimestamp(int(ts) / 1000.0)
    safe_box = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(box_id or "BOX"))[:40]
    relative_dir = pathlib.Path(safe_box or "BOX") / moment.strftime("%Y%m%d")
    target_dir = pathlib.Path(state.config.media.root) / relative_dir
    with _SAVE_LOCK:
        target_dir.mkdir(parents=True, exist_ok=True)
        stem = moment.strftime("%H%M%S")
        seq = 1
        while True:
            name = "%s_%03d%s" % (stem, seq, suffix)
            target = target_dir / name
            if not target.exists():
                break
            seq += 1
        target.write_bytes(raw)
    clip_ref = "%s/%s" % (relative_dir.as_posix(), name)
    duration_ms = _wav_duration_ms(raw) if suffix == ".wav" else 0
    return {"clip_ref": clip_ref, "duration_ms": duration_ms, "energy_db": None}


def _new_event_id(ts: int) -> str:
    return "SIM-%d-%s" % (int(ts), uuid.uuid4().hex[:6])


def _build_ingest_event(
    state: ServiceState, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """把演示注入载荷转成契约 §3.1 事件；返回 {event, transcript, audio_path, raw}。"""
    raw_text = payload.get("text")
    transcript_hint = raw_text.strip() if isinstance(raw_text, str) and raw_text.strip() else None
    nested = payload.get("event")
    if isinstance(nested, dict) and nested.get("event_id"):
        event = EventIn.model_validate(nested).model_dump()
        return {
            "event": event,
            "transcript": transcript_hint,
            "audio_path": resolve_audio_path(
                state.config.media.root, event.get("audio", {}).get("clip_ref", "")
            ),
            "raw": payload,
        }

    if payload.get("event_id") and payload.get("trigger") and isinstance(payload.get("audio"), dict):
        event = EventIn.model_validate(payload).model_dump()
        return {
            "event": event,
            "transcript": transcript_hint,
            "audio_path": resolve_audio_path(
                state.config.media.root, event.get("audio", {}).get("clip_ref", "")
            ),
            "raw": payload,
        }

    kind = str(payload.get("type") or "").strip().lower()
    if kind not in ("text", "audio"):
        raise ApiError(
            "E_INVALID_PAYLOAD",
            "ingest 需为 text/audio 载荷或契约事件结构",
            400,
        )
    ts = int(payload.get("ts_ms") or now_ms())
    source = payload.get("source") or {}
    meta = dict(payload.get("meta") or {})
    node_id = str(source.get("node_id") or payload.get("node_id") or "SIM-N01")
    box_id = str(source.get("edge_id") or payload.get("box_id") or "EDGE-01")
    room = str(source.get("room_id") or meta.get("room") or "")
    if room:
        meta.setdefault("room", room)
    meta.setdefault("source_kind", str(source.get("kind") or "simulated"))

    transcript: Optional[str] = None
    audio_path: Optional[str] = None
    audio = {"clip_ref": "", "duration_ms": 0, "energy_db": None}
    if kind == "text":
        transcript = str(payload.get("text") or "").strip()
        if not transcript:
            raise ApiError("E_INVALID_PAYLOAD", "missing field: text", 400)
        event_type = "keyword"
        trigger = transcript[:40]
        score = 0.6
    else:
        audio_payload = payload.get("audio") or {}
        if not isinstance(audio_payload, dict):
            raise ApiError("E_INVALID_PAYLOAD", "field audio must be object", 400)
        audio = _save_clip(state, audio_payload, box_id, ts)
        audio_path = resolve_audio_path(state.config.media.root, audio["clip_ref"])
        event_type = "acoustic"
        trigger = str(audio_payload.get("filename") or "audio")[:40]
        score = 0.5

    event = {
        "event_id": str(payload.get("event_id") or _new_event_id(ts)),
        "ts": ts,
        "node_id": node_id,
        "box_id": box_id,
        "type": event_type,
        "trigger": trigger,
        "score": score,
        "audio": audio,
        "kws": list(payload.get("kws") or []),
        "aed": list(payload.get("aed") or []),
        "meta": meta,
    }
    return {"event": event, "transcript": transcript, "audio_path": audio_path, "raw": payload}


def _event_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """把 events 表行还原成事件结构，供 /v1/analyze 重跑。"""
    raw = row.get("payload") or {}
    raw_dict = raw if isinstance(raw, dict) else {}
    if raw_dict.get("event_id") and isinstance(raw_dict.get("audio"), dict):
        return {
            "event_id": str(raw_dict.get("event_id")),
            "ts": int(raw_dict.get("ts") or row.get("ts") or now_ms()),
            "node_id": str(raw_dict.get("node_id") or row.get("node_id") or ""),
            "box_id": str(raw_dict.get("box_id") or row.get("box_id") or ""),
            "type": str(raw_dict.get("type") or row.get("type") or "keyword"),
            "trigger": str(raw_dict.get("trigger") or row.get("trigger") or ""),
            "score": float(raw_dict.get("score") or row.get("score") or 0.0),
            "audio": dict(raw_dict.get("audio") or {}),
            "kws": list(raw_dict.get("kws") or []),
            "aed": list(raw_dict.get("aed") or []),
            "meta": dict(raw_dict.get("meta") or {}),
        }
    return {
        "event_id": str(row.get("event_id") or ""),
        "ts": int(row.get("ts") or now_ms()),
        "node_id": str(row.get("node_id") or ""),
        "box_id": str(row.get("box_id") or ""),
        "type": str(row.get("type") or "keyword"),
        "trigger": str(row.get("trigger") or ""),
        "score": float(row.get("score") or 0.0),
        "audio": {
            "clip_ref": str(row.get("clip_ref") or ""),
            "duration_ms": int(row.get("duration_ms") or 0),
            "energy_db": row.get("energy_db"),
        },
        "kws": list(raw_dict.get("kws") or []),
        "aed": list(raw_dict.get("aed") or []),
        "meta": dict(raw_dict.get("meta") or {}),
    }


def _transcript_from_raw(raw: Any) -> Optional[str]:
    if isinstance(raw, dict):
        text = raw.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def _process_event(
    state: ServiceState,
    event: Dict[str, Any],
    transcript: Optional[str],
    audio_path: Optional[str],
    raw: Any,
) -> Optional[Dict[str, Any]]:
    _validate_node(state, str(event.get("node_id") or ""))
    inserted = state.db.insert_event(event, raw=raw)
    if not inserted:
        existing = state.db.find_clue_by_event(str(event.get("event_id") or ""))
        return state.db.get_clue(existing) if existing else None
    clue = state.pipeline.run(event, transcript=transcript, audio_path=audio_path)
    if clue:
        _publish_clue(state, clue)
    return clue


# ---------- 路由 ----------


@app.exception_handler(ApiError)
async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
    return fail(exc.code, exc.message, exc.status)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    detail = exc.errors()[0] if exc.errors() else {}
    location = ".".join(str(part) for part in detail.get("loc", [])) or "payload"
    message = "%s: %s" % (location, detail.get("msg", "invalid payload"))
    return fail("E_INVALID_PAYLOAD", message, 400)


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("未分类内部错误: %s", exc)
    return fail("E_INTERNAL", "internal error", 500)


@app.get("/")
def index() -> JSONResponse:
    return ok({"service": "wscf-center", "version": __version__, "docs": "/docs"})


@app.get("/v1/health")
def health(request: Request) -> JSONResponse:
    return ok(_state(request).readiness())


# 设备上线状态（跨看板会话共享）：任一会话点击「检测」后写入，其余会话读同一结果。
# 状态放中心进程内存；中心重启后清空，重新点「检测」即可（临时演示口径，不做持久化）。
_CONSOLE_DEVICE_STATUS: Dict[str, Dict[str, Any]] = {}
_CONSOLE_DEVICE_STATUS_LOCK = threading.Lock()


class DeviceStatusIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    key: str = Field(min_length=1, max_length=64)
    online: bool


@app.get("/v1/console/device-status")
def get_device_status() -> JSONResponse:
    with _CONSOLE_DEVICE_STATUS_LOCK:
        items = {k: dict(v) for k, v in _CONSOLE_DEVICE_STATUS.items()}
    return ok({"items": items})


@app.post("/v1/console/device-status")
def set_device_status(payload: DeviceStatusIn) -> JSONResponse:
    with _CONSOLE_DEVICE_STATUS_LOCK:
        _CONSOLE_DEVICE_STATUS[str(payload.key)] = {
            "online": bool(payload.online),
            "checked_at": now_ms(),
        }
    return ok({"key": str(payload.key), "online": bool(payload.online)})


@app.post("/v1/events")
def post_event(request: Request, event: EventIn) -> JSONResponse:
    """接收边缘事件；若事件内嵌 audio.data_b64 则落盘，供中心转写使用。"""
    state = _state(request)
    state.limiter.check()
    data = event.model_dump()
    audio_payload = data.get("audio") or {}
    # 边缘默认只传元数据（音频留在边缘加密缓存）。需要中心转写时，
    # 边缘会在事件里附带 audio.data_b64，这里落盘并回填 clip_ref，
    # 之后 pipeline 发现没有转写文本就会用本地 ASR 转写该切片。
    if str(audio_payload.get("data_b64") or "").strip():
        saved = _save_clip(
            state,
            audio_payload,
            str(data.get("box_id") or "BOX"),
            int(data.get("ts") or 0),
        )
        data.setdefault("audio", {})
        data["audio"]["clip_ref"] = saved["clip_ref"]
        if not data["audio"].get("duration_ms"):
            data["audio"]["duration_ms"] = saved["duration_ms"]
        data["meta"] = dict(data.get("meta") or {})
        data["meta"]["audio_uploaded"] = True
    # 落库的 payload 必须剥掉 base64 音频：一条 4 s/16 kHz/mono 音频 base64 约 171 KB，
    # 连续流下事件量涨一个量级，原样入库会把 events 表撑到 100 MB/小时。
    raw_for_db = dict(data)
    raw_audio = dict(raw_for_db.get("audio") or {})
    raw_audio.pop("data_b64", None)
    raw_for_db["audio"] = raw_audio
    # 边缘已做转写时（事件带 text），直接用边缘文本，中心不再跑 ASR
    clue = _process_event(state, data, _transcript_from_raw(raw_for_db), resolve_audio_path(
        state.config.media.root, data.get("audio", {}).get("clip_ref", "")
    ), raw=raw_for_db)
    return ok(_clue_brief(clue), status_code=201)


def _check_hhmm_pair(item: Any, label: str) -> None:
    """校验 {lights_out, wake} 两个字段均为合法 HH:MM。"""
    if not isinstance(item, dict):
        raise ValueError("%s 必须是 {lights_out, wake}" % label)
    for key in ("lights_out", "wake"):
        text = str(item.get(key) or "")
        parts = text.replace("：", ":").split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            raise ValueError("%s.%s 必须是 HH:MM" % (label, key))
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("%s.%s 时间越界" % (label, key))


class ScheduleIn(BaseModel):
    """作息表：default 为默认熄灯/起床，rooms 按监室覆盖。"""

    model_config = ConfigDict(extra="allow")
    default: Dict[str, str]
    rooms: Dict[str, Dict[str, str]] = Field(default_factory=dict)
    note: Optional[str] = None

    @field_validator("default")
    @classmethod
    def _check_default(cls, value: Any) -> Any:
        _check_hhmm_pair(value, "default")
        return value

    @field_validator("rooms")
    @classmethod
    def _check_rooms(cls, value: Any) -> Any:
        for room, cfg in (value or {}).items():
            _check_hhmm_pair(cfg, "rooms.%s" % room)
        return value


@app.get("/v1/schedule")
def get_schedule(request: Request) -> JSONResponse:
    """读取当前生效作息表（监室级优先，否则默认；未配置时用内置 21:00–06:00）。"""
    state = _state(request)
    active = None
    for item in state.db.list_rules():
        if item.get("kind") == "schedule" and item.get("active"):
            active = item
            break
    content = (active or {}).get("content")
    schedule = content if isinstance(content, dict) and content else grading.DEFAULT_SCHEDULE
    return ok(
        {
            "schedule": schedule,
            "source": "rule" if active else "default",
            "version": (active or {}).get("version"),
            "updated_at": (active or {}).get("published_at"),
        }
    )


@app.post("/v1/schedule")
def publish_schedule(request: Request, body: ScheduleIn) -> JSONResponse:
    """保存作息表（热更新，立即影响黑话的时段判断）；写接口仅本机可调。"""
    state = _state(request)
    allow_remote = bool(getattr(getattr(state.config, "server", None), "allow_remote_rules", False))
    if not allow_remote and not _is_loopback(request):
        raise ApiError("E_FORBIDDEN", "作息表写接口仅允许中心本机调用（看板与服务同机）", 403)
    payload = {
        "default": {k: str(v) for k, v in (body.default or {}).items()},
        "rooms": {
            str(room): {k: str(v) for k, v in (cfg or {}).items()}
            for room, cfg in (body.rooms or {}).items()
        },
    }
    version = "sched-%d" % now_ms()
    published = state.db.publish_rules(
        version=version,
        kind="schedule",
        content=payload,
        note=body.note or "看板更新作息表",
        activate=True,
    )
    return ok({"schedule": payload, "version": published.get("version"), "saved": True})


@app.get("/v1/suppressed")
def get_suppressed(
    request: Request,
    limit: int = 50,
    node_id: Optional[str] = None,
    since_s: Optional[int] = None,
) -> JSONResponse:
    """黑话留档：命中黑话但语义判断为正常语境的记录（不计线索、不推送）。"""
    state = _state(request)
    since_ms = None
    if since_s is not None and int(since_s) > 0:
        since_ms = now_ms() - int(since_s) * 1000
    items = state.db.list_suppressed(limit=limit, node_id=node_id, since_ms=since_ms)
    counts = state.db.count_suppressed_by_term(since_ms=since_ms)
    return ok(
        {
            "items": items,
            "counts_by_term": counts,
            "total": len(items),
            "note": "黑话命中但语义正常，仅留档、不生成线索、不推送",
        }
    )


@app.post("/v1/ingest")
def post_ingest(request: Request, payload: Dict[str, Any] = Body(...)) -> JSONResponse:
    state = _state(request)
    state.limiter.check()
    built = _build_ingest_event(state, payload)
    clue = _process_event(
        state,
        built["event"],
        built["transcript"],
        built["audio_path"],
        built["raw"],
    )
    return ok(_clue_brief(clue), status_code=201)


@app.post("/v1/analyze")
def post_analyze(request: Request, body: AnalyzeIn) -> JSONResponse:
    state = _state(request)
    if not state.pipeline.llm.is_ready(timeout=2.0):
        raise ApiError("E_MODEL_NOT_READY", "LLM 未就绪，无法重跑研判", 503)
    original = state.db.get_clue(body.clue_id, include_event_ids=True)
    if original is None:
        raise ApiError("E_CLUE_NOT_FOUND", "线索不存在: %s" % body.clue_id, 404)
    rows = state.db.get_events(list(original.get("event_ids") or []))
    if not rows:
        raise ApiError("E_INVALID_PAYLOAD", "线索缺少可重跑的原始事件", 400)
    row = rows[0]
    event = _event_from_row(row)
    transcript = _transcript_from_raw(row.get("payload"))
    audio_path = resolve_audio_path(
        state.config.media.root, str((event.get("audio") or {}).get("clip_ref") or "")
    )
    clue = state.pipeline.run(event, transcript=transcript, audio_path=audio_path)
    if clue:
        state.db.add_ledger(
            clue["clue_id"],
            clue["level"],
            "escalated",
            "analyze",
            "重跑研判，原线索 %s" % body.clue_id,
        )
        _publish_clue(state, clue)
    return ok(clue)


@app.get("/v1/clues")
def list_clues(
    request: Request,
    level: Optional[int] = Query(default=None, ge=1, le=3),
    status: Optional[str] = Query(default=None),
    from_ms: Optional[int] = Query(default=None, alias="from"),
    to_ms: Optional[int] = Query(default=None, alias="to"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    state = _state(request)
    if status is not None and status not in CLUE_STATUSES:
        raise ApiError("E_INVALID_PAYLOAD", "invalid status: %s" % status, 400)
    items = state.db.list_clues(
        level=level, status=status, start_ms=from_ms, end_ms=to_ms, limit=limit, offset=offset
    )
    user = _current_user(request)
    if user.get("room_scope"):
        items = [item for item in items if _visible_clue(item, user)]
    total = state.db.count_clues(level=level, status=status, start_ms=from_ms, end_ms=to_ms)
    return ok({"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset})


@app.get("/v1/clues/{clue_id}")
def get_clue(request: Request, clue_id: str) -> JSONResponse:
    state = _state(request)
    clue = state.db.get_clue(clue_id)
    if clue is None:
        raise ApiError("E_CLUE_NOT_FOUND", "线索不存在: %s" % clue_id, 404)
    if not _visible_clue(clue, _current_user(request)):
        raise ApiError("E_FORBIDDEN", "该线索不在当前账号的监区范围内", 403)
    return ok(clue)


@app.post("/v1/clues/{clue_id}/review")
def review_clue(request: Request, clue_id: str, body: ReviewIn) -> JSONResponse:
    state = _state(request)
    existing = state.db.get_clue(clue_id)
    if existing is None:
        raise ApiError("E_CLUE_NOT_FOUND", "线索不存在: %s" % clue_id, 404)
    if not _visible_clue(existing, _current_user(request)):
        raise ApiError("E_FORBIDDEN", "该线索不在当前账号的监区范围内", 403)
    status = body.status
    if status is None:
        status = "dismissed" if ("排除" in body.result or "误报" in body.result) else "closed"
    updated = state.db.review_clue(
        clue_id,
        result=body.result,
        reviewed_by=body.reviewed_by,
        status=status,
        note=body.note,
    )
    state.bus.publish(
        "clue.updated",
        {"clue_id": clue_id, "status": updated["status"], "level": updated["level"]},
    )
    return ok(updated)


@app.get("/v1/evidence/{clip_ref:path}")
def get_evidence(request: Request, clip_ref: str) -> FileResponse:
    state = _state(request)
    path = resolve_audio_path(state.config.media.root, clip_ref)
    if not path:
        raise ApiError("E_CLIP_NOT_FOUND", "证据切片不存在或已过期: %s" % clip_ref, 404)
    suffix = pathlib.Path(path).suffix.lower()
    media_type = "audio/wav" if suffix == ".wav" else "audio/mpeg" if suffix == ".mp3" else "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=pathlib.Path(path).name)


@app.get("/v1/ledger")
def list_ledger(
    request: Request,
    level: Optional[int] = Query(default=None, ge=1, le=3),
    from_ms: Optional[int] = Query(default=None, alias="from"),
    to_ms: Optional[int] = Query(default=None, alias="to"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    state = _state(request)
    items = state.db.list_ledger(
        limit=limit, offset=offset, level=level, start_ms=from_ms, end_ms=to_ms
    )
    return ok({"items": items, "count": len(items), "limit": limit, "offset": offset})


def _slang_entries_from_rules(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """从 rules 表取生效的黑话词条（权威来源）。没有下发过规则时返回空列表。"""
    for item in items:
        if item.get("kind") != "slang" or not item.get("active"):
            continue
        content = item.get("content")
        entries = content.get("entries") if isinstance(content, dict) else content
        if isinstance(entries, list):
            return [x for x in entries if isinstance(x, dict)]
        return []
    return []


@app.get("/v1/rules")
def get_rules(request: Request) -> JSONResponse:
    state = _state(request)
    items = state.db.list_rules()
    active: Dict[str, Any] = {}
    for item in items:
        if item.get("active") and item["kind"] not in active:
            active[item["kind"]] = item
    # 当前生效的黑话词条：**以 rules 表为权威来源**（民警录入的词在那里），
    # 索引里的词条只作回退。这样模型/索引异常时不会读不到已落库的词，
    # 也就不会出现「前端把旧索引整包提交、覆盖掉刚写进库的词条」。
    slang_entries: List[Dict[str, Any]] = _slang_entries_from_rules(items)
    if not slang_entries:
        try:
            slang_entries = [dict(item) for item in state.pipeline.vector.entries]
        except Exception as exc:  # 模型/索引不可用时不影响规则查询
            logger.warning("读取当前黑话词条失败: %s", exc)
    return ok(
        {
            "active": active,
            "items": items,
            "hard_rules": grading.HARD_RULES,
            "danger_patterns": {key: list(value) for key, value in grading.DANGER_PATTERNS.items()},
            "slang_entries": slang_entries,
        }
    )


def _is_loopback(request: Request) -> bool:
    """判断请求是否来自本机回环地址（看板与服务同机部署）。"""
    client = getattr(request, "client", None)
    host = str(getattr(client, "host", "") or "")
    if not host:
        return False
    if host in ("localhost", "::1"):
        return True
    return host.startswith("127.") or host.startswith("::ffff:127.")


@app.post("/v1/rules")
def publish_rules(request: Request, body: RulesIn) -> JSONResponse:
    """发布词库/阈值版本；写接口默认只允许本机调用，避免局域网任意改写词库。"""
    state = _state(request)
    allow_remote = bool(getattr(getattr(state.config, "server", None), "allow_remote_rules", False))
    if not allow_remote and not _is_loopback(request):
        raise ApiError(
            "E_FORBIDDEN",
            "规则写接口仅允许中心本机调用（看板与服务同机）；如需远程写入请走 SSH 隧道",
            403,
        )
    published = state.db.publish_rules(
        version=body.version,
        kind=body.kind,
        content=body.content,
        note=body.note,
        activate=body.activate,
    )
    # 写库与重建索引不是原子操作：把索引结果回传，前端据此提示，
    # 避免「库里有、索引没有」时界面仍显示成功、下一条提交又把新词覆盖掉。
    index_rebuilt: Optional[bool] = None
    index_error = ""
    if body.kind == "slang" and body.activate:
        entries: Optional[List[Dict[str, Any]]] = None
        if isinstance(body.content, dict):
            raw_entries = body.content.get("entries")
            entries = raw_entries if isinstance(raw_entries, list) else None
        elif isinstance(body.content, list):
            entries = body.content
        if entries:
            try:
                state.pipeline.vector.reload(entries)
                index_rebuilt = True
            except Exception as exc:  # 模型缺失时仍保留规则，下次启动再建索引
                index_rebuilt = False
                index_error = str(exc)[:200]
                logger.warning("黑话词库热更新后重建索引失败（规则已存库）: %s", exc)
                state.db.add_audit(
                    "rules", "slang.index_failed", body.version, {"error": index_error}
                )
    if index_rebuilt is not None:
        published = dict(published)
        published["index_rebuilt"] = index_rebuilt
        if not index_rebuilt:
            published["index_error"] = index_error
    return ok(published)


# ---------- 分级推送（WS） ----------


@app.post("/v1/staff")
def upsert_staff(request: Request, body: StaffIn) -> JSONResponse:
    """新增或更新人员（角色、联系方式、在岗状态）。"""
    state = _state(request)
    record = state.db.add_or_update_staff(
        body.staff_id, body.name, body.role, phone=body.phone, on_duty=body.on_duty
    )
    state.db.add_audit(
        "api",
        "staff.upsert",
        body.staff_id,
        {"role": body.role, "on_duty": bool(body.on_duty), "phone": body.phone},
    )
    return ok(record)


@app.get("/v1/staff")
def list_staff(
    request: Request,
    role: Optional[str] = Query(default=None),
    on_duty: Optional[bool] = Query(default=None),
) -> JSONResponse:
    """人员列表与在岗状态。"""
    state = _state(request)
    items = state.db.list_staff(role=role, on_duty=on_duty)
    return ok({"items": items, "count": len(items)})


@app.post("/v1/devices/register")
def register_device(request: Request, body: DeviceRegisterIn) -> JSONResponse:
    """App 注册设备，返回 WS 连接用的推送令牌。

    登录态必须用本人 staff_id（防止冒领他人推送）；服务令牌（边缘/脚本）保留手填能力。
    """
    state = _state(request)
    user = _current_user(request)
    login_staff = str(user.get("staff_id") or "")
    requested = str(body.staff_id or "").strip()
    if login_staff:
        if requested and requested != login_staff:
            raise ApiError("E_FORBIDDEN", "不能为他人注册设备", 403)
        requested = login_staff
    if not requested:
        raise ApiError("E_INVALID_PAYLOAD", "staff_id 不能为空", 400)
    if state.db.get_staff(requested) is None:
        raise ApiError("E_INVALID_PAYLOAD", "未登记人员: %s" % requested, 400)
    record = state.db.register_device(requested, body.platform, body.device_name)
    state.db.add_audit(
        "api",
        "device.register",
        record["device_id"],
        {"staff_id": requested, "platform": body.platform, "device_name": body.device_name},
    )
    return ok(record)


@app.get("/v1/push/pending")
def list_pending_pushes(
    request: Request, staff_id: Optional[str] = Query(default=None)
) -> JSONResponse:
    """拉取未签收推送（断线重连补偿）。"""
    state = _state(request)
    user = _current_user(request)
    if user.get("staff_id"):
        staff_id = str(user["staff_id"])
    items = state.db.list_pending_pushes(staff_id=staff_id)
    return ok({"items": items, "count": len(items)})


@app.get("/v1/push")
def list_pushes(
    request: Request,
    clue_id: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    level: Optional[int] = Query(default=None, ge=1, le=3),
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    """列出推送记录（按线索/状态/级别），供看板展示「推送与签收」链路。"""
    state = _state(request)
    items = state.db.list_pushes(status=status, level=level, clue_id=clue_id, limit=limit)
    return ok({"items": items, "count": len(items)})


@app.get("/v1/push/stats")
def push_stats(request: Request) -> JSONResponse:
    """各角色待签收/升级数、在线连接数与推送开关。"""
    state = _state(request)
    data = state.db.push_stats()
    data["connections"] = state.push.hub.connection_count()
    data["enabled"] = bool(getattr(state.config.push, "enabled", True))
    return ok(data)


@app.post("/v1/push/{push_id}/ack")
def ack_push(request: Request, push_id: str, body: PushAckIn) -> JSONResponse:
    """签收或忽略一条推送；仅目标角色在岗人员（或兜底 L1 的指挥中心）可签收。"""
    state = _state(request)
    # 登录用户优先：看板/App 签收时用登录账号映射的 staff_id，避免「不是我签的」
    user = _current_user(request)
    staff_id = str(user.get("staff_id") or body.staff_id or "")
    staff = state.db.get_staff(staff_id)
    if staff is None:
        raise ApiError("E_INVALID_PAYLOAD", "未登记人员: %s" % staff_id, 400)
    push = state.db.get_push(push_id)
    if push is None:
        raise ApiError("E_PUSH_NOT_FOUND", "推送不存在: %s" % push_id, 404)
    if not ack_allowed(push, staff):
        state.db.add_audit(
            "api",
            "push.ack_denied",
            push_id,
            {
                "staff_id": staff_id,
                "role": staff.get("role"),
                "on_duty": bool(staff.get("on_duty")),
                "target": push.get("target"),
                "level": push.get("level"),
            },
        )
        raise ApiError(
            "E_NOT_TARGET",
            "签收人被拒绝：%s（%s）不属于推送目标角色 %s"
            % (body.staff_id, staff.get("role"), push.get("target")),
            403,
        )
    try:
        record = state.db.ack_push(push_id, body.staff_id, body.action, body.note)
    except KeyError:
        raise ApiError("E_PUSH_NOT_FOUND", "推送不存在: %s" % push_id, 404)
    state.db.add_audit(
        "api",
        "push.ack",
        push_id,
        {"staff_id": body.staff_id, "action": body.action, "note": body.note},
    )
    return ok(record)


@app.websocket("/v1/push/stream")
async def push_stream(websocket: WebSocket, token: str = Query(default="")) -> None:
    """WebSocket 长连接推送；token 校验失败直接 close(4401)，不经过 HTTP 异常包装。"""
    state = _state(websocket)
    try:
        device = state.db.get_device_by_token(token.strip()) if token else None
    except Exception as exc:
        logger.warning("推送令牌校验异常: %s", exc)
        device = None
    if device is None:
        # ASGI 在 accept 之前无法回传自定义关闭码（会退化成 HTTP 403），
        # 因此先 accept 再用 4401 关闭，客户端才能识别“令牌无效”。
        await websocket.accept()
        await websocket.close(code=4401)
        return
    staff_id = str(device.get("staff_id") or "")
    await websocket.accept()
    await state.push.hub.connect(staff_id, websocket)
    try:
        # 演示口径：连上只推新消息，默认不补发历史未签收（push.replay_on_connect=false）。
        # send_pending 保留给手动补发/测试用，补发异常也不影响后续消息接收。
        if replay_on_connect(state.config):
            try:
                await state.push.send_pending(websocket, staff_id)
            except Exception as exc:
                logger.warning("历史未签收补发失败 staff=%s: %s", staff_id, exc)
        else:
            logger.info(
                "跳过历史未签收补发（push.replay_on_connect=false）staff=%s", staff_id
            )
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        logger.info("WS 客户端断开 staff=%s", staff_id)
    except Exception as exc:
        logger.warning("推送连接异常 staff=%s: %s", staff_id, exc)
    finally:
        await state.push.hub.disconnect(staff_id, websocket)


@app.get("/v1/stream")
async def stream(request: Request) -> StreamingResponse:
    state = _state(request)
    queue = state.bus.subscribe()
    heartbeat = max(5, int(state.config.server.stream_heartbeat_s))

    async def generator():
        try:
            yield "retry: 3000\n\n"
            yield "event: system.status\ndata: %s\n\n" % json.dumps(
                state.status_payload(), ensure_ascii=False, separators=(",", ":")
            )
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=heartbeat)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                yield payload
        finally:
            state.bus.unsubscribe(queue)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
