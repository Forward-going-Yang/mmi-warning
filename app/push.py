"""分级推送（WebSocket 方案）：角色路由、在岗过滤、连接管理、签收补偿与超时升级。

权威设计见 docs/push-design.md §3~§6：
- L1 -> 当班值班民警 duty_officer + 带班领导 shift_leader（必须签收，60s 未签收升级）
- L2 -> 当班值班民警 duty_officer（静默，不需签收）
- L3 -> 不推送
专项覆盖：evidence 含防拆 -> 追加 maintenance；仅有体征异常且无语音 -> 追加 medical；
同一节点 5 分钟内 L1 >= 3 -> 强制追加 shift_leader。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from app.db import Database, now_ms

logger = logging.getLogger(__name__)

ROLE_DUTY = "duty_officer"
ROLE_SHIFT_LEADER = "shift_leader"
ROLE_COMMAND = "command_center"
ROLE_MEDICAL = "medical"
ROLE_MAINTENANCE = "maintenance"

# 设计 §5 staff.role 的全部取值；新增角色只需在这里登记。
ROLES = (
    ROLE_DUTY,
    ROLE_SHIFT_LEADER,
    ROLE_COMMAND,
    ROLE_MEDICAL,
    ROLE_MAINTENANCE,
)

# 设计 §3 的分级路由矩阵（默认值，可被 config.push.routes 覆盖）。
# 2026-11-29 演示模式：只有一个身份（值班民警），L1 才推送；L2 留档不推；L3 不推。
DEFAULT_ROUTES: Dict[int, List[str]] = {
    1: [ROLE_DUTY],
    2: [],
    3: [],
}
# 是否需要签收；L2 不强制签收（ack_deadline_ms = 0）。
NEED_ACK: Dict[int, bool] = {1: True, 2: False}
ACK_DEADLINE_MS: Dict[int, int] = {1: 60000, 2: 0}
# 未签收升级链（设计 §3/§4）：60s -> 带班领导，再 120s -> 指挥中心，再 120s -> expired。
ESCALATE_LEADER = ROLE_SHIFT_LEADER
ESCALATE_CENTER = ROLE_COMMAND
# 同节点群体事件判定窗口与阈值（设计 §3 专项路由）。
GROUP_EVENT_WINDOW_MS = 5 * 60 * 1000
GROUP_EVENT_L1_THRESHOLD = 3
# 后台升级扫描周期（秒），无需 APScheduler。
SCAN_INTERVAL_S = 2.0

SUMMARY_LIMIT = 120
EVIDENCE_BRIEF_LIMIT = 60
EVIDENCE_BRIEF_MAX = 5

RISK_SUMMARY = {
    "suicide": "疑似自杀风险，需立即复核",
    "self_harm": "疑似自伤风险，需立即复核",
    "assault": "疑似伤人风险，需立即复核",
    "danger": "疑似危险，需立即复核",
    "escape": "疑似越狱风险，需立即复核",
    "contraband": "疑似违禁品风险，需立即复核",
    "collusion": "疑似串供风险，需立即复核",
    "none": "风险方向待判，需人工复核",
}


def push_enabled(config: Any) -> bool:
    """读取 config.push.enabled，缺省按开启处理。"""
    return bool(getattr(getattr(config, "push", None), "enabled", True))


def _push_config(config: Any) -> Any:
    return getattr(config, "push", None)


def replay_on_connect(config: Any) -> bool:
    """WS 建连后是否补发历史未签收推送；缺省 False（演示口径：只推新消息）。"""
    return bool(getattr(_push_config(config), "replay_on_connect", False))


def normalized_routes(config: Any) -> Dict[int, List[str]]:
    """把 config.push.routes 的覆盖项合并进默认路由矩阵，非法项忽略，L3 恒为空。"""
    routes: Dict[int, List[str]] = {level: list(roles) for level, roles in DEFAULT_ROUTES.items()}
    raw = getattr(_push_config(config), "routes", None) or {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            try:
                level = int(key)
            except (TypeError, ValueError):
                continue
            if level not in (1, 2, 3):
                continue
            candidates = [value] if isinstance(value, str) else value
            if not isinstance(candidates, (list, tuple, set)):
                continue
            selected: List[str] = []
            for role in candidates:
                name = str(role or "").strip()
                if name in ROLES and name not in selected:
                    selected.append(name)
            routes[level] = selected
    routes[3] = []  # L3 只做统计，永不推送
    return routes


def ack_deadline_ms(level: int) -> int:
    """按级别返回签收时限毫秒（L1 60s，L2 0 表示不需签收）。"""
    return int(ACK_DEADLINE_MS.get(int(level), 0))


def need_ack(level: int) -> bool:
    """按级别判断是否需要签收。"""
    return bool(NEED_ACK.get(int(level), False))


def ack_allowed(push: Dict[str, Any], staff: Dict[str, Any]) -> bool:
    """判断签收人是否有权签收该推送：目标角色在岗人员，或指挥中心兜底任意 L1。"""
    if not push or not staff:
        return False
    role = str(staff.get("role") or "")
    target = str(push.get("target") or "")
    level = int(push.get("level") or 3)
    if role == ROLE_COMMAND and level == 1:
        return True
    if target in ROLES:
        return role == target and bool(staff.get("on_duty"))
    return str(staff.get("staff_id") or "") == target


def build_message(
    push_id: str,
    clue: Dict[str, Any],
    level: int,
    need_ack_override: Optional[bool] = None,
    deadline_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """按设计 §6 的 JSON 结构构造推送消息。"""
    level = int(level)
    return {
        "type": "clue.push",
        "push_id": str(push_id),
        "level": level,
        "need_ack": need_ack(level) if need_ack_override is None else bool(need_ack_override),
        "clue": {
            "clue_id": clue.get("clue_id"),
            "risk_dir": clue.get("risk_dir"),
            "confidence": clue.get("confidence"),
            "room": clue.get("room"),
            # 位置：优先房间名，App 详情页在 room 为空时回退显示 node_id
            "node_id": clue.get("node_id"),
            "ts": int(clue.get("ts") or now_ms()),
            "summary": summary_text(clue),
            "evidence_brief": evidence_brief(clue),
        },
        "ack_deadline_ms": ack_deadline_ms(level) if deadline_ms is None else int(deadline_ms),
    }


def summary_text(clue: Dict[str, Any]) -> str:
    """生成不超过 120 字的消息摘要（与设计 §6 示例一致的一句话风险提示）。"""
    direction = str(clue.get("risk_dir") or "none")
    base = RISK_SUMMARY.get(direction, RISK_SUMMARY["none"])
    return base[:SUMMARY_LIMIT]


def evidence_brief(clue: Dict[str, Any]) -> List[str]:
    """提取推送用证据摘要（最多 5 条、每条 60 字，不带原始音频）。"""
    brief: List[str] = []
    for item in clue.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("proposition") or "").strip()
        if text:
            brief.append(text[:EVIDENCE_BRIEF_LIMIT])
        if len(brief) >= EVIDENCE_BRIEF_MAX:
            break
    return brief


def evidence_has_tamper(evidence: Sequence[Dict[str, Any]]) -> bool:
    """判断证据里是否包含防拆/设备故障线索。"""
    for item in evidence:
        text = "%s %s" % (item.get("etype") or "", item.get("proposition") or "")
        if "tamper" in text.lower() or "防拆" in text:
            return True
    return False


def physiology_without_voice(evidence: Sequence[Dict[str, Any]]) -> bool:
    """判断是否只有体征异常证据、完全没有语音/文本证据。"""
    modalities = {str(item.get("modality") or "") for item in evidence}
    return "physiology" in modalities and "text" not in modalities


def special_targets(level: int, clue: Dict[str, Any], db: Database) -> List[str]:
    """计算专项路由追加对象（防拆->维护、体征无语音->医护、同节点 L1 密集->带班领导）。"""
    extra: List[str] = []
    evidence = [item for item in (clue.get("evidence") or []) if isinstance(item, dict)]
    if evidence_has_tamper(evidence):
        extra.append(ROLE_MAINTENANCE)
    if physiology_without_voice(evidence):
        extra.append(ROLE_MEDICAL)
    node_id = str(clue.get("node_id") or "")
    if node_id and int(level) in (1, 2):
        recent = db.count_recent_l1(node_id, GROUP_EVENT_WINDOW_MS)
        if recent >= GROUP_EVENT_L1_THRESHOLD:
            extra.append(ROLE_SHIFT_LEADER)
            logger.warning(
                "节点 %s 5 分钟内 L1 线索 %d 条，疑似群体事件，强制追加带班领导", node_id, recent
            )
    return extra


def resolve_targets(config: Any, level: int, clue: Dict[str, Any], db: Database) -> List[str]:
    """按级别、专项条件与在岗情况计算目标角色列表（去重保序，L3 返回空）。"""
    level = int(level)
    if level not in (1, 2):
        return []
    targets: List[str] = list(normalized_routes(config).get(level) or [])
    if not bool(getattr(_push_config(config), "escalation_enabled", True)):
        # 演示模式：单一身份，不追加专项路由
        return targets
    for role in special_targets(level, clue, db):
        if role not in targets:
            targets.append(role)
    return targets


class WebSocketHub:
    """按 staff_id 维护 WebSocket 长连接，发送失败时清理死连接。"""

    def __init__(self) -> None:
        self._connections: Dict[str, Set[Any]] = {}
        self._lock = threading.Lock()
        self._send_lock: Optional[asyncio.Lock] = None

    def _lock_for_send(self) -> asyncio.Lock:
        if self._send_lock is None:  # 惰性创建，避免在无事件循环的上下文构造 asyncio 原语
            self._send_lock = asyncio.Lock()
        return self._send_lock

    async def connect(self, staff_id: str, websocket: Any) -> None:
        """登记一条新的 WebSocket 连接。"""
        with self._lock:
            self._connections.setdefault(str(staff_id), set()).add(websocket)
        logger.info(
            "WS 连接建立 staff=%s 在线连接数=%d", staff_id, self.connection_count()
        )

    async def disconnect(self, staff_id: str, websocket: Any) -> None:
        """移除一条 WebSocket 连接（幂等）。"""
        key = str(staff_id)
        with self._lock:
            items = self._connections.get(key)
            if items is not None:
                items.discard(websocket)
                if not items:
                    self._connections.pop(key, None)
        logger.info("WS 连接关闭 staff=%s 在线连接数=%d", key, self.connection_count())

    def connection_count(self) -> int:
        """当前活跃连接总数。"""
        with self._lock:
            return sum(len(items) for items in self._connections.values())

    def staff_ids(self) -> List[str]:
        """当前已建立连接的 staff_id 列表。"""
        with self._lock:
            return list(self._connections)

    @staticmethod
    def _dumps(message: Dict[str, Any]) -> str:
        return json.dumps(message, ensure_ascii=False, separators=(",", ":"))

    async def send(self, staff_ids: Iterable[str], message: Dict[str, Any]) -> int:
        """向指定人员的全部连接发送消息，返回成功条数并清理发送失败的连接。"""
        payload = self._dumps(message)
        async with self._lock_for_send():
            sent = 0
            dead: List[Any] = []
            for staff_id in staff_ids:
                key = str(staff_id)
                with self._lock:
                    targets = list(self._connections.get(key, ()))
                for websocket in targets:
                    try:
                        await websocket.send_text(payload)
                        sent += 1
                    except Exception as exc:
                        logger.warning("WS 发送失败，清理死连接 staff=%s: %s", key, exc)
                        dead.append((key, websocket))
            for key, websocket in dead:
                await self.disconnect(key, websocket)
                try:
                    await websocket.close(code=1011)
                except Exception:
                    pass
            return sent

    async def send_one(self, websocket: Any, message: Dict[str, Any]) -> bool:
        """向单条连接发送一条消息，失败返回 False。"""
        try:
            await websocket.send_text(self._dumps(message))
            return True
        except Exception as exc:
            logger.warning("WS 单连接发送失败: %s", exc)
            return False


class PushService:
    """推送编排：路由落库、WS 投递、重连补偿与 L1 超时升级。"""

    def __init__(
        self, config: Any, db: Database, hub: Optional[WebSocketHub] = None
    ) -> None:
        self.config = config
        self.db = db
        self.hub = hub or WebSocketHub()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._id_lock = threading.Lock()
        self._futures: Set[Any] = set()
        self._center_warned: Set[str] = set()  # 已经告警过“指挥中心无人在岗”的线索，避免日志刷屏
        self._demo_route_warned: Set[int] = set()  # 已经告警过“演示口径 L2 不推送”的级别

    # ---------- 生命周期 ----------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定 FastAPI 事件循环，供同步线程调度 WS 投递。"""
        self._loop = loop

    async def start(self) -> None:
        """启动后台升级扫描任务（push.enabled=false 时不启动）。"""
        if not push_enabled(self.config):
            logger.info("push.enabled=false，分级推送与升级定时器均不启动")
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._escalation_loop(), name="push-escalation")
        routes = normalized_routes(self.config)
        # 演示口径：L2 只留档不推手机。若配置里给 L2 配了目标，启动时明确提示该配置不生效。
        for level in (2, 3):
            if routes.get(level):
                logger.warning(
                    "config.push.routes 为 L%d 配置了目标 %s，但演示口径 L2 只留档不推送，已忽略",
                    level, ",".join(routes[level]),
                )
        logger.info(
            "分级推送启动 routes=%s l1_ack_timeout_s=%s escalate_timeout_s=%s replay_on_connect=%s",
            routes,
            getattr(_push_config(self.config), "l1_ack_timeout_s", 60),
            getattr(_push_config(self.config), "escalate_timeout_s", 120),
            replay_on_connect(self.config),
        )

    async def stop(self) -> None:
        """停止后台升级扫描任务（幂等）。"""
        self._stop.set()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # pragma: no cover - 任务自身异常在循环内已记录
            logger.warning("升级扫描任务退出异常: %s", exc)

    # ---------- 线索触发 ----------

    def notify_clue(self, clue: Dict[str, Any]) -> List[Dict[str, Any]]:
        """线索落库后触发分级推送；内部吞掉所有异常，绝不阻断线索生成。"""
        try:
            return self._notify(clue)
        except Exception as exc:
            logger.exception("分级推送分发失败（不影响线索生成）: %s", exc)
            return []

    def _notify(self, clue: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not push_enabled(self.config):
            return []
        if not clue or not clue.get("clue_id"):
            return []
        level = int(clue.get("level") or 3)
        # 演示口径兜底：L2/L3 只留档不推手机。默认路由矩阵里 L2/L3 本就是空的，
        # 这里再显式拦一道，确保 config.push.routes 误配 L2 也不会把预警推到手机。
        if level != 1:
            configured = normalized_routes(self.config).get(level) or []
            if not configured:
                logger.debug(
                    "线索 %s 级别 L%d 路由为空，按演示口径只留档不推送",
                    clue.get("clue_id"), level,
                )
            elif level not in self._demo_route_warned:
                self._demo_route_warned.add(level)
                logger.warning(
                    "config.push.routes 为 L%d 配置了目标 %s，但演示口径 L2 只留档不推送，已忽略",
                    level, ",".join(configured),
                )
            return []
        targets = resolve_targets(self.config, level, clue, self.db)
        if not targets:
            logger.info("线索 %s 级别 L%d 无需推送", clue.get("clue_id"), level)
            return []
        created: List[Dict[str, Any]] = []
        for role in targets:
            try:
                created.extend(self._dispatch_role(clue, level, role))
            except Exception as exc:
                logger.exception(
                    "推送角色 %s 失败 clue=%s: %s", role, clue.get("clue_id"), exc
                )
        return created

    # ---------- 落库 + 投递 ----------

    def _dispatch_role(
        self,
        clue: Dict[str, Any],
        level: int,
        role: str,
        message: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """给一个目标角色落库并投递一条推送（无人在岗时降级并记审计）。"""
        # 幂等：同一条线索对同一角色只落一行。跨阈值那次如果没推出去（无人在岗/
        # 事件循环未绑定），重放/重试时不会因为"已经跨过阈值"而永远补不上。
        if self.db.has_push(str(clue.get("clue_id")), role):
            return []
        staff_list = self.db.list_staff(role=role, on_duty=True)
        degraded = False
        if not staff_list:
            self.db.add_audit(
                "push",
                "no_one_on_duty",
                role,
                {
                    "clue_id": clue.get("clue_id"),
                    "level": int(level),
                    "role": role,
                    "ts": now_ms(),
                },
            )
            logger.warning(
                "角色 %s 无人在岗，降级推送给该角色任意人 clue=%s", role, clue.get("clue_id")
            )
            degraded = True
            staff_list = self.db.list_staff(role=role)
        staff_ids = [str(item.get("staff_id")) for item in staff_list]
        if not staff_ids:
            # 没有任何人员也照样落一条 pending：大屏/APK 重连后能看到，值班员到岗后可直接签收。
            # 以前这里直接 return []，结果是"线索有、推送表没有、现场什么都没看到"。
            logger.warning(
                "角色 %s 没有任何人员，仍落 pending 推送 clue=%s", role, clue.get("clue_id")
            )
        with self._id_lock:
            push_id = self.db.next_push_id()
            if message is None:
                payload = build_message(push_id, clue, level)
            else:
                payload = dict(message)
                payload["push_id"] = push_id
            record = self.db.create_push(
                clue_id=str(clue.get("clue_id")),
                level=int(level),
                target=role,
                payload=payload,
                push_id=push_id,
            )
        self.db.add_audit(
            "push",
            "push.created",
            record["push_id"],
            {
                "clue_id": record["clue_id"],
                "level": int(level),
                "target": role,
                "degraded": degraded,
                "staff_ids": staff_ids,
            },
        )
        self._schedule(self._deliver(record["push_id"], payload, staff_ids, role, degraded))
        return [
            {
                "push_id": record["push_id"],
                "clue_id": record["clue_id"],
                "level": int(level),
                "target": role,
                "degraded": degraded,
                "staff_ids": staff_ids,
                "message": payload,
            }
        ]

    async def _deliver(
        self,
        push_id: str,
        payload: Dict[str, Any],
        staff_ids: List[str],
        role: str,
        degraded: bool,
    ) -> None:
        """把一条推送投递给目标人员的全部在线连接。"""
        try:
            sent = await self.hub.send(staff_ids, payload)
        except Exception as exc:
            logger.exception("推送投递异常 push=%s: %s", push_id, exc)
            return
        if sent > 0:
            logger.info(
                "推送投递完成 push=%s target=%s staff=%s 连接数=%d degraded=%s",
                push_id, role, ",".join(staff_ids), sent, degraded,
            )
        else:
            logger.warning(
                "推送无人接收 push=%s target=%s staff=%s（离线，等待重连补偿）",
                push_id, role, ",".join(staff_ids),
            )

    def _schedule(self, coro: Any) -> None:
        """把协程调度到 FastAPI 事件循环执行（同步调用方不阻塞）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.warning("事件循环未绑定，跳过本次 WS 投递（推送已落库，可重连补偿）")
            coro.close()
            return
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as exc:
            logger.warning("WS 投递调度失败: %s", exc)
            coro.close()
            return
        self._futures.add(future)

        def _done(item: Any) -> None:
            self._futures.discard(item)
            try:
                item.result()
            except Exception as exc:  # pragma: no cover - _deliver 已兜底
                logger.warning("WS 后台投递异常: %s", exc)

        future.add_done_callback(_done)

    async def send_pending(self, websocket: Any, staff_id: str) -> int:
        """连接建立后补发该人员未签收的推送（断线重连补偿）。"""
        sent = 0
        for record in reversed(self.db.list_pending_pushes(staff_id=staff_id)):
            payload = record.get("payload") or {}
            if isinstance(payload, dict) and payload.get("type") == "clue.push":
                if await self.hub.send_one(websocket, payload):
                    sent += 1
        if sent:
            logger.info("重连补偿补发 %d 条未签收推送给 %s", sent, staff_id)
        return sent

    # ---------- 升级 ----------

    async def _escalation_loop(self) -> None:
        """后台任务：周期性扫描 L1 未签收推送并执行升级/过期。"""
        while True:
            try:
                self._scan_escalations()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("推送升级扫描失败: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=SCAN_INTERVAL_S)
                return  # stop 已置位
            except asyncio.TimeoutError:
                continue

    def _escalated_message(self, payload: Dict[str, Any], target: str) -> Dict[str, Any]:
        """基于原推送内容构造升级消息（保留线索摘要，标明升级目标）。"""
        message = dict(payload) if isinstance(payload, dict) else {}
        message["type"] = "clue.push"
        message["need_ack"] = True
        message["escalated"] = True
        message["escalated_to"] = str(target)
        message["ack_deadline_ms"] = ack_deadline_ms(1)
        return message

    def _clue_for_escalation(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """取升级所需线索数据，线索行缺失时退化为推送中保存的内容。"""
        clue = self.db.get_clue(str(record.get("clue_id") or ""))
        if clue is not None:
            return clue
        logger.warning("线索不存在，改用推送中保存的内容升级 clue=%s", record.get("clue_id"))
        return {"clue_id": record.get("clue_id"), "level": 1, "evidence": []}

    def _has_target_push(self, clue_id: str, target: str) -> bool:
        """判断某线索是否已有指定目标的推送记录，用于升级去重。"""
        if not clue_id:
            return False
        return any(
            str(row.get("target")) == str(target)
            for row in self.db.list_pushes(clue_id=clue_id)
        )

    def _scan_escalations(self) -> None:
        """执行一次升级链扫描：L1 60s 未签收升级带班领导，再 120s 升级指挥中心，再 120s 标记 expired。"""
        push_conf = _push_config(self.config)
        if not bool(getattr(push_conf, "escalation_enabled", True)):
            return  # 演示模式：单一身份，不做超时升级
        stage1_ms = int(round(float(getattr(push_conf, "l1_ack_timeout_s", 60)) * 1000))
        stage_gap_ms = int(round(float(getattr(push_conf, "escalate_timeout_s", 120)) * 1000))
        moment = now_ms()

        # 阶段 1：60s 未签收 -> 升级带班领导（已在领导/指挥中心手里的只标记状态，避免重复派单）
        for record in self.db.list_pushes(status="pending", level=1):
            created_at = int(record.get("created_at") or 0)
            waited = moment - created_at
            if waited < stage1_ms:
                continue
            push_id = str(record.get("push_id"))
            target = str(record.get("target") or "")
            # 指挥中心是升级链末端，不应再被标记为「已升级」，否则看板会误显示
            if target == ESCALATE_CENTER:
                continue
            self.db.update_push_status(push_id, "escalated", escalated=True)
            self.db.add_audit(
                "push",
                "push.escalate",
                push_id,
                {
                    "clue_id": record.get("clue_id"),
                    "level": 1,
                    "stage": 1,
                    "from": target,
                    "to": ESCALATE_LEADER,
                    "waited_ms": waited,
                },
            )
            logger.warning(
                "L1 推送 %d 秒未签收，升级带班领导 push=%s target=%s",
                waited // 1000, push_id, target,
            )
            if target in (ESCALATE_LEADER, ESCALATE_CENTER):
                continue
            clue = self._clue_for_escalation(record)
            for item in self._dispatch_role(
                clue,
                1,
                ESCALATE_LEADER,
                message=self._escalated_message(record.get("payload") or {}, ESCALATE_LEADER),
            ):
                self.db.add_audit(
                    "push",
                    "push.escalated_new",
                    item["push_id"],
                    {"from": push_id, "target": ESCALATE_LEADER, "stage": 1},
                )

        # 阶段 2：升级带班领导后再 120s 未签收 -> 升级指挥中心（同一线索只补一条）
        for record in self.db.list_pushes(status="escalated", level=1):
            created_at = int(record.get("created_at") or 0)
            waited = moment - created_at
            if waited < stage1_ms + stage_gap_ms:
                continue
            target = str(record.get("target") or "")
            clue_id = str(record.get("clue_id") or "")
            if target == ESCALATE_CENTER:
                continue
            if self._has_target_push(clue_id, ESCALATE_CENTER):
                continue
            clue = self._clue_for_escalation(record)
            created = self._dispatch_role(
                clue,
                1,
                ESCALATE_CENTER,
                message=self._escalated_message(record.get("payload") or {}, ESCALATE_CENTER),
            )
            if not created and clue_id not in self._center_warned:
                self._center_warned.add(clue_id)
                logger.warning("指挥中心无人在岗，clue=%s 的升级链停在带班领导", clue_id)
            for item in created:
                self.db.add_audit(
                    "push",
                    "push.escalate_center",
                    item["push_id"],
                    {"from": record.get("push_id"), "target": ESCALATE_CENTER, "stage": 2},
                )

        # 阶段 3：指挥中心仍无人签收 -> expired
        for record in self.db.list_pushes(status="escalated", level=1):
            created_at = int(record.get("created_at") or 0)
            waited = moment - created_at
            if waited < stage1_ms + stage_gap_ms * 2:
                continue
            push_id = str(record.get("push_id"))
            self.db.update_push_status(push_id, "expired")
            self.db.add_audit(
                "push",
                "push.expired",
                push_id,
                {
                    "clue_id": record.get("clue_id"),
                    "level": 1,
                    "stage": 3,
                    "target": record.get("target"),
                    "waited_ms": waited,
                },
            )
            logger.error("L1 推送升级链末端仍无人签收，标记 expired push=%s", push_id)
