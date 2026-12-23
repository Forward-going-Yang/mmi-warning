# -*- coding: utf-8 -*-
"""判级口径统一 A（2026-12-18）：统一决策器 app/grading_decision.py 单元测试。

覆盖任务书 A 节：GradingInput/Decision 合同字段、decide() 固定顺序
（证据归一 → 场景/护栏 → 方向 → 等级阶梯 → 四要素一致门 → 输出）、
L1/L2/L3、多方向、护栏、reported、规则-only、降级封顶、quote 归一/30 字 cap、
POLICY_VERSION 盖章、异常输入不抛异常。
"""
from __future__ import annotations

from app import grading, grading_context as gc, grading_decision as gd


def _l1_hard_rules_only():
    return gd.decide(
        text="救命",
        services={"llm": False},
        evidence={"hard_signal": True, "quote": "救命", "quote_valid": True},
    )


def test_policy_version_and_dataclass_contract() -> None:
    """合同 §1.1：Decision 字段齐全、policy_version 固定。"""
    assert gd.POLICY_VERSION == "v3-2026-12-18"
    inp = gd.GradingInput(
        text="救命",
        context=["上一句"],
        hard_signal={"matched": ["救命"]},
        model_review=None,
        scene="in_scope",
        guards={},
        services={"llm": False},
        evidence={"hard_signal": True, "quote": "救命", "quote_valid": True},
        merge_flag=False,
    )
    decision = gd.decide(inp)
    assert isinstance(decision, gd.Decision)
    for key in (
        "level",
        "risk_dirs",
        "reason_standard",
        "evidence_quote",
        "confidence",
        "degraded_reason",
        "policy_version",
    ):
        assert hasattr(decision, key), "Decision 缺少合同字段 %s" % key
    assert decision.policy_version == gd.POLICY_VERSION
    assert decision.risk_dir == decision.risk_dirs[0]
    assert "caps" in decision.raw and "standard_v2" in decision.raw


def test_l1_hard_signal_rules_only() -> None:
    """规则-only 硬信号：L1 + danger 主方向 + 标准理由/引用。"""
    decision = _l1_hard_rules_only()
    assert decision.level == grading.LEVEL_L1
    assert decision.risk_dirs[0] == "danger"
    assert decision.reason_standard == grading.reason_standard_for("danger")
    assert decision.evidence_quote == "救命"
    assert decision.rules_only is True
    assert decision.raw["standard_v2"]["standard_version"] == gc.RULES_ONLY_VERSION
    assert any("LLM 关闭" in item for item in decision.degraded_reason)


def test_l2_direct_threat_v2() -> None:
    """LLM 可用：v2 直接威胁（第一人称）判 L2，主方向与理由由改判后方向决定。"""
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
    assert decision.risk_dirs[0] == "assault"
    assert decision.reason_standard == grading.reason_standard_for("assault")
    assert decision.evidence_quote == "弄死你"
    assert decision.policy_version == gd.POLICY_VERSION
    assert decision.raw["consistency"]["consistency"] == "ok"


def test_l3_vague_rules_only() -> None:
    """规则-only 模糊暗示（活着没意思类）：L3 灰卡留档。"""
    decision = gd.decide(text="活着没意思", services={"llm": False})
    assert decision.level == grading.LEVEL_L3
    assert decision.risk_dirs[0] == "suicide"
    assert decision.evidence_quote == "活着没意思"


def test_reported_third_person_rules_only() -> None:
    """转述（第三人称）规则-only：封顶 L2，不判 L1。"""
    decision = gd.decide(text="他想死", services={"llm": False})
    assert decision.level == grading.LEVEL_L2
    assert decision.risk_dirs[0] == "suicide"
    assert decision.evidence_quote == "想死"


def test_reported_with_quotation_guard_rules_only() -> None:
    """显式引用护栏（quotation）：规则-only 的 L2 兜底封顶 L3（修复 B 口径）。"""
    decision = gd.decide(
        text="他说他想死",
        services={"llm": False},
        guards={"quotation": True},
    )
    assert decision.level == grading.LEVEL_L3
    assert any("转述" in cap or "引用" in cap for cap in decision.caps)


def test_multi_risk_primary_first_and_dedupe() -> None:
    """多风险：主方向在前、去重、最多 3 个（合同 §1.1）。"""
    decision = gd.decide(
        text="他说他想死，还藏了一把刀在床下",
        services={"llm": False},
        raw={"precomputed": {"level": 2, "caps": [], "risk_dir": "suicide"}},
    )
    assert decision.risk_dirs[0] == "suicide"
    assert "contraband" in decision.risk_dirs
    assert len(decision.risk_dirs) <= 3
    assert len(decision.risk_dirs) == len(set(decision.risk_dirs))


def test_source_priority_rule_direction_wins() -> None:
    """方向选源：source_priority["suicide"]="rule" → 主方向取规则侧 suicide。"""
    common = dict(
        text="他说他想死",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "想死",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={"quote": "想死", "quote_valid": True, "in_transcript": True},
    )
    default_decision = gd.decide(**common)
    assert default_decision.risk_dirs[0] == "assault"  # 缺省 model
    rule_priority = gd.decide(
        **common,
        raw={"source_priority": {"suicide": "rule"}},
    )
    assert rule_priority.risk_dirs[0] == "suicide"


def test_excluded_scene_returns_no_level() -> None:
    """场景外（excluded）：v2 口径不出线索。"""
    decision = gd.decide(
        text="电影里他说我要杀了你",
        scene="excluded",
        services={"llm": True},
        model_review={
            "semantic": "fiction",
            "confidence": 0.9,
            "quote": "我要杀了你",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={"quote": "我要杀了你", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level is None


def test_exception_scene_caps_l2() -> None:
    """例外场景（家属/律师/工作人员）：明确威胁最高 L2。"""
    decision = gd.decide(
        text="老婆说我想死",
        scene="exception",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.8,
            "quote": "我想死",
            "quote_valid": True,
            "risk_dir": "suicide",
        },
        evidence={"quote": "我想死", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L2


def test_degradation_cap_asr_unavailable() -> None:
    """ASR 关闭：无转写证据，L1 封顶 L2（合同 §8 降级矩阵）。"""
    decision = gd.decide(
        text="救命",
        services={"llm": True, "asr": False},
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "danger"}},
        evidence={
            "quote": "救命",
            "quote_valid": True,
            "in_transcript": True,
            "hard_signal": True,
        },
    )
    assert decision.level == grading.LEVEL_L2
    assert any("ASR 不可用" in item for item in decision.degraded_reason)
    assert any("ASR 不可用" in cap for cap in decision.caps)


def test_four_elements_gate_downgrades_l1_without_quote() -> None:
    """四要素不一致（L1 无可见原文引用）：L1 降 L2，理由可追溯。"""
    decision = gd.decide(
        text="你等着我今天就杀了你",
        services={"llm": True},
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "assault"}},
        evidence={"quote": "", "quote_valid": False, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L2
    assert decision.raw["consistency"]["consistency"] == "violated"
    assert any("四要素不一致" in cap for cap in decision.caps)
    # evidence_quote 归一到目标句里真实出现的威胁词（可核验兜底）
    assert decision.evidence_quote and decision.evidence_quote in "你等着我今天就杀了你"


def test_l1_quote_cap_when_model_quote_not_in_text() -> None:
    """L1 quote cap：模型引用不在目标句原文 → 不得 L1。"""
    decision = gd.decide(
        text="你等着我今天就杀了你",
        services={"llm": True},
        model_review={
            "semantic": "real_risk",
            "confidence": 0.9,
            "quote": "原文里没有的句子",
            "quote_valid": True,
            "risk_dir": "assault",
        },
        evidence={
            "quote": "原文里没有的句子",
            "quote_valid": True,
            "in_transcript": True,
        },
    )
    assert decision.level == grading.LEVEL_L2
    assert decision.raw["consistency"]["consistency"] == "violated"
    quotes = [
        cap for cap in decision.caps if ("引用" in cap or "转写" in cap)
    ]
    assert quotes, decision.caps
    # 展示用引用只取目标句里真实出现过的片段（不落模型编造原文）
    assert decision.evidence_quote == "杀了你"


def test_quote_normalized_and_capped() -> None:
    """quote 归一：去成对引号、最长 30 字。"""
    text = "「我想死」"
    decision = gd.decide(
        text=text,
        services={"llm": False},
        raw={"precomputed": {"level": 3, "caps": [], "risk_dir": "suicide"}},
        evidence={"quote": "「我想死」", "quote_valid": True, "in_transcript": True},
    )
    assert decision.evidence_quote == "我想死"
    long_text = "这" * 10 + "想死" + "的" * 28
    long_decision = gd.decide(
        text=long_text,
        services={"llm": False},
        raw={"precomputed": {"level": 3, "caps": [], "risk_dir": "suicide"}},
        evidence={"quote": long_text, "quote_valid": True, "in_transcript": True},
    )
    assert len(long_decision.evidence_quote) <= gd.QUOTE_LIMIT
    assert long_decision.evidence_quote in long_text


def test_quote_placeholder_ignored() -> None:
    """占位引用（无/未知）不算证据。"""
    decision = gd.decide(
        text="我想死",
        services={"llm": False},
        evidence={"quote": "无", "quote_valid": False, "in_transcript": True},
    )
    # 占位引用被归一为空，再由词库扫描取目标句里真实出现的威胁词作可核验引用。
    assert decision.evidence_quote != "无"
    assert decision.evidence_quote in "我想死"


def test_merge_flag_upgrades_l3_to_l2() -> None:
    """窗口合并（merge_flag）：无等级或 L3 → L2 复核。"""
    decision = gd.decide(
        text="我想死",
        services={"llm": False},
        merge_flag=True,
        raw={"precomputed": {"level": 3, "caps": [], "risk_dir": "suicide"}},
    )
    assert decision.level == grading.LEVEL_L2
    assert any("窗口合并" in cap for cap in decision.caps)


def test_floor_l2_for_direct_threat() -> None:
    """直接威胁门：最低 L2（不降到 L3/不出线索）。"""
    decision = gd.decide(
        text="你等着，我今天就杀了你",
        services={"llm": True},
        raw={"precomputed": {"level": 3, "caps": [], "risk_dir": "assault"}},
        evidence={"floor_l2": True},
    )
    assert decision.level == grading.LEVEL_L2


def test_objective_trigger_skips_l1_quote_gate() -> None:
    """客观触发（快通道硬信号/legacy KWS）：无可核验转写引用时不按四要素门降级。"""
    decision = gd.decide(
        text="然后的话后面有数据链。",
        services={"llm": True},
        raw={"precomputed": {"level": 1, "caps": [], "risk_dir": "danger"}},
        evidence={
            "quote": "救命",
            "quote_valid": True,
            "in_transcript": True,
            "objective_trigger": True,
        },
    )
    assert decision.level == grading.LEVEL_L1
    assert decision.raw["consistency"]["consistency"] == "ok"


def test_precomputed_caps_and_standard_v2_passthrough() -> None:
    """raw.precomputed：既有输入计算保留，决策器负责最终四要素与盖章。"""
    standard_v2 = {
        "level": 2,
        "confidence": 0.7,
        "confidence_strength": "medium",
        "observable": {"intent": True},
        "standard_version": "v2",
    }
    decision = gd.decide(
        text="信不信我弄死你",
        services={"llm": True},
        raw={
            "precomputed": {
                "level": 2,
                "caps": ["既有封顶说明"],
                "risk_dir": "assault",
                "confidence_strength": "medium",
                "standard_v2": standard_v2,
                "rules_only": False,
            }
        },
        evidence={"quote": "弄死你", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L2
    assert decision.raw["precomputed"] is True
    assert "既有封顶说明" in decision.caps
    assert decision.raw["standard_v2"]["observable"] == {"intent": True}
    assert decision.confidence == "medium"


def test_decide_never_raises_on_bad_input() -> None:
    """决策器对脏输入容错：不抛异常，返回可读 Decision。"""
    decision = gd.decide(
        text=None,
        services="bad",
        evidence=None,
        model_review=None,
        hard_signal=None,
    )
    assert isinstance(decision, gd.Decision)
    assert decision.policy_version == gd.POLICY_VERSION
    assert decision.risk_dirs
    assert decision.risk_dirs[0] in grading.RISK_DIRS
    assert decision.reason_standard == grading.reason_standard_for(decision.risk_dirs[0])


def test_rules_only_flag_from_services() -> None:
    """services.llm=False → rules_only=True（standard_version=rules-only）。"""
    decision = _l1_hard_rules_only()
    assert decision.rules_only is True
    assert decision.raw["standard_v2"]["standard_version"] == gc.RULES_ONLY_VERSION
    llm_decision = gd.decide(
        text="我想死",
        services={"llm": True},
        model_review={"semantic": "real_risk", "confidence": 0.8, "quote": "想死", "quote_valid": True},
        evidence={"quote": "想死", "quote_valid": True, "in_transcript": True},
    )
    assert llm_decision.rules_only is False


def test_no_risk_dir_caps_l2_to_l3_with_reason() -> None:
    """判级 P0 §1.2：risk_dir=none 最高 L3，并写 level_capped_reason=no_risk_dir。"""
    decision = gd.decide(
        text="队长说上个月有人打架被记过",
        services={"llm": True},
        model_review={
            "semantic": "reported",
            "confidence": 0.8,
            "quote": "队长说上个月",
            "quote_valid": True,
            "risk_dir": "none",
        },
        evidence={"quote": "队长说上个月", "quote_valid": True, "in_transcript": True},
    )
    assert decision.level == grading.LEVEL_L3
    assert decision.risk_dirs == ["none"]
    assert decision.level_capped_reason == "no_risk_dir"
    assert decision.raw["level_capped_reason"] == "no_risk_dir"
    assert any("no_risk_dir" in cap for cap in decision.caps)
    assert decision.raw["consistency"]["consistency"] == "ok"


def test_objective_hard_signal_without_dir_gets_concrete_l1_direction() -> None:
    """P0 §1.2 例外：硬信号可 L1，但 risk_dir 必须写成具体方向（约死 → suicide）。"""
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
    assert decision.level_capped_reason == ""


def test_four_b_escalated_l1_is_capped_to_l2() -> None:
    """P0 §1.1：7B 未判 real_risk、4B 凭证据门升级不直接抬 L1（无客观触发 → L2）。"""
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
    assert any("4B 证据门升级" in cap for cap in decision.caps)


if __name__ == "__main__":
    import unittest

    unittest.main()
