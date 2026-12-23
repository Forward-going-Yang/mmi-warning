# -*- coding: utf-8 -*-
"""P2 风险分类转正：7 类 risk_dir、plan 标记、未知降级 danger、校验白名单同步。"""

from __future__ import annotations

import unittest

from app import dialog_annotate, grading, grading_context as gc
from app import push, shadow_judge, threat_lexicon
from app.pipeline import _normalize_risk_dir
from app.portal.api import clues as portal_clues


class RiskDirRulesTest(unittest.TestCase):
    def test_seven_categories(self):
        cases = {
            "我想死": "suicide",
            "我拿刀片划自己": "self_harm",
            "你等着我杀了你": "assault",
            "着火了": "danger",
            "我今晚翻墙跑出去": "escape",
            "我藏了一把刀": "contraband",
            "我们统一口径，说没看见": "collusion",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(gc.risk_dir_for_text(text), expected)

    def test_unknown_and_empty(self):
        self.assertEqual(gc.risk_dir_for_text("今天天气不错"), "none")
        self.assertEqual(gc.risk_dir_for_text(""), "none")
        self.assertEqual(_normalize_risk_dir("weird_value"), "danger")
        self.assertEqual(_normalize_risk_dir(""), "none")

    def test_danger_category_and_assault_priority(self):
        self.assertEqual(
            threat_lexicon.risk_dir_for_category("danger", ["救命"]), "danger"
        )
        self.assertEqual(
            threat_lexicon.risk_dir_for_category("danger", ["拿刀"]), "assault"
        )
        self.assertEqual(gc.risk_dir_for_text("他拿刀杀人了"), "assault")

    def test_hard_terms_include_new_directions(self):
        self.assertEqual(gc.risk_dir_for_hard_terms(["翻墙跑出去"]), "escape")
        self.assertEqual(gc.risk_dir_for_hard_terms(["藏了一把刀"]), "contraband")

    def test_strong_rule_fallback(self):
        self.assertEqual(gc.risk_dir_strong_rule("我今晚翻墙出去"), "escape")
        self.assertEqual(gc.risk_dir_strong_rule("我藏了一把刀在床下"), "contraband")
        self.assertEqual(gc.risk_dir_strong_rule("我们说好统一口径"), "collusion")
        self.assertEqual(gc.risk_dir_strong_rule("今天买了手机"), "none")


class RiskDirsConsistencyTest(unittest.TestCase):
    def test_whitelists_are_seven_plus_none(self):
        expected = {
            "suicide", "self_harm", "assault", "danger",
            "escape", "contraband", "collusion", "none",
        }
        self.assertEqual(set(threat_lexicon.RISK_DIRS), expected)
        self.assertEqual(set(grading.RISK_DIRS), expected)
        self.assertEqual(set(dialog_annotate.RISK_TYPES), expected - {"none"})
        self.assertEqual(set(shadow_judge.SHADOW_RISK_DIRS), expected)
        self.assertEqual(
            set(portal_clues.RISK_DIRS), expected
        )

    def test_labels_and_push_copy(self):
        for direction in ("escape", "contraband", "collusion", "danger"):
            self.assertIn(direction, portal_clues.RISK_LABELS)
            self.assertIn(direction, push.RISK_SUMMARY)
        self.assertEqual(portal_clues.risk_label("weird"), "危险")
        self.assertEqual(portal_clues.risk_label("escape"), "越狱风险")
        self.assertIn("越狱", push.RISK_SUMMARY["escape"])

    def test_dialog_annotation_new_risks(self):
        self.assertEqual(dialog_annotate.normalize_risk("越狱"), "escape")
        self.assertEqual(dialog_annotate.normalize_risk("违禁品"), "contraband")
        self.assertEqual(dialog_annotate.normalize_risk("串供"), "collusion")
        self.assertIsNone(dialog_annotate.normalize_risk("hacking"))


class PlanFlagTest(unittest.TestCase):
    def test_normalize_plan(self):
        self.assertTrue(gc.normalize_plan(True))
        self.assertTrue(gc.normalize_plan("true"))
        self.assertTrue(gc.normalize_plan("是"))
        self.assertFalse(gc.normalize_plan(None))
        self.assertFalse(gc.normalize_plan("false"))
        self.assertFalse(gc.normalize_plan("没有"))

    def test_explain_plan_and_scene(self):
        explain = gc.build_explain_v1(
            raw_text="我今晚翻墙跑出去",
            grade=2,
            plan=True,
            scene=gc.build_scene("in_scope", "cell", "监室", 0.8),
        )
        self.assertTrue(explain["plan"])
        self.assertEqual(explain["scene"]["state"], "in_scope")

    def test_shadow_plan_and_new_risk(self):
        result, valid, error = shadow_judge.validate_shadow_output(
            {
                "semantic": "real_risk",
                "risk_dir": "contraband",
                "level_hint": "L2",
                "confidence": 0.8,
                "reason": "私藏刀具",
                "evidence_quote": "藏了一把刀",
                "plan": True,
            },
            ["我藏了一把刀"],
        )
        self.assertTrue(valid, error)
        self.assertEqual(result["shadow_risk_dir"], "contraband")
        self.assertTrue(result["plan"])


if __name__ == "__main__":
    unittest.main()
