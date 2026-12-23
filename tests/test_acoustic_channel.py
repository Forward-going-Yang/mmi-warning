# -*- coding: utf-8 -*-
"""P1-15/16：判级侧消费边缘 acoustic tag phone_call + 缺失降级。

覆盖：
- from_event：合法字段归一化；缺失/旧边缘/未知版本/未知 tag/脏数据 -> None 且不抛异常；
- prompt_block：有提示才注入【声学通道】场景线索（强提示、不单独定罪），无提示返回空串；
- explain_block / scene_hint：ExplainV1 与场景判断字段；
- pipeline 集成：事件 meta.acoustic_channel 进入慢通道 prompt 与 explain；
- 降级：无该字段时 prompt 不含声学通道块、explain 无该键，判级流程不变、不报错。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from typing import Any, Dict, List

from app import acoustic_channel as ac
from app import config as config_mod
from app.db import Database
from app.pipeline import CenterPipeline


def phone_event(confidence: float = 0.9, **overrides: Any) -> Dict[str, Any]:
    payload = {
        "schema": 1,
        "tag": "phone_call",
        "confidence": confidence,
        "evidence": {"narrowband": 1.0, "mobile_quality": 1.0, "intercom_echo": 0.0},
        "echo_delay_s": 0.3,
    }
    payload.update(overrides)
    return {"event_id": "E-1", "meta": {"acoustic_channel": payload}, "aed": []}


class ParseTest(unittest.TestCase):
    def test_valid_event_normalized(self):
        hint = ac.from_event(phone_event())
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertEqual(hint["tag"], "phone_call")
        self.assertEqual(hint["schema"], 1)
        self.assertAlmostEqual(hint["confidence"], 0.9)
        self.assertEqual(hint["evidence"]["narrowband"], 1.0)
        self.assertEqual(hint["source"], "edge")
        self.assertAlmostEqual(hint["echo_delay_s"], 0.3)

    def test_confidence_0_100_compat(self):
        hint = ac.from_event(phone_event(confidence=85))
        assert hint is not None
        self.assertAlmostEqual(hint["confidence"], 0.85)

    def test_missing_or_malformed_event_degrades_to_none(self):
        cases: List[Any] = [
            None,
            {},
            {"meta": None},
            {"meta": {}},
            {"meta": {"acoustic_channel": None}},
            {"meta": {"acoustic_channel": "phone_call"}},
            {"meta": {"acoustic_channel": []}},
        ]
        for event in cases:
            self.assertIsNone(ac.from_event(event), event)

    def test_unknown_schema_or_tag_degrades_to_none(self):
        self.assertIsNone(ac.from_event(phone_event(schema=2)))
        self.assertIsNone(ac.from_event(phone_event(tag="intercom")))
        self.assertIsNone(ac.from_event(phone_event(tag="")))

    def test_bad_confidence_returns_none(self):
        for value in (None, "", "abc", [], {}, True, float("nan")):
            self.assertIsNone(ac.from_event(phone_event(confidence=value)), value)

    def test_evidence_clamped_and_missing_defaults_zero(self):
        event = phone_event(
            evidence={"narrowband": 1.7, "mobile_quality": -1, "intercom_echo": "0.6"}
        )
        hint = ac.from_event(event)
        assert hint is not None
        self.assertEqual(hint["evidence"]["narrowband"], 1.0)
        self.assertEqual(hint["evidence"]["mobile_quality"], 0.0)
        self.assertAlmostEqual(hint["evidence"]["intercom_echo"], 0.6)
        missing = ac.from_event(phone_event(evidence=None))
        assert missing is not None
        self.assertEqual(
            missing["evidence"], {"narrowband": 0.0, "mobile_quality": 0.0, "intercom_echo": 0.0}
        )

    def test_weird_delay_ignored(self):
        event = phone_event(echo_delay_s=99)
        hint = ac.from_event(event)
        assert hint is not None
        self.assertNotIn("echo_delay_s", hint)

    def test_from_event_never_raises_on_weird_meta(self):
        class Exploding(dict):
            def get(self, *args, **kwargs):  # type: ignore[override]
                raise RuntimeError("boom")

        self.assertIsNone(ac.from_event({"meta": Exploding()}))


class PromptTest(unittest.TestCase):
    def test_none_returns_empty(self):
        self.assertEqual(ac.prompt_block(None), "")
        self.assertEqual(ac.prompt_block({}), "")
        self.assertEqual(ac.prompt_block({"tag": "other"}), "")

    def test_phone_hint_is_strong_clue_not_conviction(self):
        text = ac.prompt_block(ac.from_event(phone_event()))
        self.assertIn("声学通道", text)
        self.assertIn("电话通道", text)
        self.assertIn("置信度 0.90", text)
        self.assertIn("家属通话", text)
        self.assertIn("不单独定罪", text)
        self.assertIn("in_scope", text)
        self.assertIn("excluded", text)

    def test_hit_evidence_labels(self):
        text = ac.prompt_block(ac.from_event(phone_event()))
        self.assertIn("窄带", text)
        self.assertIn("手机音质", text)
        self.assertNotIn("对讲回声", text)

    def test_explain_block(self):
        block = ac.explain_block(ac.from_event(phone_event()))
        assert block is not None
        self.assertEqual(block["tag"], "phone_call")
        self.assertAlmostEqual(block["confidence"], 0.9)
        self.assertEqual(block["source"], "edge")
        json.dumps(block)
        self.assertIsNone(ac.explain_block(None))

    def test_scene_hint(self):
        hint = ac.scene_hint(ac.from_event(phone_event()))
        assert hint is not None
        self.assertEqual(hint["channel"], "phone_call")
        self.assertEqual(hint["channel_zh"], "电话通道")
        self.assertIsNone(ac.scene_hint(None))


class _FakeDB(Database):
    def __init__(self, path: str):
        super().__init__(path=path, backend="sqlite")


class PipelineChannelTest(unittest.TestCase):
    """慢通道：tag 进 prompt/explain；无 tag 时与原来完全一致（纯内容判断）。"""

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
        self.prompts: List[str] = []

    def tearDown(self):
        self._tmp.cleanup()

    def _review(self) -> Dict[str, Any]:
        return {
            "available": True,
            "semantic": "real_risk",
            "risk_dir": "assault",
            "confidence": 0.8,
            "reason": "测试",
            "quote": "杀了你",
            "quote_valid": True,
            "primary_model": "fake-7b",
            "primary_latency_ms": 10,
            "secondary_model": "",
            "secondary_latency_ms": None,
            "disagreement": False,
            "semantic_secondary": None,
            "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
        }

    def _run(self, session: str, text: str, channel: Any = None, ts: int = 1000) -> int:
        from app import grading_context as gc

        payloads: List[Dict[str, Any]] = []

        def fake_review(payload: Dict[str, Any]) -> Dict[str, Any]:
            payloads.append(payload)
            # 真 prompt 构建也要跑一遍：确保 channel 块注入/降级正确
            self.prompts.append(gc.build_context_review_prompt(payload))
            return self._review()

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
            "acoustic_channel": channel,
        }
        self.pipe._finalize_candidate(session, target, [{"ts": ts, "text": text}], [], 0, "")
        rows = [
            row
            for row in self.db._conn()
            .execute(
                "SELECT clue_id, explain FROM clues WHERE node_id = ? ORDER BY clue_id", (session,)
            )
            .fetchall()
        ]
        self._payloads = payloads
        self._rows = rows
        return len(rows)

    def _explain_of(self) -> Dict[str, Any]:
        row = self._rows[-1]
        explain = row["explain"]
        return json.loads(explain) if isinstance(explain, str) else explain

    def test_phone_tag_enters_prompt_and_explain(self):
        hint = ac.from_event(phone_event())
        count = self._run("S-CH", "老婆说我想死", channel=hint)
        self.assertEqual(count, 1)
        self.assertEqual(self._payloads[0].get("acoustic_channel"), hint)
        self.assertIn("【声学通道】", self.prompts[0])
        self.assertIn("电话通道", self.prompts[0])
        explain = self._explain_of()
        self.assertEqual((explain.get("acoustic_channel") or {}).get("tag"), "phone_call")

    def test_missing_tag_degrades_to_content_only(self):
        count = self._run("S-NOCH", "你等着我今天就杀了你", channel=None)
        self.assertEqual(count, 1)
        self.assertNotIn("【声学通道】", self.prompts[0])
        self.assertIsNone(self._payloads[0].get("acoustic_channel"))
        explain = self._explain_of()
        self.assertNotIn("acoustic_channel", explain)

    def test_review_payload_and_fast_prompt_carry_channel(self):
        """快通道 AI 复核/直判 payload 与 build_shadow_messages 同步带通道提示。"""
        from app.shadow_judge import build_shadow_messages

        hint = ac.from_event(phone_event())
        target = {"ts": 2000, "text": "你等着我杀了你", "node_id": "S-FAST", "acoustic_channel": hint}
        payload = self.pipe._review_payload(
            session_id="S-FAST", ts=2000, text="你等着我杀了你", entry=target
        )
        self.assertEqual(payload.get("acoustic_channel"), hint)
        messages = build_shadow_messages(payload)
        user_text = messages[-1]["content"]
        self.assertIn("【声学通道】", user_text)
        self.assertIn("电话通道", user_text)
        plain = build_shadow_messages(
            {
                "text": "你等着我杀了你",
                "context_prev": [],
                "context_next": [],
                "acoustic_events": [],
            }
        )
        self.assertNotIn("【声学通道】", plain[-1]["content"])


if __name__ == "__main__":
    unittest.main()
