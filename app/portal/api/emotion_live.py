"""实时偏离监测（试验）：浏览器 4~5 秒切片 → 个人基线偏离 → 亢奋/低落/正常。

定位
----
- 演示用实时链路：浏览器麦克风 4 秒切片 → WAV/base64 → 复用
  app.emotion_baseline 的特征提取/基线/评分，输出「相对个人正常声音的偏离提示」。
- 只给提示、不做情绪分类、不自动报警；文案固定「仅供参考，需人工复核」。
- 校准样本与评分仍在**进程内存**（最多 100 个会话）；校准完成第 5 段时，若带
  node_key 则把基线持久化到 app.emotion_store 的共享文件存储
  （默认 sy_data/emotion_baselines/，可用 WSCF_EMOTION_BASELINE_DIR 覆盖）。
  portal 与 wscf-api 流水线同机同用户、同 cwd，流水线据此读取基线参与判级；
  页面刷新/服务重启后，score 仍可按同一 node_key 从磁盘加载基线继续监测。

接口（全部要求登录，路由最终挂载在 /api/emotion/live 下）
---------------------------------------------------------
POST /baseline              追加一段校准音频；样本数 >= 5 时建立/刷新个人基线并持久化
POST /score                 会话内存基线优先，否则按 node_key 从共享存储加载后打分
GET  /status                会话状态（样本数 / 是否就绪；带 node_key 时附磁盘基线状态）
GET  /baselines             已持久化的设备基线列表（可按 node_key 过滤）
DELETE /baseline/{key}      删除已持久化的设备基线（幂等）
DELETE /session/{id}        重置会话（清空样本与内存基线，不影响已持久化基线）

node_key 约定
-------------
设备节点标识（device.node_id 优先，如 cell-07-bed-01；没有则用设备 IP），
baseline 接口在采满第 5 段时必须提供，否则 400 E_NODE_KEY_REQUIRED；
同一 node_key 重复校准/追加会覆盖同一份记录（created_at 保留、updated_at 刷新）。

错误统一走 app.portal.errors.PortalError：
- E_INVALID_PAYLOAD   参数/session_id/base64/node_key 不合法（400）
- E_NODE_KEY_REQUIRED 采满校准样本但未提供 node_key（400）
- E_AUDIO_INVALID     WAV 解析失败（400）
- E_AUDIO_TOO_LARGE   解码后音频超过 2MB（413）
- E_AUDIO_UNUSABLE    音频质量门控未通过（400）
- E_NO_BASELINE       会话与共享存储都没有可用基线（409）
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query
from pydantic import BaseModel, field_validator

from app import emotion_baseline as baseline_lib
from app import emotion_store

from ..auth import CurrentUser
from ..errors import PortalError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/emotion/live", tags=["emotion-live"])

# ---------------------------------------------------------------------------
# 可调常量（阈值集中在此，前端不写死）
# ---------------------------------------------------------------------------

#: 建立个人基线所需的可用样本数。
#: 2026-12-03 由 5 提高到 10：5 句时逐特征 MAD 过小，留出正常话的偏离分
#: 平均 6.57（27 段里 26 段 alarm），几乎任何话都被判为偏离；10 句明显收敛。
BASELINE_SAMPLE_TARGET = 15

#: 单段音频解码后体积上限（2MB；浏览器 4s@16k/16bit 单声道约 128KB）。
MAX_AUDIO_BYTES = 2 * 1024 * 1024

#: 内存会话上限；超出按 LRU 淘汰最久未使用的会话。
MAX_SESSIONS = 100

#: 单个会话最多保留的校准样本数（防止长期调用无限增长；基线始终用最近样本）。
MAX_SAMPLES_PER_SESSION = 40

#: session_id 只允许 URL 安全字符（前端用 uuid）。
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

#: node_key（设备节点标识）长度上限：既作 emotion_store 的文件 key，也作 DELETE 路径参数。
NODE_KEY_MAX_LEN = 128

#: node_key 允许字母/数字/._:@-（IP、cell-07-bed-01 等），不含 "/" 以保证可作 URL 路径片段。
NODE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")

#: 方向阈值：direction >= 该值为「亢奋」，<= -该值为「低落」，否则「正常」。
#: 2026-12-03 由 0.3 提高到 1.0：音高特征尺度下限为 5Hz，0.3 个 z 仅相当于
#: 1.5Hz 音高差，实测 37% 的正常说话被误判「亢奋」；1.0 时降到约 4%。
#: 2026-12-03 由 1.0 提高到 2.0（用户口径：正负两边都更难触发，宁可少报不误报）。
DIRECTION_LABEL_THRESHOLD = 2.0

LABEL_HIGH = "亢奋"
LABEL_LOW = "低落"
LABEL_NORMAL = "正常"

#: 展示文案（前端直接展示，后端集中管理，保证「仅供参考」口径一致）。
HINT_HIGH = "偏离个人正常水平偏高，可能亢奋（仅供参考，需人工复核）"
HINT_LOW = "偏离个人正常水平偏低，可能低落/抑制（仅供参考，需人工复核）"
HINT_NORMAL = "接近个人正常水平（仅供参考，需人工复核）"
HINT_UNUSABLE = "本段音频不可用，未给出偏离结果（仅供参考，需人工复核）"

LABEL_HINTS: Dict[str, str] = {
    LABEL_HIGH: HINT_HIGH,
    LABEL_LOW: HINT_LOW,
    LABEL_NORMAL: HINT_NORMAL,
}


# ---------------------------------------------------------------------------
# 会话存储（进程内存 + threading.Lock）
# ---------------------------------------------------------------------------


class LiveSession:
    """一个浏览器会话的校准样本与基线（全部内存态）。"""

    __slots__ = ("session_id", "samples", "baseline", "created_by", "created_at", "updated_at")

    def __init__(self, session_id: str, created_by: str = "") -> None:
        self.session_id = session_id
        self.samples: List[Dict[str, Any]] = []
        self.baseline: Optional[Dict[str, Any]] = None
        self.created_by = created_by
        self.created_at = time.time()
        self.updated_at = self.created_at

    def status(self) -> Dict[str, Any]:
        """对外状态：样本数 / 还差几段 / 是否就绪 / 基线质量。"""
        count = len(self.samples)
        baseline = self.baseline
        if baseline is not None:
            quality = str(baseline.get("quality") or "unknown")
        elif count > 0:
            quality = "collecting"
        else:
            quality = "empty"
        return {
            "session_id": self.session_id,
            "exists": True,
            "sample_count": count,
            "need": max(0, BASELINE_SAMPLE_TARGET - count),
            "ready": baseline is not None,
            "quality": quality,
            "target": BASELINE_SAMPLE_TARGET,
        }


class LiveSessionStore:
    """线程安全的内存会话字典（最多 MAX_SESSIONS 个，LRU 淘汰）。"""

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self._lock = threading.Lock()
        self._sessions: "OrderedDict[str, LiveSession]" = OrderedDict()
        self._max_sessions = max(1, int(max_sessions))

    def _touch(self, session: LiveSession) -> None:
        session.updated_at = time.time()

    def _get_locked(self, session_id: str) -> Optional[LiveSession]:
        session = self._sessions.get(session_id)
        if session is not None:
            self._sessions.move_to_end(session_id)
            self._touch(session)
        return session

    def status(self, session_id: str) -> Dict[str, Any]:
        """查询状态；不存在的会话返回 exists=False（不自动创建）。"""
        with self._lock:
            session = self._get_locked(session_id)
            if session is None:
                return {
                    "session_id": session_id,
                    "exists": False,
                    "sample_count": 0,
                    "need": BASELINE_SAMPLE_TARGET,
                    "ready": False,
                    "quality": "empty",
                    "target": BASELINE_SAMPLE_TARGET,
                }
            return session.status()

    def get_baseline(self, session_id: str) -> Optional[Dict[str, Any]]:
        """取当前基线（未建立返回 None）。"""
        with self._lock:
            session = self._get_locked(session_id)
            return session.baseline if session is not None else None

    def add_sample(
        self,
        session_id: str,
        features: Dict[str, Any],
        created_by: str = "",
    ) -> Dict[str, Any]:
        """追加一个已通过质量门控的校准样本；样本够数时建立/刷新基线。"""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                if len(self._sessions) >= self._max_sessions:
                    evicted_id, _ = self._sessions.popitem(last=False)
                    logger.info(
                        "实时监测会话达上限 %d，淘汰最久未用会话 %s",
                        self._max_sessions,
                        evicted_id,
                    )
                session = LiveSession(session_id, created_by=created_by)
                self._sessions[session_id] = session
            else:
                self._sessions.move_to_end(session_id)

            session.samples.append(dict(features))
            if len(session.samples) > MAX_SAMPLES_PER_SESSION:
                del session.samples[: len(session.samples) - MAX_SAMPLES_PER_SESSION]
            self._touch(session)

            if len(session.samples) >= BASELINE_SAMPLE_TARGET:
                session.baseline = baseline_lib.build_baseline(session.samples)
            return session.status()

    def delete(self, session_id: str) -> bool:
        """重置会话；返回是否真的删除了已存在的会话。"""
        with self._lock:
            existed = session_id in self._sessions
            self._sessions.pop(session_id, None)
            return existed


#: 模块级单例（uvicorn 单进程内共享；多 worker 部署时各进程独立）。
STORE = LiveSessionStore()


# ---------------------------------------------------------------------------
# 请求体与工具
# ---------------------------------------------------------------------------


class AudioPayload(BaseModel):
    """POST /baseline 与 POST /score 的公共请求体。"""

    session_id: str
    audio_base64: str
    #: 设备节点标识（如 cell-07-bed-01 / 设备 IP）：baseline 持久化时必填；
    #: score 在会话无内存基线时用它从 emotion_store 加载（页面刷新/重启后继续监测）。
    node_key: Optional[str] = None
    #: 犯人 ID（可空）：仅随基线记录持久化，便于后台/流水线追溯；score 不使用。
    inmate_id: Optional[str] = None

    @field_validator("session_id")
    @classmethod
    def _session_id_valid(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not SESSION_ID_RE.match(text):
            raise ValueError("session_id 需为 8~64 位 [A-Za-z0-9_-] 字符")
        return text

    @field_validator("audio_base64")
    @classmethod
    def _audio_not_blank(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("audio_base64 必填")
        return text


def _require_session_id(value: Any) -> str:
    """路径/查询参数里的 session_id 校验。"""
    text = str(value or "").strip()
    if not SESSION_ID_RE.match(text):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "session_id 需为 8~64 位 [A-Za-z0-9_-] 字符",
            400,
        )
    return text


def _clean_optional_text(value: Any) -> Optional[str]:
    """可空文本：None/空白 -> None，否则去首尾空白。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_node_key(value: Any) -> Optional[str]:
    """校验并规范化 node_key；空 -> None，非法 -> 400 E_INVALID_PAYLOAD。"""
    text = _clean_optional_text(value)
    if text is None:
        return None
    if len(text) > NODE_KEY_MAX_LEN or not NODE_KEY_RE.match(text):
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "node_key 需为 1~%d 位设备节点标识（字母/数字/._:@-，如 cell-07-bed-01 或设备 IP）"
            % NODE_KEY_MAX_LEN,
            400,
        )
    return text


def _normalize_inmate_id(value: Any) -> Optional[str]:
    """校验可空 inmate_id（仅长度保护）；空 -> None。"""
    text = _clean_optional_text(value)
    if text is None:
        return None
    if len(text) > NODE_KEY_MAX_LEN:
        raise PortalError(
            "E_INVALID_PAYLOAD",
            "inmate_id 过长（最多 %d 字符）" % NODE_KEY_MAX_LEN,
            400,
        )
    return text


def _record_summary(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """emotion_store 记录 -> 对外摘要（隐藏 baseline 特征本体）。"""
    if not isinstance(record, dict):
        return None
    return {
        "key": record.get("key"),
        "node_id": record.get("node_id"),
        "inmate_id": record.get("inmate_id"),
        "sample_count": record.get("sample_count"),
        "quality": record.get("quality"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _persist_baseline(
    node_key: str,
    baseline: Dict[str, Any],
    inmate_id: Optional[str],
) -> Dict[str, Any]:
    """把会话基线写入共享文件存储（portal 与流水线共用目录；同 key 覆盖）。"""
    try:
        return emotion_store.save_baseline(
            node_key,
            baseline,
            node_id=node_key,
            inmate_id=inmate_id or "",
            source="live",
        )
    except ValueError as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "基线保存失败：%s" % exc, 400
        ) from exc
    except OSError as exc:  # pragma: no cover - 磁盘异常
        logger.exception("基线写入失败 node_key=%s", node_key)
        raise PortalError("E_INTERNAL", "基线写入失败", 500) from exc


def _load_stored_baseline(node_key: str) -> Optional[Dict[str, Any]]:
    """按 node_key 从共享存储加载基线本体；无记录 -> None。"""
    try:
        return emotion_store.load_baseline(node_key)
    except ValueError as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "node_key 不合法：%s" % exc, 400
        ) from exc
    except OSError as exc:  # pragma: no cover - 磁盘异常
        logger.exception("基线读取失败 node_key=%s", node_key)
        raise PortalError("E_INTERNAL", "基线读取失败", 500) from exc


def _decode_audio(audio_base64: Any) -> bytes:
    """base64（可带 data URL 前缀）→ WAV 字节，限制解码后 2MB。"""
    raw = str(audio_base64 or "").strip()
    if not raw:
        raise PortalError("E_INVALID_PAYLOAD", "audio_base64 必填", 400)
    head = raw[:5].lower()
    if head.startswith("data:"):
        comma = raw.find(",")
        if comma < 0:
            raise PortalError(
                "E_INVALID_PAYLOAD", "data URL 格式的 audio_base64 缺少逗号分隔符", 400
            )
        raw = raw[comma + 1 :]
    raw = "".join(raw.split())  # 容忍换行/空白
    if not raw:
        raise PortalError("E_INVALID_PAYLOAD", "audio_base64 为空", 400)
    # base64 字符数上限（先于解码做体积保护，避免解出超大对象）。
    max_chars = (MAX_AUDIO_BYTES + 2) // 3 * 4 + 16
    if len(raw) > max_chars:
        raise PortalError(
            "E_AUDIO_TOO_LARGE",
            "音频过大：解码后超过 %dMB 上限" % (MAX_AUDIO_BYTES // (1024 * 1024)),
            413,
        )
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "audio_base64 不是合法 base64", 400
        ) from exc
    if not data:
        raise PortalError("E_INVALID_PAYLOAD", "音频为空", 400)
    if len(data) > MAX_AUDIO_BYTES:
        raise PortalError(
            "E_AUDIO_TOO_LARGE",
            "音频过大：解码后超过 %dMB 上限" % (MAX_AUDIO_BYTES // (1024 * 1024)),
            413,
        )
    return data


def _extract_features(wav_bytes: bytes) -> Dict[str, Any]:
    """调用 emotion_baseline.extract_features（WAV 解析失败 → E_AUDIO_INVALID）。"""
    try:
        return baseline_lib.extract_features(wav_bytes=wav_bytes)
    except ValueError as exc:
        raise PortalError(
            "E_AUDIO_INVALID", "WAV 解析失败：%s" % exc, 400
        ) from exc
    except Exception as exc:  # pragma: no cover - 防御性兜底
        logger.exception("实时监测特征提取失败")
        raise PortalError("E_INTERNAL", "音频特征提取失败", 500) from exc


def _label_for_direction(direction: Any, level: Any = None) -> str:
    """方向 → 亢奋/低落/正常（阈值集中在此，前端不重复判断）。

    2026-12-03（奥卡姆口径）：必须同时满足「偏离显著」和「方向明确」才给标签，
    否则一律「正常」——单看方向会把语速/音高轻微漂移的正常说话判成亢奋或低落。
    level 为 warn/alarm 时才算偏离显著（warn 阈值见 emotion_baseline）。
    """
    try:
        value = float(direction)
    except (TypeError, ValueError):
        return LABEL_NORMAL
    if str(level or "") not in ("warn", "alarm"):
        return LABEL_NORMAL
    if value >= DIRECTION_LABEL_THRESHOLD:
        return LABEL_HIGH
    if value <= -DIRECTION_LABEL_THRESHOLD:
        return LABEL_LOW
    return LABEL_NORMAL


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.post("/baseline")
def add_baseline_sample(body: AudioPayload, user: CurrentUser) -> Dict[str, Any]:
    """追加一段校准音频；累计 5 段可用样本后建立（或刷新）个人基线。

    - 质量门控不通过的片段返回 400 E_AUDIO_UNUSABLE，由前端提示重录；
    - 采满第 5 段时必须带 node_key，否则 400 E_NODE_KEY_REQUIRED（该段不计数，
      补上 node_key 重发同段即可），保证完成校准即有可被流水线读取的持久化基线；
    - 带 node_key 时，样本数 >= 5 后每次追加都会覆盖同一 node_key 的记录。
    """
    wav_bytes = _decode_audio(body.audio_base64)
    features = _extract_features(wav_bytes)
    if not bool(features.get("usable")):
        reason = str(features.get("reason") or "音频质量门控未通过")
        raise PortalError(
            "E_AUDIO_UNUSABLE", "音频不可用，请重录一段：%s" % reason, 400
        )

    node_key = _normalize_node_key(body.node_key)
    inmate_id = _normalize_inmate_id(body.inmate_id)

    # 提前校验：若这一段会让样本数达到目标但没给 node_key，不消耗该样本。
    before = STORE.status(body.session_id)
    if (
        node_key is None
        and int(before.get("sample_count") or 0) + 1 >= BASELINE_SAMPLE_TARGET
    ):
        raise PortalError(
            "E_NODE_KEY_REQUIRED",
            "采满 %d 段后需要 node_key 才能保存设备基线（如 cell-07-bed-01 或设备 IP）"
            % BASELINE_SAMPLE_TARGET,
            400,
        )

    status = STORE.add_sample(
        body.session_id, features, created_by=str(user.get("sub") or "")
    )
    count = int(status["sample_count"])

    saved = False
    key: Optional[str] = None
    node_id: Optional[str] = None
    saved_inmate_id: Optional[str] = None
    saved_at: Optional[int] = None
    if bool(status["ready"]) and node_key is not None:
        baseline = STORE.get_baseline(body.session_id)
        if baseline is not None:
            record = _persist_baseline(node_key, baseline, inmate_id)
            saved = True
            key = str(record.get("key") or node_key)
            node_id = str(record.get("node_id") or node_key)
            saved_inmate_id = str(record.get("inmate_id") or "") or None
            saved_at = record.get("updated_at")

    if status["ready"]:
        message = "基线已建立（quality=%s，样本 %d 段）" % (status["quality"], count)
        if saved:
            message = "基线已建立并保存到设备（quality=%s，样本 %d 段，node_key=%s）" % (
                status["quality"],
                count,
                key,
            )
    else:
        message = "已采集 %d/%d 段，还差 %d 段" % (
            count,
            BASELINE_SAMPLE_TARGET,
            int(status["need"]),
        )
    return {
        "ready": bool(status["ready"]),
        "sample_count": count,
        "need": int(status["need"]),
        "quality": status["quality"],
        "accepted": True,
        "target": BASELINE_SAMPLE_TARGET,
        "threshold": DIRECTION_LABEL_THRESHOLD,
        "message": message,
        "node_key": node_key,
        "saved": saved,
        "key": key,
        "node_id": node_id,
        "inmate_id": saved_inmate_id,
        "saved_at": saved_at,
    }


def _f0_weighted_direction(result: Dict[str, Any]):
    """F0 主导的方向分（试点校准：音高与音高起伏最能区分亢奋/低落）。

    返回 None 时调用方回退到 score_features 的原始 direction。
    """
    z = result.get("feature_z")
    if not isinstance(z, dict):
        return None

    def value(key: str) -> float:
        try:
            return float(z.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    return 0.5 * value("f0_median") + 0.3 * value("f0_iqr") + 0.2 * value("rms_db_mean")


@router.post("/score")
def score_live_sample(body: AudioPayload, user: CurrentUser) -> Dict[str, Any]:
    """给一段音频打分，返回 亢奋 / 低落 / 正常 三种展示标签。

    基线优先级：会话内存基线 → 按 node_key 从 emotion_store 共享存储加载
    （页面刷新/服务重启后仍可继续监测）；两者都没有 → 409 E_NO_BASELINE。
    """
    del user  # 仅要求登录，不做数据归属隔离
    node_key = _normalize_node_key(body.node_key)
    _normalize_inmate_id(body.inmate_id)  # 接受该字段但打分不使用

    baseline = STORE.get_baseline(body.session_id)
    baseline_source: Optional[str] = "session" if baseline is not None else None
    if baseline is None and node_key is not None:
        baseline = _load_stored_baseline(node_key)
        if baseline is not None:
            baseline_source = "store"
    if baseline is None:
        message = "尚未建立个人基线，请先完成校准（连续 %d 段正常说话）" % (
            BASELINE_SAMPLE_TARGET
        )
        if node_key is not None:
            message += "；设备 %s 也没有已保存的基线" % node_key
        raise PortalError("E_NO_BASELINE", message, 409)

    wav_bytes = _decode_audio(body.audio_base64)
    features = _extract_features(wav_bytes)
    result = baseline_lib.score_features(features, baseline)

    if not bool(result.get("usable")):
        return {
            "ready": True,
            "usable": False,
            "node_key": node_key,
            "baseline_source": baseline_source,
            "reason": str(result.get("reason") or "本段音频不可用"),
            "label": None,
            "level": "invalid",
            "deviation": result.get("deviation"),
            "direction": result.get("direction"),
            "hint": HINT_UNUSABLE,
            "threshold": DIRECTION_LABEL_THRESHOLD,
            "baseline_quality": result.get("baseline_quality"),
            "baseline_sample_count": result.get("baseline_sample_count"),
        }

    raw_direction = result.get("direction")
    tuned_direction = _f0_weighted_direction(result)
    direction = tuned_direction if tuned_direction is not None else raw_direction
    label = _label_for_direction(direction, result.get("level"))
    return {
        "ready": True,
        "usable": True,
        "node_key": node_key,
        "baseline_source": baseline_source,
        "deviation": result.get("deviation"),
        "direction": direction,
        "direction_raw": raw_direction,
        "label": label,
        "level": result.get("level"),
        "hint": LABEL_HINTS.get(label, HINT_NORMAL),
        "top_features": result.get("top_features") or [],
        "thresholds": result.get("thresholds"),
        "threshold": DIRECTION_LABEL_THRESHOLD,
        "baseline_quality": result.get("baseline_quality"),
        "baseline_sample_count": result.get("baseline_sample_count"),
        "direction_label": result.get("direction_label"),
    }


@router.get("/status")
def live_status(
    user: CurrentUser,
    session_id: str = Query(..., description="前端生成的会话 uuid（8~64 位）"),
    node_key: Optional[str] = Query(
        default=None,
        description="可选：设备节点标识；返回该设备是否已有持久化基线",
    ),
) -> Dict[str, Any]:
    """查询会话样本数 / 是否已建立基线；带 node_key 时附带磁盘基线状态。"""
    del user
    sid = _require_session_id(session_id)
    key = _normalize_node_key(node_key)
    status = STORE.status(sid)
    status["threshold"] = DIRECTION_LABEL_THRESHOLD
    status["target"] = BASELINE_SAMPLE_TARGET
    status["max_sessions"] = MAX_SESSIONS
    status["max_audio_bytes"] = MAX_AUDIO_BYTES
    status["node_key"] = key
    status["stored_baseline"] = False
    status["stored_record"] = None
    if key is not None:
        try:
            record = emotion_store.load_record(key)
        except OSError:  # pragma: no cover - 磁盘异常时降级为「无记录」
            logger.exception("读取基线记录失败 node_key=%s", key)
            record = None
        status["stored_baseline"] = record is not None
        status["stored_record"] = _record_summary(record)
    return status


@router.delete("/session/{session_id}")
def reset_live_session(session_id: str, user: CurrentUser) -> Dict[str, Any]:
    """重置会话（清空样本与基线）；幂等，未存在也返回 ok。"""
    del user
    sid = _require_session_id(session_id)
    removed = STORE.delete(sid)
    return {"ok": True, "removed": removed, "session_id": sid}


# ---------------------------------------------------------------------------
# 基线持久化（emotion_store 共享文件存储；portal 写入、流水线读取）
# ---------------------------------------------------------------------------


@router.get("/baselines")
def list_live_baselines(
    user: CurrentUser,
    node_key: Optional[str] = Query(
        default=None, description="可选：按设备节点标识精确过滤"
    ),
) -> Dict[str, Any]:
    """列出已持久化的设备基线（与流水线共享 sy_data/emotion_baselines 目录）。

    只返回摘要元信息，不含 baseline 特征本体；created_at/updated_at 为 Unix 毫秒。
    """
    del user
    key = _normalize_node_key(node_key)
    try:
        records = emotion_store.list_records()
    except OSError as exc:  # pragma: no cover - 磁盘异常
        logger.exception("读取基线列表失败")
        raise PortalError("E_INTERNAL", "读取基线列表失败", 500) from exc
    items = [_record_summary(record) for record in records]
    items = [item for item in items if item is not None]
    if key is not None:
        items = [item for item in items if str(item.get("key") or "") == key]
    return {"items": items, "total": len(items)}


@router.delete("/baseline/{key}")
def delete_live_baseline(key: str, user: CurrentUser) -> Dict[str, Any]:
    """删除已持久化的设备基线；幂等（不存在也返回 200、removed=false）。

    仅删除磁盘基线，不影响调用方会话内存中的样本/基线；删除后流水线与 score
    将读不到该 node_key 的基线（需要重新校准）。
    """
    del user
    node_key = _normalize_node_key(key)
    if node_key is None:  # 路径参数非空，理论上到不了这里
        raise PortalError("E_NODE_KEY_REQUIRED", "node_key 不能为空", 400)
    try:
        removed = emotion_store.delete_baseline(node_key)
    except ValueError as exc:
        raise PortalError(
            "E_INVALID_PAYLOAD", "node_key 不合法：%s" % exc, 400
        ) from exc
    except OSError as exc:  # pragma: no cover - 磁盘异常
        logger.exception("删除基线失败 node_key=%s", node_key)
        raise PortalError("E_INTERNAL", "删除基线失败", 500) from exc
    return {"ok": True, "removed": bool(removed), "key": node_key}
