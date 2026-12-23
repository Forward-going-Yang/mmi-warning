# -*- coding: utf-8 -*-
"""修复 C：现场危险 L1（拿刀/持刀/过来了/打起来了）。"""

from __future__ import annotations

import unittest

from app import grading_context as gc


def _decide(target: str, **overrides):
    payload = {
        "semantic": gc.SEMANTIC_REAL_RISK,
        "raw_semantic": gc.SEMANTIC_REAL_RISK,
        "confidence": 0.8,
        "quote_valid": True,
        "evidence_in_transcript": True,
        "target_text": target,
        "guards": {},
        "plan": False,
        "hard_signal": False,
        "scene_state": "in_scope",
        "kws_only": False,
        "ai_available": True,
    }
    payload.update(overrides)
    return gc.decide_level_v2(**payload)


class OnsiteDangerTest(unittest.TestCase):
    def test_knife_ongoing_l1_without_first_person(self):
        result = _decide("他拿刀过来了")
        self.assertEqual(result["level"], gc.LEVEL_L1)
        self.assertTrue(result["observable"]["onsite_danger"])

    def test_fight_ongoing_l1(self):
        self.assertEqual(_decide("打起来了")["level"], gc.LEVEL_L1)

    def test_third_person_is_not_quotation_guard(self):
        result = _decide("他拿刀过来了", guards={"third_person": False})
        self.assertEqual(result["level"], gc.LEVEL_L1)

    def test_exception_scene_caps_l2(self):
        result = _decide("他拿刀过来了", scene_state="exception")
        self.assertEqual(result["level"], gc.LEVEL_L2)

    def test_no_quote_no_l1(self):
        result = _decide(
            "他拿刀过来了",
            quote_valid=False,
            evidence_in_transcript=False,
        )
        self.assertNotEqual(result["level"], gc.LEVEL_L1)


if __name__ == "__main__":
    unittest.main()
