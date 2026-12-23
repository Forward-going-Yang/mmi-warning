# -*- coding: utf-8 -*-
"""判级侧消费边缘声学通道 tag（P1-15 / P1-16）。

边缘事件 meta.acoustic_channel（ceiling 见 edge/acoustic_channel.py）：

    {"schema": 1, "tag": "phone_call", "confidence": 0.9,
     "evidence": {"narrowband": 1.0, "mobile_quality": 1.0, "intercom_echo": 0.0},
     "echo_delay_s": 0.3}

本模块负责三件事：
1. from_event：严格校验；缺失/旧边缘/关闭/脏数据/未知版本 -> None（纯内容降级）；
2. prompt_block：有提示时给 7B 加一段【声学通道】场景线索，没有就不出现（零新增延迟）；
3. explain_block：写入 explain.acoustic_channel，供大屏/复盘查看通道依据。

口径（与需求书 §5.5 第 3 层、实施计划 P1-15/16 一致）：
- **强提示、不单独定罪**：只提示「可能为电话/对讲通道（家属通话、律师会见常见）」，
  是否 exception/excluded 仍由模型结合原文内容和证据判断，不能因 phone_call 直接改级；
- **缺失即降级**：旧边缘未升级、开关关闭、检测失败时没有该字段，prompt 不出现该块，
  判级逻辑/explain/延迟与原来完全一致，不报错、不阻断；
- 不新增模型、不新增调用、不新增依赖。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

#: 与边缘 edge/acoustic_channel.py 的 tag 枚举保持一致
TAG_PHONE_CALL = "phone_call"
SUPPORTED_TAGS = (TAG_PHONE_CALL,)
#: 字段结构版本；未知版本按「无提示」降级，避免未来字段变更把旧中心判挂
SUPPORTED_SCHEMA = 1
#: evidence 里的三类通道特征（与边缘同键名）
EVIDENCE_KEYS = (
    ("narrowband", "窄带 300–3400Hz"),
    ("mobile_quality", "手机音质"),
    ("intercom_echo", "对讲回声"),
)


def _number(value: Any) -> Optional[float]:
    """只接受有限数值（bool 不算数值），非数字返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    if number != number or number in (float("inf"), float("-inf")):  # NaN/Inf
        return None
    return number


def _clip01(value: float) -> float:
    return float(min(1.0, max(0.0, value)))


def _confidence(value: Any) -> Optional[float]:
    number = _number(value)
    if number is None:
        return None
    # 兼容 0~100 的写法（与 explain.scene 的 scene_confidence 口径一致）
    if 1.0 < number <= 100.0:
        number = number / 100.0
    return _clip01(number)


def from_event(event: Any) -> Optional[Dict[str, Any]]:
    """从中心事件读取 meta.acoustic_channel，返回归一化提示；无效一律 None。

    绝不抛异常：判级链路不允许因边缘扩展字段失败而报错（P1-16）。
    """
    try:
        if not isinstance(event, dict):
            return None
        meta = event.get("meta")
        if not isinstance(meta, dict):
            return None
        raw = meta.get("acoustic_channel")
        if not isinstance(raw, dict):
            return None
        schema = raw.get("schema")
        if isinstance(schema, bool) or not isinstance(schema, (int, str)):
            return None
        try:
            schema_value = int(schema)
        except (TypeError, ValueError):
            return None
        if schema_value != SUPPORTED_SCHEMA:
            return None
        tag = str(raw.get("tag") or "").strip().lower()
        if tag not in SUPPORTED_TAGS:
            return None
        confidence = _confidence(raw.get("confidence"))
        if confidence is None:
            return None
        evidence_raw = raw.get("evidence")
        if not isinstance(evidence_raw, dict):
            evidence_raw = {}
        evidence: Dict[str, float] = {}
        for key, _label in EVIDENCE_KEYS:
            value = _number(evidence_raw.get(key))
            evidence[key] = round(_clip01(value), 3) if value is not None else 0.0
        hint: Dict[str, Any] = {
            "schema": schema_value,
            "tag": tag,
            "confidence": round(confidence, 3),
            "evidence": evidence,
            "source": "edge",
        }
        delay = _number(raw.get("echo_delay_s"))
        if delay is not None and 0.0 <= delay <= 2.0:
            hint["echo_delay_s"] = round(delay, 3)
        return hint
    except Exception:  # noqa: BLE001 - 边缘扩展字段任何异常都按「无提示」降级
        return None


def prompt_block(hint: Optional[Dict[str, Any]]) -> str:
    """生成判级 prompt 的【声学通道】块；无提示时返回空串（不改变原 prompt）。"""
    if not isinstance(hint, dict) or hint.get("tag") != TAG_PHONE_CALL:
        return ""
    confidence = _confidence(hint.get("confidence"))
    if confidence is None:
        return ""
    evidence = hint.get("evidence") if isinstance(hint.get("evidence"), dict) else {}
    hit_labels = []
    for key, label in EVIDENCE_KEYS:
        value = _number((evidence or {}).get(key))
        if value is not None and value >= 0.5:
            hit_labels.append(label)
    detail = "、".join(hit_labels) if hit_labels else "窄带/音质特征"
    return (
        "【声学通道】边缘判定：电话通道（%s，置信度 %.2f）→ 更可能为家属通话、"
        "律师会见或工作人员通话（exception 场景倾向）；仅作场景强提示，不单独定罪，"
        "必须结合原文内容和证据判断：内容明确在监室内仍按 in_scope，影视/新闻等仍按 excluded。\n"
        % (detail, confidence)
    )


def explain_block(hint: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """ExplainV1 的 acoustic_channel 块；无提示返回 None（不写空对象）。"""
    if not isinstance(hint, dict) or hint.get("tag") != TAG_PHONE_CALL:
        return None
    block: Dict[str, Any] = {
        "tag": TAG_PHONE_CALL,
        "confidence": hint.get("confidence"),
        "evidence": dict(hint.get("evidence") or {}),
        "source": str(hint.get("source") or "edge"),
    }
    if hint.get("echo_delay_s") is not None:
        block["echo_delay_s"] = hint.get("echo_delay_s")
    return block


def scene_hint(hint: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """给大屏「场景判断」一行的轻量字段；无提示返回 None。"""
    if not isinstance(hint, dict) or hint.get("tag") != TAG_PHONE_CALL:
        return None
    return {
        "channel": TAG_PHONE_CALL,
        "channel_zh": "电话通道",
        "confidence": hint.get("confidence"),
        "source": "edge_acoustic",
    }
