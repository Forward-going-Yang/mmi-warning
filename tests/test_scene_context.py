# -*- coding: utf-8 -*-
"""修复 A：场景上下文语义化 —— 取消机械粘滞 + prompt 先验 + 后置覆盖。"""

from __future__ import annotations

import unittest

from app import grading_context as gc


class SceneOverrideTest(unittest.TestCase):
    def test_onsite_danger_overrides_excluded(self):
        scene = gc.scene_override_from_text("他拿刀过来了")
        self.assertIsNotNone(scene)
        self.assertEqual(scene["state"], "in_scope")

    def test_first_person_threat_overrides_excluded(self):
        scene = gc.scene_override_from_text("我出去就杀了他")
        self.assertIsNotNone(scene)
        self.assertEqual(scene["state"], "in_scope")

    def test_family_call_gets_exception(self):
        scene = gc.scene_override_from_text("老婆，我出去就杀了他")
        self.assertIsNotNone(scene)
        self.assertEqual(scene["state"], "exception")
        self.assertEqual(scene["kind"], "family_call")

    def test_chat_does_not_override(self):
        self.assertIsNone(gc.scene_override_from_text("今天天气不错"))

    def test_prompt_contains_window_prior_and_override_rule(self):
        prompt = gc.build_context_review_prompt(
            {
                "transcript": "他拿刀过来了",
                "prior_scene": {
                    "state": "excluded",
                    "kind": "media",
                    "reason": "影视台词",
                    "confidence": 0.9,
                },
            }
        )
        self.assertIn("窗口场景先验", prompt)
        self.assertIn("excluded", prompt)
        self.assertIn("不得继承 excluded", prompt)


if __name__ == "__main__":
    unittest.main()
