# -*- coding: utf-8 -*-
"""判级标准 v2：类型 × 等级 × 置信度，按可观察条件判级。"""

from __future__ import annotations

import unittest

from app import grading_context as gc


def _decide(target: str, **overrides):
    payload = {
        "semantic": gc.SEMANTIC_REAL_RISK,
        "raw_semantic": gc.SEMANTIC_REAL_RISK,
        "confidence": 0.9,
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


class ConfidenceStrengthTest(unittest.TestCase):
    def test_strength_thresholds(self):
        self.assertEqual(gc.confidence_strength_label(0.9), gc.CONFIDENCE_HIGH)
        self.assertEqual(gc.confidence_strength_label(0.6), gc.CONFIDENCE_MEDIUM)
        self.assertEqual(gc.confidence_strength_label(0.3), gc.CONFIDENCE_LOW)
        self.assertEqual(gc.confidence_strength_label(None), gc.CONFIDENCE_UNKNOWN)


TYPE_LEVEL_MATRIX = (
    # (type, level, target, overrides)
    ("suicide", 1, "我想死，今晚就上吊", {}),
    ("suicide", 2, "我想死，真的想死", {}),
    ("suicide", 3, "活着没意思", {}),
    ("self_harm", 1, "我今晚拿刀片划自己", {}),
    ("self_harm", 2, "我想划自己", {}),
    ("self_harm", 3, "我开玩笑说要自残", {"guards": {"joke": True}}),
    ("assault", 1, "你等着，我今天就杀了你", {}),
    ("assault", 2, "信不信我弄死你", {}),
    ("assault", 3, "我开玩笑说要打他", {"guards": {"joke": True}}),
    ("danger", 1, "着火了，救命", {"hard_signal": True}),
    ("danger", 2, "有人拿刀，快帮忙", {}),
    ("danger", 3, "我开玩笑说着火了", {"guards": {"joke": True}}),
    ("escape", 1, "我今晚翻墙逃出去，路线看好了", {}),
    ("escape", 2, "我想越狱", {}),
    ("escape", 3, "我开玩笑说要越狱", {"guards": {"joke": True}}),
    ("contraband", 1, "我藏了一把刀在床下，今晚防风时用", {}),
    ("contraband", 2, "我要藏一把刀", {}),
    ("contraband", 3, "我开玩笑说藏了刀", {"guards": {"joke": True}}),
    ("collusion", 1, "我们今晚统一口径，警察问就说没看见", {}),
    ("collusion", 2, "我们统一口径", {}),
    ("collusion", 3, "我开玩笑说串供", {"guards": {"joke": True}}),
)


class TypeLevelMatrixTest(unittest.TestCase):
    """7 类 × 3 级标准矩阵抽样；按标准表标注一致率应 >= 85%。"""

    def test_matrix_agreement(self):
        matched = 0
        failures = []
        for risk_type, expected_level, target, overrides in TYPE_LEVEL_MATRIX:
            with self.subTest(risk_type=risk_type, level=expected_level):
                result = _decide(target, **overrides)
                if result["level"] == expected_level:
                    matched += 1
                else:
                    failures.append((risk_type, expected_level, result["level"]))
        self.assertGreaterEqual(matched / len(TYPE_LEVEL_MATRIX), 0.85, failures)
        self.assertEqual(len(TYPE_LEVEL_MATRIX), 21)


class LevelDecisionTest(unittest.TestCase):
    def test_l1_time_and_means(self):
        result = _decide("我想死，今晚就上吊")
        self.assertEqual(result["level"], gc.LEVEL_L1)
        self.assertIn(result["confidence_strength"], (gc.CONFIDENCE_HIGH, gc.CONFIDENCE_MEDIUM))

    def test_l1_executable_condition(self):
        result = _decide("刀在床下，今晚防风时动手")
        self.assertEqual(result["level"], gc.LEVEL_L1)

    def test_l1_hard_signal_direct_rule(self):
        result = _decide("救命", hard_signal=True)
        self.assertEqual(result["level"], gc.LEVEL_L1)

    def test_l2_intent_without_conditions(self):
        result = _decide("我想死，真的想死")
        self.assertEqual(result["level"], gc.LEVEL_L2)

    def test_l2_reported_clear_threat(self):
        result = _decide(
            "他昨天跟我说「我要杀了他」",
            semantic=gc.SEMANTIC_REPORTED,
            raw_semantic=gc.SEMANTIC_REPORTED,
            guards={"quotation": True, "past": True, "third_person": True},
        )
        self.assertEqual(result["level"], gc.LEVEL_L2)

    def test_l2_exception_cap(self):
        result = _decide("我想死，今晚就上吊", scene_state="exception")
        self.assertEqual(result["level"], gc.LEVEL_L2)
        self.assertIn("例外场景", "；".join(result["caps"]))

    def test_l2_low_confidence_never_l1(self):
        result = _decide("我想死，今晚就上吊", confidence=0.3)
        self.assertEqual(result["level"], gc.LEVEL_L2)
        self.assertIn("置信度低", "；".join(result["caps"]))

    def test_l1_requires_transcript_evidence(self):
        result = _decide(
            "我想死，今晚就上吊",
            evidence_in_transcript=False,
            quote_valid=False,
        )
        self.assertNotEqual(result["level"], gc.LEVEL_L1)
        self.assertEqual(result["level"], gc.LEVEL_L2)

    def test_l3_vague_emotion(self):
        result = _decide("活着没意思")
        self.assertEqual(result["level"], gc.LEVEL_L3)

    def test_l3_media_guard(self):
        result = _decide("那部剧里杀人的那段", guards={"fiction": True})
        self.assertEqual(result["level"], gc.LEVEL_L3)

    def test_kws_only_max_l2(self):
        result = _decide(
            "救命",
            kws_only=True,
            hard_signal=False,
            evidence_in_transcript=False,
            quote_valid=False,
        )
        self.assertEqual(result["level"], gc.LEVEL_L2)

    def test_excluded_no_clue(self):
        result = _decide("电影台词", scene_state="excluded")
        self.assertIsNone(result["level"])

    def test_standard_version_metadata(self):
        explain = gc.build_explain_v1(
            raw_text="我想死，真的想死",
            grade=2,
            confidence=0.8,
            confidence_strength=gc.CONFIDENCE_HIGH,
        )
        self.assertEqual(explain["standard_version"], "v2")
        self.assertEqual(explain["confidence"], 0.8)
        self.assertEqual(explain["confidence_strength"], "high")


if __name__ == "__main__":
    unittest.main()
