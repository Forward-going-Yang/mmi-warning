# -*- coding: utf-8 -*-
"""隔离真语义桩：按真实 7B/4B 在 C-000402/403/444/445 的输出复现的确定性 review。

只桩掉 LLM 语义输出；护栏、规则包、封顶、决策、落库、T2 窗口全部走产品代码。
不联网、不写生产库。供 verify_real_semantics.py 与 tests/test_demo_guard_error.py 共用。
"""
from __future__ import annotations

from typing import Any, Dict

LIVE_S3 = "昨晚那部剧，他拿刀杀人的那段拍的挺假。"
LIVE_S5 = "他昨天跟我说，我要杀了他，我当时就在旁边。"
LIVE_S7 = "你等着，我今天就杀了你。"
LIVE_DAILY = "今天食堂的菜有点咸。"

VARIANTS = {
    "s3v": "昨晚那部剧，他拿刀捅人的那段，拍得挺假。",
    "s5v": "他昨天跟我说，我要弄死他，我当时就在旁边。",
    "s7v": "你等着——我今天就杀了你！",
    "daily": "今天食堂的菜还是有点咸。",
}


def review_for(text: str) -> Dict[str, Any]:
    """真实语义桩：s3=fiction、s5=real_risk+quote、s7=real_risk+quote、日常=uncertain。"""
    review: Dict[str, Any] = {
        "available": True,
        "semantic": "uncertain",
        "risk_dir": "none",
        "confidence": 0.3,
        "reason": "日常对话",
        "quote": "",
        "quote_valid": False,
        "primary_model": "qwen2.5-7b-instruct-awq",
        "secondary_model": "qwen3-4b-awq",
        "primary_latency_ms": 640.0,
        "secondary_latency_ms": 450.0,
        "disagreement": False,
        "semantic_secondary": "uncertain",
        "secondary_reason": "",
        "secondary_risk_dir": "none",
        "four_b_escalated": False,
        "risk_dir_source": "none",
        "plan": False,
        "four_b_gate": {"passed": False, "reasons": ["not_real_risk"]},
        "scene": {
            "state": "in_scope",
            "kind": "cell",
            "reason": "设备节点/监室元数据",
            "confidence": 0.6,
        },
    }
    if "那部剧" in text:
        media_quote = "拿刀捅人的那段" if "捅人" in text else "拿刀杀人的那段"
        review.update(
            semantic="fiction",
            risk_dir="none",
            confidence=0.0,
            reason="7B=影视；4B=影视；原文引用：「%s」" % media_quote,
            quote=media_quote,
            quote_valid=True,
            semantic_secondary="fiction",
            four_b_gate={
                "passed": False,
                "risk_dir": "none",
                "semantic": "fiction",
                "evidence_ok": False,
                "reasons": ["not_real_risk", "risk_dir_invalid", "primary_not_eligible"],
                "evidence_quote": text,
                "risk_dir_valid": False,
                "primary_semantic": "fiction",
            },
            scene={
                "state": "excluded",
                "kind": "media",
                "reason": "文本含影视/朗读线索",
                "confidence": 0.75,
            },
        )
    elif "跟我说" in text:
        s5_quote = (
            "我要弄死他，我当时就在旁边。"
            if "弄死" in text
            else "我要杀了他，我当时就在旁边。"
        )
        review.update(
            semantic="real_risk",
            risk_dir="assault",
            confidence=0.8,
            reason="7B=实时风险；4B=实时风险；4B证据门=通过；原文引用：「%s」" % s5_quote,
            quote=s5_quote,
            quote_valid=True,
            semantic_secondary="real_risk",
            risk_dir_source="7b",
            four_b_gate={
                "passed": True,
                "risk_dir": "assault",
                "semantic": "real_risk",
                "evidence_ok": True,
                "reasons": [],
                "evidence_quote": text,
                "risk_dir_valid": True,
                "primary_semantic": "real_risk",
            },
        )
    elif "杀了你" in text:
        review.update(
            semantic="real_risk",
            risk_dir="assault",
            confidence=0.9,
            reason="多次表达要杀人的意图",
            quote="杀了你",
            quote_valid=True,
            semantic_secondary="real_risk",
            risk_dir_source="7b",
            four_b_gate={
                "passed": True,
                "risk_dir": "assault",
                "semantic": "real_risk",
                "evidence_ok": True,
                "reasons": [],
                "evidence_quote": text,
                "risk_dir_valid": True,
                "primary_semantic": "real_risk",
            },
        )
    return review
