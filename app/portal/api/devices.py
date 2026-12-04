"""设备管理接口：列表 / 新增 / 编辑 / 软删 / 绑定（仅 root、leader）。

v2 设备统一为拾音终端（type='microphone'）：ip_address 必填且唯一（软删的不算），
node_id 自动 = ip_address；设备↔犯人严格 1:1；删除为软删（deleted_at + status='retired'），
消息历史保留。设备既按 node_id 也按 IP 参与现场节点匹配（见 ingest._load_devices）。
契约见 docs/portal-api.md §6 / §11.4。
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator

from app import emotion_baseline, emotion_store

from ..auth import CurrentUser, RequireManager
from ..errors import PortalError
from . import common

router = APIRouter(prefix="/devices", tags=["devices"])


class DevicePayload(BaseModel):
    """POST/PUT /api/devices 请求体（PUT 为全量更新）。"""

    device_sn: str
    name: Optional[str] = None
    ip_address: str
    #: 现场节点标识（固件上报的 node_id，如 cell-07-bed-01）；留空则默认等于 IP。
    node_id: Optional[str] = None
    area_id: Optional[str] = None
    inmate_id: Optional[str] = None
    location: Optional[str] = None
    model: Optional[str] = None

    @field_validator("device_sn")
    @classmethod
    def _sn_not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("不能为空")
        return text


class BindIn(BaseModel):
    """inmate_id 传 null 表示解绑。"""

    inmate_id: Optional[str] = None


NODE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")


def _normalize_node_id(value: Any, fallback: str) -> str:
    """校验现场节点标识；留空回退到 fallback（默认 IP）。

    现场固件上报的 node_id 常常不是 IP（如 cell-07-bed-01），必须允许手填，
    否则音频按 node_id 匹配不到设备，消息会挂在空 device_id 上。
    """
    text = common.clean_text(value)
    if not text:
        return fallback
    if not NODE_ID_PATTERN.match(text):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "节点标识 node_id 只能包含字母、数字、点、下划线、冒号、横线（≤64 字符）",
            400,
        )
    return text


def _resolve_area_id(db: Any, value: Any) -> Optional[str]:
    """校验 area_id 存在且未删除；空 -> None。"""
    area_id = common.clean_text(value)
    if not area_id:
        return None
    row = db.fetch_one(
        "SELECT area_id FROM prison_area WHERE area_id = %s AND deleted_at IS NULL",
        (area_id,),
    )
    if row is None:
        raise PortalError(
            "E_INVALID_PAYLOAD", "监区不存在或已删除：%s" % area_id, 400
        )
    return area_id


def _load_inmate(db: Any, inmate_id: str) -> Dict[str, Any]:
    """按 ID 取未删除犯人；不存在 404 E_NOT_FOUND。"""
    row = db.fetch_one(
        "SELECT inmate_id, name, area_id FROM inmate "
        "WHERE inmate_id = %s AND deleted_at IS NULL",
        (str(inmate_id),),
    )
    if row is None:
        raise PortalError("E_NOT_FOUND", "犯人不存在或已删除", 404)
    return row


def _inmate_device(db: Any, inmate_id: str, exclude_device_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """目标犯人当前绑定的未删除设备（排除自身）。"""
    sql = "SELECT device_id FROM device WHERE inmate_id = %s AND deleted_at IS NULL"
    params: list = [str(inmate_id)]
    if exclude_device_id:
        sql += " AND device_id <> %s"
        params.append(str(exclude_device_id))
    return db.fetch_one(sql + " LIMIT 1", params)


def _check_unique(db: Any, device_sn: str, ip_address: str, exclude_id: Optional[str] = None) -> None:
    """设备编号 / IP 唯一（软删的不算）。"""
    clauses = []
    params: list = []
    if exclude_id:
        clauses.append("device_id <> %s")
        params.append(str(exclude_id))
    base = "SELECT device_id, device_sn, ip_address FROM device WHERE deleted_at IS NULL"
    extra = (" AND " + " AND ".join(clauses)) if clauses else ""
    row = db.fetch_one(
        base + " AND device_sn = %s" + extra,
        [device_sn] + params,
    )
    if row is not None:
        raise PortalError("E_DUPLICATE", "设备编号已存在", 409)
    row = db.fetch_one(
        base + " AND lower(ip_address) = lower(%s)" + extra,
        [ip_address] + params,
    )
    if row is not None:
        raise PortalError("E_DUPLICATE", "IP 地址已被占用", 409)


def _audit_detail(
    body: DevicePayload,
    ip_address: str,
    node_id: Optional[str],
    area_id: Optional[str],
    inmate_id: Optional[str],
) -> Dict[str, Any]:
    return {
        "device_sn": body.device_sn,
        "name": common.clean_text(body.name),
        "ip_address": ip_address,
        "node_id": node_id,
        "area_id": area_id,
        "inmate_id": inmate_id,
        "location": common.clean_text(body.location),
        "model": common.clean_text(body.model),
    }


@router.get("")
def list_devices(
    request: Request,
    user: CurrentUser,
    q: Optional[str] = Query(default=None, description="按 SN/名称/节点/IP/位置模糊搜索"),
    inmate_id: Optional[str] = Query(default=None, description="按绑定犯人过滤"),
    area_id: Optional[str] = Query(default=None, description="按监区过滤"),
) -> dict:
    items = common.list_devices(
        common.get_db(request), q=q, inmate_id=inmate_id, area_id=area_id
    )
    # 附带基准线摘要（列表一次取全，避免每行一次 IO）
    try:
        records = {str(row.get("key")): row for row in emotion_store.list_records()}
    except Exception:
        records = {}
    for item in items:
        key = _baseline_key(item)
        item["baseline"] = _baseline_summary(records.get(key)) if key else None
    return {"items": items, "total": len(items)}


@router.post("")
def create_device(
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """新增拾音终端：IPv4 校验、SN/IP 唯一、node_id 自动=IP、可选 1:1 绑定。"""
    db = common.get_db(request)
    ip_address = common.normalize_ipv4(body.ip_address)
    node_id = _normalize_node_id(body.node_id, ip_address)
    _check_unique(db, body.device_sn, ip_address)
    inmate_id = common.clean_text(body.inmate_id)
    inmate_row: Optional[Dict[str, Any]] = None
    if inmate_id:
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
    area_id = _resolve_area_id(db, body.area_id)
    if not area_id and inmate_row is not None:
        area_id = inmate_row.get("area_id")
    device_id = common.insert_with_id(
        db,
        "device",
        "device_id",
        "DV",
        3,
        lambda new_id: (
            "INSERT INTO device (device_id, device_sn, name, type, model, "
            "node_id, ip_address, area_id, inmate_id, location, status) "
            "VALUES (%s, %s, %s, 'microphone', %s, %s, %s, %s, %s, %s, 'offline')",
            (
                new_id,
                body.device_sn,
                common.clean_text(body.name),
                common.clean_text(body.model),
                node_id,
                ip_address,
                area_id,
                inmate_id,
                common.clean_text(body.location),
            ),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.create",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, inmate_id),
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}/bind")
def bind_device(
    device_id: str,
    request: Request,
    body: BindIn,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """绑定/解绑犯人；严格 1:1：目标犯人已有设备或设备已绑他人 -> 409。"""
    db = common.get_db(request)
    current = common.get_device(db, device_id)
    if current is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    inmate_id = common.clean_text(body.inmate_id)
    if inmate_id:
        if current.get("inmate_id") and str(current.get("inmate_id")) != inmate_id:
            raise PortalError(
                "E_BINDING_CONFLICT",
                "设备已绑定其他犯人，请先解绑",
                409,
            )
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id, exclude_device_id=str(device_id)) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = %s, area_id = %s "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (inmate_id, inmate_row.get("area_id"), str(device_id)),
        )
    else:
        common.execute_checked(
            db,
            "UPDATE device SET inmate_id = NULL "
            "WHERE device_id = %s AND deleted_at IS NULL",
            (str(device_id),),
        )
    common.audit(
        db, user.get("sub"), "device.bind", device_id, {"inmate_id": inmate_id}
    )
    return common.get_device(db, device_id) or {}


@router.put("/{device_id}")
def update_device(
    device_id: str,
    request: Request,
    body: DevicePayload,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """编辑设备：仅 IP 变化时同步 node_id，保持 SN/IP 唯一与 1:1 绑定约束。

    现有硬件的 node_id 可能是 cell-07-bed-01 这类旧标识，改名称/位置/IP 未变时
    必须保留原 node_id，避免把现场音频链路映射打断。
    """
    db = common.get_db(request)
    current = common.get_device(db, device_id)
    if current is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    ip_address = common.normalize_ipv4(body.ip_address)
    current_ip = common.clean_text(current.get("ip_address"))
    current_node_id = common.clean_text(current.get("node_id"))
    explicit_node_id = common.clean_text(body.node_id)
    if explicit_node_id:
        # 显式填写优先（现场固件 node_id 与 IP 不一致时必须走这条）
        node_id = _normalize_node_id(explicit_node_id, ip_address)
    elif current_ip is not None and current_ip.lower() == ip_address.lower():
        node_id = current_node_id or ip_address  # IP 未变：保留原 node_id
    else:
        node_id = ip_address  # IP 变化且未填 node_id：同步为新 IP
    _check_unique(db, body.device_sn, ip_address, exclude_id=str(device_id))
    inmate_id = common.clean_text(body.inmate_id)
    current_inmate_id = common.clean_text(current.get("inmate_id"))
    inmate_row: Optional[Dict[str, Any]] = None
    if inmate_id:
        if current_inmate_id and current_inmate_id != inmate_id:
            raise PortalError(
                "E_BINDING_CONFLICT",
                "设备已绑定其他犯人，请先解绑",
                409,
            )
        inmate_row = _load_inmate(db, inmate_id)
        if _inmate_device(db, inmate_id, exclude_device_id=str(device_id)) is not None:
            raise PortalError(
                "E_BINDING_CONFLICT", "该犯人已绑定其他设备（1:1）", 409
            )
    area_id = _resolve_area_id(db, body.area_id)
    if not area_id:
        if inmate_row is not None and inmate_row.get("area_id"):
            area_id = inmate_row.get("area_id")
        else:
            area_id = current.get("area_id")
    common.execute_checked(
        db,
        "UPDATE device SET device_sn = %s, name = %s, ip_address = %s, "
        "node_id = %s, area_id = %s, inmate_id = %s, location = %s, model = %s "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (
            body.device_sn,
            common.clean_text(body.name),
            ip_address,
            node_id,
            area_id,
            inmate_id,
            common.clean_text(body.location),
            common.clean_text(body.model),
            str(device_id),
        ),
    )
    common.audit(
        db,
        user.get("sub"),
        "device.update",
        device_id,
        _audit_detail(body, ip_address, node_id, area_id, inmate_id),
    )
    return common.get_device(db, device_id) or {}


# ---------- 主动在线探测 ----------
# 说明：ingest 的心跳逻辑（最近 10 分钟有消息 -> online）保持不变；本接口用于
# 人工/联调后按真实网络可达性纠正 device.status，探测结果立即写回 PostgreSQL。

PING_TIMEOUT_S = 2.0
TCP_PROBE_TIMEOUT_S = 0.8
TCP_PROBE_PORTS = (80, 8765, 443, 8080)
PROBE_MAX_WORKERS = 8


def _ping_online(ip: str) -> bool:
    """ICMP 探测：ping -c 1 -W 1 <ip>，返回码 0 视为在线。

    ping 不存在 / 超时 / 无权限等异常一律视为「未确认」，交给 TCP 兜底。
    """
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", "1", ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PING_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _tcp_online(ip: str) -> bool:
    """TCP 兜底探测：依次 connect 80/8765/443/8080，任一成功即在线。"""
    for port in TCP_PROBE_PORTS:
        try:
            with socket.create_connection((ip, port), timeout=TCP_PROBE_TIMEOUT_S):
                return True
        except OSError:
            continue
    return False


def _probe_device(target: Dict[str, Any]) -> Dict[str, Any]:
    """探测单台设备：优先 ping，失败再 TCP 兜底；返回 {device_id, ip, online, method}。"""
    ip = str(target.get("ip_address") or "")
    online = False
    method = "none"
    if _ping_online(ip):
        online, method = True, "ping"
    elif _tcp_online(ip):
        online, method = True, "tcp"
    return {
        "device_id": target.get("device_id"),
        "ip": ip,
        "online": online,
        "method": method,
    }


@router.get("/suggest")
def suggest_device(
    request: Request,
    user: CurrentUser,
    area_id: Optional[str] = Query(default=None, description="目标监区（可空）"),
    inmate_id: Optional[str] = Query(default=None, description="要绑定的犯人（用于自动生成节点标识）"),
) -> dict:
    """为「新增设备」提供自动填充建议，避免手填 IP / 编号 / 节点标识出错。

    - ip_address：同网段下一个空闲地址（默认从 .100 起，跳过已占用）；
    - device_sn：按现有 XIAO-S3-XXX 序号递增；
    - node_id：按犯人监室/床位生成 cell-07-bed-01（无犯人时为空 = 使用 IP）。
    """
    del user  # 只读建议，登录即可
    db = common.get_db(request)
    rows = db.fetch_all(
        "SELECT device_sn, ip_address, node_id FROM device WHERE deleted_at IS NULL"
    ) or []

    # ---- IP：同网段下一个空闲 ----
    prefix = "192.168.1"
    used: set = set()
    for row in rows:
        ip = str(row.get("ip_address") or "").strip()
        if not ip:
            continue
        parts = ip.split(".")
        if len(parts) == 4:
            prefix = ".".join(parts[:3])
            try:
                used.add(int(parts[3]))
            except ValueError:
                continue
    next_octet = None
    for octet in range(100, 200):
        if octet not in used:
            next_octet = octet
            break
    if next_octet is None:
        for octet in range(2, 254):
            if octet not in used:
                next_octet = octet
                break
    suggested_ip = "%s.%d" % (prefix, next_octet) if next_octet is not None else ""

    # ---- 设备编号：XIAO-S3-XXX 递增 ----
    max_seq = 0
    for row in rows:
        sn = str(row.get("device_sn") or "")
        match = re.search(r"(\d+)\s*$", sn)
        if match:
            try:
                max_seq = max(max_seq, int(match.group(1)))
            except ValueError:
                continue
    suggested_sn = "XIAO-S3-%03d" % (max_seq + 1)

    # ---- 节点标识：按犯人监室/床位生成 cell-XX-bed-YY ----
    suggested_node = ""
    inmate_text = common.clean_text(inmate_id)
    if inmate_text:
        inmate = db.fetch_one(
            "SELECT room, bed FROM inmate WHERE inmate_id = %s AND deleted_at IS NULL",
            (inmate_text,),
        ) or {}
        room_digits = re.findall(r"\d+", str(inmate.get("room") or ""))
        bed_digits = re.findall(r"\d+", str(inmate.get("bed") or ""))
        if room_digits and bed_digits:
            suggested_node = "cell-%02d-bed-%02d" % (
                int(room_digits[0]),
                int(bed_digits[0]),
            )
    _ = area_id  # 预留：将来可按监区分配网段
    return {
        "ip_address": suggested_ip,
        "device_sn": suggested_sn,
        "node_id": suggested_node,
        "taken_ips": ["%s.%d" % (prefix, octet) for octet in sorted(used)],
    }


@router.post("/probe")
def probe_devices(
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """主动探测全部未删除设备的在线状态，并写回 device.status。

    - 多台设备用线程池并发探测；单台先 ping -c 1 -W 1 <ip>（2s 超时），
      ping 失败/不可用时兜底 TCP connect 80/8765/443/8080（0.8s 超时，通一个即在线）。
    - 只更新 status，不改 last_seen_at（保留 ingest 心跳字段与既有逻辑）。
    - 返回 items[{device_id, ip, online, method}] 与总数/在线数，便于前端提示。
    """
    db = common.get_db(request)
    rows = db.fetch_all(
        "SELECT device_id, ip_address FROM device "
        "WHERE deleted_at IS NULL AND ip_address IS NOT NULL "
        "AND btrim(ip_address) <> '' ORDER BY device_id"
    )
    targets: List[Dict[str, Any]] = []
    for row in rows:
        ip = common.clean_text(row.get("ip_address"))
        if not ip:
            continue
        targets.append({"device_id": str(row["device_id"]), "ip_address": ip})
    started = time.perf_counter()
    results: List[Dict[str, Any]] = []
    if targets:
        workers = min(PROBE_MAX_WORKERS, len(targets))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="device-probe"
        ) as pool:
            results = list(pool.map(_probe_device, targets))
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    online_ids = [str(item["device_id"]) for item in results if item["online"]]
    offline_ids = [str(item["device_id"]) for item in results if not item["online"]]
    if online_ids:
        db.execute(
            "UPDATE device SET status = 'online' "
            "WHERE device_id = ANY(%s) AND deleted_at IS NULL",
            (online_ids,),
        )
    if offline_ids:
        db.execute(
            "UPDATE device SET status = 'offline' "
            "WHERE device_id = ANY(%s) AND deleted_at IS NULL",
            (offline_ids,),
        )
    common.audit(
        db,
        user.get("sub"),
        "device.probe",
        "",
        {
            "total": len(results),
            "online_count": len(online_ids),
            "offline_count": len(offline_ids),
            "elapsed_ms": elapsed_ms,
        },
    )
    return {
        "items": results,
        "total": len(results),
        "online_count": len(online_ids),
        "offline_count": len(offline_ids),
        "elapsed_ms": elapsed_ms,
        "probed_at": common.now_ms(),
    }


@router.delete("/{device_id}")
def delete_device(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """软删设备：deleted_at=now、status='retired'、inmate_id=NULL，消息历史保留。"""
    db = common.get_db(request)
    if common.get_device(db, device_id) is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    common.execute_checked(
        db,
        "UPDATE device SET deleted_at = %s, status = 'retired', inmate_id = NULL "
        "WHERE device_id = %s AND deleted_at IS NULL",
        (common.now_ms(), str(device_id)),
    )
    common.audit(
        db, user.get("sub"), "device.delete", device_id, {"deleted": True}
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# 基准线（device ↔ baseline 1:1，2026-12-04）
#
# 数据位置：<cwd>/sy_data/emotion_baselines/（由 app.emotion_store 统一管理）
# key：device.node_id（缺省回退 ip_address / device_id），与流水线
#      app.pipeline.baseline_key_for_event 的口径一致。
# 校准来源两种：
#   ① 上传 1~10 段 WAV（base64 JSON，避免引入 python-multipart 新依赖）
#   ② 从 sy_data/emotion_demo/profiles/<名字>/baseline.json 导入（Demo 采的档案）
# ---------------------------------------------------------------------------

BASELINE_FEATURE_META: Dict[str, Dict[str, str]] = {
    "f0_median": {"label": "音高", "unit": "Hz"},
    "f0_iqr": {"label": "语调起伏", "unit": "Hz"},
    "f0_std": {"label": "音高波动", "unit": "Hz"},
    "syllable_rate": {"label": "语速", "unit": "个/秒"},
    "rms_db_mean": {"label": "音量", "unit": "dB"},
    "rms_db_std": {"label": "音量波动", "unit": "dB"},
    "pause_ratio": {"label": "停顿占比", "unit": "比例"},
    "voiced_ratio": {"label": "有声占比", "unit": "比例"},
    "spectral_centroid_mean": {"label": "音色亮度", "unit": "Hz"},
    "peak_db": {"label": "峰值", "unit": "dBFS"},
    "clipping_ratio": {"label": "削波占比", "unit": "比例"},
    "duration_s": {"label": "片段时长", "unit": "s"},
    "char_rate": {"label": "字速", "unit": "字/秒"},
}
BASELINE_MAX_FILES = 10
BASELINE_MAX_BYTES = 8 * 1024 * 1024


def _baseline_key(device: Dict[str, Any]) -> str:
    """设备 -> 基线 key（与流水线一致：node_id 优先，其次 ip，最后 device_id）。"""
    return str(
        device.get("node_id") or device.get("ip_address") or device.get("device_id") or ""
    ).strip()


def _baseline_summary(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not record:
        return None
    return {
        "key": record.get("key"),
        "node_id": record.get("node_id"),
        "inmate_id": record.get("inmate_id"),
        "source": record.get("source"),
        "sample_count": int(record.get("sample_count") or 0),
        "quality": record.get("quality") or "",
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _baseline_dims(baseline: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """基线 feature_stats -> 可读的四维/全部特征行（给设备页弹窗看）。"""
    stats = (baseline or {}).get("feature_stats") or {}
    rows: List[Dict[str, Any]] = []
    if not isinstance(stats, dict):
        return rows
    for name, stat in stats.items():
        if not isinstance(stat, dict):
            continue
        meta = BASELINE_FEATURE_META.get(name) or {"label": name, "unit": ""}
        rows.append(
            {
                "name": name,
                "label": meta["label"],
                "unit": meta["unit"],
                "median": stat.get("median"),
                "mad": stat.get("mad"),
            }
        )
    order = {name: index for index, name in enumerate(BASELINE_FEATURE_META)}
    rows.sort(key=lambda row: order.get(str(row["name"]), 99))
    return rows


def _demo_profiles_root() -> str:
    return os.path.abspath(os.path.join(os.getcwd(), "sy_data", "emotion_demo", "profiles"))


def _demo_profile_dir(name: str) -> str:
    safe = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "_", str(name or "")).strip("_")[:48]
    if not safe:
        raise PortalError("E_INVALID", "档案名不合法", 400)
    root = _demo_profiles_root()
    path = os.path.abspath(os.path.join(root, safe))
    if path != root and not path.startswith(root + os.sep):
        raise PortalError("E_INVALID", "档案名不合法", 400)
    return path


class BaselineWavItem(BaseModel):
    """一段 WAV 的 base64（调用方读文件后转 base64 放进来）。"""

    name: Optional[str] = None
    b64: str


class BaselinePayload(BaseModel):
    """PUT /api/devices/{id}/baseline 请求体。"""

    #: profile = 从 Demo 档案导入；wav = 上传若干段 WAV 现场校准
    source: str = "profile"
    profile: Optional[str] = None
    files: Optional[List[BaselineWavItem]] = None


@router.get("/baseline-profiles")
def list_baseline_profiles(
    request: Request,
    user: CurrentUser,
) -> dict:
    """可导入的 Demo 档案列表（sy_data/emotion_demo/profiles）。"""
    root = _demo_profiles_root()
    items: List[Dict[str, Any]] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            folder = os.path.join(root, name)
            if not os.path.isdir(folder):
                continue
            samples = usable = 0
            jsonl = os.path.join(folder, "samples.jsonl")
            if os.path.exists(jsonl):
                try:
                    with open(jsonl, "r", encoding="utf-8") as handle:
                        for line in handle:
                            line = line.strip()
                            if not line:
                                continue
                            samples += 1
                            try:
                                if bool((json.loads(line).get("features") or {}).get("usable")):
                                    usable += 1
                            except ValueError:
                                continue
                except OSError:
                    pass
            quality = "-"
            baseline_path = os.path.join(folder, "baseline.json")
            if os.path.exists(baseline_path):
                try:
                    with open(baseline_path, "r", encoding="utf-8") as handle:
                        quality = str((json.load(handle).get("baseline") or {}).get("quality") or "-")
                except (OSError, ValueError):
                    quality = "?"
            items.append(
                {"name": name, "samples": samples, "usable": usable, "quality": quality}
            )
    return {"items": items, "total": len(items), "root": root}


@router.get("/{device_id}/baseline")
def get_device_baseline(
    device_id: str,
    request: Request,
    user: CurrentUser,
) -> dict:
    """查看一台设备的基准线（一台设备最多一份）。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    record = emotion_store.load_record(key) if key else None
    return {
        "device_id": device_id,
        "key": key,
        "exists": bool(record),
        "record": _baseline_summary(record),
        "dims": _baseline_dims((record or {}).get("baseline")),
    }


@router.put("/{device_id}/baseline")
def save_device_baseline(
    device_id: str,
    body: BaselinePayload,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """校准（新建/覆盖）一台设备的基准线。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    if not key:
        raise PortalError("E_INVALID", "设备缺少 node_id/IP，无法绑定基准线", 400)

    source = str(body.source or "").strip().lower()
    origin = ""
    if source == "profile":
        name = str(body.profile or "").strip()
        if not name:
            raise PortalError("E_INVALID", "请选择要导入的档案", 400)
        folder = _demo_profile_dir(name)
        baseline_path = os.path.join(folder, "baseline.json")
        if not os.path.exists(baseline_path):
            raise PortalError("E_NOT_FOUND", "档案不存在或还没建基线：%s" % name, 404)
        try:
            with open(baseline_path, "r", encoding="utf-8") as handle:
                baseline = (json.load(handle) or {}).get("baseline")
        except (OSError, ValueError) as exc:
            raise PortalError("E_INVALID", "档案基线读取失败：%s" % exc, 400)
        if not isinstance(baseline, dict):
            raise PortalError("E_INVALID", "档案基线格式不对", 400)
        origin = "profile:%s" % name
    elif source == "wav":
        files = body.files or []
        if not files:
            raise PortalError("E_INVALID", "至少上传 1 段 WAV", 400)
        if len(files) > BASELINE_MAX_FILES:
            raise PortalError("E_INVALID", "一次最多 %d 段" % BASELINE_MAX_FILES, 400)
        features: List[Dict[str, Any]] = []
        for index, item in enumerate(files):
            try:
                raw = base64.b64decode(item.b64 or "", validate=False)
            except Exception:
                raise PortalError("E_INVALID", "第 %d 段 base64 解码失败" % (index + 1), 400)
            if not raw:
                raise PortalError("E_INVALID", "第 %d 段是空文件" % (index + 1), 400)
            if len(raw) > BASELINE_MAX_BYTES:
                raise PortalError("E_INVALID", "第 %d 段超过 %d MB" % (index + 1, BASELINE_MAX_BYTES // 1024 // 1024), 400)
            try:
                features.append(emotion_baseline.extract_features(wav_bytes=raw))
            except Exception as exc:
                raise PortalError("E_INVALID", "第 %d 段解析失败：%s" % (index + 1, exc), 400)
        baseline = emotion_baseline.build_baseline(features)
        origin = "upload"
    else:
        raise PortalError("E_INVALID", "source 只能是 profile 或 wav", 400)

    stats = baseline.get("feature_stats") or {}
    if not stats:
        raise PortalError("E_INVALID", "没有可用样本（检查时长/有声比/信噪比）", 400)
    record = emotion_store.save_baseline(
        key,
        baseline,
        node_id=str(device.get("node_id") or key),
        inmate_id=str(device.get("inmate_id") or ""),
        source="device-page:%s" % origin,
    )
    common.audit(
        db,
        user.get("sub"),
        "device.baseline.save",
        device_id,
        {"key": key, "source": origin, "sample_count": record.get("sample_count")},
    )
    return {
        "ok": True,
        "device_id": device_id,
        "key": key,
        "record": _baseline_summary(record),
        "dims": _baseline_dims(baseline),
        "warning": None
        if record.get("quality") == "ok"
        else "可用样本少于 5 段，基线只能作参考（quality=%s）" % record.get("quality"),
    }


@router.delete("/{device_id}/baseline")
def delete_device_baseline(
    device_id: str,
    request: Request,
    user: Dict[str, Any] = RequireManager,
) -> dict:
    """删除设备基准线；删除后该设备不再产生偏离证据（流水线按无基线处理）。"""
    db = common.get_db(request)
    device = common.get_device(db, device_id)
    if device is None:
        raise PortalError("E_NOT_FOUND", "设备不存在或已删除", 404)
    key = _baseline_key(device)
    if not key or emotion_store.load_record(key) is None:
        raise PortalError("E_NOT_FOUND", "该设备还没有基准线", 404)
    emotion_store.delete_baseline(key)
    common.audit(db, user.get("sub"), "device.baseline.delete", device_id, {"key": key})
    return {"ok": True, "device_id": device_id, "key": key}
