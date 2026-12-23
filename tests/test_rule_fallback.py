# -*- coding: utf-8 -*-
"""规则兜底多方向（合同 §1.5）：7 方向打分 / 取方向 / decide_rules_only 扩展 / 冲突选源。

覆盖 AI-3-C 任务书：
- score_rule_risk_dirs：单方向、多方向、无词打分（口径见 grading_context docstring）；
- pick_rule_risk_dir：非歧义、并列、分差小于阈值、边界（分差 == 阈值）、无信号；
- decide_rules_only：新键存在、歧义 → danger + risk_ambiguous（非硬信号按 L2 待复核；
  硬信号/直接威胁/现场危险触发的客观 L1 不降级）、单方向文本不误判歧义、
  无信号 risk_dir=none 且不歧义；
- resolve_source_conflict：无冲突 / priority=model / priority=rule / 另一来源更严重。

离线、确定性：只用纯函数，不调 LLM / 不发网络 / 不读 DB。
"""
from __future__ import annotations

from typing import Any, Dict, List

import pytest

from app import grading_context as gc
from app import threat_lexicon

#: decide_rules_only 新增返回键（合同 §1.5）。
RISK_RESULT_KEYS = ("risk_dir", "risk_dirs", "risk_ambiguous", "risk_scores")


def _decide(**kwargs: Any) -> Dict[str, Any]:
    return gc.decide_rules_only(**kwargs)


def _level_of(result: Dict[str, Any]) -> Any:
    try:
        return int(result.get("level"))
    except (TypeError, ValueError):
        return None


class TestScoreRuleRiskDirs:
    """7 方向规则打分：单方向 / 多方向 / 无词 / 口径细节。"""

    def test_result_has_seven_directions_and_no_none(self) -> None:
        scores = gc.score_rule_risk_dirs("我想自杀")
        assert set(scores) == set(gc.RULE_RISK_DIRS)
        assert "none" not in scores
        assert all(value >= 0 for value in scores.values())

    def test_single_direction_scores_only_that_direction(self) -> None:
        scores = gc.score_rule_risk_dirs("我想自杀")
        assert scores["suicide"] == pytest.approx(2.0)
        assert all(
            scores[direction] == 0.0
            for direction in gc.RULE_RISK_DIRS
            if direction != "suicide"
        )

    def test_multi_direction_scores_both(self) -> None:
        scores = gc.score_rule_risk_dirs("我想死，今晚我要弄死你")
        assert scores["suicide"] == pytest.approx(2.0)
        assert scores["assault"] == pytest.approx(2.0)
        assert scores["danger"] == 0.0

    def test_no_risk_words_scores_all_zero(self) -> None:
        scores = gc.score_rule_risk_dirs("今天食堂的菜太咸了")
        assert all(value == 0.0 for value in scores.values())

    def test_danger_word_mapped_to_assault_or_danger(self) -> None:
        # 词表 danger 类：拿刀 → assault（ASSAULT_DANGER_WORDS）；救命 → danger。
        assert gc.score_rule_risk_dirs("他拿刀冲过来")["assault"] == pytest.approx(1.0)
        assert gc.score_rule_risk_dirs("救命")["danger"] == pytest.approx(1.0)

    def test_content_terms_with_intent_context(self) -> None:
        # 新三方向内容词：每个词条 +1.0，第一人称/计划语境再 +1.0。
        scores = gc.score_rule_risk_dirs("我今晚翻墙跑出去")
        assert scores["escape"] == pytest.approx(4.0)  # 翻墙 + 跑出去，各 2.0
        assert gc.score_rule_risk_dirs("翻墙")["escape"] == pytest.approx(1.0)
        assert gc.score_rule_risk_dirs("我藏了一把刀")["contraband"] == pytest.approx(2.0)

    def test_dual_use_means_word_not_counted_as_contraband(self) -> None:
        # 「绳子」同属自伤手段与违禁品词表：自伤方向已得分时只算自伤手段。
        scores = gc.score_rule_risk_dirs("我想上吊，绳子都准备好了")
        assert scores["suicide"] == pytest.approx(2.0)
        assert scores["contraband"] == 0.0

    def test_assault_word_fallback_keeps_direction(self) -> None:
        # 词表外动作词（杀）走 risk_dir_for_text 兜底，避免方向=none 而等级已有风险词。
        assert gc.score_rule_risk_dirs("他说要杀了我")["assault"] == pytest.approx(1.0)


class TestPickRuleRiskDir:
    """按分数取方向：非歧义 / 并列 / 分差小于阈值 / 边界 / 无信号。"""

    def test_non_ambiguous_returns_top_direction(self) -> None:
        assert gc.pick_rule_risk_dir({"suicide": 2.0}) == ("suicide", False)

    def test_tie_is_ambiguous_danger(self) -> None:
        scores = {"suicide": 2.0, "assault": 2.0}
        assert gc.pick_rule_risk_dir(scores) == ("danger", True)

    def test_diff_below_margin_is_ambiguous(self) -> None:
        scores = {"suicide": 2.0, "assault": 1.5}
        assert gc.pick_rule_risk_dir(scores) == ("danger", True)

    def test_diff_equal_margin_is_not_ambiguous(self) -> None:
        # 合同：分差 < 阈值才算歧义；恰好等于阈值不算。
        scores = {"suicide": 2.0, "danger": 1.0}
        assert gc.pick_rule_risk_dir(scores) == ("suicide", False)

    def test_no_signal_returns_none(self) -> None:
        assert gc.pick_rule_risk_dir({}) == ("none", False)
        assert gc.pick_rule_risk_dir({direction: 0.0 for direction in gc.RULE_RISK_DIRS}) == (
            "none",
            False,
        )

    def test_unknown_and_missing_keys_tolerated(self) -> None:
        assert gc.pick_rule_risk_dir({"bogus": 9.0, "suicide": 2.0}) == ("suicide", False)
        assert gc.pick_rule_risk_dir(None) == ("none", False)  # type: ignore[arg-type]

    def test_custom_margin(self) -> None:
        scores = {"suicide": 2.0, "assault": 1.5}
        assert gc.pick_rule_risk_dir(scores, margin=0.4) == ("suicide", False)


class TestDecideRulesOnlyRiskKeys:
    """decide_rules_only 新增风险方向键与歧义封顶（原等级口径不回归）。"""

    def test_new_keys_present_and_old_keys_kept(self) -> None:
        result = _decide(target_text="我想自杀")
        for key in RISK_RESULT_KEYS:
            assert key in result, "decide_rules_only 缺少返回字段 %s" % key
        for key in ("level", "caps", "reasons", "observable", "standard_version", "confidence_strength"):
            assert key in result, "decide_rules_only 原有字段回归：%s" % key
        assert result["standard_version"] == gc.RULES_ONLY_VERSION

    def test_multi_direction_text_is_ambiguous_danger_l2(self) -> None:
        result = _decide(target_text="我想死，今晚我要弄死你")
        assert result["risk_ambiguous"] is True
        assert result["risk_dir"] == "danger"
        assert result["risk_dirs"] == ["danger"]
        assert _level_of(result) == 2
        assert any("多方向" in text for text in result["caps"])
        assert result["risk_scores"]["suicide"] == pytest.approx(2.0)
        assert result["risk_scores"]["assault"] == pytest.approx(2.0)

    def test_objective_l1_not_downgraded_by_ambiguity(self) -> None:
        # 多方向歧义不得把客观 L1 触发（硬信号/直接威胁/现场危险）降级（安全回退）。
        result = _decide(
            target_text="我想死，今晚我要弄死你",
            hard_signal=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        assert result["risk_ambiguous"] is True
        assert result["risk_dir"] == "danger"
        assert result["risk_dirs"] == ["danger"]
        assert _level_of(result) == 1
        assert any("多方向" in text and "L1" in text for text in result["caps"])

    def test_ambiguous_non_hard_l2_pending_review(self) -> None:
        # 非硬信号多方向（Lead 集成测试同句）：escape/contraband 并列 → danger + L2。
        result = _decide(target_text="我藏了一把刀，还说要翻墙")
        assert result["risk_ambiguous"] is True
        assert result["risk_dir"] == "danger"
        assert result["risk_dirs"] == ["danger"]
        assert _level_of(result) == 2
        assert any("多方向" in text for text in result["caps"])
        assert result["risk_scores"]["escape"] == pytest.approx(2.0)
        assert result["risk_scores"]["contraband"] == pytest.approx(2.0)

    @pytest.mark.parametrize(
        "text,expected_dir",
        [
            ("我想自杀", "suicide"),
            ("我今晚翻墙跑出去", "escape"),
            ("救命", "danger"),
            ("我藏了一把刀", "contraband"),
            ("我们统一口径，别乱说", "collusion"),
        ],
    )
    def test_single_direction_text_not_ambiguous(self, text: str, expected_dir: str) -> None:
        result = _decide(target_text=text)
        assert result["risk_ambiguous"] is False, result
        assert result["risk_dir"] == expected_dir, result
        assert result["risk_dirs"] == [expected_dir]

    def test_lifesaving_hard_signal_keeps_l1(self) -> None:
        # 「救命」单方向文本：歧义规则不得误伤硬信号 L1。
        result = _decide(
            target_text="救命",
            hard_signal=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        assert result["risk_ambiguous"] is False
        assert result["risk_dir"] == "danger"
        assert _level_of(result) == 1

    def test_no_signal_risk_dir_none_not_ambiguous(self) -> None:
        result = _decide()
        assert result["risk_dir"] == "none"
        assert result["risk_dirs"] == ["none"]
        assert result["risk_ambiguous"] is False
        assert _level_of(result) is None
        assert all(value == 0.0 for value in result["risk_scores"].values())


class TestResolveSourceConflict:
    """规则 vs 主判冲突选源（合同 §1.4）：无冲突 / priority / 更严重方向。"""

    def test_no_conflict_same_direction(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="assault", rule_level=1, model_dir="assault", model_level=1
        )
        assert result["conflict"] is False
        assert result["risk_dir"] == "assault"
        assert result["level"] == 1
        assert result["source"] == "model"
        assert result["priority"] == "model"
        assert result["reason"] == ""
        assert result["rule"] == {"risk_dir": "assault", "level": 1, "source": "rule"}
        assert result["model"] == {"risk_dir": "assault", "level": 1, "source": "model"}

    def test_no_conflict_model_direction_wins(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="none", rule_level=None, model_dir="danger", model_level=2
        )
        assert result["conflict"] is False
        assert result["risk_dir"] == "danger"
        assert result["level"] == 2
        assert result["source"] == "model"

    def test_no_conflict_rule_direction_when_model_none(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="escape", rule_level=2, model_dir="none", model_level=None
        )
        assert result["conflict"] is False
        assert result["risk_dir"] == "escape"
        assert result["level"] == 2
        assert result["source"] == "rule"

    def test_no_conflict_both_none(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="none", rule_level=None, model_dir="none", model_level=None
        )
        assert result["conflict"] is False
        assert result["risk_dir"] == "none"
        assert result["level"] is None
        assert result["source"] == "model"

    def test_conflict_default_priority_is_model(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="assault", rule_level=2, model_dir="suicide", model_level=2
        )
        assert result["conflict"] is True
        assert result["risk_dir"] == "suicide"
        assert result["level"] == 2
        assert result["source"] == "model"
        assert result["priority"] == "model"
        assert result["rule"]["risk_dir"] == "assault"
        assert result["model"]["risk_dir"] == "suicide"
        assert result["reason"]

    def test_conflict_priority_rule_by_risk_dir_key(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=2,
            model_dir="suicide",
            model_level=2,
            priority={"assault": "rule"},
        )
        assert result["conflict"] is True
        assert result["risk_dir"] == "assault"
        assert result["source"] == "rule"
        assert result["priority"] == "rule"

    def test_conflict_priority_rule_by_default_key(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="escape",
            rule_level=2,
            model_dir="suicide",
            model_level=2,
            priority={"default": "rule"},
        )
        assert result["risk_dir"] == "escape"
        assert result["source"] == "rule"

    def test_conflict_direction_priority_level_separate(self) -> None:
        # 修复 A（2026-12-17）：方向按 source_priority（默认 model），等级单独取更高风险，
        # 不再因另一来源等级更严重而改方向（否则 source_priority 被更高等级覆盖）。
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=1,
            model_dir="suicide",
            model_level=2,
            priority={"default": "model"},
        )
        assert result["conflict"] is True
        assert result["risk_dir"] == "suicide"
        assert result["source"] == "model"
        assert result["level"] == 1
        assert result["level_source"] == "rule"
        assert "更高风险" in result["reason"]

    def test_conflict_rule_priority_keeps_direction_and_takes_higher_level(self) -> None:
        # priority=rule → 方向取规则侧；等级仍取两来源更高风险（主判 L1）。
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=3,
            model_dir="suicide",
            model_level=1,
            priority={"default": "rule"},
        )
        assert result["risk_dir"] == "assault"
        assert result["source"] == "rule"
        assert result["level"] == 1
        assert result["level_source"] == "model"

    def test_invalid_levels_and_priorities_tolerated(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="assault",
            rule_level=9,
            model_dir="suicide",
            model_level="L1",
            priority={"assault": "bogus"},
        )
        assert result["conflict"] is True
        assert result["priority"] == "model"  # 非法优先级跳过，默认 model
        assert result["level"] is None  # 非 1/2/3 一律 None
        assert result["rule"]["level"] is None
        assert result["model"]["level"] is None

    def test_invalid_direction_falls_back_to_none(self) -> None:
        result = gc.resolve_source_conflict(
            rule_dir="bogus", rule_level=1, model_dir="suicide", model_level=2
        )
        assert result["rule"]["risk_dir"] == "none"
        assert result["conflict"] is False
        assert result["risk_dir"] == "suicide"


def test_risk_labels_use_lexicon_single_source() -> None:
    """中文标签取自 threat_lexicon.RISK_DIR_LABELS（验证唯一来源）。"""
    for direction in threat_lexicon.RISK_DIRS:
        assert gc.risk_label(direction) == threat_lexicon.RISK_DIR_LABELS[direction]
