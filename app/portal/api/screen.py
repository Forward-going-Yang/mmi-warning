"""大屏接口（免登录，仅内网）：状态快照（ETag/304）+ SSE 变更通知 + 已读回执。

GET /api/screen/state 的 ETag 按"去掉 generated_at 的响应体 JSON"计算 sha1 前 16 位，
这样同一份数据重复轮询可以命中 304；generated_at 只用于前端展示取数时间。

2026-12-07（契约 §F）：新增 area_id / cell_id 过滤。左树点监区/监室时，先按
inmate.area_id / inmate.cell_id 取在押犯人集合，再过滤 messages / clues / stats 与
犯人人卡；不传两参数时行为与之前一致。仍保持免登录（与 /api/tree 相同）。

2026-12-08（提速）：新增 GET /api/screen/stream，用 httpx 异步流式代理中心
WSCF_CENTER_API 的 /v1/stream（浏览器不能直连 .142，由 portal 同源转发）。
- SSE 只作"变更通知"：上游命名事件统一改写为 screen.changed，数据仍走 state 接口；
- 可选 Last-Event-ID：优先取请求头，其次 ?last_event_id=，原样转发给上游；
- 连接/空闲读/单连接总时长均有限制，到达上限或上游断开就结束（前端自动重连）；
- 全程 async + httpx.AsyncClient 流式读取，不占线程池。

2026-12-15（消息流改造 R1–R5）：新增 GET /api/screen/messages，按
（ts DESC, message_id DESC）倒序做游标分页（before_ts + before_message_id），
并返回当前筛选范围 total 与 has_more，供大屏向下无限加载；/api/screen/state 语义不变。

2026-12-16（多风险 §1.1）：/api/screen/state 的 clues 原样透传 item.risk_dirs /
risk_labels（主方向在前；旧线索无 risk_dirs 时回退 [risk_dir]）；本模块只按
area/cell/inmate 过滤 items，不做字段裁剪或重写（序列化由 clues.clue_item 负责）。

2026-12-20（8502 极简改造合同 §2）：
- 消息列表（/state messages[]、/messages items[]）新增 audio_available /
  audio_duration_ms：LEFT JOIN LATERAL 关联 core.events(node_id, ts) 取一条非空 clip_ref
  与 duration_ms（同 ts 多事件不放大消息行；无事件消息保留）；
- GET /api/screen/messages/{message_id}/audio：免登录消息级音频，message -> events.clip_ref，
  回退 clue.audio_ref；复用 clues.fetch_edge_clip（边缘 -> 中心 evidence 回退）；
- GET /api/screen/messages?clue_id=：点卡相关消息（普通线索取 m.clue_id + event_ids；
  合并卡取 merged_from 事件 -> core.events -> (node_id, ts) -> message + event_ids，
  不再并 m.clue_id；去重排序；忽略 levels/before/area/cell/inmate；total=返回条数、
  has_more=false）。
"""

from __future__ import annotations
import asyncio
import os

import codecs
import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..errors import PortalError
from . import clues, common
from .common import (
    DAY_MS,
    MESSAGE_SELECT,
    VERDICT_SELECT,
    int_or_none,
    message_item,
    now_ms,
    verdict_item,
)

router = APIRouter(prefix="/screen", tags=["screen"])

logger = logging.getLogger(__name__)

# 大屏订阅用的统一变更事件名：上游命名事件（clue.created/alarm.triggered/...）
# 一到 portal 就改写成它，前端只借事件触发一次 state 拉取，不解析事件体。
SSE_CHANGE_EVENT = "screen.changed"
_SSE_CHANGE_LINE = "event: " + SSE_CHANGE_EVENT
# 与 config.CENTER_STREAM_PATH 保持一致（此处不 import config，方便单测桩）。
_CENTER_STREAM_PATH = "/v1/stream"

# ---------- 消息关联等级（R3） ----------
#
# 大屏消息的「关联等级」= 命中线索的等级，线索缺失时回退消息自身等级：
#   COALESCE(c.level, m.level)
# 只用于等级筛选与研判区/消息流联动，消息行不展示等级（不上行）。
# LEFT JOIN 的是主键 clue_id，不会放大行数，因此 count(*) 与列表可以共用同一份
# FROM/WHERE，保证「共 N 条」与向下分页口径完全一致。
_MESSAGE_CLUE_JOIN = " LEFT JOIN core.clues c ON c.clue_id = m.clue_id"
_LINK_LEVEL_SQL = "COALESCE(c.level, m.level) AS link_level"
#: 复核入口（2026-12-21 复核页合同 §1.3）：需要关联线索的 c.status / c.level（
#: 与 m.level 区分开，link_level 会回退消息等级，不能用来判断线索等级）以及
#: c.clue_id（判断 m.clue_id 是否真的关联到线索；悬挂 clue_id 视为无 clue）。
_LINK_CLUE_SELECT = (
    "c.clue_id AS linked_clue_id, c.status AS clue_status, c.level AS clue_level, "
)
#: 消息计数/列表共用的 FROM（含线索 JOIN，保证 link_level 恒可用）。
SCREEN_MESSAGE_FROM = "FROM message m" + _MESSAGE_CLUE_JOIN
#: 消息级音频（2026-12-20 §2.1）：public.message -> (node_id, ts) -> core.events。
#: 同一 (node_id, ts) 历史重放可能有多条事件，LATERAL 只取 1 条（优先非空 clip_ref、
#: 最新 created_at）避免消息行翻倍；LEFT JOIN 保证无事件消息仍保留（audio_available=false）。
_EVENT_AUDIO_SELECT = "ev.clip_ref AS audio_clip_ref, ev.duration_ms AS audio_duration_ms, "
_EVENT_AUDIO_JOIN = (
    " LEFT JOIN LATERAL ("
    "SELECT NULLIF(btrim(e.clip_ref), '') AS clip_ref, e.duration_ms "
    "FROM core.events e WHERE e.node_id = m.node_id AND e.ts = m.ts "
    "ORDER BY (NULLIF(btrim(e.clip_ref), '') IS NOT NULL) DESC, "
    "e.created_at DESC NULLS LAST, e.event_id DESC LIMIT 1"
    ") ev ON TRUE"
)
#: 列表查询：在 MESSAGE_SELECT 基础上补「关联等级」「消息级音频」列与 core.clues JOIN。
SCREEN_MESSAGE_SELECT = MESSAGE_SELECT.replace(
    "SELECT ",
    "SELECT " + _LINK_LEVEL_SQL + ", " + _LINK_CLUE_SELECT + _EVENT_AUDIO_SELECT,
    1,
) + _MESSAGE_CLUE_JOIN + _EVENT_AUDIO_JOIN


def _sse_error_event(code: str, message: str) -> str:
    """代理错误 -> 一条 SSE 事件（随后连接结束，浏览器触发 onerror 回退轮询）。"""
    payload = json.dumps(
        {"code": code, "message": message},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "event: screen.error\ndata: %s\n\n" % payload


def _normalize_sse_line(line: str) -> str:
    """上游命名事件行统一改写；data/id/retry/注释/空行原样保留。"""
    if line.startswith("event:"):
        return _SSE_CHANGE_LINE
    return line


async def _proxy_screen_stream(
    request: Request,
    url: str,
    headers: Dict[str, str],
    *,
    connect_timeout_s: float,
    read_timeout_s: float,
    max_s: float,
):
    """把中心 /v1/stream 逐行转发给浏览器；超时/断线静默优雅结束。

    使用 httpx.AsyncClient 异步流式读取（async def 生成器），不占线程池；
    空闲读超时由 httpx.Timeout(read=...) 控制，单连接总时长由 max_s 控制。
    """
    timeout = httpx.Timeout(read_timeout_s, connect=connect_timeout_s)
    deadline = time.monotonic() + max(1.0, max_s)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buffer = ""
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream("GET", url, headers=headers) as upstream:
                if upstream.status_code != 200:
                    logger.warning(
                        "中心 SSE 不可用 url=%s status=%s", url, upstream.status_code
                    )
                    yield _sse_error_event(
                        "E_CENTER_STREAM",
                        "中心事件流不可用（HTTP %d）" % upstream.status_code,
                    )
                    return
                async for chunk in upstream.aiter_bytes():
                    if await request.is_disconnected():
                        break
                    if time.monotonic() >= deadline:
                        logger.info(
                            "中心 SSE 单连接达到 %.0fs 上限，主动结束 url=%s", max_s, url
                        )
                        break
                    buffer += decoder.decode(chunk)
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        yield _normalize_sse_line(line) + "\n"
                # 正常 EOF / 达到时长上限：丢弃不足一行的尾巴，避免吐出半截事件。
    except httpx.TimeoutException:
        logger.info("中心 SSE 连接或读超时 url=%s", url)
    except httpx.HTTPError as exc:
        logger.warning("中心 SSE 连接异常 url=%s: %s", url, exc)
    except Exception as exc:  # noqa: BLE001 - 代理层不把异常抛给 ASGI
        logger.warning("中心 SSE 代理异常 url=%s: %s", url, exc)


async def _watch_message_changes(request: Request, interval_s: float = 0.5):
    """本地兜底：普通消息落库不会触发中心 SSE，这里轮询 message 最新 ID 补发事件。

    只在有新增消息时发 screen.changed；中心 SSE 的线索事件仍由上游原样转发。
    轮询间隔 0.5s，查询走线程池，避免阻塞事件循环。
    """
    db = common.get_db(request)

    def latest_message_id() -> int:
        row = db.fetch_one("SELECT COALESCE(MAX(message_id), 0) AS latest FROM message")
        if not row:
            return 0
        try:
            value = row["latest"] if hasattr(row, "keys") else row[0]
        except Exception:
            return 0
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    try:
        last = await asyncio.to_thread(latest_message_id)
    except Exception as exc:  # noqa: BLE001 - 数据库短暂不可用不拖垮 SSE
        logger.warning("大屏消息监听初始化失败: %s", exc)
        return
    while True:
        await asyncio.sleep(interval_s)
        if await request.is_disconnected():
            break
        try:
            current = await asyncio.to_thread(latest_message_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("大屏消息监听查询失败: %s", exc)
            continue
        if current != last:
            last = current
            yield "event: " + SSE_CHANGE_EVENT + "\ndata: {}\n\n"


async def _merge_screen_streams(
    request: Request,
    upstream,
    watcher,
):
    """合并中心 SSE 与本地消息监听；中心流结束则关闭本次连接让浏览器重连。"""
    queue: asyncio.Queue = asyncio.Queue()

    async def pump(name: str, source) -> None:
        try:
            async for item in source:
                await queue.put((name, item))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("大屏 SSE %s 异常: %s", name, exc)
        finally:
            await queue.put((name, None))

    tasks = [
        asyncio.create_task(pump("upstream", upstream)),
        asyncio.create_task(pump("messages", watcher)),
    ]
    try:
        while True:
            name, item = await queue.get()
            if item is None:
                if name == "upstream":
                    break
                continue
            yield item
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _screen_scope_ids(
    inmates: Sequence[Dict[str, Any]],
    area_id: Optional[str],
    cell_id: Optional[str],
) -> Optional[List[str]]:
    """按 area_id / cell_id 取在押犯人 ID 集合；两参数都没传返回 None（不过滤）。"""
    if not area_id and not cell_id:
        return None
    target_area = str(area_id or "").strip()
    target_cell = str(cell_id or "").strip()
    ids: List[str] = []
    for item in inmates:
        if target_area and str(item.get("area_id") or "") != target_area:
            continue
        if target_cell and str(item.get("cell_id") or "") != target_cell:
            continue
        inmate_id = str(item.get("inmate_id") or "").strip()
        if inmate_id and inmate_id not in ids:
            ids.append(inmate_id)
    return ids


def _screen_scope_ids_lookup(
    db: Any, area_id: Optional[str], cell_id: Optional[str]
) -> Optional[List[str]]:
    """按 area_id / cell_id 查在押犯人 ID 集合（与 /state 的 list_inmates 同口径）。

    只取 inmate_id/area_id/cell_id 三列，再复用 _screen_scope_ids 的过滤逻辑，
    避免为了分页接口去组装整份犯人卡；两个参数都没传返回 None（不过滤）。
    """
    target_area = str(area_id or "").strip()
    target_cell = str(cell_id or "").strip()
    if not target_area and not target_cell:
        return None
    clauses = ["deleted_at IS NULL"]
    params: List[Any] = []
    if target_area:
        clauses.append("area_id = %s")
        params.append(target_area)
    if target_cell:
        clauses.append("cell_id = %s")
        params.append(target_cell)
    rows = db.fetch_all(
        "SELECT inmate_id, area_id, cell_id FROM inmate WHERE "
        + " AND ".join(clauses),
        tuple(params),
    )
    return _screen_scope_ids(rows, target_area or None, target_cell or None)


def _screen_inmates(
    db: Any, inmates: Optional[Sequence[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """犯人卡数据：基础信息 + 主设备 + 未读分级 + 最近消息。

    inmates 传入时只组装这些犯人（供 area/cell 过滤），否则取全部未删除犯人。
    """
    if inmates is None:
        inmates = common.list_inmates(db)
    if not inmates:
        return []
    ids = [str(item["inmate_id"]) for item in inmates]
    unread_rows = db.fetch_all(
        "SELECT inmate_id, level, COUNT(*) AS cnt FROM message "
        "WHERE NOT is_read AND inmate_id = ANY(%s) "
        "GROUP BY inmate_id, level",
        (ids,),
    )
    unread: Dict[str, Dict[str, int]] = {}
    for row in unread_rows:
        key = str(row.get("inmate_id"))
        bucket = unread.setdefault(key, {"l1": 0, "l2": 0, "l3": 0})
        level = int_or_none(row.get("level"))
        count = int_or_none(row.get("cnt")) or 0
        if level in (1, 2, 3):
            bucket["l%d" % level] = count
    result: List[Dict[str, Any]] = []
    for item in inmates:
        key = str(item["inmate_id"])
        bucket = unread.get(key) or {"l1": 0, "l2": 0, "l3": 0}
        result.append(
            {
                "inmate_id": item.get("inmate_id"),
                "inmate_no": item.get("inmate_no"),
                "name": item.get("name"),
                "area_name": item.get("area_name"),
                "room": item.get("room"),
                "cell_id": item.get("cell_id"),
                "cell_name": item.get("cell_name"),
                "bed": item.get("bed"),
                "risk_level": item.get("risk_level"),
                "device": common.pick_primary_device(item.get("devices") or []),
                "message_count": item.get("message_count") or 0,
                "unread_count": item.get("unread_count") or 0,
                "unread": {
                    "l1": int(bucket.get("l1") or 0),
                    "l2": int(bucket.get("l2") or 0),
                    "l3": int(bucket.get("l3") or 0),
                },
                "last_message_at": item.get("last_message_at"),
                "last_level": item.get("last_level"),
            }
        )
    return result


def _screen_messages(
    db: Any,
    inmate_id: Optional[str],
    limit: int,
    inmate_ids: Optional[Sequence[str]] = None,
    *,
    before_ts: Optional[int] = None,
    before_message_id: Optional[int] = None,
    levels: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    """实时消息；inmate_id 精确到人，inmate_ids 为 area/cell 过滤后的犯人集合。

    before_ts/before_message_id 同时给出时按 (ts, message_id) 游标取更早消息，
    保证同一毫秒内的多条消息分页不重复、不遗漏（排序固定 ts DESC, message_id DESC）。

    levels 为归一后的等级集合（1/2/3）：按「关联等级」COALESCE(clue.level, message.level)
    过滤；为空/None 时不筛等级（R3）。返回值每条都带 link_level（关联等级，可为 null）。
    """
    if inmate_ids is not None and not inmate_ids:
        return []  # 空集合：该监区/监室没有在押犯人，直接返回空（避免 ANY(空数组)）
    clauses, params = _screen_message_where(inmate_id, inmate_ids, levels)
    if before_ts is not None and before_message_id is not None:
        # 行值比较：等价 (ts < before_ts) OR (ts = before_ts AND message_id < id)，
        # 同一毫秒多条消息也能严格向前翻页（R1/R5）。
        clauses.append("(m.ts, m.message_id) < (%s, %s)")
        params.extend([int(before_ts), int(before_message_id)])
    sql = SCREEN_MESSAGE_SELECT
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    params.append(int(limit))
    items: List[Dict[str, Any]] = []
    for row in db.fetch_all(sql, params):
        items.append(_screen_message_item(row))
    # acoustic_tags 已随 MESSAGE_SELECT/message_item 落库投影；这里只补 clue_id
    # （node_id+ts 关联 core.clues），attach 用 setdefault 不会覆盖已有标签。
    return clues.attach_message_clues(db, items)


def _screen_message_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """消息行 -> 大屏消息 item：MessageItem + link_level + 消息级音频字段 + 复核入口。

    - link_level：关联等级 COALESCE(线索等级, 消息等级)，只参与筛选/联动；
    - audio_available / audio_duration_ms（2026-12-20 §2.1）：来自 LATERAL 事件
      ev.clip_ref / ev.duration_ms；无事件或 clip_ref 为空 -> false / null。
    - review_kind / review_id（2026-12-21 复核页合同 §1.3）：
      关联线索非 suppressed 且 level in (1,2) -> clue/clue_id；
      否则若 emotion in ('亢奋','低落') 且（无线索 或 关联 L3 非 suppressed）
      -> emotion/str(message_id)；其余（含 suppressed 成员）-> null/null。
    """
    item = message_item(row)
    # 关联等级只参与筛选/联动，不在消息行展示；脏值降级为 null（无等级）。
    level = int_or_none(row.get("link_level"))
    item["link_level"] = level if level in (1, 2, 3) else None
    clip_ref = common.clean_text(row.get("audio_clip_ref"))
    duration = int_or_none(row.get("audio_duration_ms"))
    item["audio_available"] = bool(clip_ref)
    item["audio_duration_ms"] = (
        duration if clip_ref and duration is not None and duration >= 0 else None
    )
    review_kind, review_id = _review_entry(row)
    item["review_kind"] = review_kind
    item["review_id"] = review_id
    return item


def _review_entry(row: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """消息行 -> (review_kind, review_id)，严格按复核页合同 §1.3。

    - 关联 clue 非 suppressed 且 level in (1,2) -> ('clue', clue_id)；
    - 否则若 emotion in ('亢奋','低落') 且（无 clue 或 关联 L3 非 suppressed）
      -> ('emotion', str(message_id))；
    - 其余（suppressed 成员、普通消息、L3 非偏离/无 clue）-> (None, None)。

    行来自 SCREEN_MESSAGE_SELECT 时带 linked_clue_id / clue_status / clue_level；
    兼容旧测试桩/旧投影（缺这三列）时按 m.clue_id 是否存在判断“有关联线索”，
    但无法判定等级/状态 -> 不臆测入口（返回 None）。
    """
    message_id = int_or_none(row.get("message_id"))
    message_clue_id = common.clean_text(row.get("clue_id"))
    linked_clue_id = common.clean_text(row.get("linked_clue_id"))
    clue_status = common.clean_text(row.get("clue_status"))
    clue_level = int_or_none(row.get("clue_level"))
    has_link_cols = (
        "linked_clue_id" in row or "clue_status" in row or "clue_level" in row
    )
    if has_link_cols:
        has_clue = bool(linked_clue_id or clue_status is not None or clue_level is not None)
        linked_id = linked_clue_id or message_clue_id
    else:
        # 旧投影/旧测试桩：无 c.* 列，只能按 m.clue_id 判断是否有关联线索。
        has_clue = bool(message_clue_id)
        linked_id = message_clue_id
    suppressed = (clue_status or "").strip().lower() == "suppressed"
    if has_clue and not suppressed and linked_id and clue_level in (1, 2):
        return "clue", str(linked_id)
    emotion = str(row.get("emotion") or "").strip()
    if emotion in ("亢奋", "低落") and message_id is not None:
        if not has_clue or (not suppressed and clue_level == 3):
            return "emotion", str(message_id)
    return None, None


def _screen_message_where(
    inmate_id: Optional[str],
    inmate_ids: Optional[Sequence[str]],
    levels: Optional[Sequence[int]] = None,
) -> Tuple[List[str], List[Any]]:
    """消息列表与 count(*) 共用的 WHERE 条件（保证 total 与列表口径完全一致）。"""
    # 去规则化（2026-12-15）：大屏只显示真实语音消息，隐藏 source='clue' 的系统判级摘要
    # （如「上下文判级：语义=实时风险…封顶规则：L2 兜底」）。列表与 count 共用，保证
    # 「共 N 条」/向下分页口径一致；NULL/旧数据按非 clue 保留（不清空历史转写）。
    clauses: List[str] = ["m.source IS DISTINCT FROM 'clue'"]
    params: List[Any] = []
    if inmate_id:
        clauses.append("m.inmate_id = %s")
        params.append(str(inmate_id))
    if inmate_ids is not None:
        clauses.append("m.inmate_id = ANY(%s)")
        params.append([str(item) for item in inmate_ids])
    if levels:
        # R3：关联等级 = 线索等级优先，线索缺失回退消息自身等级；两者都空 = 无等级。
        clauses.append("COALESCE(c.level, m.level) = ANY(%s)")
        params.append([int(level) for level in levels])
    return clauses, params


def _screen_messages_total(
    db: Any,
    inmate_id: Optional[str],
    inmate_ids: Optional[Sequence[str]] = None,
    levels: Optional[Sequence[int]] = None,
) -> int:
    """当前筛选范围的消息总数（过滤条件与 _screen_messages 共用同一份 WHERE）。"""
    if inmate_ids is not None and not inmate_ids:
        return 0
    clauses, params = _screen_message_where(inmate_id, inmate_ids, levels)
    sql = "SELECT COUNT(*) AS total " + SCREEN_MESSAGE_FROM
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    row = db.fetch_one(sql, params) or {}
    return int(int_or_none(row.get("total")) or 0)


def build_screen_message_page(
    db: Any,
    inmate_id: Optional[str] = None,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
    before_ts: Optional[int] = None,
    before_message_id: Optional[int] = None,
    limit: int = 30,
    levels: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """GET /api/screen/messages 的数据组装：倒序游标分页 + total + has_more。

    先按 area/cell 推导犯人集合（与 /state 的 area/cell 过滤同口径），再用与列表
    完全一致的 WHERE 统计 total；多取 1 条判断 has_more，next_before_* 指向本页最后一条。
    游标只同时给 before_ts 与 before_message_id 才生效（缺一按“无游标”处理）。
    levels 为归一后的等级集合：列表与 count 同时按关联等级过滤（R3，total 一致）。
    """
    page_limit = max(1, min(int(limit or 30), 200))
    cursor_ts = int(before_ts) if before_ts is not None else None
    cursor_id = int(before_message_id) if before_message_id is not None else None
    scope_ids = _screen_scope_ids_lookup(db, area_id, cell_id)
    if scope_ids is not None and not scope_ids:
        # 空集合：该监区/监室没有在押犯人，不查 count/列表（与 state 语义一致）。
        return {
            "items": [],
            "total": 0,
            "has_more": False,
            "next_before_ts": None,
            "next_before_message_id": None,
        }
    total = _screen_messages_total(db, inmate_id, scope_ids, levels)
    fetched = _screen_messages(
        db,
        inmate_id,
        page_limit + 1,  # 多取 1 条：有第 limit+1 条就说明还有更早的
        scope_ids,
        before_ts=cursor_ts,
        before_message_id=cursor_id,
        levels=levels,
    )
    has_more = len(fetched) > page_limit
    items = fetched[:page_limit] if has_more else fetched
    last = items[-1] if items else None
    return {
        "items": items,
        "total": total,
        "has_more": has_more,
        "next_before_ts": int_or_none(last.get("ts")) if last else None,
        "next_before_message_id": int_or_none(last.get("message_id")) if last else None,
    }


def _empty_message_page() -> Dict[str, Any]:
    """空消息页（结构同 /api/screen/messages）。"""
    return {
        "items": [],
        "total": 0,
        "has_more": False,
        "next_before_ts": None,
        "next_before_message_id": None,
    }


#: 点卡相关消息：只取 clue_id / event_ids / explain（merged_from），不组装整张线索卡。
CLUE_RELATED_SELECT = (
    "SELECT c.clue_id, c.event_ids, c.explain FROM core.clues c WHERE c.clue_id = %s"
)


def _clue_related_where(
    clue_id: str, event_ids: Any, explain: Any
) -> Tuple[List[str], List[Any]]:
    """构造点卡相关消息 WHERE（2026-12-20 §2.3 合同）。

    - 普通线索：m.clue_id = clue_id，并纳入 clue.event_ids 解析出的消息；
    - 合并卡（merged_from 非空）：只取 merged_from 解析出的消息（event_id ->
      core.events -> (node_id, ts) -> public.message；数字 message_id / source_id
      兼容），并纳入 clue.event_ids；**不再并 m.clue_id**（如 C-000704 的
      m.clue_id=6474 是触发句、不在 merged_from 的 5 条成员里，合并会变成 6 条）；
    - 始终排除 source='clue' 的系统判级摘要（与 /api/screen/messages 主列表同口径）。
    """
    merged_ids = clues.parse_merged_from(clues.parse_explain(explain), limit=None)
    event_ids_list = clues.parse_event_ids(event_ids)
    clauses: List[str] = ["m.source IS DISTINCT FROM 'clue'"]
    params: List[Any] = []
    if merged_ids:
        numeric, all_text, textual = clues.merged_query_params(merged_ids)
        event_candidates: List[str] = []
        for event_id in list(textual) + list(event_ids_list):
            if event_id not in event_candidates:
                event_candidates.append(event_id)
        sub: List[str] = []
        if numeric:
            sub.append("m.message_id = ANY(%s::bigint[])")
            params.append(numeric)
        if all_text:
            sub.append("m.source_id = ANY(%s)")
            params.append(all_text)
        if event_candidates:
            sub.append(
                "EXISTS (SELECT 1 FROM core.events e "
                "WHERE e.event_id = ANY(%s) AND e.node_id = m.node_id AND e.ts = m.ts)"
            )
            params.append(event_candidates)
        clauses.append("(" + " OR ".join(sub) + ")" if sub else "FALSE")
    else:
        clauses.append("m.clue_id = %s")
        params.append(str(clue_id))
        if event_ids_list:
            clauses.append(
                "EXISTS (SELECT 1 FROM core.events e "
                "WHERE e.event_id = ANY(%s) AND e.node_id = m.node_id AND e.ts = m.ts)"
            )
            params.append(event_ids_list)
    return clauses, params


def build_clue_message_page(
    db: Any, clue_id: str, limit: int = 30
) -> Dict[str, Any]:
    """GET /api/screen/messages?clue_id= 的数据组装（2026-12-20 §2.3）。

    - 返回结构同 /api/screen/messages；total=返回条数，has_more=false，next_before_*=null；
    - 传 clue_id 时忽略 levels/before/area/cell/inmate（路由层直接走本函数）；
    - 去重按 message_id，按 ts DESC, message_id DESC 排序；
    - 线索不存在 / 无相关消息 -> 空页（过滤语义返回空，不 404）。
    """
    page_limit = max(1, min(int(limit or 30), 200))
    target = str(clue_id).strip()
    row = db.fetch_one(CLUE_RELATED_SELECT, (target,))
    if not row:
        return _empty_message_page()
    clauses, params = _clue_related_where(
        target, row.get("event_ids"), row.get("explain")
    )
    sql = SCREEN_MESSAGE_SELECT + " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY m.ts DESC, m.message_id DESC LIMIT %s"
    params.append(page_limit)
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for message_row in db.fetch_all(sql, params):
        item = _screen_message_item(message_row)
        message_id = item.get("message_id")
        if message_id in seen:
            continue
        seen.add(message_id)
        items.append(item)
    items = clues.attach_message_clues(db, items)
    return {
        "items": items,
        "total": len(items),
        "has_more": False,
        "next_before_ts": None,
        "next_before_message_id": None,
    }


def _screen_verdicts(db: Any) -> List[Dict[str, Any]]:
    """最近 30 条三级判断；过滤软删犯人的判断，未分配(inmate_id null)的保留。"""
    rows = db.fetch_all(
        VERDICT_SELECT
        + " WHERE v.inmate_id IS NULL OR i.deleted_at IS NULL "
        "ORDER BY v.ts DESC, v.clue_id DESC LIMIT 30"
    )
    return [verdict_item(row) for row in rows]


def _screen_stats(
    db: Any, inmate_ids: Optional[Sequence[str]] = None
) -> Dict[str, int]:
    """最近 24h 分级计数；传 inmate_ids 时只统计这些犯人（空集合 -> 全 0，不查库）。"""
    if inmate_ids is not None and not inmate_ids:
        return {"l1": 0, "l2": 0, "l3": 0, "total": 0}
    since = now_ms() - DAY_MS
    sql = "SELECT level, COUNT(*) AS cnt FROM message WHERE ts >= %s"
    params: List[Any] = [since]
    if inmate_ids is not None:
        sql += " AND inmate_id = ANY(%s)"
        params.append([str(item) for item in inmate_ids])
    sql += " GROUP BY level"
    rows = db.fetch_all(sql, params)
    stats = {"l1": 0, "l2": 0, "l3": 0, "total": 0}
    for row in rows:
        level = int_or_none(row.get("level"))
        count = int_or_none(row.get("cnt")) or 0
        stats["total"] += count
        if level in (1, 2, 3):
            stats["l%d" % level] = count
    return stats


def _filter_clues_payload(
    payload: Dict[str, Any], inmate_ids: Optional[Sequence[str]]
) -> Dict[str, Any]:
    """按 area/cell 的犯人集合过滤待复核线索（保持 {items,total} 结构）。"""
    if inmate_ids is None:
        return payload
    allowed = {str(item) for item in inmate_ids}
    items = [
        item
        for item in (payload.get("items") or [])
        if str(item.get("inmate_id") or "") in allowed
    ]
    return {"items": items, "total": len(items)}


def build_screen_state(
    db: Any,
    inmate_id: Optional[str],
    limit: int,
    area_id: Optional[str] = None,
    cell_id: Optional[str] = None,
) -> Dict[str, Any]:
    inmates = common.list_inmates(db)
    scope_ids = _screen_scope_ids(inmates, area_id, cell_id)
    if scope_ids is not None:
        allowed = set(scope_ids)
        inmates = [
            item for item in inmates if str(item.get("inmate_id") or "") in allowed
        ]
    return {
        "inmate_id": inmate_id or None,
        "area_id": str(area_id).strip() if area_id else None,
        "cell_id": str(cell_id).strip() if cell_id else None,
        "inmates": _screen_inmates(db, inmates),
        "messages": _screen_messages(db, inmate_id, limit, scope_ids),
        "verdicts": _screen_verdicts(db),
        "stats": _screen_stats(db, scope_ids),
        # P3：待复核线索（范围过滤走 SQL，避免全局 top30 截断）
        "clues": clues.list_clues(
            db,
            status="pending",
            limit=30,
            area_id=area_id,
            cell_id=cell_id,
            inmate_id=inmate_id,
        ),
    }


def _etag_for(payload: Dict[str, Any]) -> str:
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return '"%s"' % hashlib.sha1(raw).hexdigest()[:16]


def _etag_matches(header: str, etag: str) -> bool:
    target = str(etag or "").strip()
    bare = target[1:-1] if target.startswith('"') and target.endswith('"') else target
    for part in str(header or "").split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        if token and (token == bare or token == target):
            return True
    return False


@router.get("/state")
def screen_state(
    request: Request,
    inmate_id: Optional[str] = Query(default=None, description="可选：只看某个犯人"),
    area_id: Optional[str] = Query(default=None, description="可选：只看某个监区"),
    cell_id: Optional[str] = Query(default=None, description="可选：只看某个监室"),
    limit: int = Query(default=60, ge=1, le=200, description="消息条数上限"),
) -> Response:
    db = common.get_db(request)
    target = str(inmate_id).strip() if inmate_id is not None else ""
    target_area = str(area_id).strip() if area_id is not None else ""
    target_cell = str(cell_id).strip() if cell_id is not None else ""
    payload = build_screen_state(
        db,
        target or None,
        int(limit),
        area_id=target_area or None,
        cell_id=target_cell or None,
    )
    etag = _etag_for(payload)
    if _etag_matches(request.headers.get("if-none-match") or "", etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )
    body = {"generated_at": now_ms()}
    body.update(payload)
    return JSONResponse(
        body, headers={"ETag": etag, "Cache-Control": "no-cache"}
    )


@router.get("/messages")
def screen_messages(
    request: Request,
    inmate_id: Optional[str] = Query(default=None, description="可选：只看某个犯人"),
    area_id: Optional[str] = Query(default=None, description="可选：只看某个监区"),
    cell_id: Optional[str] = Query(default=None, description="可选：只看某个监室"),
    clue_id: Optional[str] = Query(
        default=None,
        description="可选：只看某条线索的相关消息（忽略 levels/before/area/cell/inmate）",
    ),
    levels: Optional[List[str]] = Query(  # noqa: B008 - FastAPI 依赖注入惯例
        default=None,
        description="可选：关联等级多选，levels=1,2（逗号分隔）或 levels=1&levels=2",
    ),
    before_ts: Optional[int] = Query(
        default=None, description="游标：已加载最后一条的 ts（毫秒）"
    ),
    before_message_id: Optional[int] = Query(
        default=None, description="游标：已加载最后一条的 message_id，与 before_ts 成对"
    ),
    limit: int = Query(default=30, ge=1, le=200, description="本页条数，默认 30"),
) -> dict:
    """消息历史游标分页（倒序，最新在前），供大屏向下无限加载。

    与 /api/screen/state 同样免登录、同样的 area/cell/inmate 过滤；不返回 ETag，
    由前端按 next_before_ts/next_before_message_id 游标逐页拉取更早消息。
    levels 按关联等级 COALESCE(clue.level, message.level) 过滤，total 用同一份 WHERE
    统计，保证「共 N 条」与分页结果一致（R3）。

    clue_id（2026-12-20 §2.3）：普通线索取 m.clue_id（+event_ids）；合并卡取
    merged_from（event_id -> core.events -> (node_id, ts) -> message，+event_ids），
    按 ts DESC, message_id DESC 去重排序；返回结构不变，total=返回条数、has_more=false；
    传 clue_id 时忽略 levels/before/area/cell/inmate。
    """
    db = common.get_db(request)
    target_clue = str(clue_id).strip() if clue_id is not None else ""
    if target_clue:
        return build_clue_message_page(db, target_clue, limit=int(limit))
    target = str(inmate_id).strip() if inmate_id is not None else ""
    target_area = str(area_id).strip() if area_id is not None else ""
    target_cell = str(cell_id).strip() if cell_id is not None else ""
    return build_screen_message_page(
        db,
        inmate_id=target or None,
        area_id=target_area or None,
        cell_id=target_cell or None,
        before_ts=before_ts,
        before_message_id=before_message_id,
        limit=int(limit),
        levels=clues.normalize_levels(levels),
    )


# ---------- 消息级音频（2026-12-20 §2.2） ----------


def _event_clip_ref(db: Any, node_id: Any, ts: Any) -> Optional[str]:
    """message -> (node_id, ts) -> core.events.clip_ref；同 ts 多条事件取一条非空 clip。"""
    node = common.clean_text(node_id)
    ts_value = int_or_none(ts)
    if not node or ts_value is None:
        return None
    row = db.fetch_one(
        "SELECT clip_ref FROM core.events WHERE node_id = %s AND ts = %s "
        "ORDER BY (NULLIF(btrim(clip_ref), '') IS NOT NULL) DESC, "
        "created_at DESC NULLS LAST, event_id DESC LIMIT 1",
        (node, int(ts_value)),
    )
    return common.clean_text(row.get("clip_ref")) if row else None


def resolve_message_audio_ref(db: Any, message_id: int) -> str:
    """解析消息可回放的 clip_ref（2026-12-20 §2.2）。

    1) message -> (node_id, ts) -> core.events.clip_ref；
    2) 无则回退 message.clue_id -> core.clues.audio_ref；
    3) 仍无 -> 404 E_NO_AUDIO；消息不存在 -> 404 E_AUDIO_NOT_FOUND。
    """
    row = db.fetch_one(
        "SELECT message_id, node_id, ts, clue_id FROM public.message WHERE message_id = %s",
        (int(message_id),),
    )
    if not row:
        raise PortalError("E_AUDIO_NOT_FOUND", "消息不存在或没有音频", 404)
    clip_ref = _event_clip_ref(db, row.get("node_id"), row.get("ts"))
    if not clip_ref:
        clue_id = common.clean_text(row.get("clue_id"))
        if clue_id:
            clue_row = db.fetch_one(
                "SELECT audio_ref FROM core.clues WHERE clue_id = %s", (clue_id,)
            )
            clip_ref = (
                common.clean_text(clue_row.get("audio_ref")) if clue_row else None
            )
    if not clip_ref:
        raise PortalError("E_NO_AUDIO", "该消息没有音频片段", 404)
    return clip_ref


@router.get("/messages/{message_id}/audio")
def screen_message_audio(message_id: int, request: Request) -> Response:
    """消息级音频：免登录，代理边缘/中心片段；成功回放写 audit_log（actor=screen）。

    - 200 audio/wav + Content-Disposition: inline + Cache-Control: no-store；
    - 消息不存在/无音频 404（E_AUDIO_NOT_FOUND / E_NO_AUDIO）；过期 404 E_AUDIO_EXPIRED；
    - 边缘/中心均不可用 502 E_AUDIO_UNAVAILABLE（错误映射复用 clues.fetch_edge_clip）。
    """
    db = common.get_db(request)
    clip_ref = resolve_message_audio_ref(db, message_id)
    data = clues.fetch_edge_clip(clip_ref)
    # 免登录接口：actor 固定记 screen（与 /api/clues/{id}/audio 在 screen 模式一致）。
    common.audit(
        db,
        clues.SCREEN_ACTOR,
        "audio.play",
        "message:%d" % int(message_id),
        {"message_id": int(message_id), "clip_ref": clip_ref, "bytes": len(data)},
    )
    return Response(
        content=data,
        media_type=clues.AUDIO_MEDIA_TYPE,
        headers={
            "Content-Disposition": (
                'inline; filename="%s"'
                % clues.audio_filename("message-%d" % int(message_id))
            ),
            "Cache-Control": "no-store",
        },
    )


@router.get("/stream")
async def screen_stream(
    request: Request,
    last_event_id: Optional[str] = Query(
        default=None, description="可选：断线重连补偿的事件 ID（等价 Last-Event-ID 头）"
    ),
) -> Response:
    """SSE 变更通知：流式代理中心 /v1/stream，事件只触发前端重新拉 state。

    浏览器在大屏同源（.156:8502）访问本接口，portal 再向 WSCF_CENTER_API
    （默认 http://192.168.1.142:8080）拉 /v1/stream，避开浏览器跨到中心机的
    CORS/网络限制。未配置中心或上游不可用时返回 503/错误事件，前端回退 1s 轮询。
    """
    config = common.get_config(request)
    base = str(getattr(config, "center_api", "") or "").strip().rstrip("/")
    if not base:
        return JSONResponse(
            {
                "error": {
                    "code": "E_CENTER_UNAVAILABLE",
                    "message": "未配置中心 API（WSCF_CENTER_API）",
                }
            },
            status_code=503,
        )
    url = (
        str(getattr(config, "center_stream_url", "") or "").strip()
        or (base + _CENTER_STREAM_PATH)
    )
    headers: Dict[str, str] = {
        "Accept": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Service-Token": os.environ.get("WSCF_CENTER_SERVICE_TOKEN")
        or "wscf-service-local",
    }
    # Last-Event-ID：浏览器重连时会带请求头；手动重建 EventSource 时用 query 兜底。
    event_id = (
        request.headers.get("last-event-id") or last_event_id or ""
    ).strip()
    if event_id:
        headers["Last-Event-ID"] = event_id

    return StreamingResponse(
        _merge_screen_streams(
            request,
            _proxy_screen_stream(
                request,
                url,
                headers,
                connect_timeout_s=float(
                    getattr(config, "stream_connect_timeout_s", 3.0) or 3.0
                ),
                read_timeout_s=float(
                    getattr(config, "stream_read_timeout_s", 30.0) or 30.0
                ),
                max_s=float(getattr(config, "stream_max_s", 600.0) or 600.0),
            ),
            _watch_message_changes(request),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ReadIn(BaseModel):
    """大屏点击犯人时上报的已读对象。"""

    inmate_id: str = Field(min_length=1, max_length=64)


@router.post("/read")
def screen_read(request: Request, body: ReadIn) -> dict:
    """把该犯人未读消息置为已读。"""
    updated = common.get_db(request).execute(
        "UPDATE message SET is_read = TRUE WHERE inmate_id = %s AND NOT is_read",
        (str(body.inmate_id).strip(),),
    )
    return {"ok": True, "updated": int(updated or 0)}
