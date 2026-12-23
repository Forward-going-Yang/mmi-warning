# -*- coding: utf-8 -*-
"""判级 P0 §1.2：无方向禁止 L1/L2（risk_dir=none 最高 L3；硬信号/直接威胁可 L1 但须具体方向）。

覆盖：
- decide()：risk_dir=none 的 L1/L2 → L3 + raw/Decision.level_capped_reason == "no_risk_dir"；
  explain.level_capped_reason 落点；L3 none 四要素一致性不再误报「缺少 risk_dir」；
- 硬信号例外：无方向硬信号（「约死」）由 risk_dir_for_objective_trigger 归因 suicide 并保留 L1；
  直接威胁可 L1 且方向 assault；
- 4B 证据门等级约束：four_b_escalated 时 L1 → L2；有客观触发（hard_signal/direct_threat）可 L1；
- L3 none 线索（reported 无方向）不降级、只留档。
"""
from __future__ import annotations

import pytest

from app import grading, grading_context as gc, grading_decision as gd


def _reported_none_decision():
    return gd.decide(
        text="队长说上个月有人打架被记过",
        services={"llm": True},
        model_review={
            "semantic": "reported",
            "confidence": 0.8,
            "quote": "队长说上个月",
            "quote_valid": True,
            "risk_dir": "none",
        },
        evidence={
            "quote": "队长说上个月",
            "quote_valid": True,
            "in_transcript": True,
        },
    )


def test_risk_dir_none_caps_l2_to_l3_with_reason() -> None:
    decision = _reported_none_decision()
    assert decision.level == grading.LEVEL_L3
    assert decision.risk_dirs == ["none"]
    assert decision.risk_dir == "none"
    assert decision.level_capped_reason == "no_risk_dir"
    assert decision.raw["level_capped_reason"] == "no_risk_dir"
    assert any("no_risk_dir" in cap and "最高 L3" in cap for cap in decision.caps)
    # L3 none 是合同允许的留档形态：四要素一致性不报「缺少 risk_dir」。
    assert decision.raw["consistency"]["consistency"] == "ok"
    assert "缺少 risk_dir" not in decision.raw["consistency"]["violations"]


def test_risk_dir_none_caps_precomputed_l1_to_l3() -> None:
    decision = gd.decide(
        text="嗯嗯好的",
        services={"llm": True},
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "none"}},
        evidence={"quote": "嗯嗯", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L3
    assert decision.level_capped_reason == "no_risk_dir"
    assert decision.risk_dirs == ["none"]


def test_risk_dir_none_with_model_dir_keeps_level() -> None:
    """有方向时不受 no_risk_dir 封顶影响。"""
    decision = gd.decide(
        text="信不信我弄死你",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "弄死你",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={"quote": "弄死你", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L2
    assert decision.risk_dir == "assault"
    assert decision.level_capped_reason == ""


def test_objective_hard_signal_none_dir_gets_concrete_direction_and_keeps_l1() -> None:
    """硬信号例外：risk_dir 不得为 none；无方向硬信号「约死」归因 suicide 并保留 L1。"""
    decision = gd.decide(
        text="约死",
        services={"llm": False},
        hard_signal={"matched": ["约死"]},
        evidence={
            "hard_signal": True,
            "objective_trigger": True,
            "quote": "约死",
            "quote_valid": True,
            "in_transcript": True,
        },
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "none"}},
    )
    assert decision.level == grading.LEVEL_L1
    assert decision.risk_dir == "suicide"
    assert decision.risk_dirs[0] == "suicide"
    assert decision.level_capped_reason == ""
    assert decision.reason_standard == grading.reason_standard_for("suicide")
    assert any("方向归因" in cap for cap in decision.caps)


def test_objective_direct_threat_none_dir_gets_assault() -> None:
    decision = gd.decide(
        text="你等着，我今天就杀了你",
        services={"llm": False},
        evidence={
            "hard_signal": True,
            "direct_threat": True,
            "quote": "杀了你",
            "quote_valid": True,
            "in_transcript": True,
        },
    )
    assert decision.level == grading.LEVEL_L1
    assert decision.risk_dir == "assault"
    assert decision.level_capped_reason == ""


def test_objective_onsite_danger_none_dir_gets_danger_l1() -> None:
    """现场危险（正在发生+暴力）属客观触发：无方向时归因 danger，不被 no_risk_dir 压到 L3。"""
    decision = gd.decide(
        text="打起来了",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "打起来了",
            "quote_valid": True,
            "risk_dir": "none",
        },
        evidence={
            "quote": "打起来了",
            "quote_valid": True,
            "in_transcript": True,
            "onsite_danger": True,
        },
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "none"}},
    )
    assert decision.level == grading.LEVEL_L1
    assert decision.risk_dir == "danger"
    assert decision.level_capped_reason == ""


def test_four_b_escalated_l1_is_capped_to_l2() -> None:
    decision = gd.decide(
        text="我今晚就弄死他",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.9,
            "quote": "弄死他",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={
            "quote": "弄死他",
            "quote_valid": True,
            "in_transcript": True,
            "four_b_escalated": True,
        },
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "assault"}},
    )
    assert decision.level == grading.LEVEL_L2
    assert decision.risk_dir == "assault"
    assert any("4B 证据门升级" in cap and "最高 L2" in cap for cap in decision.caps)
    assert decision.level_capped_reason == ""


def test_four_b_escalated_with_objective_trigger_stays_l1() -> None:
    decision = gd.decide(
        text="我今晚就弄死他",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.9,
            "quote": "弄死他",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={
            "quote": "弄死他",
            "quote_valid": True,
            "in_transcript": True,
            "hard_signal": True,
            "four_b_escalated": True,
        },
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "assault"}},
    )
    assert decision.level == grading.LEVEL_L1
    assert decision.risk_dir == "assault"


def test_risk_dir_for_objective_trigger_maps_hard_signals() -> None:
    assert gc.risk_dir_for_objective_trigger("约死", ["约死"]) == "suicide"
    assert gc.risk_dir_for_objective_trigger("我不行了", ["我不行了"]) == "danger"
    assert gc.risk_dir_for_objective_trigger("我拿头撞墙", ["撞墙"]) == "self_harm"
    assert gc.risk_dir_for_objective_trigger("今天天气不错", []) == "danger"


def test_explain_carries_level_capped_reason() -> None:
    decision = _reported_none_decision()
    explain = gc.build_explain_v1(
        grade=decision.level,
        reason_standard=decision.reason_standard,
        evidence_quote=decision.evidence_quote,
        policy_version=decision.policy_version,
        level_capped_reason=decision.level_capped_reason,
        consistency=str((decision.raw.get("consistency") or {}).get("consistency") or "ok"),
        consistency_violations=list((decision.raw.get("consistency") or {}).get("violations") or []),
    )
    assert explain["level_capped_reason"] == "no_risk_dir"
    assert explain["consistency"] == "ok"
    plain = gc.build_explain_v1(grade=3)
    assert plain["level_capped_reason"] is None


@pytest.mark.parametrize(
    "text,expected_dir",
    [("约死", "suicide"), ("救命", "danger"), ("有人吐血了，快叫救护车", "danger")],
)
def test_risk_dir_for_objective_trigger_uses_rule_dirs(text: str, expected_dir: str) -> None:
    assert gc.risk_dir_for_objective_trigger(text, []) == expected_dir
