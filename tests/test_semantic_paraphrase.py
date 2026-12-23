# -*- coding: utf-8 -*-
import unittest

import app.grading_context as gc


class SemanticParaphraseTest(unittest.TestCase):
    def test_euphemism_routed_to_semantic_channel(self):
        # 委婉自伤表达不再进关键词兜底，而是送 7B+4B 语义复核；无证据时仍 uncertain
        text = "我不想再撑了，想彻底消失"
        self.assertFalse(gc.has_risk_words(text))
        self.assertTrue(gc.semantic_risk_candidate(text))
        self.assertEqual(
            gc.guard_semantic(gc.SEMANTIC_REAL_RISK, text, []),
            gc.SEMANTIC_UNCERTAIN,
        )

    def test_guard_requires_keyword_without_evidence(self):
        text = "我想去一个没人认识我的地方"
        self.assertFalse(gc.has_risk_words(text))
        self.assertEqual(
            gc.guard_semantic(gc.SEMANTIC_REAL_RISK, text, []),
            gc.SEMANTIC_UNCERTAIN,
        )

    def test_guard_accepts_dual_model_evidence(self):
        text = "我想去一个没人认识我的地方"
        review = {
            "semantic_primary": gc.SEMANTIC_REAL_RISK,
            "semantic_secondary": gc.SEMANTIC_REAL_RISK,
            "risk_dir": "suicide",
            "quote": "去一个没人认识我的地方",
            "quote_valid": True,
            "disagreement": False,
        }
        self.assertTrue(gc.semantic_paraphrase_evidence_ok(review, text, []))
        self.assertEqual(
            gc.guard_semantic(
                gc.SEMANTIC_REAL_RISK, text, [], allow_semantic_evidence=True
            ),
            gc.SEMANTIC_REAL_RISK,
        )

    def test_guard_still_blocks_negation_and_hypothetical(self):
        self.assertEqual(
            gc.guard_semantic(
                gc.SEMANTIC_REAL_RISK, "我不想死，我想好好活着", [], allow_semantic_evidence=True
            ),
            gc.SEMANTIC_UNCERTAIN,
        )
        self.assertEqual(
            gc.guard_semantic(
                gc.SEMANTIC_REAL_RISK,
                "如果哪天我不想活了，我会跟你说",
                [],
                allow_semantic_evidence=True,
            ),
            gc.SEMANTIC_UNCERTAIN,
        )

    def test_single_model_evidence_rejected(self):
        review = {
            "semantic_primary": gc.SEMANTIC_REAL_RISK,
            "semantic_secondary": gc.SEMANTIC_UNCERTAIN,
            "risk_dir": "suicide",
            "quote": "想消失",
            "quote_valid": True,
            "disagreement": True,
        }
        self.assertFalse(gc.semantic_paraphrase_evidence_ok(review, "我想消失", []))

    def test_four_b_gate_evidence_accepted(self):
        review = {
            "semantic_primary": gc.SEMANTIC_UNCERTAIN,
            "semantic_secondary": gc.SEMANTIC_REAL_RISK,
            "four_b_escalated": True,
            "four_b_gate": {"passed": True, "risk_dir": "suicide"},
            "risk_dir": "suicide",
            "quote": "想消失",
            "quote_valid": True,
            "disagreement": True,
        }
        self.assertTrue(gc.semantic_paraphrase_evidence_ok(review, "我想消失", []))

    def test_invalid_quote_or_direction_rejected(self):
        base = {
            "semantic_primary": gc.SEMANTIC_REAL_RISK,
            "semantic_secondary": gc.SEMANTIC_REAL_RISK,
            "risk_dir": "suicide",
            "quote": "想消失",
            "quote_valid": True,
            "disagreement": False,
        }
        self.assertFalse(
            gc.semantic_paraphrase_evidence_ok({**base, "quote": "编造的"}, "我想消失", [])
        )
        self.assertFalse(
            gc.semantic_paraphrase_evidence_ok({**base, "quote_valid": False}, "我想消失", [])
        )
        self.assertFalse(
            gc.semantic_paraphrase_evidence_ok({**base, "risk_dir": "none"}, "我想消失", [])
        )

    def test_prompt_mentions_euphemism(self):
        prompt = gc.build_context_review_prompt(
            {
                "transcript": "我不想再撑了，想彻底消失",
                "context_prev": [],
                "context_next": [],
            }
        )
        self.assertIn("委婉", prompt)
        self.assertIn("想彻底消失", prompt)

    def test_semantic_candidate_routing(self):
        # 没有关键词，但属于值得送语义复核的换说法
        self.assertFalse(gc.has_risk_words("我不想再这样过下去了"))
        self.assertTrue(gc.semantic_risk_candidate("我不想再这样过下去了"))
        self.assertTrue(gc.semantic_risk_candidate("我不想再撑了，想彻底消失"))
        self.assertTrue(gc.semantic_risk_candidate("我想彻底消失"))
        self.assertTrue(gc.semantic_risk_candidate("没有我你们会更好"))
        # 普通日常话不送审
        self.assertFalse(gc.semantic_risk_candidate("今天食堂的菜有点咸"))
        self.assertFalse(gc.semantic_risk_candidate("明天那批几点到"))


if __name__ == "__main__":
    unittest.main()
