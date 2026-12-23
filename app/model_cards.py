"""模型卡片探测（8501 模型上线页的子行）：7B 主判 + 4B 复核。

不是独立服务：`semantic/llm` 一个开关启停，4B 常开；本模块只负责按模型
真实探测 `/v1/models`，给 8501 返回每一行的在线状态，避免伪造在线。
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "config/model_cards.yaml"


def _load() -> List[Dict[str, Any]]:
    path = Path(ROOT / "config/model_cards.yaml")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    models = data.get("models")
    return models if isinstance(models, list) else []


def _probe(host: str, port: int, model_id: str, timeout: float = 2.0) -> Dict[str, Any]:
    url = "http://%s:%s/v1/models" % (host, port)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        items = payload.get("data") or []
        for item in items:
            if str(item.get("id") or "") == model_id:
                return {"healthy": True, "error": ""}
        return {"healthy": False, "error": "模型列表中没有 %s" % model_id}
    except Exception as exc:  # noqa: BLE001
        return {"healthy": False, "error": str(exc)[:120]}


def collect_models() -> List[Dict[str, Any]]:
    """返回模型卡片行：id/service/name/role/host/port/model/healthy/error。"""
    rows: List[Dict[str, Any]] = []
    for item in _load():
        host = str(item.get("host") or "")
        model_id = str(item.get("model") or "")
        try:
            port = int(item.get("port") or 0)
        except Exception:  # noqa: BLE001
            port = 0
        probe = _probe(host, port, model_id) if host and port else {"healthy": False, "error": "配置不完整"}
        rows.append({
            "id": str(item.get("id") or ""),
            "service": str(item.get("service") or "llm"),
            "name": str(item.get("name") or model_id),
            "role": str(item.get("role") or ""),
            "host": host,
            "port": port,
            "model": model_id,
            "healthy": bool(probe.get("healthy")),
            "error": str(probe.get("error") or ""),
        })
    return rows
