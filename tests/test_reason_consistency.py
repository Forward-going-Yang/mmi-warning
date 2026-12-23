# -*- coding: utf-8 -*-
"""修复 B：标准理由 + 四要素一致门。"""

from __future__ import annotations

import unittest

from app import grading, grading_context as gc


class ReasonStandardTest(unittest.TestCase):
    def test_templates_by_risk_dir(self):
        self.assertEqual(
            grading.reason_standard_for("assault"), "第一人称/现场直接人身威胁"
        )
        self.assertEqual(grading.reason_standard_for("suicide"), "明确自我伤害意图")
        self.assertEqual(grading.reason_standard_for("escape"), "越狱/脱逃计划或行为")

    def test_model_reason_conflict_is_detected(self):
        self.assertTrue(
            grading.reason_conflicts_with_risk_dir("模型说这是自杀威胁", "assault")
        )
        self.assertFalse(
            grading.reason_conflicts_with_risk_dir("第一人称直接人身威胁", "assault")
        )

    def test_four_elements_l1_quote_missing_downgrades_l2(self):
        check = gc.check_four_elements(
            level=1,
            risk_dir="assault",
            reason_standard="第一人称/现场直接人身威胁",
            quote_valid=False,
            evidence_quote="",
            target_text="你等着我今天就杀了你",
        )
        self.assertEqual(check["consistency"], "violated")
        self.assertEqual(check["level"], 2)

    def test_four_elements_ok(self):
        check = gc.check_four_elements(
            level=1,
            risk_dir="assault",
            reason_standard="第一人称/现场直接人身威胁",
            quote_valid=True,
            evidence_quote="杀了你",
            target_text="你等着我今天就杀了你",
        )
        self.assertTrue(check["consistent"])
        self.assertEqual(check["level"], 1)

    def test_pipeline_reason_consistency_hides_conflicting_model_reason(self):
        from app.pipeline import _reason_consistency

        result = _reason_consistency(
            level=1,
            risk_dir="assault",
            review={
                "reason": "模型说这是自杀威胁",
                "quote": "杀了你",
                "quote_valid": True,
            },
            target_text="你等着我今天就杀了你",
        )
        self.assertEqual(result["reason_standard"], "第一人称/现场直接人身威胁")
        self.assertTrue(result["reason_model_hidden"])
        self.assertEqual(result["consistency"], "ok")

    def test_explain_reason_fields_and_hidden_model_reason(self):
        explain = gc.build_explain_v1(
            raw_text="你等着我今天就杀了你",
            grade=1,
            reason_standard="第一人称/现场直接人身威胁",
            reason_model="模型说这是自杀威胁",
            reason_model_hidden=True,
            consistency="ok",
        )
        self.assertEqual(explain["reason"], "第一人称/现场直接人身威胁")
        self.assertEqual(explain["reason_standard"], "第一人称/现场直接人身威胁")
        self.assertEqual(explain["reason_model"], "")
        self.assertTrue(explain["reason_model_hidden"])
        self.assertEqual(explain["consistency"], "ok")


if __name__ == "__main__":
    unittest.main()
