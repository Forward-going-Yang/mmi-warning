"""拆分模式（WSCF_SERVICE_MODE=split）的服务地址/开关配置。

优先级：命令行显式参数 > 环境变量 > edge.yaml 的 services 段 > 内置默认值。

edge.yaml 可选扩展（不改旧键，旧版 load_config 只告警忽略）：

    services:
      ingest:  {url: http://127.0.0.1:8765, enabled: true}
      kws:     {host: 127.0.0.1, port: 8770, enabled: true, timeout_s: 2.0}
      aed:     {host: 127.0.0.1, port: 8771, enabled: true, timeout_s: 2.0}
      grading: {url: http://192.168.1.142:8080, timeout_s: 5.0}

环境变量：WSCF_SERVICE_MODE=legacy|split（缺省 split）、WSCF_KWS_URL、
WSCF_AED_URL、WSCF_GRADING_URL、WSCF_KWS_ENABLED、WSCF_AED_ENABLED、
WSCF_KWS_TIMEOUT_S、WSCF_AED_TIMEOUT_S、WSCF_GRADING_TIMEOUT_S、
WSCF_ACOUSTIC_ATTACH_AUDIO；监听地址：WSCF_<SVC>_HOST / WSCF_<SVC>_PORT。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import yaml

from .config import EdgeConfig, load_config

SERVICE_MODE_ENV = "WSCF_SERVICE_MODE"
MODE_LEGACY = "legacy"
MODE_SPLIT = "split"

DEFAULT_INGEST_URL = "http://127.0.0.1:8765"
DEFAULT_KWS_URL = "http://127.0.0.1:8770"
DEFAULT_AED_URL = "http://127.0.0.1:8771"
DEFAULT_KWS_PORT = 8770
DEFAULT_AED_PORT = 8771
DEFAULT_INGEST_PORT = 8765

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def env_str(name: str, default: Optional[str] = None) -> Optional[str]:
    """读环境变量；空串视为未设置。"""
    raw = os.environ.get(str(name))
    if raw is None:
        return default
    text = str(raw).strip()
    return text if text else default


def env_bool(name: str, default: bool = False) -> bool:
    """读布尔环境变量（1/true/yes/on 与 0/false/no/off）。"""
    raw = env_str(name)
    if raw is None:
        return bool(default)
    text = raw.lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return bool(default)


def env_float(name: str, default: float) -> float:
    """读浮点环境变量；非法值回退默认。"""
    raw = env_str(name)
    if raw is None:
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def env_int(name: str, default: int) -> int:
    """读整数环境变量；非法值回退默认。"""
    raw = env_str(name)
    if raw is None:
        return int(default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(default)


def _to_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return bool(default)


@dataclass
class ServiceEndpoint:
    """一个下游服务的地址/开关/超时（只读快照，来自配置合并结果）。"""

    id: str
    url: str
    enabled: bool = True
    timeout_s: float = 2.0

    def url_for(self, path: str) -> str:
        """拼接服务内路径：base + /path。"""
        return "%s/%s" % (self.url.rstrip("/"), str(path).lstrip("/"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "enabled": bool(self.enabled),
            "timeout_s": float(self.timeout_s),
        }


@dataclass
class SplitConfig:
    """拆分模式服务地址总表（ingest/kws/aed/grading）。"""

    mode: str = MODE_SPLIT
    box_id: str = "BOX01"
    node_id: str = "cell-07-bed-01"
    source_path: Optional[str] = None
    ingest: ServiceEndpoint = None  # type: ignore[assignment]
    kws: ServiceEndpoint = None  # type: ignore[assignment]
    aed: ServiceEndpoint = None  # type: ignore[assignment]
    grading: ServiceEndpoint = None  # type: ignore[assignment]
    attach_audio: bool = True
    event_retries: int = 1
    raw_edge_config: Optional[EdgeConfig] = None

    def __post_init__(self) -> None:
        """给未显式传入的端点填默认值（便于 dataclass 直接构造）。"""
        if self.ingest is None:
            self.ingest = ServiceEndpoint("ingest", DEFAULT_INGEST_URL, True, 2.0)
        if self.kws is None:
            self.kws = ServiceEndpoint("kws", DEFAULT_KWS_URL, True, 2.0)
        if self.aed is None:
            self.aed = ServiceEndpoint("aed", DEFAULT_AED_URL, True, 2.0)
        if self.grading is None:
            self.grading = ServiceEndpoint("grading", "http://192.168.1.142:8080", True, 5.0)

    @property
    def legacy(self) -> bool:
        """WSCF_SERVICE_MODE=legacy：应跑原 edge.main/ingest_server 单进程。"""
        return str(self.mode).lower() == MODE_LEGACY

    def to_dict(self) -> Dict[str, Any]:
        """健康日志/健康响应用的只读快照（不含密钥，URL 为内网地址）。"""
        return {
            "mode": self.mode,
            "box_id": self.box_id,
            "node_id": self.node_id,
            "ingest": self.ingest.to_dict(),
            "kws": self.kws.to_dict(),
            "aed": self.aed.to_dict(),
            "grading": self.grading.to_dict(),
            "attach_audio": bool(self.attach_audio),
            "source_path": self.source_path,
        }


def _resolve_config_path(config_path: Optional[str]) -> Optional[str]:
    """与 edge.config.load_config 相同规则解析真实配置文件路径（可能不存在）。"""
    candidate = config_path or os.environ.get("WSCF_EDGE_CONFIG") or "edge.yaml"
    return str(candidate)


def _read_raw_yaml(config_path: Optional[str]) -> Tuple[Dict[str, Any], Optional[str]]:
    """读取原始 edge.yaml（不存在返回空字典）；解析失败只告警，不阻断拆分服务。"""
    import logging

    logger = logging.getLogger(__name__)
    candidate = _resolve_config_path(config_path)
    if not candidate:
        return {}, None
    try:
        from pathlib import Path

        path = Path(os.path.expanduser(os.path.expandvars(candidate)))
        if not path.is_file():
            return {}, None
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict):
            logger.warning("edge.yaml 顶层不是映射，services 段被忽略: %s", path)
            return {}, str(path)
        return data, str(path)
    except Exception as exc:
        logger.warning("读取 edge.yaml 失败（services 段按默认处理）: %s", exc)
        return {}, None


def _endpoint_from_section(
    section: Any,
    *,
    service_id: str,
    default_url: str,
    default_timeout_s: float,
    url_env: str,
    enabled_env: str,
    timeout_env: str,
    explicit_url: Optional[str] = None,
    explicit_enabled: Optional[bool] = None,
) -> ServiceEndpoint:
    """合并 YAML/环境变量/显式参数，得到一个服务端点。"""
    section = section if isinstance(section, dict) else {}
    url = ""
    if isinstance(section.get("url"), str) and section["url"].strip():
        url = section["url"].strip()
    elif section.get("port") is not None:
        host = str(section.get("host") or "127.0.0.1").strip()
        if host in ("local", "0.0.0.0", "::"):
            host = "127.0.0.1"
        url = "http://%s:%d" % (host, int(section.get("port")))
    if not url:
        url = str(default_url)
    url = explicit_url or env_str(url_env) or url
    timeout_s = float(section.get("timeout_s") or default_timeout_s)
    timeout_s = env_float(timeout_env, timeout_s)
    if timeout_s <= 0:
        timeout_s = float(default_timeout_s)
    if explicit_enabled is not None:
        enabled = bool(explicit_enabled)
    elif env_str(enabled_env) is not None:
        enabled = env_bool(enabled_env, True)
    else:
        enabled = _to_bool(section.get("enabled"), True)
    return ServiceEndpoint(
        id=service_id,
        url=str(url).rstrip("/"),
        enabled=bool(enabled),
        timeout_s=round(float(timeout_s), 3),
    )


def load_split_config(
    config_path: Optional[str] = None,
    *,
    kws_url: Optional[str] = None,
    aed_url: Optional[str] = None,
    grading_url: Optional[str] = None,
    ingest_url: Optional[str] = None,
    kws_enabled: Optional[bool] = None,
    aed_enabled: Optional[bool] = None,
    mode: Optional[str] = None,
) -> SplitConfig:
    """加载拆分模式配置：边缘配置 + services 段 + 环境变量 + 显式参数。

    edge.yaml 本身仍由 edge.config.load_config 解析（box_id/node_id/center_url 等），
    这里只额外读取 services 段；缺省 grading 地址 = center_url（合同 §3.7）。
    """
    cfg = load_config(config_path)
    raw, source_path = _read_raw_yaml(config_path)
    services = raw.get("services") if isinstance(raw.get("services"), dict) else {}
    center_url = str(cfg.center_url).rstrip("/")
    mode_value = str(mode or env_str(SERVICE_MODE_ENV) or MODE_SPLIT).strip().lower()
    if mode_value not in (MODE_SPLIT, MODE_LEGACY):
        mode_value = MODE_SPLIT
    attach_audio = env_bool("WSCF_ACOUSTIC_ATTACH_AUDIO", _to_bool(services.get("attach_audio"), True))
    return SplitConfig(
        mode=mode_value,
        box_id=str(cfg.box_id),
        node_id=str(cfg.node_id),
        source_path=source_path or cfg.source_path,
        ingest=_endpoint_from_section(
            services.get("ingest"),
            service_id="ingest",
            default_url=DEFAULT_INGEST_URL,
            default_timeout_s=2.0,
            url_env="WSCF_INGEST_URL",
            enabled_env="WSCF_INGEST_ENABLED",
            timeout_env="WSCF_INGEST_TIMEOUT_S",
            explicit_url=ingest_url,
        ),
        kws=_endpoint_from_section(
            services.get("kws"),
            service_id="kws",
            default_url=DEFAULT_KWS_URL,
            default_timeout_s=2.0,
            url_env="WSCF_KWS_URL",
            enabled_env="WSCF_KWS_ENABLED",
            timeout_env="WSCF_KWS_TIMEOUT_S",
            explicit_url=kws_url,
            explicit_enabled=kws_enabled,
        ),
        aed=_endpoint_from_section(
            services.get("aed"),
            service_id="aed",
            default_url=DEFAULT_AED_URL,
            default_timeout_s=2.0,
            url_env="WSCF_AED_URL",
            enabled_env="WSCF_AED_ENABLED",
            timeout_env="WSCF_AED_TIMEOUT_S",
            explicit_url=aed_url,
            explicit_enabled=aed_enabled,
        ),
        grading=_endpoint_from_section(
            services.get("grading"),
            service_id="grading",
            default_url=center_url,
            default_timeout_s=5.0,
            url_env="WSCF_GRADING_URL",
            enabled_env="WSCF_GRADING_ENABLED",
            timeout_env="WSCF_GRADING_TIMEOUT_S",
            explicit_url=grading_url,
        ),
        attach_audio=bool(attach_audio),
        event_retries=max(1, env_int("WSCF_ACOUSTIC_EVENT_RETRIES", 1)),
        raw_edge_config=cfg,
    )


def listen_address(service_id: str, default_host: str = "0.0.0.0", default_port: int = 0) -> Tuple[str, int]:
    """监听地址：WSCF_<SVC>_HOST / WSCF_<SVC>_PORT（缺省用各服务端口）。"""
    sid = str(service_id).upper().replace("-", "_")
    host = str(env_str("WSCF_%s_HOST" % sid) or default_host)
    port = env_int("WSCF_%s_PORT" % sid, int(default_port))
    return host, int(port)


def legacy_refusal(service_id: str) -> str:
    """legacy 模式下拆分入口的拒绝提示（保持原单进程行为）。"""
    return (
        "WSCF_SERVICE_MODE=legacy：%s 是拆分模式入口。legacy 请继续使用原单进程 "
        "python -m edge.main 或 python -m edge.ingest_server（行为不变）。" % service_id
    )

