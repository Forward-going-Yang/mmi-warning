"""值班看板：线索列表、分级灯、证据回放、三员投票与台账（Streamlit）。"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_config  # noqa: E402

st.set_page_config(page_title="监所多模态预警 · 值班看板", page_icon="🚨", layout="wide")

LEVEL_META = {
    1: {"label": "L1 立即推送", "color": "#c62828", "text": "#ffffff", "desc": "声光 + 弹窗 + 视频联动"},
    2: {"label": "L2 复核队列", "color": "#f9a825", "text": "#111111", "desc": "进复核队列，不弹窗"},
    3: {"label": "L3 仅统计", "color": "#2e7d32", "text": "#ffffff", "desc": "只做统计，不进台账"},
}
STATUS_LABELS = {
    "new": "新线索",
    "reviewing": "复核中",
    "closed": "已闭合",
    "dismissed": "已排除",
}
RISK_LABELS = {
    "suicide": "自杀",
    "self_harm": "自伤",
    "assault": "伤人",
    "none": "待判",
}
DECISION_LABELS = {"support": "支持", "oppose": "反对", "abstain": "弃权"}
REVIEWER_LABELS = {
    "reviewer_a": "语义侧审核员 A",
    "reviewer_b": "感知侧审核员 B",
    "reviewer_c": "交叉盲审员 C",
}

_ALARM_CSS = """
<style>
.alarm-overlay {
  position: fixed; inset: 0; z-index: 999999; pointer-events: none;
  background: radial-gradient(circle, rgba(255,0,0,0.12), rgba(255,0,0,0.55));
  animation: wscf-alarm-blink 0.9s infinite;
}
@keyframes wscf-alarm-blink {
  0%, 100% { opacity: 0.15; }
  50% { opacity: 0.75; }
}
.wscf-badge {
  display: inline-block; padding: 10px 16px; border-radius: 10px;
  font-weight: 800; font-size: 16px; letter-spacing: 1px;
}
.wscf-card {
  border: 1px solid rgba(128,128,128,0.25); border-radius: 10px;
  padding: 10px 14px; margin-bottom: 8px;
}
.wscf-notice {
  background: #fff8e1; border: 1px solid #ffe082; border-left: 6px solid #f9a825;
  border-radius: 8px; padding: 12px 16px; margin: 6px 0 14px;
  font-size: 15px; line-height: 1.6; color: #5d4037;
}
.wscf-impl {
  display: inline-block; padding: 1px 8px; border-radius: 8px;
  font-size: 12px; font-weight: 600; white-space: nowrap;
}
.wscf-bar {
  display: inline-block; height: 7px; border-radius: 4px; margin-right: 6px;
  vertical-align: middle; background: #90a4ae;
}
</style>
"""

_ALARM_JS = """
<script>
(function () {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) { return; }
    const ctx = new Ctx();
    const gain = ctx.createGain();
    gain.gain.value = 0.12;
    gain.connect(ctx.destination);
    let t = ctx.currentTime;
    for (let i = 0; i < 3; i++) {
      const osc = ctx.createOscillator();
      osc.type = "square";
      osc.frequency.value = i % 2 === 0 ? 880 : 1320;
      osc.connect(gain);
      osc.start(t);
      osc.stop(t + 0.22);
      t += 0.3;
    }
  } catch (err) {
    console.log("audio beep blocked:", err);
  }
})();
</script>
"""


class ApiClientError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


def _api_base() -> str:
    cfg = get_config()
    return str(cfg.console.api_base).rstrip("/")


def _request(
    method: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    raw: bool = False,
    timeout: float = 10.0,
) -> Any:
    base = _api_base()
    url = base + path
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        if query:
            url += "?" + query
    data = None
    headers = {"Accept": "application/json"}
    token = ""
    try:
        token = str(st.session_state.get("auth_token") or "")
    except Exception:
        token = ""
    if token:
        headers["Authorization"] = "Bearer %s" % token
    elif os.environ.get("WSCF_CONSOLE_NO_AUTH") == "1":
        headers["X-Service-Token"] = os.environ.get(
            "WSCF_SERVICE_TOKEN", "wscf-service-local"
        )
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            info = (json.loads(body) or {}).get("error") or {}
        except ValueError:
            info = {}
        raise ApiClientError(
            info.get("code") or "E_HTTP",
            info.get("message") or "HTTP %s: %s" % (exc.code, body[:120]),
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiClientError("E_UNREACHABLE", "中心服务不可达: %s" % exc) from exc
    if raw:
        return body
    try:
        envelope = json.loads(body.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ApiClientError("E_BAD_JSON", "响应不是 JSON") from exc
    if not envelope.get("ok"):
        info = envelope.get("error") or {}
        raise ApiClientError(info.get("code", "E_UNKNOWN"), info.get("message", "unknown error"))
    return envelope.get("data")


def _fmt_ts(ts_ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000.0).strftime("%m-%d %H:%M:%S")
    except (ValueError, OSError, TypeError):
        return "-"


def _badge(level: int) -> str:
    meta = LEVEL_META.get(int(level), LEVEL_META[3])
    return (
        '<span class="wscf-badge" style="background:%s;color:%s">%s</span>'
        % (meta["color"], meta["text"], meta["label"])
    )


def _render_alarm(active_l1: List[Dict[str, Any]]) -> None:
    if not active_l1:
        return
    st.markdown(_ALARM_CSS, unsafe_allow_html=True)
    st.markdown('<div class="alarm-overlay"></div>', unsafe_allow_html=True)
    st.components.v1.html(_ALARM_JS, height=0, width=0)
    newest = active_l1[0]
    st.error(
        "🚨 L1 告警：线索 %s · %s · %s · %s"
        % (
            newest.get("clue_id"),
            newest.get("room") or newest.get("node_id"),
            RISK_LABELS.get(str(newest.get("risk_dir")), "待判"),
            _fmt_ts(newest.get("ts")),
        )
    )
    st.caption(
        "说明：看板声光只是本地提示，不等于签收。"
        "L1 已按规则推送给值班民警 + 带班领导，请在手机端或侧边栏「我的待签收」签收；"
        "未签收会按 60/180/300 秒升级。"
    )
    if st.button("确认告警，停止声光", type="primary", key="ack_alarm"):
        st.session_state["alarm_ack_until"] = time.time()
        st.rerun()


def _load_clues(
    level: Optional[int],
    status: Optional[str],
    limit: int,
    from_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """拉线索；from_ms 用于实时看板，只取该时刻之后产生的线索。"""
    params: Dict[str, Any] = {"level": level, "status": status, "limit": limit}
    if from_ms is not None:
        params["from"] = int(from_ms)
    data = _request("GET", "/v1/clues", params=params)
    return list(data.get("items") or [])


def _load_clue(clue_id: str) -> Dict[str, Any]:
    return _request("GET", "/v1/clues/%s" % urllib.parse.quote(clue_id, safe=""))


def _load_ledger(limit: int, level: Optional[int]) -> List[Dict[str, Any]]:
    data = _request("GET", "/v1/ledger", params={"limit": limit, "level": level})
    return list(data.get("items") or [])


def _load_schedule() -> Dict[str, Any]:
    """读取当前生效作息表。"""
    return _request("GET", "/v1/schedule") or {}


def _render_schedule() -> None:
    """作息设置：选择监室设定熄灯/起床时间，保存后立即影响黑话的时段判断。"""
    st.subheader("作息设置（熄灯 / 起床）")
    st.caption(
        "黑话命中后，如果触发时刻落在该监室的熄灯时段内，会至少升为 L2 并推送值班民警；"
        "白天正常语境只留档。保存后约 10 秒内生效。"
    )
    try:
        data = _load_schedule()
    except ApiClientError as exc:
        st.error("作息表加载失败：%s" % exc.message)
        return
    schedule = data.get("schedule") or {}
    default = schedule.get("default") or {}
    rooms = schedule.get("rooms") or {}
    st.caption(
        "来源：%s%s"
        % (
            "看板配置" if data.get("source") == "rule" else "内置默认",
            (" · 版本 %s" % data.get("version")) if data.get("version") else "",
        )
    )

    with st.form(key="schedule_form"):
        st.markdown("#### 默认作息（未单独配置的监室使用）")
        columns = st.columns(2)
        default_out = columns[0].text_input(
            "熄灯时间（HH:MM）", value=str(default.get("lights_out") or "21:00"), key="sched_default_out"
        )
        default_wake = columns[1].text_input(
            "起床时间（HH:MM）", value=str(default.get("wake") or "06:00"), key="sched_default_wake"
        )
        st.markdown("#### 监室覆盖（可选，逐行填写）")
        room_df = pd.DataFrame(
            [
                {
                    "监室": room,
                    "熄灯": str((cfg or {}).get("lights_out") or ""),
                    "起床": str((cfg or {}).get("wake") or ""),
                }
                for room, cfg in sorted(rooms.items())
            ]
            or [{"监室": "", "熄灯": "", "起床": ""}],
        )
        edited = st.data_editor(
            room_df,
            num_rows="dynamic",
            use_container_width=True,
            key="sched_rooms_editor",
            column_config={
                "监室": st.column_config.TextColumn("监室", help="例如 监室A / cell-07"),
                "熄灯": st.column_config.TextColumn("熄灯", help="HH:MM，例如 21:30"),
                "起床": st.column_config.TextColumn("起床", help="HH:MM，例如 06:30"),
            },
        )
        submitted = st.form_submit_button("保存作息表", type="primary")

    if not submitted:
        return
    rooms_payload: Dict[str, Dict[str, str]] = {}
    for _idx, row in edited.iterrows():
        room = str(row.get("监室") or "").strip()
        out = str(row.get("熄灯") or "").strip()
        wake = str(row.get("起床") or "").strip()
        if not room:
            continue
        if not out or not wake:
            st.warning("监室「%s」缺少熄灯或起床时间，已跳过。" % room)
            continue
        rooms_payload[room] = {"lights_out": out, "wake": wake}
    try:
        result = _request(
            "POST",
            "/v1/schedule",
            payload={
                "default": {
                    "lights_out": str(default_out).strip(),
                    "wake": str(default_wake).strip(),
                },
                "rooms": rooms_payload,
                "note": "看板更新作息表",
            },
            timeout=15.0,
        )
    except ApiClientError as exc:
        st.error("保存失败：%s" % exc.message)
        return
    st.success(
        "已保存（版本 %s）：默认 %s–%s，%d 个监室覆盖。"
        % (
            (result or {}).get("version") or "-",
            str(default_out).strip(),
            str(default_wake).strip(),
            len(rooms_payload),
        )
    )


def _load_suppressed(limit: int = 100) -> Dict[str, Any]:
    """读取黑话留档（命中黑话但语义正常，不计线索）。"""
    return _request("GET", "/v1/suppressed", params={"limit": limit}) or {}


def _render_health() -> None:
    try:
        health = _request("GET", "/v1/health")
    except ApiClientError as exc:
        st.warning("健康检查失败：%s" % exc.message)
        return
    columns = st.columns(6)
    keys = [("llm", "LLM"), ("asr", "ASR"), ("emotion", "情绪"), ("vector", "向量"), ("db", "数据库"), ("edge", "接入")]
    for column, (key, label) in zip(columns, keys, strict=False):
        ready = bool(health.get(key))
        column.metric(label, "就绪" if ready else "未就绪", delta=None)
    st.caption(
        "服务版本 %s · 运行 %s 秒 · 总体就绪：%s"
        % (health.get("version", "-"), health.get("uptime_s", "-"), "是" if health.get("ready") else "否")
    )


def _render_votes(clue: Dict[str, Any]) -> None:
    votes = clue.get("votes") or {}
    st.subheader("三员投票")
    st.caption("当前第 %s 轮；未消解反对 %d 条" % (votes.get("round", 1), len(votes.get("objections") or [])))
    columns = st.columns(3)
    for column, reviewer in zip(columns, ("reviewer_a", "reviewer_b", "reviewer_c"), strict=False):
        vote = votes.get(reviewer) or {}
        decision = str(vote.get("decision") or "abstain")
        color = {"support": "#c62828", "oppose": "#1565c0", "abstain": "#757575"}.get(decision, "#757575")
        column.markdown(
            '<div class="wscf-card"><b>%s</b><br>'
            '<span style="color:%s;font-weight:700">%s</span> · 置信度 %.2f<br>'
            '<span style="font-size:13px">%s</span></div>'
            % (
                REVIEWER_LABELS[reviewer],
                color,
                DECISION_LABELS.get(decision, decision),
                float(vote.get("conf") or 0.0),
                str(vote.get("reason") or "未投票"),
            ),
            unsafe_allow_html=True,
        )
    if votes.get("objections"):
        st.warning("未消解反对票：" + json.dumps(votes["objections"], ensure_ascii=False))
    if votes.get("chair_summary"):
        st.info("主席汇总：" + str(votes["chair_summary"]))


def _render_evidence(clue: Dict[str, Any]) -> None:
    st.subheader("证据链与回放")
    evidence = clue.get("evidence") or []
    if not evidence:
        st.caption("暂无可展示证据。")
        return
    for index, item in enumerate(evidence):
        raw_ref = item.get("raw_ref") or {}
        audio_seg = str(raw_ref.get("audio_seg") or "")
        clip_ref = audio_seg.split(":")[0] if ":" in audio_seg else audio_seg
        title = "#%d · %s / %s · 可靠性 %.2f" % (
            index + 1,
            item.get("modality"),
            item.get("etype"),
            float(item.get("reliability") or 0.0),
        )
        with st.expander(title, expanded=index == 0):
            st.write(item.get("proposition") or "")
            st.code(
                json.dumps(
                    {"audio_seg": audio_seg or None, "video_seg": raw_ref.get("video_seg")},
                    ensure_ascii=False,
                ),
                language="json",
            )
            if clip_ref:
                if st.button("加载并播放证据切片", key="play_%s_%d" % (clue.get("clue_id"), index)):
                    try:
                        audio_bytes = _request(
                            "GET",
                            "/v1/evidence/%s" % urllib.parse.quote(clip_ref, safe="/"),
                            raw=True,
                        )
                        st.session_state["audio_%s" % clue.get("clue_id")] = audio_bytes
                    except ApiClientError as exc:
                        st.warning("证据不可用：%s" % exc.message)
                audio_bytes = st.session_state.get("audio_%s" % clue.get("clue_id"))
                if audio_bytes:
                    st.audio(audio_bytes, format="audio/wav")


PUSH_STATUS_LABELS = {
    "pending": "待签收",
    "acked": "已签收",
    "escalated": "已升级",
    "expired": "已超时",
}


def _load_pushes(clue_id: str) -> List[Dict[str, Any]]:
    """按线索查推送记录；接口不可用时返回空列表，不影响其它区块。"""
    try:
        data = _request("GET", "/v1/push", params={"clue_id": clue_id, "limit": 50})
        return list(data.get("items") or [])
    except ApiClientError:
        return []


def _render_push_stats() -> None:
    """侧边栏：推送与签收总体情况。"""
    try:
        data = _request("GET", "/v1/push/stats")
    except ApiClientError:
        st.caption("推送统计不可用（接口未启用）")
        return
    st.divider()
    st.subheader("推送与签收")
    if not data.get("enabled", True):
        st.caption("推送模块已关闭")
        return
    columns = st.columns(2)
    columns[0].metric("待签收", data.get("pending", 0))
    columns[1].metric("已签收", data.get("acked", 0))
    columns = st.columns(2)
    columns[0].metric("已升级", data.get("escalated", 0))
    columns[1].metric("已超时", data.get("expired", 0))
    st.caption("在线终端 %s 个" % data.get("connections", 0))


def _edge_admin_url() -> str:
    """边缘盒管理地址：环境变量 WSCF_EDGE_ADMIN_URL 优先，其次 config.console.edge_admin_url。"""
    env = os.environ.get("WSCF_EDGE_ADMIN_URL")
    if env:
        return env.strip().rstrip("/")
    return str(get_config().console.edge_admin_url).rstrip("/")


def _edge_get_state(base: str) -> Optional[Dict[str, Any]]:
    """GET /admin/state → data（含 paused 等）；连不上 / 非 ok 均返回 None，不抛断整页。"""
    try:
        with urllib.request.urlopen(base + "/admin/state", timeout=3.0) as response:
            body = response.read()
        envelope = json.loads(body.decode("utf-8", "replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return None
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        return None
    data = envelope.get("data")
    return data if isinstance(data, dict) else None


def _edge_post_action(base: str, path: str) -> bool:
    """POST /admin/pause | /admin/resume；成功返回 True，否则返回 False。"""
    try:
        request = urllib.request.Request(
            base + path, data=b"", headers={"Accept": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=3.0) as response:
            body = response.read()
        envelope = json.loads(body.decode("utf-8", "replace"))
        return bool(isinstance(envelope, dict) and envelope.get("ok"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return False


def _render_edge_control() -> None:
    """侧边栏：边缘采集控制——远程暂停/恢复边缘盒对节点音频的接收（登录后可见）。"""
    st.subheader("边缘采集控制")
    base = _edge_admin_url()
    st.caption("边缘：%s" % base)

    flash = st.session_state.pop("edge_flash", None)
    if flash:
        kind, text = flash
        (st.success if kind == "ok" else st.error)(text)

    state = _edge_get_state(base)
    if state is None:
        st.error("边缘不可达：%s" % base)
    else:
        paused = bool(state.get("paused"))
        st.metric("边缘采集", "暂停中" if paused else "接收中")
        st.caption(
            "运行 %s 秒 · 片段 %s · 事件 %s · 上报 %s"
            % (
                state.get("uptime_s", "-"),
                state.get("segments", "-"),
                state.get("events", "-"),
                state.get("reported", "-"),
            )
        )

    columns = st.columns(2)
    if columns[0].button("暂停接收", type="secondary", key="edge_pause_btn"):
        if _edge_post_action(base, "/admin/pause"):
            st.session_state["edge_flash"] = ("ok", "已暂停接收")
        else:
            st.session_state["edge_flash"] = ("err", "暂停失败：边缘不可达 %s" % base)
        st.rerun()
    if columns[1].button("恢复接收", type="secondary", key="edge_resume_btn"):
        if _edge_post_action(base, "/admin/resume"):
            st.session_state["edge_flash"] = ("ok", "已恢复接收")
        else:
            st.session_state["edge_flash"] = ("err", "恢复失败：边缘不可达 %s" % base)
        st.rerun()


def _node_status_url() -> str:
    """感知节点（收音端）状态页地址：环境变量 WSCF_NODE_STATUS_URL 优先，其次 config。"""
    env = os.environ.get("WSCF_NODE_STATUS_URL")
    if env:
        return env.strip()
    return str(get_config().console.node_status_url)


def _http_probe_ok(url: str) -> bool:
    """GET 一个 URL，2 秒超时，任何 HTTP 2xx/3xx 都算在线，异常/超时算离线。"""
    try:
        with urllib.request.urlopen(url, timeout=2.0) as response:
            response.read()
        return True
    except Exception:
        return False


def _probe_workcenter() -> bool:
    """工作中心：中心 API 健康检查是否 ok。"""
    try:
        with urllib.request.urlopen(_api_base() + "/v1/health", timeout=2.0) as response:
            envelope = json.loads(response.read().decode("utf-8", "replace"))
        return bool(isinstance(envelope, dict) and envelope.get("ok"))
    except Exception:
        return False


def _probe_models() -> bool:
    """模型：中心 4 个模型（llm/asr/emotion/vector）是否全部就绪。"""
    try:
        with urllib.request.urlopen(_api_base() + "/v1/health", timeout=2.0) as response:
            envelope = json.loads(response.read().decode("utf-8", "replace"))
        data = (envelope or {}).get("data") or {}
        return all(bool(data.get(key)) for key in ("llm", "asr", "emotion", "vector"))
    except Exception:
        return False


def _probe_edge() -> bool:
    """边缘处理器：边缘盒 /health 是否在线。"""
    return _http_probe_ok(_edge_admin_url() + "/health")


def _probe_node() -> bool:
    """收音端：节点状态页 /status 是否在线。"""
    return _http_probe_ok(_node_status_url())


_ONLINE_LAMP_CSS = """
<style>
.onlamp{width:40px;height:40px;border-radius:50%;margin:2px auto 0;border:2px solid #22344c}
.onlamp.ok{background:#3ddc97;box-shadow:0 0 18px #3ddc97;animation:wscf-pulse 1.5s ease-in-out infinite}
.onlamp.bad{background:#ff5d5d;box-shadow:0 0 18px #ff5d5d}
.onlamp.idle{background:#3a4657}
@keyframes wscf-pulse{0%,100%{box-shadow:0 0 8px #3ddc97}50%{box-shadow:0 0 24px #3ddc97}}
.onname{text-align:center;font-weight:700;margin-top:8px;color:#e9eff8}
.onstate{text-align:center;font-size:13px;margin-top:2px;color:#8ea0b8}
.onstate.ok{color:#3ddc97;font-weight:700}
.onstate.bad{color:#ff5d5d;font-weight:700}
</style>
"""


def _fetch_device_status() -> Dict[str, Dict[str, Any]]:
    """从中心 API 读取共享的设备上线状态（跨看板会话一致）。"""
    try:
        data = _request("GET", "/v1/console/device-status")
    except ApiClientError:
        return {}
    items = data.get("items") or {}
    return {str(k): dict(v or {}) for k, v in items.items() if isinstance(k, str)}


def _post_device_status(key: str, online: bool) -> bool:
    """把一次检测结果写入中心共享状态；成功返回 True。"""
    try:
        _request("POST", "/v1/console/device-status", payload={"key": key, "online": online})
        return True
    except ApiClientError:
        return False


def _render_online_board() -> None:
    """「设备上线」页：四盏红绿灯 + 检测按钮，结果存中心、对所有登录账号共享。"""
    st.subheader("设备与模型上线状态")
    st.caption("点击「检测」探测对应设备；绿灯=在线。结果共享——任何账号点过，其他账号打开看到的是同一状态。")
    st.markdown(_ONLINE_LAMP_CSS, unsafe_allow_html=True)

    store = _fetch_device_status()
    items = [
        ("工作中心", "wc", _probe_workcenter),
        ("模型就绪", "mdl", _probe_models),
        ("边缘处理器", "edge", _probe_edge),
        ("收音端", "node", _probe_node),
    ]
    cols = st.columns(len(items))
    for col, (label, key, probefn) in zip(cols, items, strict=False):
        with col:
            entry = store.get(key)
            if entry is None:
                cls, color, text = "idle", "#3a4657", "未检测"
            elif entry.get("online"):
                cls, color, text = "ok", "#3ddc97", "已上线"
            else:
                cls, color, text = "bad", "#ff5d5d", "未上线"
            st.markdown(
                '<div class="onlamp %s" style="background:%s"></div>'
                '<div class="onname">%s</div>'
                '<div class="onstate %s">%s</div>'
                % (cls, color, label.strip(), "ok" if (entry and entry.get("online")) else "bad" if entry else "", text),
                unsafe_allow_html=True,
            )
            if st.button("检测", key="onbtn_" + key, type="secondary", use_container_width=True):
                _post_device_status(key, probefn())
                st.rerun()


def _render_push_status(clue: Dict[str, Any]) -> None:
    """线索详情：这条线索推给了谁、谁签收、是否升级。"""
    pushes = _load_pushes(str(clue.get("clue_id")))
    st.subheader("推送与签收")
    if not pushes:
        st.caption("这条线索没有推送记录（L3 不推送，或推送模块未开启）。")
        return

    rows = []
    for item in pushes:
        rows.append(
            {
                "推送编号": item.get("push_id"),
                "目标角色": ROLE_LABELS.get(str(item.get("target")), item.get("target")),
                "状态": PUSH_STATUS_LABELS.get(str(item.get("status")), str(item.get("status"))),
                "签收人": item.get("acked_by") or "-",
                "是否升级": "是" if item.get("escalated") else "否",
                "推送时间": _fmt_ts(item.get("created_at")),
            }
        )
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    pending = [i for i in pushes if str(i.get("status")) in ("pending", "escalated")]
    if pending:
        st.warning("仍有 %d 条推送未签收（升级/待签收状态），请确认值班人员是否在岗。" % len(pending))
    else:
        st.success("该线索的推送均已签收或已结束。")
    st.caption("推送只带线索摘要，不带原始音频；签收记录可追溯到人。")


def _render_review(clue: Dict[str, Any]) -> None:
    st.subheader("民警复核回写")
    with st.form(key="review_%s" % clue.get("clue_id")):
        result = st.text_area("复核结论", placeholder="例如：经调取视频与谈话，排除风险 / 确认存在风险，已按规程处置")
        reviewed_by = st.text_input("复核人", value="值班民警")
        status = st.selectbox(
            "线索状态", options=["closed", "dismissed", "reviewing"],
            format_func=lambda value: STATUS_LABELS.get(value, value),
        )
        note = st.text_input("备注（可选）")
        submitted = st.form_submit_button("提交复核", type="primary")
    if submitted:
        if not result.strip():
            st.warning("请填写复核结论。")
            return
        try:
            _request(
                "POST",
                "/v1/clues/%s/review" % urllib.parse.quote(str(clue.get("clue_id")), safe=""),
                payload={
                    "result": result.strip(),
                    "reviewed_by": reviewed_by or "值班民警",
                    "status": status,
                    "note": note or None,
                },
            )
            st.success("复核结论已回写，台账已记录。")
            st.rerun()
        except ApiClientError as exc:
            st.error("回写失败：%s" % exc.message)


CAPABILITIES_PATH = ROOT / "config" / "capabilities.json"

# 声学事件的类型中文名（与 edge 侧 aed.py 的四类映射一致）
ROLE_LABELS = {
    "duty_officer": "值班民警",
    "shift_leader": "带班领导",
    "command_center": "指挥中心",
    "medical": "医护岗",
    "maintenance": "设备维护岗",
}

AUDIO_EVENT_LABELS = {
    "scream": "尖叫",
    "impact": "撞击",
    "glass_break": "玻璃破碎",
    "metal_scrape": "金属摩擦",
}


@st.cache_data(ttl=10, show_spinner=False)
def _load_clue_cached(clue_id: str) -> Dict[str, Any]:
    """带 10 秒缓存的线索详情加载，供列表批量取辅助判读字段。"""
    return _load_clue(clue_id)


def _aux_summary(clue: Dict[str, Any]) -> Dict[str, str]:
    """从证据里抽取「声学事件」与「情绪」两类辅助判读，返回可直接展示的短文本。"""
    acoustic_parts: List[str] = []
    emotion_text = "-"
    for item in clue.get("evidence") or []:
        if str(item.get("modality")) != "acoustic":
            continue
        etype = str(item.get("etype") or "")
        reliability = float(item.get("reliability") or 0.0)
        if etype == "emotion":
            proposition = str(item.get("proposition") or "")
            match = re.search(r"判定为(.+?)（(.+?)，置信度 ([0-9.]+)）", proposition)
            if match:
                emotion_text = "%s %.2f" % (match.group(1), float(match.group(3)))
            else:
                emotion_text = "%.2f" % reliability
        else:
            acoustic_parts.append("%s %.2f" % (AUDIO_EVENT_LABELS.get(etype, etype), reliability))
    return {
        "acoustic": "、".join(acoustic_parts) if acoustic_parts else "无",
        "emotion": emotion_text,
    }


def _render_aux_block(clue: Dict[str, Any]) -> None:
    """线索详情里的「辅助判读」区块：声学事件类型与置信度、情绪类别与置信度。"""
    acoustic_items: List[Dict[str, Any]] = []
    emotion_item: Optional[Dict[str, Any]] = None
    for item in clue.get("evidence") or []:
        if str(item.get("modality")) != "acoustic":
            continue
        if str(item.get("etype")) == "emotion":
            emotion_item = item
        else:
            acoustic_items.append(item)

    st.subheader("辅助判读：声学事件 / 情绪")
    st.caption("以下两项均为模型给出的辅助证据，不是结论，也不单独决定级别。")

    left, right = st.columns(2)
    with left:
        st.markdown("**声学事件**（PANNs CNN14 · 尖叫 / 撞击 / 玻璃破碎 / 金属摩擦）")
        if not acoustic_items:
            st.caption(
                "本次未命中声学事件。判定阈值：撞击与玻璃 0.35、叮当类 0.30；"
                "只有真实声响才会触发，合成音频通常触发不了。"
            )
        for item in acoustic_items:
            etype = str(item.get("etype") or "")
            reliability = float(item.get("reliability") or 0.0)
            st.markdown(
                '<div class="wscf-card"><b>%s</b>　置信度 <b style="color:#1565c0">%.2f</b><br>'
                '<span style="font-size:12px;color:#888">%s</span></div>'
                % (
                    AUDIO_EVENT_LABELS.get(etype, etype),
                    reliability,
                    str(item.get("proposition") or ""),
                ),
                unsafe_allow_html=True,
            )
    with right:
        st.markdown("**声学情绪**（emotion2vec · 仅高唤醒负性情绪会展示）")
        if not emotion_item:
            st.caption(
                "本次没有可展示的情绪证据。可能原因：① 没有音频到达中心；"
                "② 情绪为正向/中性，已按规则抑制；③ 置信度低于 0.5。"
            )
            st.caption("抑制规则：文本已命中高危表述时，正向情绪（如 happy）与文本矛盾，一律不展示、不参与判级。")
        else:
            reliability = float(emotion_item.get("reliability") or 0.0)
            proposition = str(emotion_item.get("proposition") or "")
            match = re.search(r"判定为(.+?)（(.+?)，置信度 ([0-9.]+)）", proposition)
            label = match.group(1) if match else "未知"
            en = match.group(2) if match else ""
            score = float(match.group(3)) if match else reliability
            st.markdown(
                '<div class="wscf-card"><b>%s</b>（%s）　置信度 <b style="color:#1565c0">%.2f</b><br>'
                '<span style="font-size:12px;color:#888">情绪仅作辅助证据；实测存在误判，不能据此定级。</span></div>'
                % (label, en, score),
                unsafe_allow_html=True,
            )
    st.caption("辅助判断：声学事件与情绪只提高或降低人工关注优先级，最终判断由值班民警复核决定。")


CONFIDENCE_COLOR = {"high": "#c62828", "medium": "#f9a825", "low": "#2e7d32"}
IMPLEMENTED_COLOR = {
    "已实现": ("#e8f5e9", "#2e7d32"),
    "已实现（需音频上报）": ("#e8f5e9", "#2e7d32"),
    "未实现": ("#eceff1", "#546e7a"),
    "未采购": ("#fff3e0", "#ef6c00"),
}


# ---------- 黑话词库维护（民警辅助录入） ----------

SLANG_RISK_OPTIONS = ("none", "suicide", "self_harm", "assault")


def _load_slang_entries() -> List[Dict[str, Any]]:
    """读取当前生效的黑话词库条目。未下发过规则时返回空列表。"""
    data = _request("GET", "/v1/rules") or {}
    # 优先用后端给出的「当前生效词条」（含内置 16 条），避免只看到手工下发的部分
    direct = data.get("slang_entries")
    if isinstance(direct, list):
        return [x for x in direct if isinstance(x, dict)]
    active = data.get("active") or {}
    slang = active.get("slang") or {}
    content = slang.get("content")
    if isinstance(content, list):
        return [x for x in content if isinstance(x, dict)]
    if isinstance(content, dict):
        entries = content.get("entries")
        if isinstance(entries, list):
            return [x for x in entries if isinstance(x, dict)]
    return []


def _slang_entry_view(entry: Dict[str, Any]) -> Dict[str, str]:
    return {
        "黑话": str(entry.get("term") or ""),
        "含义": str(entry.get("meaning") or ""),
        "风险方向": RISK_LABELS.get(str(entry.get("risk_dir") or "none"), "待判"),
        "别名": "、".join(str(x) for x in (entry.get("aliases") or [])),
        "场景说明": str(entry.get("note") or ""),
    }


def _render_slang_library() -> None:
    """民警录入/查看黑话词库：含义 + 使用时间与场景，落库后热更新向量索引。"""
    st.subheader("黑话词库维护（辅助录入）")
    st.caption(
        "录入你在监区里听到的隐语、暗号及其含义、常见使用时间与场景。"
        "词库供中心语义研判检索，仅作辅助线索，不构成定性。"
    )
    st.info(
        "录入后即刻生效：会重建中心黑话语义索引，影响所有新线索的黑话检索。"
        "请确认含义与场景描述准确，避免把日常用语误录为暗语。"
    )

    try:
        current = _load_slang_entries()
    except ApiClientError as exc:
        st.error("词库加载失败：%s" % exc.message)
        return

    st.markdown("#### 当前词库（%d 条）" % len(current))
    if current:
        st.dataframe(
            pd.DataFrame([_slang_entry_view(e) for e in current]),
            use_container_width=True,
            hide_index=True,
        )
        with st.expander("查看原始条目 JSON"):
            st.code(json.dumps(current, ensure_ascii=False, indent=2), language="json")
    else:
        st.info("当前没有生效的黑话词库条目，可在下方新增。")

    st.divider()
    st.markdown("#### 新增一条黑话")
    with st.form(key="slang_library_add"):
        term = st.text_input("黑话词 / 暗语 *", placeholder="例如：开饭")
        meaning = st.text_area("含义 *", placeholder="这个黑话在监区里实际指什么")
        usage = st.text_area(
            "使用时间与场景 *",
            placeholder="例如：夜间熄灯后、放风时；用于约架或串供，替代明说",
            help="填写常见时段和使用场景，检索时作为语义线索，不直接参与命中判定。",
        )
        risk_dir = st.selectbox(
            "风险方向",
            options=list(SLANG_RISK_OPTIONS),
            format_func=lambda v: RISK_LABELS.get(v, v),
            help="不确定时选「待判」，不要为了触发告警而夸大风险方向。",
        )
        aliases_raw = st.text_input("别名 / 变体（逗号分隔，可选）", placeholder="开饭了,开饭吧")
        submitted = st.form_submit_button("加入词库并生效", type="primary")

    if not submitted:
        return

    term_clean = str(term or "").strip()
    meaning_clean = str(meaning or "").strip()
    usage_clean = str(usage or "").strip()
    if not term_clean or not meaning_clean or not usage_clean:
        st.warning("黑话词、含义、使用时间与场景都是必填项。")
        return
    if any(str(e.get("term") or "").strip() == term_clean for e in current):
        st.warning("词库中已存在「%s」，请编辑原条目而不是重复新增。" % term_clean)
        return

    aliases = [a.strip() for a in re.split(r"[,，、]", str(aliases_raw or "")) if a.strip()]
    new_entry = {
        "term": term_clean,
        "meaning": meaning_clean,
        "risk_dir": str(risk_dir),
        "aliases": aliases,
        "examples": [],
        "note": usage_clean,
    }
    version = "v-console-%d" % int(time.time() * 1000)
    try:
        result = _request(
            "POST",
            "/v1/rules",
            payload={
                "version": version,
                "kind": "slang",
                "content": {"entries": current + [new_entry]},
                "note": "看板录入黑话：%s" % term_clean,
                "activate": True,
            },
            timeout=30.0,
        )
    except ApiClientError as exc:
        st.error("写入失败：%s" % exc.message)
        st.caption("索引重建可能失败，但规则已存库；下一次服务启动会重试建索引。")
        return
    result = result if isinstance(result, dict) else {}
    if result.get("index_rebuilt") is False:
        st.warning(
            "词条已写入数据库，但向量索引重建失败，本次检索暂不生效。"
            "请勿重复录入，下次服务启动会自动用库里的词条重建索引。"
        )
        st.caption("失败原因：%s" % (result.get("index_error") or "未知"))
    else:
        st.success("已加入词库：%s（触发向量索引重建）" % term_clean)
    st.rerun()


def _load_capabilities() -> Dict[str, Any]:
    """读取能力清单（config/capabilities.json）；缺失时返回空结构，看板不崩。"""
    try:
        with CAPABILITIES_PATH.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": str(exc), "stages": [], "confidence_meaning": [], "grading_rule": "", "disclaimer": ""}


def _render_disclaimer() -> None:
    """顶部固定渲染「辅助判断」声明，避免任何页面被误读为结论。"""
    caps = _load_capabilities()
    text = caps.get("disclaimer") or "本系统输出为辅助判断线索，不构成结论；处置由值班民警决定。"
    st.markdown('<div class="wscf-notice">⚠️ <b>辅助判断，不是结论</b>：%s</div>' % text, unsafe_allow_html=True)


def _conf_bar(value: float, color: str = "#90a4ae") -> str:
    """渲染一个 0—1 的置信度小条。"""
    pct = max(0.0, min(1.0, float(value or 0.0)))
    width = int(round(pct * 90))
    return '<span class="wscf-bar" style="width:%dpx;background:%s"></span>' % (width, color)


def _render_capability_panel() -> None:
    """渲染「已实现功能 + 置信度 + 边界」总览页。"""
    caps = _load_capabilities()
    if caps.get("error"):
        st.warning("能力清单读取失败：%s（检查 config/capabilities.json）" % caps["error"])
        return

    _render_disclaimer()

    st.subheader("置信度与分级规则")
    for item in caps.get("confidence_meaning") or []:
        color = CONFIDENCE_COLOR.get({"高": "high", "中": "medium", "低": "low"}.get(item.get("level"), "low"), "#90a4ae")
        st.markdown(
            '<div class="wscf-card"><b style="color:%s">置信度%s</b>　%s　→　<b>%s</b></div>'
            % (color, item.get("level"), item.get("rule"), item.get("effect")),
            unsafe_allow_html=True,
        )
    if caps.get("grading_rule"):
        st.info("分级规则：" + str(caps["grading_rule"]))

    st.subheader("已实现能力与每一段的置信度")
    st.caption("这一段说明每层在做什么、输出什么、置信度从哪来；「未实现」项如实标出，不做美化。")
    rows = []
    for stage in caps.get("stages") or []:
        impl = str(stage.get("impl") or "")
        bg, fg = IMPLEMENTED_COLOR.get(impl, ("#eceff1", "#546e7a"))
        rows.append(
            {
                "环节": stage.get("stage"),
                "状态": impl,
                "配置 / 条件": stage.get("config"),
                "输出": stage.get("output"),
                "置信度来源": stage.get("confidence"),
            }
        )
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.subheader("各模块实时就绪状态")
    _render_health()

    st.subheader("明确不做的事")
    for line in (
        "不下结论：所有线索 is_conclusion 恒为 false，措辞只用「疑似」「存在……迹象」。",
        "不自动处置：不联动门禁、不通知个人、不执行任何动作。",
        "不做身份识别、不做定位、不做连续录音。",
        "不做视频分析：字段预留，未接视频源。",
        "不做多节点时空交叉：设计有，代码未实现。",
    ):
        st.markdown("- " + line)


def _render_confidence_breakdown(clue: Dict[str, Any]) -> None:
    """在线索详情里展示置信度是怎么来的：哪几路命中、各证据可靠性、三员投票。"""
    confidence = str(clue.get("confidence") or "low")
    color = CONFIDENCE_COLOR.get(confidence, "#90a4ae")
    evidence = clue.get("evidence") or []
    votes = clue.get("votes") or {}

    st.subheader("置信度构成（辅助判断）")
    st.markdown(
        '<div class="wscf-card">综合置信度：<b style="color:%s;font-size:18px">%s</b>　'
        '分级：<b>L%s</b>　证据条数：%d　三员投票：%d 票</div>'
        % (color, confidence, clue.get("level"), len(evidence), len([v for v in votes.values() if isinstance(v, dict)])),
        unsafe_allow_html=True,
    )

    if evidence:
        st.caption("各条证据的源头可靠性（0—1，模型或规则给出，不代表事实成立概率）")
        for item in evidence:
            reliability = float(item.get("reliability") or 0.0)
            st.markdown(
                '%s<b>%s</b>　%s　<span style="color:#888">%.2f</span>'
                % (
                    _conf_bar(reliability, color),
                    str(item.get("etype") or ""),
                    str(item.get("proposition") or "")[:80],
                    reliability,
                ),
                unsafe_allow_html=True,
            )

    if votes.get("chair_summary"):
        st.caption("汇总说明：" + str(votes["chair_summary"]))
    st.caption("以上均为辅助判断依据，需人工复核后决定处置。")


def _render_clue_detail(clue_id: str) -> None:
    try:
        clue = _load_clue(clue_id)
    except ApiClientError as exc:
        st.error("线索加载失败：%s" % exc.message)
        return

    st.markdown(_badge(int(clue.get("level") or 3)), unsafe_allow_html=True)
    columns = st.columns(5)
    columns[0].metric("线索编号", clue.get("clue_id"))
    columns[1].metric("风险方向", RISK_LABELS.get(str(clue.get("risk_dir")), "待判"))
    columns[2].metric("置信度", str(clue.get("confidence")))
    columns[3].metric("状态", STATUS_LABELS.get(str(clue.get("status")), str(clue.get("status"))))
    columns[4].metric("是否结论", "否（恒为 false）")
    st.caption(
        "节点 %s · 房间 %s · 时间 %s · 模型 %s"
        % (clue.get("node_id"), clue.get("room") or "-", _fmt_ts(clue.get("ts")), clue.get("model_tag"))
    )
    st.info("建议复核点：" + str(clue.get("suggested_action") or "-"))
    if clue.get("chair_summary"):
        st.caption("主席汇总：" + str(clue["chair_summary"]))
    if clue.get("review_result"):
        st.success("已复核（%s）：%s" % (clue.get("reviewed_by") or "-", clue["review_result"]))

    _render_confidence_breakdown(clue)
    _render_aux_block(clue)
    _render_push_status(clue)

    left, right = st.columns([3, 2])
    with left:
        _render_evidence(clue)
    with right:
        _render_votes(clue)
    _render_review(clue)


def _render_suppressed_panel() -> None:
    """黑话留档面板：命中黑话但语义正常 → 不计线索、不推送，仅统计。"""
    try:
        data = _load_suppressed(limit=100)
    except ApiClientError as exc:
        st.caption("黑话留档加载失败：%s" % exc.message)
        return
    items = data.get("items") or []
    counts = data.get("counts_by_term") or {}
    with st.expander("黑话留档（语义正常，不计线索）：%d 条" % len(items), expanded=False):
        st.caption(
            "这些是命中黑话但中心语义判断为正常语境的记录：不生成线索、不推送、不进台账，"
            "留档只为事后统计「说过几次」。"
        )
        if counts:
            st.dataframe(
                pd.DataFrame(
                    [{"黑话": term, "次数": count} for term, count in sorted(counts.items(), key=lambda x: -x[1])]
                ),
                use_container_width=True,
                hide_index=True,
            )
        if not items:
            st.info("暂无黑话留档。")
            return
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "时间": _fmt_ts(item.get("ts")),
                        "节点": item.get("node_id"),
                        "监室": item.get("room") or "-",
                        "命中黑话": "、".join(item.get("terms") or []),
                        "转写": (item.get("transcript") or "")[:40],
                    }
                    for item in items
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )


def _render_clue_list(live_since: Optional[int] = None) -> None:
    """渲染线索列表。live_since 非空时进入实时模式：只显示该时刻之后的新线索。"""
    live = live_since is not None
    st.subheader("🔴 实时线索" if live else "📚 历史线索")
    if live:
        st.caption(
            "只显示本次打开看板之后产生的新线索；此前的历史请切到「历史看板」。"
        )
    columns = st.columns(4)
    level = columns[0].selectbox("级别", options=[None, 1, 2, 3], format_func=lambda v: "全部" if v is None else "L%d" % v, key="lv_%s" % live)
    status = columns[1].selectbox(
        "状态", options=[None, "new", "reviewing", "closed", "dismissed"],
        format_func=lambda v: "全部" if v is None else STATUS_LABELS.get(v, v),
        key="st_%s" % live,
    )
    limit = columns[2].slider("条数", min_value=10, max_value=200, value=50, step=10, key="lim_%s" % live)
    columns[3].caption("L1 弹窗声光；L2 进复核队列；L3 仅统计。")

    try:
        items = _load_clues(level=level, status=status, limit=limit, from_ms=live_since)
    except ApiClientError as exc:
        st.error("线索加载失败：%s" % exc.message)
        return

    if live and not items:
        st.info(
            "等待新线索…\n\n"
            "在开发机执行：`python3 scripts/send_node_audio.py`（异常音频应产生 L1，正常音频应无线索）。"
        )
        return

    level_counts = {1: 0, 2: 0, 3: 0}
    for item in items:
        level_counts[int(item.get("level") or 3)] = level_counts.get(int(item.get("level") or 3), 0) + 1

    lamp_columns = st.columns(3)
    for column, lamp_level in zip(lamp_columns, (1, 2, 3), strict=False):
        meta = LEVEL_META[lamp_level]
        column.markdown(
            '<div class="wscf-card" style="border-color:%s">'
            '<span class="wscf-badge" style="background:%s;color:%s">%s</span>'
            '<div style="font-size:30px;font-weight:800">%d</div>'
            '<div style="font-size:12px;color:#888">%s</div></div>'
            % (meta["color"], meta["color"], meta["text"], meta["label"], level_counts[lamp_level], meta["desc"]),
            unsafe_allow_html=True,
        )

    ack_until = float(st.session_state.get("alarm_ack_until", 0.0))
    active_l1 = [
        item for item in items
        if int(item.get("level") or 3) == 1
        and int(item.get("ts") or 0) / 1000.0 > ack_until
    ]
    _render_alarm(active_l1)

    if not items:
        st.info("暂无符合条件的线索。")
        return

    # 每条线索补上「声学事件」「情绪」两个辅助判读列（详情接口带证据，带 10 秒缓存）
    aux_rows: Dict[str, Dict[str, str]] = {}
    if len(items) <= 60:
        for item in items:
            clue_id = str(item.get("clue_id"))
            try:
                aux_rows[clue_id] = _aux_summary(_load_clue_cached(clue_id))
            except ApiClientError:
                aux_rows[clue_id] = {"acoustic": "-", "emotion": "-"}

    table = pd.DataFrame(
        [
            {
                "线索编号": item.get("clue_id"),
                "时间": _fmt_ts(item.get("ts")),
                "级别": "L%d" % int(item.get("level") or 3),
                "风险方向": RISK_LABELS.get(str(item.get("risk_dir")), "待判"),
                "置信度": item.get("confidence"),
                "声学事件（辅助）": aux_rows.get(str(item.get("clue_id")), {}).get("acoustic", "-"),
                "情绪（辅助）": aux_rows.get(str(item.get("clue_id")), {}).get("emotion", "-"),
                "状态": STATUS_LABELS.get(str(item.get("status")), str(item.get("status"))),
                "节点": item.get("node_id"),
                "房间": item.get("room") or "-",
                "建议复核点": item.get("suggested_action") or "",
            }
            for item in items
        ]
    )
    st.caption("「声学事件」「情绪」两列为模型辅助判读，括号内为置信度；不是结论，需人工复核。")
    st.dataframe(table, use_container_width=True, hide_index=True)

    options = [str(item.get("clue_id")) for item in items]
    selected = st.selectbox(
        "查看线索详情",
        options=options,
        format_func=lambda clue_id: "%s · %s · %s" % (
            clue_id,
            "L%d" % int(next((i.get("level") for i in items if str(i.get("clue_id")) == clue_id), 3) or 3),
            next((_fmt_ts(i.get("ts")) for i in items if str(i.get("clue_id")) == clue_id), "-"),
        ),
    )
    if selected:
        _render_clue_detail(selected)


def _render_ledger() -> None:
    st.subheader("台账")
    _render_suppressed_panel()
    st.divider()
    columns = st.columns(3)
    level = columns[0].selectbox("级别", options=[None, 1, 2, 3], format_func=lambda v: "全部" if v is None else "L%d" % v, key="ledger_level")
    limit = columns[1].slider("条数", min_value=20, max_value=500, value=200, step=20, key="ledger_limit")
    columns[2].caption("台账只增不改；L3 不进台账。")
    try:
        items = _load_ledger(limit=limit, level=level)
    except ApiClientError as exc:
        st.error("台账加载失败：%s" % exc.message)
        return
    if not items:
        st.info("暂无台账记录。")
        return
    table = pd.DataFrame(
        [
            {
                "时间": _fmt_ts(item.get("ts")),
                "线索编号": item.get("clue_id"),
                "级别": "L%d" % int(item.get("level") or 3),
                "动作": item.get("action"),
                "操作人": item.get("actor") or "-",
                "详情": item.get("detail") or "",
            }
            for item in items
        ]
    )
    st.dataframe(table, use_container_width=True, hide_index=True)
    st.download_button(
        "导出台账 CSV",
        data=table.to_csv(index=False).encode("utf-8-sig"),
        file_name="wscf_ledger.csv",
        mime="text/csv",
    )


def _auth_gate() -> Dict[str, Any]:
    """未登录只显示登录页；测试环境用 WSCF_CONSOLE_NO_AUTH=1 跳过。"""
    if os.environ.get("WSCF_CONSOLE_NO_AUTH") == "1":
        role = os.environ.get("WSCF_CONSOLE_ROLE", "root")
        labels = {"root": "系统管理员", "leader": "带班领导", "officer": "值班民警"}
        return {"police_id": "test", "name": "测试账号", "role": role, "role_label": labels.get(role, role)}
    user = st.session_state.get("auth_user")
    if user:
        return user
    st.title("🔐 监所预警系统 · 登录")
    st.caption("账号由管理员分配（警号 + 密码），暂无注册入口。")
    with st.form("login_form"):
        police_id = st.text_input("警号", placeholder="例如 900001")
        password = st.text_input("密码", type="password")
        submitted = st.form_submit_button("登录", type="primary")
    if submitted:
        try:
            data = _request("POST", "/v1/auth/login", payload={"police_id": police_id, "password": password})
            st.session_state["auth_token"] = data.get("token")
            st.session_state["auth_user"] = data.get("user") or {}
            st.rerun()
        except ApiClientError as exc:
            st.error("登录失败：%s" % exc.message)
    st.stop()
    return {}  # pragma: no cover


def _render_users() -> None:
    """账号管理（仅 root）：只读列表，账号由初始化写入。"""
    st.subheader("账号列表")
    try:
        data = _request("GET", "/v1/users")
    except ApiClientError as exc:
        st.error("读取账号失败：%s" % exc.message)
        return
    rows = data.get("items") or []
    st.dataframe(
        [
            {
                "警号": item.get("police_id"),
                "姓名": item.get("name"),
                "角色": item.get("role"),
                "手机": item.get("phone") or "-",
                "状态": "启用" if int(item.get("status") or 0) else "停用",
                "最近登录": _fmt_ts(item.get("last_login_at")) if item.get("last_login_at") else "-",
            }
            for item in rows
        ],
        use_container_width=True,
        hide_index=True,
    )
    st.caption("当前为最小实现：账号初始化时写入，暂不支持页面增删改。")


def _render_my_pending() -> None:
    """登录账号自己的待签收推送 + 一键签收（走登录身份，不再用 staff_id 手填）。"""
    try:
        data = _request("GET", "/v1/push/pending")
    except ApiClientError as exc:
        st.caption("待签收读取失败：%s" % exc.message)
        return
    items = data.get("items") or []
    if not items:
        st.caption("我的待签收：无")
        return
    st.caption("我的待签收：%d 条" % len(items))
    for item in items[:5]:
        push_id = str(item.get("push_id") or "")
        if not push_id:
            continue
        if st.button(
            "签收 %s（L%s）" % (push_id, item.get("level")),
            key="ack_%s" % push_id,
            type="primary",
        ):
            try:
                _request(
                    "POST",
                    "/v1/push/%s/ack" % push_id,
                    payload={"staff_id": "", "action": "accept"},
                )
                st.success("已签收 %s" % push_id)
                st.rerun()
            except ApiClientError as exc:
                st.error("签收失败：%s" % exc.message)


def main() -> None:
    st.markdown(_ALARM_CSS, unsafe_allow_html=True)
    user = _auth_gate()
    role = str(user.get("role") or "officer")
    st.title("🚨 监所多模态预警 · 值班看板")
    st.caption("当前账号：%s（%s）" % (user.get("name") or "-", user.get("role_label") or role))
    _render_disclaimer()

    live_mode = True
    interval = 3
    with st.sidebar:
        st.subheader("看板模式")
        mode = st.radio(
            "选择看板",
            options=["实时看板（本次打开后）", "历史看板（数据库留存）"],
            index=0,
            help="实时看板打开时为空，只显示之后新到的线索；历史看板读取数据库里的全部留存。",
        )
        live_mode = mode.startswith("实时")
        if live_mode:
            if "live_since" not in st.session_state:
                st.session_state["live_since"] = int(time.time() * 1000)
            st.caption("计时起点：%s" % _fmt_ts(st.session_state["live_since"]))
            if st.button("重新开始计时", type="secondary"):
                st.session_state["live_since"] = int(time.time() * 1000)
                st.rerun()
        st.divider()
        st.subheader("连接与刷新")
        st.caption("中心 API：%s" % _api_base())
        auto_refresh = st.checkbox("自动刷新", value=live_mode, key="auto_%s" % live_mode)
        interval = st.slider(
            "刷新间隔（秒）", min_value=2, max_value=30, value=3 if live_mode else 10, step=1,
            key="int_%s" % live_mode,
        )
        if st.button("立即刷新", type="secondary"):
            st.rerun()
        st.divider()
        _render_edge_control()
        st.divider()
        _render_health()
        _render_push_stats()
        st.divider()
        scope = str(user.get("room_scope") or "")
        st.caption(
            "账号：%s（%s）%s"
            % (
                user.get("name") or "-",
                user.get("role_label") or role,
                "，监区 %s" % scope if scope else "",
            )
        )
        _render_my_pending()
        if os.environ.get("WSCF_CONSOLE_NO_AUTH") != "1" and st.button("退出登录", type="secondary"):
            st.session_state.pop("auth_token", None)
            st.session_state.pop("auth_user", None)
            st.rerun()

    def _health_block() -> None:
        st.subheader("模型与服务就绪状态")
        _render_health()
        st.caption("就绪字段来自 /v1/health：llm / asr / emotion / vector / db / edge。")

    entries: List[tuple] = []
    entries.append(("设备上线", _render_online_board))
    if live_mode:
        entries.append(("实时线索", lambda: _render_clue_list(live_since=int(st.session_state["live_since"]))))
    else:
        entries.append(("历史线索", lambda: _render_clue_list()))
    entries.append(("能力与置信度", _render_capability_panel))
    if role in ("root", "leader"):
        entries.append(("黑话词库", _render_slang_library))
    if role in ("root", "leader") and not live_mode:
        entries.append(("台账", _render_ledger))
    if role == "root":
        entries.append(("作息设置", _render_schedule))
    entries.append(("健康状态", _health_block))
    if role == "root":
        entries.append(("账号管理", _render_users))

    try:
        tabs = st.tabs([label for label, _ in entries])
        for tab, (_, render) in zip(tabs, entries, strict=False):
            with tab:
                render()
    except ApiClientError as exc:
        st.error("中心服务不可达或返回错误：%s" % exc.message)
        st.stop()

    # 自刷新用 sleep + rerun 实现；无头测试时用 WSCF_CONSOLE_NO_AUTOREFRESH=1 关掉，
    # 否则脚本永远在「睡—重跑」之间循环，测试无法结束。
    if auto_refresh and os.environ.get("WSCF_CONSOLE_NO_AUTOREFRESH") != "1":
        time.sleep(interval)
        st.rerun()


if __name__ == "__main__":
    main()
