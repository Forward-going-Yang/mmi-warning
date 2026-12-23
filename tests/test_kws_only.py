# -*- coding: utf-8 -*-
"""KWS 单路命中修复：转写无证据不得直接 L1；KWS-only 走 AI 慢判，最多 L2。

覆盖：
- strict：trigger/keyword_hits 词不在转写 → 不 L1、candidate 标记 kws_only；
- trigger_fallback（无 ASR，text=trigger）→ 不 L1；
- KWS-only AI real_risk + 有效引用 + confidence>=0.6 → L2（evidence_source=kws_only）；
- AI none/低置信/引用无效 → 不出线索，metrics dropped；
- 转写含「救命」/条件化自伤 → 仍毫秒级 L1；
- legacy 模式回退旧行为；
- metrics/结构化决策字段。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from typing import Any, Dict

from app import config as config_mod
from app import pipeline as pipeline_mod
from app.db import Database
from app.pipeline import CenterPipeline


def _review(**overrides: Any) -> Dict[str, Any]:
    base = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "danger",
        "confidence": 0.8,
        "reason": "KWS 复核",
        "quote": "数据链",
        "quote_valid": True,
        "primary_model": "fake-7b",
        "secondary_model": "",
        "primary_latency_ms": 10,
        "secondary_latency_ms": None,
        "disagreement": False,
        "semantic_secondary": None,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }
    base.update(overrides)
    return base


class KwsOnlyTest(unittest.TestCase):
    def setUp(self):
        pipeline_mod.KWS_ONLY_METRICS.update(
            {"kws_only_total": 0, "kws_only_l2": 0, "kws_only_dropped": 0}
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = config_mod.load_config(
            overrides={
                "db": {"path": os.path.join(self._tmp.name, "wscf.db"), "backend": "sqlite"},
                "grading": {
                    "mode": "context",
                    "profile": "hand",
                    "shadow_ai": {"enabled": False},
                    "ai_review": {"enabled": False},
                    "kws_only": {"mode": "strict", "min_confidence": 0.6},
                },
                "push": {"enabled": False},
            }
        )
        self.db = Database(path=self.cfg.db.path, backend="sqlite")
        self.pipe = CenterPipeline(self.cfg, self.db)
        self.pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
        self.review_calls = 0

    def tearDown(self):
        self._tmp.cleanup()

    def _event(self, *, trigger: str = "", text: str = "", transcript: str = "") -> Dict[str, Any]:
        return {
            "event_id": "E-" + trigger,
            "ts": 1797300000000,
            "node_id": "cell-07-bed-01",
            "type": "keyword" if trigger else "text",
            "trigger": trigger,
            "kws": [{"word": trigger}] if trigger else [],
            "aed": [],
            "text": text,
        }

    def _run(self, event: Dict[str, Any], transcript: str = "") -> Any:
        return self.pipe._run_context(event, transcript=transcript or None, audio_path=None)

    def _finalize(self, session_id: str, review: Dict[str, Any]) -> int:
        def fake_review(payload: Dict[str, Any]) -> Dict[str, Any]:
            self.review_calls += 1
            return review

        self.pipe._context_semantic_review = fake_review  # type: ignore[assignment]
        with self.pipe._ctx_lock:
            session = self.pipe._ctx_sessions.get(session_id) or {}
            candidates = list(session.get("candidates") or [])
            entries = list(session.get("entries") or [])
        if not candidates:
            return 0
        self.pipe._finalize_candidate(
            session_id, candidates[0], entries, [], 0, ""
        )
        rows = [
            row
            for row in self.db._conn().execute(
                "SELECT clue_id, level, node_id, explain FROM clues ORDER BY clue_id"
            ).fetchall()
            if row["node_id"] == session_id
        ]
        return len(rows)

    def _explain(self, session_id: str) -> Dict[str, Any]:
        row = self.db._conn().execute(
            "SELECT explain FROM clues WHERE node_id = ? ORDER BY clue_id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return json.loads(row["explain"]) if isinstance(row["explain"], str) else row["explain"]

    def test_kws_only_trigger_does_not_immediate_l1(self):
        event = self._event(trigger="救命", transcript="")
        result = self._run(event, transcript="然后的话后面有数据链。")
        self.assertIsNone(result)
        with self.pipe._ctx_lock:
            candidate = (self.pipe._ctx_sessions["cell-07-bed-01"]["candidates"] or [])[0]
        self.assertTrue(candidate.get("kws_only"))
        self.assertEqual(candidate.get("kws_only_terms"), ["救命"])
        self.assertEqual(pipeline_mod.get_kws_only_metrics()["kws_only_total"], 1)

    def test_trigger_fallback_does_not_immediate_l1(self):
        event = self._event(trigger="救命", transcript="")
        result = self._run(event, transcript="")
        self.assertIsNone(result)
        with self.pipe._ctx_lock:
            candidate = (self.pipe._ctx_sessions["cell-07-bed-01"]["candidates"] or [])[0]
        self.assertTrue(candidate.get("kws_only"))
        self.assertEqual(candidate.get("asr_source"), "trigger_fallback")

    def test_kws_only_ai_realrisk_quote_conf_creates_l2(self):
        event = self._event(trigger="救命", transcript="")
        self._run(event, transcript="然后的话后面有数据链。")
        count = self._finalize("cell-07-bed-01", _review())
        self.assertEqual(count, 1)
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain["grade"], "L2")
        self.assertEqual(explain["fast_path"]["evidence_source"], "kws_only")
        self.assertEqual(explain["fast_path"]["rule_id"], "kws_review")
        self.assertTrue(explain["kws_review"]["applied"])
        self.assertEqual(explain["kws_review"]["words"], ["救命"])
        metrics = pipeline_mod.get_kws_only_metrics()
        self.assertEqual(metrics["kws_only_l2"], 1)
        self.assertEqual(metrics["kws_only_dropped"], 0)

    def test_kws_only_ai_low_confidence_drops(self):
        event = self._event(trigger="救命", transcript="")
        self._run(event, transcript="然后的话后面有数据链。")
        count = self._finalize(
            "cell-07-bed-01",
            _review(confidence=0.3, semantic="none", quote="", quote_valid=False),
        )
        self.assertEqual(count, 0)
        metrics = pipeline_mod.get_kws_only_metrics()
        self.assertEqual(metrics["kws_only_dropped"], 1)
        self.assertEqual(metrics["kws_only_l2"], 0)

    def test_kws_only_invalid_quote_drops(self):
        event = self._event(trigger="救命", transcript="")
        self._run(event, transcript="然后的话后面有数据链。")
        count = self._finalize(
            "cell-07-bed-01",
            _review(quote="原文没有", quote_valid=False),
        )
        self.assertEqual(count, 0)
        self.assertEqual(pipeline_mod.get_kws_only_metrics()["kws_only_dropped"], 1)

    def test_transcript_hard_signal_still_fast_l1(self):
        event = self._event(text="救命")
        result = self._run(event, transcript="救命")
        self.assertIsNotNone(result)
        self.assertEqual(result["level"], 1)
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain["fast_path"]["evidence_source"], "transcript")

    def test_conditional_self_harm_still_fast_l1(self):
        event = self._event(text="我想死，今晚就上吊")
        result = self._run(event, transcript="我想死，今晚就上吊")
        self.assertIsNotNone(result)
        self.assertEqual(result["level"], 1)
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain["fast_path"]["evidence_source"], "conditional")

    def test_legacy_mode_keeps_old_behavior(self):
        self.cfg.grading.kws_only.mode = "legacy"
        event = self._event(trigger="救命", transcript="")
        result = self._run(event, transcript="然后的话后面有数据链。")
        self.assertIsNotNone(result)
        self.assertEqual(result["level"], 1)


if __name__ == "__main__":
    unittest.main()
