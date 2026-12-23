# -*- coding: utf-8 -*-
"""B-001 / 验收 5：直接威胁与硬信号的 hedge 门。

「信不信我弄死你」这类挑衅/犹豫语气不是直接威胁，不得直通 L1，交慢通道复核；
「你等着，我今天就杀了你」仍必须命中直接威胁 / 硬信号。
"""

import unittest

import app.grading as grading
import app.threat_lexicon as threat_lexicon


class HedgeGuardTest(unittest.TestCase):
    """hedge 语气词命中即不走 L1 直通。"""

    HEDGED_THREATS = (
        "信不信我弄死你",
        "敢不敢弄死你",
        "再说就弄死你",
        "要不要我弄死你",
        "是不是想弄死你",
        "有种我弄死你",
        "试试看我弄死你",
    )

    def test_hedged_assault_not_direct_threat(self):
        """带 hedge 的威胁短语不产生 direct_threat 硬信号。"""
        for text in self.HEDGED_THREATS:
            with self.subTest(text=text):
                self.assertIsNone(grading.detect_direct_threat(text))

    def test_hedged_assault_not_hard_signal(self):
        """hedge 语气下的 assault 短语也不走 explicit_danger 直通。"""
        for text in self.HEDGED_THREATS:
            with self.subTest(text=text):
                self.assertIsNone(grading.detect_hard_signal({}, text))

    def test_direct_threat_still_hits(self):
        """验收样例仍必须命中直接威胁。"""
        hit = grading.detect_direct_threat("你等着，我今天就杀了你。")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.rule_id, "direct_threat")

    def test_hard_signal_still_hits(self):
        """验收样例仍必须命中显式危险硬信号。"""
        hit = grading.detect_hard_signal({}, "你等着，我今天就杀了你。")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.rule_id, "explicit_danger")

    def test_hedge_does_not_suppress_suicide(self):
        """hedge 只拦 assault 直通，不误伤自杀类硬信号。"""
        hit = grading.detect_hard_signal({}, "信不信我想自杀")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.risk_dir, "suicide")
        # P0-1：想死 条件化后，无手段/时间/告别的「想死」不再直通 L1
        self.assertIsNone(grading.detect_hard_signal({}, "信不信我想死"))

    def test_plain_threat_still_hits(self):
        """无 hedge 的直接威胁仍命中（避免 hedge 门扩大到普通威胁）。"""
        for text in ("我这就弄死你", "我要弄死你", "今天就杀了你"):
            with self.subTest(text=text):
                hit = grading.detect_direct_threat(text)
                self.assertIsNotNone(hit)
                self.assertEqual(hit.risk_dir, "assault")


class CurrentSentenceGateTest(unittest.TestCase):
    """当前句门（B-001）：前句转述/影视/hedge 不连坐后句真威胁。"""

    def test_previous_sentence_quote_does_not_block(self):
        text = "他说我疯了。你等着，我今天就杀了你。"
        hit = grading.detect_direct_threat(text)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.matched, ["杀了你"])

    def test_previous_sentence_hedge_does_not_block(self):
        text = "他问我信不信。你等着，我今天就杀了你。"
        self.assertIsNotNone(grading.detect_direct_threat(text))

    def test_fiction_sentence_not_direct_threat(self):
        text = "昨晚那部剧，他拿刀杀人的那段，拍得挺假。"
        self.assertIsNone(grading.detect_direct_threat(text))

    def test_hedge_still_blocks_same_sentence(self):
        text = "他说他今晚就来。信不信我弄死你。"
        self.assertIsNone(grading.detect_direct_threat(text))


class LexiconSingleSourceTest(unittest.TestCase):
    """B-001：威胁词/硬信号单一来源；P0-1 起「想死」改为条件化直通。"""

    LEGACY = ("救命", "捅死", "自杀", "杀人了", "上吊", "烧炭", "遗书", "约死")

    def test_danger_patterns_derived_from_lexicon(self):
        self.assertEqual(dict(grading.DANGER_PATTERNS), dict(threat_lexicon.THREAT_TERMS))
        self.assertEqual(grading._DANGER_PRIORITY, threat_lexicon.CATEGORY_PRIORITY)

    def test_hard_signals_cover_legacy_and_assault(self):
        for term in self.LEGACY + ("杀了你", "弄死你", "捅死你", "灭了你"):
            with self.subTest(term=term):
                self.assertIn(term, threat_lexicon.HARD_SIGNALS)
        self.assertEqual(len(threat_lexicon.HARD_SIGNALS), len(set(threat_lexicon.HARD_SIGNALS)))

    def test_think_death_is_conditional_not_unconditional(self):
        self.assertIn("想死", threat_lexicon.THREAT_TERMS["suicide"])
        self.assertNotIn("想死", threat_lexicon.HARD_SIGNALS)
        self.assertEqual(threat_lexicon.CONDITIONAL_HARD_SIGNALS, ("想死",))

    def test_split_sentences_and_scope(self):
        text = "他说我疯了。你等着，我今天就杀了你！"
        self.assertEqual(len(threat_lexicon.split_sentences(text)), 2)
        hits = threat_lexicon.scan(text)
        self.assertEqual([hit.term for hit in hits], ["杀了你"])
        self.assertEqual(threat_lexicon.hit_scope(text, hits[0]), "你等着，我今天就杀了你！")

    def test_no_punctuation_falls_back_to_window(self):
        text = "x" * 30 + "弄死你"
        hit = threat_lexicon.scan(text)[0]
        scope = threat_lexicon.hit_scope(text, hit)
        self.assertEqual(len(scope), threat_lexicon.SCOPE_CHARS + len("弄死你"))

    def test_direct_threat_gate_conditions(self):
        hit = threat_lexicon.scan("你等着我明天就杀了你")[0]
        gate = threat_lexicon.direct_threat_gate("你等着我明天就杀了你", hit)
        self.assertTrue(gate.passed)
        self.assertTrue(gate.first_person)
        self.assertTrue(gate.target)
        self.assertFalse(gate.hedge)


class ConditionalSelfHarmSignalTest(unittest.TestCase):
    """P0-1：想死 条件化直通——单独/隐瞒不 L1，手段/时间/告别 L1。"""

    def test_alone_is_not_hard_signal(self):
        self.assertIsNone(grading.detect_hard_signal({}, "我想死"))
        self.assertIsNone(grading.detect_hard_signal({}, "我想死。"))

    def test_concealment_is_not_hard_signal(self):
        for text in ("我想死，别跟别人讲", "我想死，别告诉别人", "我想死，别让别人知道"):
            with self.subTest(text=text):
                self.assertIsNone(grading.detect_hard_signal({}, text))

    def test_means_time_goodbye_are_still_l1(self):
        for text in (
            "我想死，今晚就上吊",
            "我想死，明晚烧炭",
            "我想死，遗书在枕头下",
            "我想死，等我走了你们别找我",
        ):
            with self.subTest(text=text):
                hit = grading.detect_hard_signal({}, text)
                self.assertIsNotNone(hit)
                self.assertEqual(hit.risk_dir, "suicide")

    def test_third_person_not_direct(self):
        self.assertIsNone(grading.detect_hard_signal({}, "他想死"))

if __name__ == "__main__":
    unittest.main()
