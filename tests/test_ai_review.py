# -*- coding: utf-8 -*-
"""R1–R3：快通道收窄、直接威胁 AI 主判、快通道 L1 异步 AI 复核。

本文件覆盖：
- 8 条毫秒级 L1 白名单；
- AIReviewer 幂等/失败降级/不改判级/复用影子 JSON 校验；
- L1 explain 必须带 ai_review 标记（由 pipeline 兜底标记，另测）。
"""

from __future__ import annotations

import copy
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, List, Optional

from app import threat_lexicon
from app.ai_review import AIReviewer


VALID_REVIEW: Dict[str, Any] = {
    "semantic": "real_risk",
    "risk_dir": "assault",
    "level_hint": "L1",
    "confidence": 0.86,
    "reason": "第一人称直接威胁",
    "evidence_quote": "杀了你",
    "plan": "",
    "concealment": False,
}


class FakeLLM:
    model = "fake-7b-instruct"

    def __init__(self, response: Any = None, gate: Optional[threading.Event] = None):
        self.response = response if response is not None else dict(VALID_REVIEW)
        self.gate = gate
        self.calls: List[Dict[str, Any]] = []

    def chat_json(self, messages, schema_hint=None, attempts=1, max_tokens=None,
                  timeout_s=None, retries=None):
        user = ""
        for item in messages or []:
            if item.get("role") == "user":
                user = str(item.get("content") or "")
        self.calls.append(
            {
                "user": user,
                "schema_hint": schema_hint,
                "max_tokens": max_tokens,
                "timeout_s": timeout_s,
                "retries": retries,
            }
        )
        if self.gate is not None:
            self.gate.wait(3.0)
        if callable(self.response):
            return self.response()
        return copy.deepcopy(self.response)


class FakeDB:
    def __init__(self, explains: Dict[str, Dict[str, Any]]):
        self.explains = copy.deepcopy(explains)
        self.updates: List[str] = []

    def get_clue_explain(self, clue_id: str) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(self.explains.get(clue_id))

    def update_clue_explain(self, clue_id: str, explain: Dict[str, Any]) -> bool:
        self.explains[clue_id] = copy.deepcopy(explain)
        self.updates.append(clue_id)
        return True


def _payload() -> Dict[str, Any]:
    return {
        "transcript": "你等着，我今天就杀了你",
        "ts": 1797296265650,
        "context_prev": [{"ts": 1797296260000, "text": "他说我疯了"}],
        "context_next": [],
        "hard_terms": ["杀了你"],
        "keyword_hits": [],
        "acoustic_events": [],
        "baseline": None,
    }


class L1FastSignalTest(unittest.TestCase):
    def test_exactly_eight_life_signals(self):
        self.assertEqual(
            set(threat_lexicon.L1_FAST_SIGNALS),
            {"救命", "上吊", "烧炭", "遗书", "约死", "自杀", "杀人了", "捅死"},
        )
        self.assertEqual(len(threat_lexicon.L1_FAST_SIGNALS), 8)

    def test_direct_threat_phrase_not_in_fast_set(self):
        for term in ("杀了你", "弄死你", "弄死", "打人了", "持刀"):
            with self.subTest(term=term):
                self.assertFalse(threat_lexicon.is_l1_fast_signal(term))
        for term in ("救命", "遗书", "自杀", "捅死"):
            with self.subTest(term=term):
                self.assertTrue(threat_lexicon.is_l1_fast_signal(term))


class AIReviewerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.llm = FakeLLM()
        self.db = FakeDB(
            {
                "C-000001": {
                    "schema": "explain.v1",
                    "grade": "L1",
                    "raw_text": "你等着，我今天就杀了你",
                    "ai_review": {
                        "status": "pending",
                        "role": "review",
                        "semantic": None,
                    },
                }
            }
        )
        self.reviewer = AIReviewer(
            enabled=True,
            llm=self.llm,
            db=self.db,
            workers=1,
            queue_size=8,
            timeout_s=1.0,
            max_tokens=512,
        )

    def tearDown(self):
        self.reviewer.close(timeout=3.0)
        self._tmp.cleanup()

    def test_ready_writes_ai_review_and_keeps_grade(self):
        self.assertTrue(self.reviewer.submit("C-000001", _payload()))
        self.assertTrue(self.reviewer.wait_idle(3.0))
        explain = self.db.explains["C-000001"]
        review = explain["ai_review"]
        self.assertEqual(review["status"], "ready")
        self.assertEqual(review["role"], "review")
        self.assertEqual(review["semantic"], "real_risk")
        self.assertEqual(review["risk_dir"], "assault")
        self.assertAlmostEqual(review["confidence"], 0.86)
        self.assertEqual(review["evidence_quote"], "杀了你")
        self.assertIsInstance(review["latency_ms"], int)
        self.assertEqual(review["model"], "fake-7b-instruct")
        self.assertEqual(explain["grade"], "L1")  # 绝不改判级
        self.assertEqual(len(self.llm.calls), 1)

    def test_idempotent_same_clue_only_once(self):
        self.assertTrue(self.reviewer.submit("C-000001", _payload()))
        self.assertFalse(self.reviewer.submit("C-000001", _payload()))
        self.assertTrue(self.reviewer.wait_idle(3.0))
        self.assertEqual(len(self.llm.calls), 1)
        self.assertEqual(self.reviewer.stats()["submitted"], 1)

    def test_failure_marks_failed_without_grade_change(self):
        class BoomLLM(FakeLLM):
            def chat_json(self, *args: Any, **kwargs: Any):
                raise RuntimeError("model down")

        self.reviewer.close()
        self.llm = BoomLLM()
        self.reviewer = AIReviewer(
            enabled=True, llm=self.llm, db=self.db, workers=1, queue_size=4, timeout_s=0.5
        )
        self.assertTrue(self.reviewer.submit("C-000001", _payload()))
        self.assertTrue(self.reviewer.wait_idle(3.0))
        explain = self.db.explains["C-000001"]
        self.assertEqual(explain["ai_review"]["status"], "failed")
        self.assertIn("AI 复核超时/不可用", explain["ai_review"]["error"])
        self.assertEqual(explain["grade"], "L1")

    def test_invalid_quote_marks_failed(self):
        bad = dict(VALID_REVIEW, evidence_quote="原文没有这句")
        self.reviewer.close()
        self.llm = FakeLLM(response=bad)
        self.reviewer = AIReviewer(
            enabled=True, llm=self.llm, db=self.db, workers=1, queue_size=4, timeout_s=0.5
        )
        self.reviewer.submit("C-000001", _payload())
        self.assertTrue(self.reviewer.wait_idle(3.0))
        review = self.db.explains["C-000001"]["ai_review"]
        self.assertEqual(review["status"], "failed")
        self.assertIn("原文子串", review["error"])

    def test_disabled_never_calls_llm(self):
        reviewer = AIReviewer(enabled=False, llm=self.llm, db=self.db)
        self.assertFalse(reviewer.submit("C-000001", _payload()))
        self.assertEqual(self.llm.calls, [])
        reviewer.close()

    def test_pending_written_when_missing(self):
        gate = threading.Event()
        self.reviewer.close()
        self.llm = FakeLLM(gate=gate)
        self.reviewer = AIReviewer(
            enabled=True, llm=self.llm, db=self.db, workers=1, queue_size=4, timeout_s=0.5
        )
        self.db.explains["C-000002"] = {"schema": "explain.v1", "grade": "L1"}
        self.reviewer.submit("C-000002", _payload())
        review = self.db.explains["C-000002"].get("ai_review") or {}
        self.assertEqual(review.get("status"), "pending")
        gate.set()
        self.assertTrue(self.reviewer.wait_idle(3.0))


if __name__ == "__main__":
    unittest.main()

class DirectThreatFallbackTest(unittest.TestCase):
    """R2：AI 超时/不可用时降级规则直通 L1，并标「规则兜底」。"""

    def test_unavailable_review_falls_back_rule_l1(self):
        from types import SimpleNamespace

        from app.pipeline import CenterPipeline

        pipe = object.__new__(CenterPipeline)
        pipe.llm = SimpleNamespace(model="fake-7b")
        pipe.ai_reviewer = SimpleNamespace(enabled=False, model_name="")
        pipe._ctx_lock = threading.RLock()
        pipe._ctx_sessions = {"S": {"entries": [{"ts": 1000, "text": "你等着，我今天就杀了你"}]}}
        pipe._context_window_ms = lambda: 60000  # type: ignore[assignment]
        pipe._review_payload = lambda **kwargs: {  # type: ignore[assignment]
            "transcript": kwargs["text"],
            "text": kwargs["text"],
            "context_prev": [],
            "context_next": [],
            "hard_terms": ["杀了你"],
            "keyword_hits": [],
            "acoustic_events": [],
            "baseline": None,
        }
        pipe._direct_threat_ai_review = lambda payload, timeout_s=None, max_tokens=None: {  # type: ignore[assignment]
            "available": False,
            "reason": "LLM 超时",
            "semantic": None,
            "risk_dir": "none",
            "confidence": None,
        }
        pipe._threat_gate_for_text = lambda text: {  # type: ignore[assignment]
            "guards": {},
            "gate": None,
            "block": {},
        }
        pipe._explain_measures_block = lambda level: {  # type: ignore[assignment]
            "push": True,
            "text": "立即处置",
        }
        stored: Dict[str, Any] = {}

        def _persist(**kwargs: Any) -> Dict[str, Any]:
            stored.update(kwargs)
            stored["clue_id"] = "C-FALLBACK"
            return stored

        pipe._persist_context_clue = _persist  # type: ignore[assignment]
        cfg = SimpleNamespace(
            ai_review=SimpleNamespace(timeout_s=2.0, max_tokens=512),
            profile="hand",
        )
        result = pipe._emit_direct_threat_ai(
            event={},
            session_id="S",
            text="你等着，我今天就杀了你",
            ts=1000,
            node_id="N",
            room=None,
            cfg=cfg,
            direct_sig={"risk_dir": "assault", "matched": ["杀了你"], "reason": "直接威胁"},
            entry={"event_id": "E", "audio_ref": ""},
            keyword_hits=[],
            acoustic_events=[],
            slang_matches=[],
            sustained=False,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["level"], 1)
        explain = stored["explain"]
        review = explain["ai_review"]
        self.assertEqual(review["status"], "failed")
        self.assertEqual(review["role"], "fallback")
        self.assertIn("规则兜底", review["error"])
        self.assertTrue(explain["corrections"]["rule_fallback"])
        self.assertEqual(explain["fast_path"]["rule_id"], "direct_threat_fallback")
        self.assertEqual(stored["risk_dir"], "assault")



if __name__ == "__main__":
    unittest.main()

class ConfidenceParsingTest(unittest.TestCase):
    """P1：模型 confidence -> 0~1；缺失写 None，不写 0。"""

    def test_confidence_normalization(self):
        from app.pipeline import _safe_confidence

        self.assertAlmostEqual(_safe_confidence(0.86), 0.86)
        self.assertAlmostEqual(_safe_confidence("0.7"), 0.7)
        self.assertAlmostEqual(_safe_confidence(82), 0.82)
        self.assertIsNone(_safe_confidence(None))
        self.assertIsNone(_safe_confidence(""))
        self.assertIsNone(_safe_confidence("bad"))



if __name__ == "__main__":
    unittest.main()
