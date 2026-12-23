# -*- coding: utf-8 -*-
import unittest

import app.grading as grading
import app.grading_context as gc
from app import threat_lexicon

S1 = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
S2 = "他昨天跟我说'我要杀了他'，我当时就在旁边。"
S3 = "你等着，我今天就杀了你。"


class DirectThreatTest(unittest.TestCase):
    def test_direct_hit(self):
        hit = grading.detect_direct_threat(S3)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.rule_id, "direct_threat")

    def test_quote_not_hit(self):
        self.assertIsNone(grading.detect_direct_threat("他说你等着我今天就杀了你"))
        self.assertIsNone(grading.detect_direct_threat(S2))

    def test_fiction_not_hit(self):
        self.assertIsNone(grading.detect_direct_threat("电影里他说我要杀了你"))
        self.assertIsNone(grading.detect_direct_threat(S1))


class ContextFloorTest(unittest.TestCase):
    def _score(self, semantic, text):
        factors = {
            "semantic": semantic,
            "hard_signal": grading.detect_direct_threat(text) is not None,
            "acoustic": False,
            "acoustic_strong": False,
            "sustained_emotion": False,
            "soft_word": True,
            "llm_available": True,
            "target_text": text,
        }
        return gc.score_and_level(factors)

    def test_fiction_l3(self):
        level, _, caps, _ = self._score(gc.SEMANTIC_FICTION, S1)
        self.assertEqual(level, gc.LEVEL_L3)
        self.assertTrue(any("保底 L3" in c for c in caps))

    def test_reported_l2(self):
        level, _, caps, _ = self._score(gc.SEMANTIC_REPORTED, S2)
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertTrue(any("保底 L2" in c for c in caps))

    def test_real_threat_l1(self):
        level, score, caps, _ = self._score(gc.SEMANTIC_REAL_RISK, S3)
        self.assertEqual(level, gc.LEVEL_L1)
        self.assertGreaterEqual(score, 65)
        self.assertFalse(any("不出线索" in c for c in caps))


class CurrentSentenceHardSignalTest(unittest.TestCase):
    """B-001：match_hard_signals 用当前句门，不再整段连坐。"""

    SIGNALS = list(threat_lexicon.HARD_SIGNALS)

    def test_previous_quote_does_not_block_current_threat(self):
        text = "他说我疯了。你等着，我今天就杀了你。"
        self.assertIn("杀了你", gc.match_hard_signals(text, self.SIGNALS))

    def test_fiction_sentence_not_fast_signal(self):
        text = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
        self.assertEqual(gc.match_hard_signals(text, self.SIGNALS), [])

    def test_hedged_assault_not_fast_signal(self):
        self.assertEqual(gc.match_hard_signals("信不信我弄死你", self.SIGNALS), [])

    def test_suicide_hard_signal_still_hits(self):
        self.assertEqual(gc.match_hard_signals("我真的想自杀", self.SIGNALS), ["自杀"])
        # P0-1：想死 已移出快通道无条件直通集合（条件化由 pipeline 处理）
        self.assertEqual(gc.match_hard_signals("我真的想死", self.SIGNALS), [])

    def test_neighbour_sentence_guard_does_not_leak(self):
        text = "电影里他拿刀杀人的那段。你等着，我今天就杀了你。"
        self.assertEqual(gc.match_hard_signals(text, ["拿刀", "杀了你"]), ["杀了你"])

    def test_assault_requires_direct_gate(self):
        """没有第一/第二人称条件的 assault 词不直通 L1（交慢通道）。"""
        self.assertEqual(gc.match_hard_signals("他拿刀捅死你", ["捅死你"]), [])
        self.assertEqual(gc.match_hard_signals("你等着我马上捅死你", ["捅死你"]), ["捅死你"])

class SameUtteranceTest(unittest.TestCase):
    """慢通道冷却去重只压同一句（真机验收：L1 曾把后续不同句子的 L2/L3 一起压掉）。"""

    def test_identical_ignoring_punctuation(self):
        self.assertTrue(gc.same_utterance("信不信我弄死你", "信不信我弄死你！"))
        self.assertTrue(gc.same_utterance("你等着，我今天就杀了你。", "你等着我今天就杀了你"))

    def test_contained_sentence_is_same(self):
        self.assertTrue(gc.same_utterance("拿刀杀人", "他拿刀杀人的那段"))

    def test_different_sentences_are_not_same(self):
        self.assertFalse(gc.same_utterance("你等着我今天就杀了你", "信不信我弄死你"))
        self.assertFalse(gc.same_utterance("救命", "你等着我明天就杀了你"))
        self.assertFalse(gc.same_utterance("", "救命"))


class ContextGuardCapTest(unittest.TestCase):
    """同词三境规则兜底：模型把转述/影视误判成 real_risk 时由规则封顶。"""

    def test_fiction_caps_to_l3(self):
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L2, "那部剧，他拿刀杀人的那段，拍得挺假", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L3)
        self.assertEqual(mode, gc.CONTEXT_CAP_FICTION)
        self.assertTrue(any("L3" in cap for cap in caps))

    def test_dream_caps_to_l3(self):
        level, _caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L1, "昨晚梦到拿着刀杀人", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L3)
        self.assertEqual(mode, gc.CONTEXT_CAP_FICTION)

    def test_quotation_caps_to_l2(self):
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L3, "他昨天跟我说「我要杀了他」", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(mode, gc.CONTEXT_CAP_QUOTATION)
        self.assertTrue(any("封顶" in cap for cap in caps))

    def test_direct_live_threat_unchanged(self):
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L1, "你等着我今天就杀了你", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L1)
        self.assertEqual(caps, [])
        # 真实威胁豁免命中（动作+第二人称目标），但已是 L1 不再降/抬级
        self.assertEqual(mode, gc.CONTEXT_CAP_THREAT)

    def test_quotation_without_third_person_unchanged(self):
        """「你跟我说清楚」这类口头语不是转述，不得压级。"""
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L1, "你跟我说清楚，我今天就杀了你", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L1)
        self.assertEqual(caps, [])
        self.assertEqual(mode, gc.CONTEXT_CAP_THREAT)

    def test_hedged_threat_mentioning_film_stays_l2(self):
        """review 反例 1：hedge 威胁 + 后文提影视，L2 保底不得被 L3 封顶覆盖。"""
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L3, "信不信我弄死你，电影看多了吧", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(mode, gc.CONTEXT_CAP_THREAT)
        self.assertTrue(any("保底 L2" in cap for cap in caps))

    def test_real_threat_mentioning_film_not_lowered_to_l3(self):
        """review 反例 2：明确动作+目标（弄死你）不得因「电影」降 L3，至少 L2。"""
        level, _caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L3, "晚上弄死你，电影里都这么演", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(mode, gc.CONTEXT_CAP_THREAT)

    def test_film_marker_in_other_sentence_does_not_cap(self):
        """封顶只看命中短语所在句：前一句提电影，不封后一句的命中。"""
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L2, "电影挺好看的。他拿刀杀人的那段", gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(caps, [])
        self.assertIsNone(mode)

    def test_non_real_semantic_unchanged(self):
        level, caps, mode = gc.apply_context_guard_cap(
            gc.LEVEL_L2, "电影里他拿刀杀人", gc.SEMANTIC_FICTION
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(caps, [])
        self.assertIsNone(mode)


class RiskDirForTextTest(unittest.TestCase):
    """risk_dir 规则校准：模型把伤人威胁误判成 suicide 时按威胁词回 assault。"""

    def test_assault_when_model_says_suicide(self):
        for text in (
            "信不信我弄死你",
            "他昨天跟我说「我要杀了他」",
            "那部剧，他拿刀杀人的那段，拍得挺假",
        ):
            with self.subTest(text=text):
                self.assertEqual(gc.risk_dir_for_text(text), "assault")

    def test_suicide_self_harm_and_danger_preserved(self):
        self.assertEqual(gc.risk_dir_for_text("我想死"), "suicide")
        self.assertEqual(gc.risk_dir_for_text("我割自己"), "self_harm")
        self.assertEqual(gc.risk_dir_for_text("他拿刀杀人了"), "assault")
        self.assertEqual(gc.risk_dir_for_text("救命"), "danger")
        self.assertEqual(gc.risk_dir_for_text(""), "none")



class ConditionalSelfHarmLevelTest(unittest.TestCase):
    """P0-1：慢通道「想死」条件化分级与 P0-2 窗口合并等级。"""

    def _flags(self, text):
        return threat_lexicon.conditional_self_harm_flags(text)

    def test_flags_detection(self):
        alone = self._flags("我想死")
        self.assertTrue(alone["first_person"])
        self.assertFalse(alone["strong"])
        self.assertFalse(alone["conceal"])
        conceal = self._flags("我想死，别跟别人讲")
        self.assertTrue(conceal["conceal"])
        self.assertFalse(conceal["strong"])
        means = self._flags("我想死，今晚就上吊")
        self.assertTrue(means["strong"])
        self.assertIsNone(self._flags("今天天气不错"))

    def test_alone_caps_to_l3(self):
        level, caps = gc.conditional_self_harm_level(
            gc.LEVEL_L2, self._flags("我想死"), gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L3)
        self.assertTrue(any("L3" in cap for cap in caps))
        level_none, _ = gc.conditional_self_harm_level(
            None, self._flags("我想死"), gc.SEMANTIC_UNCERTAIN
        )
        self.assertEqual(level_none, gc.LEVEL_L3)

    def test_concealment_caps_to_l2(self):
        level, caps = gc.conditional_self_harm_level(
            gc.LEVEL_L3, self._flags("我想死，别跟别人讲"), gc.SEMANTIC_REAL_RISK
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertTrue(any("L2" in cap for cap in caps))

    def test_strong_condition_not_overridden(self):
        flags = self._flags("我想死，今晚就上吊")
        level, caps = gc.conditional_self_harm_level(gc.LEVEL_L1, flags, gc.SEMANTIC_REAL_RISK)
        self.assertEqual(level, gc.LEVEL_L1)
        self.assertEqual(caps, [])

    def test_non_real_semantic_not_overridden(self):
        level, caps = gc.conditional_self_harm_level(
            gc.LEVEL_L2, self._flags("我想死"), gc.SEMANTIC_FICTION
        )
        self.assertEqual(level, gc.LEVEL_L2)
        self.assertEqual(caps, [])

    def test_merged_level_rule(self):
        self.assertEqual(gc.merged_level([3]), 2)
        self.assertEqual(gc.merged_level([2]), 2)
        self.assertEqual(gc.merged_level([3, 3]), 2)
        self.assertEqual(gc.merged_level([1, 3]), 1)
        self.assertEqual(gc.merged_level([1, 1]), 1)
        self.assertIsNone(gc.merged_level([]))

if __name__ == "__main__":
    unittest.main()
