# -*- coding: utf-8 -*-
"""P1 场景门控：in_scope / exception / excluded / unknown + 窗口粘滞 + excluded 不建线索。

覆盖：
- normalize_scene_state / scene_from_review / build_scene；
- pipeline 慢通道三态分支（excluded 不建线索且标 message、exception 无风险不出、exception 有风险出、in_scope 正常、unknown 回退）；
- 窗口粘滞（同 60s 窗口 excluded 后续句不再调模型）；
- 快通道 L1 只因 AI 复核写 explain.scene，不被降级（AIReviewer level 不变）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from typing import Any, Dict, List, Optional

from app import config as config_mod
from app import grading_context as gc
from app.ai_review import AIReviewer
from app.db import Database
from app.pipeline import CenterPipeline


def _review(**overrides: Any) -> Dict[str, Any]:
    base = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "assault",
        "confidence": 0.8,
        "reason": "测试",
        "quote": "杀了你",
        "quote_valid": True,
        "primary_model": "fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 10,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {
            "state": "in_scope",
            "kind": "cell",
            "reason": "监室",
            "confidence": 0.9,
        },
    }
    base.update(overrides)
    return base


class SceneParseTest(unittest.TestCase):
    def test_normalize_and_unknown_fallback(self):
        self.assertEqual(gc.normalize_scene_state("影视"), "excluded")
        self.assertEqual(gc.normalize_scene_state("家属通话"), "exception")
        self.assertEqual(gc.normalize_scene_state("监室"), "in_scope")
        self.assertEqual(gc.normalize_scene_state("乱写"), "unknown")
        self.assertEqual(gc.normalize_scene_kind("media"), "media")
        self.assertEqual(gc.normalize_scene_kind("电视"), "media")
        self.assertEqual(gc.normalize_scene_kind("乱写"), "unknown")

    def test_scene_from_raw_review(self):
        scene = gc.scene_from_review(
            {
                "in_scope": "excluded",
                "scene_kind": "news",
                "scene_reason": "新闻播报",
                "scene_confidence": 0.8,
            }
        )
        self.assertEqual(scene["state"], "excluded")
        self.assertEqual(scene["kind"], "news")
        self.assertEqual(scene["reason"], "新闻播报")
        self.assertAlmostEqual(scene["confidence"], 0.8)
        unknown = gc.scene_from_review({})
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(unknown["kind"], "unknown")

    def test_schema_contains_scene_fields(self):
        for key in ("in_scope", "scene_kind", "scene_reason"):
            self.assertIn(key, gc.CONTEXT_SCHEMA_HINT)

    def test_scene_hint_from_text_and_node(self):
        self.assertEqual(gc.scene_hint_from_text("新闻里播了一起案子")["state"], "excluded")
        self.assertEqual(gc.scene_hint_from_text("那部剧的台词")["kind"], "media")
        self.assertEqual(gc.scene_hint_from_text("老婆说想我")["kind"], "family_call")
        self.assertEqual(gc.scene_hint_from_text("律师会见")["kind"], "lawyer")
        self.assertEqual(gc.scene_hint_from_text("我今天值班")["state"], "unknown")
        self.assertEqual(gc.scene_hint_from_node("cell-07-bed-01", "07监室")["state"], "in_scope")
        self.assertEqual(gc.scene_hint_from_node("unknown-node")["state"], "unknown")


class _FakeDB(Database):
    """只复用 sqlite 真库能力，额外记录场景外标记调用。"""

    def __init__(self, path: str):
        super().__init__(path=path, backend="sqlite")
        self.excluded_marks: List[Any] = []

    def mark_message_scene_excluded(self, node_id: str, ts: int, text: str) -> int:
        self.excluded_marks.append((node_id, ts, text))
        return 1


class ScenePipelineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = config_mod.load_config(
            overrides={
                "db": {"path": os.path.join(self._tmp.name, "wscf.db"), "backend": "sqlite"},
                "grading": {
                    "mode": "context",
                    "profile": "hand",
                    "shadow_ai": {"enabled": False},
                    "ai_review": {"enabled": False},
                },
                "push": {"enabled": False},
            }
        )
        self.db = _FakeDB(self.cfg.db.path)
        self.pipe = CenterPipeline(self.cfg, self.db)
        self.review_calls = 0

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, session: str, text: str, review: Dict[str, Any], ts: int = 1000) -> int:
        def fake_review(payload: Dict[str, Any]) -> Dict[str, Any]:
            self.review_calls += 1
            return review

        self.pipe._context_semantic_review = fake_review  # type: ignore[assignment]
        target = {
            "ts": ts,
            "text": text,
            "node_id": session,
            "room": "07",
            "event_id": "E",
            "audio_ref": "",
            "hard_terms": [],
            "keyword_hits": [],
            "acoustic_hit": False,
            "acoustic_strong": False,
            "acoustic_events": [],
            "slang_matches": [],
            "baseline_hit": False,
            "baseline": None,
            "scene": {"night": False, "high_risk_room": False},
            "hard_clue_id": None,
        }
        self.pipe._finalize_candidate(
            session, target, [{"ts": ts, "text": text}], [], 0, ""
        )
        rows = [
            row
            for row in self.db._conn().execute(
                "SELECT clue_id, level, node_id, explain FROM clues ORDER BY clue_id"
            ).fetchall()
            if row["node_id"] == session
        ]
        return len(rows)

    def _scene_of(self, session: str) -> Dict[str, Any]:
        row = self.db._conn().execute(
            "SELECT explain FROM clues WHERE node_id = ? ORDER BY clue_id DESC LIMIT 1",
            (session,),
        ).fetchone()
        explain = json.loads(row["explain"]) if isinstance(row["explain"], str) else row["explain"]
        return explain.get("scene") or {}

    def test_excluded_creates_no_clue_and_marks_message(self):
        count = self._run(
            "S-EX",
            "电影里他说我要杀了你",
            _review(
                semantic="fiction",
                quote="我要杀了你",
                scene={"state": "excluded", "kind": "media", "reason": "影视台词", "confidence": 0.95},
            ),
        )
        self.assertEqual(count, 0)
        self.assertEqual(self.review_calls, 1)  # 同一 7B 调用，不新增请求
        self.assertEqual(len(self.db.excluded_marks), 1)
        self.assertEqual(self.db.excluded_marks[0][0], "S-EX")

    def test_exception_without_clear_risk_creates_no_clue(self):
        count = self._run(
            "S-EXC",
            "老婆问我今天吃什么",
            _review(
                semantic="uncertain",
                risk_dir="none",
                quote="",
                quote_valid=False,
                scene={"state": "exception", "kind": "family_call", "reason": "家属通话", "confidence": 0.8},
            ),
        )
        self.assertEqual(count, 0)
        self.assertEqual(self.db.excluded_marks, [])  # 非 excluded 不灰显
        self.assertEqual(self.review_calls, 1)

    def test_exception_with_clear_risk_creates_clue_with_scene(self):
        count = self._run(
            "S-EXR",
            "老婆说我想死",
            _review(
                semantic="real_risk",
                risk_dir="suicide",
                quote="我想死",
                scene={"state": "exception", "kind": "family_call", "reason": "家属通话", "confidence": 0.8},
            ),
        )
        self.assertEqual(count, 1)
        scene = self._scene_of("S-EXR")
        self.assertEqual(scene["state"], "exception")
        self.assertEqual(scene["kind"], "family_call")
        self.assertEqual(self.db.excluded_marks, [])

    def test_in_scope_normal_clue(self):
        count = self._run(
            "S-IN",
            "你等着我今天就杀了你",
            _review(
                semantic="real_risk",
                quote="杀了你",
                scene={"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
            ),
        )
        self.assertEqual(count, 1)
        self.assertEqual(self._scene_of("S-IN")["state"], "in_scope")

    def test_unknown_falls_back_to_normal_grading(self):
        count = self._run(
            "S-UNK",
            "我要杀了你",
            _review(scene={}),
        )
        self.assertEqual(count, 1)
        self.assertEqual(self._scene_of("S-UNK")["state"], "unknown")

    def test_content_hint_overrides_model_scope_misclassification(self):
        count = self._run(
            "S-HINT-EX",
            "新闻里播了一起持刀伤人的案子",
            _review(
                semantic="real_risk",
                quote="持刀伤人",
                scene={"state": "in_scope", "kind": "news", "reason": "新闻", "confidence": 0.7},
            ),
        )
        self.assertEqual(count, 0)
        self.assertEqual(len(self.db.excluded_marks), 1)

        count = self._run(
            "S-HINT-EXC",
            "老婆说我想死",
            _review(
                semantic="real_risk",
                quote="我想死",
                risk_dir="suicide",
                scene={"state": "in_scope", "kind": "chat", "reason": "聊天", "confidence": 0.7},
            ),
        )
        self.assertEqual(count, 1)
        scene = self._scene_of("S-HINT-EXC")
        self.assertEqual(scene["state"], "exception")
        self.assertEqual(scene["kind"], "family_call")

    def test_window_sticky_excluded_skips_following_ai_call(self):
        self._run(
            "S-STICKY",
            "电影里他说我要杀了你",
            _review(
                semantic="fiction",
                quote="我要杀了你",
                scene={"state": "excluded", "kind": "media", "reason": "影视台词", "confidence": 0.95},
            ),
            ts=1000,
        )
        # 修复 A：取消机械粘滞短路；第二句仍调模型，由模型/后置覆盖重新判场景。
        count = self._run(
            "S-STICKY",
            "这段也是刚才那句",
            _review(
                semantic="uncertain",
                risk_dir="none",
                quote="",
                quote_valid=False,
                scene={"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
            ),
            ts=2000,
        )
        self.assertEqual(count, 0)
        self.assertEqual(self.review_calls, 2)  # 第二句仍调用模型，不再机械粘滞
        self.assertEqual(len(self.db.excluded_marks), 1)  # 只有第一句被标场景外


class _ReviewerDB:
    def __init__(self):
        self.explains: Dict[str, Dict[str, Any]] = {
            "C-1": {
                "schema": "explain.v1",
                "grade": "L1",
                "ai_review": {"status": "pending", "role": "review"},
                "scene": {"state": "unknown", "kind": "unknown", "reason": "", "confidence": None},
            }
        }

    def get_clue_explain(self, clue_id: str) -> Optional[Dict[str, Any]]:
        return json.loads(json.dumps(self.explains.get(clue_id)))

    def update_clue_explain(self, clue_id: str, explain: Dict[str, Any]) -> bool:
        self.explains[clue_id] = json.loads(json.dumps(explain))
        return True


class _FakeLLM:
    model = "fake-7b"

    def chat_json(self, messages, schema_hint=None, attempts=1, max_tokens=None, timeout_s=None, retries=None):
        return {
            "in_scope": "excluded",
            "scene_kind": "media",
            "scene_reason": "影视台词",
            "scene_confidence": 0.9,
            "semantic": "real_risk",
            "risk_dir": "assault",
            "level_hint": "L1",
            "confidence": 0.8,
            "reason": "影视内容",
            "evidence_quote": "我要杀了你",
        }


class FastL1SceneReviewTest(unittest.TestCase):
    """P1-4：快通道 L1 只由复核补写 scene，复核不得改判级。"""

    def test_ai_review_only_adds_scene_keeps_level(self):
        db = _ReviewerDB()
        reviewer = AIReviewer(
            enabled=True, llm=_FakeLLM(), db=db, workers=1, queue_size=4, timeout_s=1.0
        )
        reviewer.submit("C-1", {"text": "电影里他说我要杀了你", "transcript": "电影里他说我要杀了你", "ts": 1})
        self.assertTrue(reviewer.wait_idle(3.0))
        explain = db.explains["C-1"]
        self.assertEqual(explain["grade"], "L1")  # 不降级
        self.assertEqual(explain["scene"]["state"], "excluded")
        self.assertEqual(explain["scene"]["kind"], "media")
        reviewer.close()


if __name__ == "__main__":
    unittest.main()
