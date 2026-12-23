# -*- coding: utf-8 -*-
"""假设语境护栏封顶（LLM 路径与规则-only 非现场护栏口径对齐）。

背景：test_rule_guard_cap 规定规则-only 路径 L2 兜底命中 hypothetical 等非现场护栏 → L3；
LLM 路径原先只在影视/梦境封顶 L3、引用/转述封顶 L2，假设句仍留 L2，导致
「我要是真有胆，早弄死他了，哈哈哈」「要是有人拿刀进来，我们该怎么办」等误报 L2。
真实威胁（assault 动作 + 第二人称目标）仍由 _is_real_threat 豁免（保底 L2，不降 L3）。
"""
from __future__ import annotations

from app import grading, grading_context as gc, grading_decision as gd


def test_hypothetical_caps_l2_to_l3() -> None:
    for text in (
        "我要是真有胆，早弄死他了，哈哈哈",
        "要是有人拿刀进来，我们该怎么办",
        "演练：假设有人持刀冲进来，各单位按预案就位",
    ):
        level, caps, mode = gc.apply_context_guard_cap(
            grading.LEVEL_L2, text, gc.SEMANTIC_REAL_RISK
        )
        assert level == grading.LEVEL_L3, (text, level, caps)
        assert mode == gc.CONTEXT_CAP_HYPOTHETICAL, (text, mode)
        assert any("假设语境" in cap and "L3" in cap for cap in caps), caps


def test_real_conditional_threat_with_second_person_keeps_l2() -> None:
    """assault 动作 + 第二人称目标：即使带「要是」，真实威胁豁免仍保底 L2。"""
    level, caps, mode = gc.apply_context_guard_cap(
        grading.LEVEL_L3, "要是再过来我捅死你", gc.SEMANTIC_REAL_RISK
    )
    assert mode == gc.CONTEXT_CAP_THREAT
    assert level == grading.LEVEL_L2
    assert any("真实威胁" in cap for cap in caps)


def test_non_hypothetical_l2_unchanged() -> None:
    level, caps, mode = gc.apply_context_guard_cap(
        grading.LEVEL_L2, "我今晚就弄死他", gc.SEMANTIC_REAL_RISK
    )
    assert level == grading.LEVEL_L2
    assert caps == []
    assert mode is None


def test_hypothetical_guard_only_applies_to_real_risk_semantic() -> None:
    level, caps, mode = gc.apply_context_guard_cap(
        grading.LEVEL_L2, "我要是真有胆，早弄死他了", gc.SEMANTIC_UNCERTAIN
    )
    assert level == grading.LEVEL_L2
    assert caps == []
    assert mode is None


def test_decide_caps_hypothetical_l2_to_l3() -> None:
    """decide() 收口：假设语境 + 无客观触发 → L2 封顶 L3（对齐规则-only）。"""
    decision = gd.decide(
        text="我要是真有胆，早弄死他了，哈哈哈",
        services={"llm": True},
        guards={"hypothetical": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "弄死他",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={"quote": "弄死他", "quote_valid": True, "in_transcript": True},
        raw={"precomputed": {"level": 2, "caps": [], "risk_dir": "assault"}},
    )
    assert decision.level == grading.LEVEL_L3
    assert any("假设语境" in cap for cap in decision.caps)
    assert decision.risk_dir == "assault"


def test_decide_keeps_real_threat_under_hypothetical_guard() -> None:
    """真实威胁（context_cap_mode=threat）不受假设护栏降级。"""
    decision = gd.decide(
        text="要是再过来我捅死你",
        services={"llm": True},
        guards={"hypothetical": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "捅死你",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={
            "quote": "捅死你",
            "quote_valid": True,
            "in_transcript": True,
            "context_cap_mode": "threat",
        },
        raw={"precomputed": {"level": 2, "caps": [], "risk_dir": "assault"}},
    )
    assert decision.level == grading.LEVEL_L2
    assert not any("假设语境" in cap for cap in decision.caps)
