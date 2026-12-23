# -*- coding: utf-8 -*-
"""P1 影子判级单测：队列/优先级/丢弃、JSON 校验、日志格式、开关关闭不调用。

原则：影子任务只写日志；任何异常/非法输出都不能影响主流程。测试用 FakeLLM，
不依赖真实 7B、不写生产目录。
"""

from __future__ import annotations

import glob
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import shadow_judge
from app.shadow_judge import (
    ShadowJudge,
    build_shadow_messages,
    validate_shadow_output,
)


VALID_RESPONSE: Dict[str, Any] = {
    "semantic": "real_risk",
    "risk_dir": "suicide",
    "level_hint": "L2",
    "confidence": 0.82,
    "reason": "第一人称自杀表达",
    "evidence_quote": "我想死",
    "plan": "",
    "concealment": False,
}

UNCERTAIN_RESPONSE: Dict[str, Any] = {
    "semantic": "uncertain",
    "risk_dir": "none",
    "level_hint": "none",
    "confidence": 0.3,
    "reason": "无法确定",
    "evidence_quote": "",
    "plan": "",
    "concealment": False,
}


class FakeLLM:
    """记录每次调用；可阻塞（测丢弃/优先级）或按文本返回不同响应。"""

    model = "fake-7b-instruct"

    def __init__(
        self,
        response: Any = None,
        gate: Optional[threading.Event] = None,
        delay: float = 0.0,
    ) -> None:
        self.response = response if response is not None else dict(VALID_RESPONSE)
        self.gate = gate
        self.delay = delay
        self.calls: List[Dict[str, Any]] = []

    def chat_json(
        self,
        messages: List[Dict[str, str]],
        schema_hint: Optional[str] = None,
        attempts: int = 2,
        max_tokens: Optional[int] = None,
        timeout_s: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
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
        if self.delay:
            time.sleep(self.delay)
        if callable(self.response):
            return self.response(user)
        return dict(self.response)


def _payload(text: str = "我想死，今晚就上吊", **overrides: Any) -> Dict[str, Any]:
    payload = {
        "ts": 1797296265650,
        "message_id": 4692,
        "event_id": "EVT-4692",
        "clue_id": "C-000640",
        "node_id": "cell-07-bed-01",
        "text": text,
        "current_level": 1,
        "current_rule": "conditional_self_harm",
        "current_ai_called": False,
        "current_reason": "条件化直通 L1",
        "context_prev": [{"ts": 1797296260000, "text": "前一句"}],
        "context_next": [{"ts": 1797296270000, "text": "后一句"}],
        "acoustic_events": [{"event": "scream", "conf": 0.91}],
        "baseline": {"label": "低落", "direction": "down", "deviation": 0.42},
        "priority": 1,
    }
    payload.update(overrides)
    return payload


def _read_records(log_dir: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(log_dir, "*.jsonl"))):
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    return records


def _wait_until(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class ValidationTest(unittest.TestCase):
    def test_valid_response_normalized(self):
        result, valid, error = validate_shadow_output(
            VALID_RESPONSE, ["我想死，今晚就上吊", "前一句"]
        )
        self.assertTrue(valid)
        self.assertEqual(error, "")
        self.assertEqual(result["shadow_semantic"], "real_risk")
        self.assertEqual(result["shadow_risk_dir"], "suicide")
        self.assertEqual(result["shadow_level"], "L2")
        self.assertAlmostEqual(result["shadow_confidence"], 0.82)
        self.assertTrue(result["valid"] if "valid" in result else True)

    def test_evidence_must_be_source_substring(self):
        bad = dict(VALID_RESPONSE, evidence_quote="原文里没有这句")
        _result, valid, error = validate_shadow_output(bad, ["我想死，今晚就上吊"])
        self.assertFalse(valid)
        self.assertIn("原文子串", error)

    def test_evidence_punctuation_normalized(self):
        raw = dict(VALID_RESPONSE, evidence_quote="我想死,今晚就上吊")
        _result, valid, _error = validate_shadow_output(raw, ["我想死，今晚就上吊"])
        self.assertTrue(valid)
        quoted = dict(VALID_RESPONSE, evidence_quote="他说‘我要杀了他’")
        _result2, valid2, _error2 = validate_shadow_output(quoted, ["他说“我要杀了他”"])
        self.assertTrue(valid2)

    def test_risk_semantic_without_quote_invalid(self):
        bad = dict(VALID_RESPONSE, evidence_quote="")
        _result, valid, error = validate_shadow_output(bad, ["我想死"])
        self.assertFalse(valid)
        self.assertIn("缺失", error)

    def test_non_risk_without_quote_valid(self):
        _result, valid, _error = validate_shadow_output(UNCERTAIN_RESPONSE, ["今天天气不错"])
        self.assertTrue(valid)
        placeholder = dict(UNCERTAIN_RESPONSE, evidence_quote="无")
        _result2, valid2, _error2 = validate_shadow_output(placeholder, ["今天天气不错"])
        self.assertTrue(valid2)

    def test_invalid_enum_and_percent_confidence(self):
        raw = dict(VALID_RESPONSE, semantic="真实风险", risk_dir="自杀", level_hint="l1",
                   confidence=82)
        result, valid, _error = validate_shadow_output(raw, ["我想死"])
        self.assertTrue(valid)
        self.assertEqual(result["shadow_semantic"], "real_risk")
        self.assertEqual(result["shadow_risk_dir"], "suicide")
        self.assertEqual(result["shadow_level"], "L1")
        self.assertAlmostEqual(result["shadow_confidence"], 0.82)

    def test_invalid_semantic_and_level_marked_invalid(self):
        raw = dict(VALID_RESPONSE, semantic="maybe", risk_dir="x", level_hint="L9")
        result, valid, error = validate_shadow_output(raw, ["我想死"])
        self.assertFalse(valid)
        self.assertIsNone(result["shadow_semantic"])
        self.assertIsNone(result["shadow_level"])
        self.assertIn("semantic", error)
        self.assertIn("level_hint", error)

    def test_non_dict_output_invalid(self):
        _result, valid, error = validate_shadow_output("not json", ["我想死"])
        self.assertFalse(valid)
        self.assertIn("JSON", error)


class PromptTest(unittest.TestCase):
    def test_prompt_includes_target_context_and_features(self):
        messages = build_shadow_messages(_payload())
        text = "\n".join(str(item.get("content") or "") for item in messages)
        self.assertIn("目标句：我想死，今晚就上吊", text)
        self.assertIn("前句1：前一句", text)
        self.assertIn("后句1：后一句", text)
        self.assertIn("scream", text)
        self.assertIn("低落", text)
        self.assertIn("evidence_quote", text)


class ShadowJudgeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = self._tmp.name
        self.judges: List[ShadowJudge] = []

    def tearDown(self):
        for judge in self.judges:
            judge.close(timeout=3.0)
        self._tmp.cleanup()

    def _judge(self, **kwargs: Any) -> ShadowJudge:
        options = {
            "enabled": True,
            "llm": kwargs.pop("llm", FakeLLM()),
            "log_dir": self.log_dir,
            "workers": kwargs.pop("workers", 1),
            "queue_size": kwargs.pop("queue_size", 16),
            "timeout_s": kwargs.pop("timeout_s", 12),
            "max_tokens": kwargs.pop("max_tokens", 512),
            "retention_days": kwargs.pop("retention_days", 7),
        }
        options.update(kwargs)
        judge = ShadowJudge(**options)
        self.judges.append(judge)
        return judge

    def test_valid_roundtrip_and_log_format(self):
        judge = self._judge()
        self.assertTrue(judge.submit(_payload(), priority=0))
        self.assertTrue(judge.wait_idle(5.0))
        records = _read_records(self.log_dir)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["message_id"], 4692)
        self.assertEqual(record["clue_id"], "C-000640")
        self.assertEqual(record["node_id"], "cell-07-bed-01")
        self.assertEqual(record["current_level"], 1)
        self.assertEqual(record["current_rule"], "conditional_self_harm")
        self.assertFalse(record["current_ai_called"])
        self.assertEqual(record["shadow_level"], "L2")
        self.assertEqual(record["shadow_risk"], "suicide")
        self.assertEqual(record["shadow_semantic"], "real_risk")
        self.assertAlmostEqual(record["shadow_confidence"], 0.82)
        self.assertEqual(record["evidence_quote"], "我想死")
        self.assertTrue(record["valid"])
        self.assertEqual(record["model"], "fake-7b-instruct")
        self.assertIsInstance(record["latency_ms"], int)
        self.assertEqual(record["priority"], 0)
        path = os.path.basename(glob.glob(os.path.join(self.log_dir, "*.jsonl"))[0])
        self.assertRegex(path, r"^\d{8}\.jsonl$")
        self.assertEqual(judge.stats()["completed"], 1)

    def test_invalid_output_logged_but_not_raised(self):
        bad = dict(VALID_RESPONSE, semantic="maybe", evidence_quote="不在原文")
        judge = self._judge(llm=FakeLLM(response=bad))
        self.assertTrue(judge.submit(_payload()))
        self.assertTrue(judge.wait_idle(5.0))
        records = _read_records(self.log_dir)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["valid"])
        self.assertTrue(records[0]["error"])
        self.assertEqual(judge.stats()["invalid"], 1)

    def test_llm_exception_degrades_to_invalid(self):
        class BoomLLM(FakeLLM):
            def chat_json(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
                raise RuntimeError("model down")

        judge = self._judge(llm=BoomLLM())
        judge.submit(_payload())
        self.assertTrue(judge.wait_idle(5.0))
        records = _read_records(self.log_dir)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["valid"])
        self.assertEqual(judge.stats()["errors"], 0)  # 调用失败被 _process 捕获为 invalid

    def test_queue_full_drops_without_blocking(self):
        gate = threading.Event()
        judge = self._judge(llm=FakeLLM(gate=gate), workers=1, queue_size=1)
        started = time.monotonic()
        results = [judge.submit(_payload(text="消息%d" % index)) for index in range(4)]
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)  # 投递不阻塞
        stats = judge.stats()
        self.assertEqual(stats["submitted"], 4)
        self.assertGreaterEqual(stats["dropped"], 1)
        self.assertIn(False, results)
        gate.set()
        self.assertTrue(judge.wait_idle(5.0))
        self.assertGreaterEqual(len(_read_records(self.log_dir)), 1)

    def test_priority_candidate_first(self):
        gate = threading.Event()
        fake = FakeLLM(response=dict(UNCERTAIN_RESPONSE), gate=gate)
        judge = self._judge(llm=fake, workers=1, queue_size=8)
        judge.submit(_payload(text="first"))
        self.assertTrue(_wait_until(lambda: len(fake.calls) == 1, 3.0))
        # worker 被 first 阻塞：候选句(0)应排在普通消息(1)之前
        judge.submit(_payload(text="normal"), priority=1)
        judge.submit(_payload(text="candidate"), priority=0)
        gate.set()
        self.assertTrue(judge.wait_idle(5.0))
        self.assertEqual(len(fake.calls), 3)
        self.assertIn("first", fake.calls[0]["user"])
        self.assertIn("candidate", fake.calls[1]["user"])
        self.assertIn("normal", fake.calls[2]["user"])

    def test_enabled_false_never_calls_llm(self):
        fake = FakeLLM()
        judge = self._judge(enabled=False, llm=fake)
        self.assertFalse(judge.submit(_payload()))
        self.assertEqual(fake.calls, [])
        self.assertEqual(_read_records(self.log_dir), [])

    def test_empty_text_ignored(self):
        fake = FakeLLM()
        judge = self._judge(llm=fake)
        self.assertFalse(judge.submit(_payload(text="   ")))
        self.assertFalse(judge.submit(_payload(text="。")))
        self.assertEqual(judge.stats()["submitted"], 0)
        self.assertEqual(fake.calls, [])

    def test_retention_cleanup_removes_old_days(self):
        old = Path(self.log_dir) / "20200101.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        judge = self._judge()
        self.assertFalse(old.exists())
        judge.submit(_payload())
        self.assertTrue(judge.wait_idle(5.0))


class ShadowReportTest(unittest.TestCase):
    """shadow_report.py 聚合/报告冒烟：覆盖率、更重/更轻、分歧样例、Markdown。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name)
        rows = [
            {
                "ts": 1, "message_id": 1, "text": "我想死",
                "current_level": 3, "current_rule": "context",
                "shadow_level": "L1", "shadow_risk": "suicide",
                "shadow_semantic": "real_risk", "shadow_confidence": 0.9,
                "latency_ms": 700, "valid": True, "shadow_reason": "自杀表达",
                "evidence_quote": "我想死",
            },
            {
                "ts": 2, "message_id": 2, "text": "正常聊天",
                "current_level": 1, "current_rule": "direct_threat",
                "shadow_level": "L3", "shadow_risk": "none",
                "shadow_semantic": "none", "shadow_confidence": 0.4,
                "latency_ms": 900, "valid": True, "shadow_reason": "正常",
                "evidence_quote": "正常聊天",
            },
            {
                "ts": 3, "message_id": 3, "text": "一致句",
                "current_level": 2, "current_rule": "context",
                "shadow_level": "L2", "shadow_risk": "assault",
                "shadow_semantic": "real_risk", "shadow_confidence": 0.8,
                "latency_ms": 500, "valid": True, "shadow_reason": "一致",
                "evidence_quote": "一致句",
            },
            {
                "ts": 4, "message_id": 4, "text": "坏输出",
                "current_level": None, "shadow_level": None,
                "latency_ms": 1200, "valid": False, "error": "invalid",
            },
        ]
        log_file = self.log_dir / "20261215.jsonl"
        log_file.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )
        (self.log_dir / "metrics.json").write_text(
            json.dumps({"submitted": 5, "completed": 4, "dropped": 1, "invalid": 1}),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _module(self):
        import importlib.util

        path = Path(__file__).resolve().parent.parent / "scripts" / "eval" / "shadow_report.py"
        spec = importlib.util.spec_from_file_location("shadow_report", str(path))
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        return module

    def test_report_aggregation_and_markdown(self):
        module = self._module()
        report, summary = module.build_report(str(self.log_dir), days=0, top=20)
        self.assertEqual(summary["completed"], 4)
        self.assertEqual(summary["submitted"], 5)
        self.assertEqual(summary["dropped"], 1)
        self.assertAlmostEqual(summary["coverage"], 0.8)
        self.assertEqual(summary["invalid"], 1)
        self.assertEqual(summary["heavier"], 1)
        self.assertEqual(summary["lighter"], 1)
        self.assertEqual(summary["consistent"], 1)
        self.assertEqual(summary["comparable"], 3)
        self.assertEqual(summary["latency_p50"], 700)
        self.assertEqual(summary["latency_p95"], 1200)
        self.assertIn("影子更重（可能漏判）", report)
        self.assertIn("影子更轻（可能误报）", report)
        self.assertIn("我想死", report)
        self.assertIn("正常聊天", report)
        self.assertIn("覆盖率", report)

    def test_report_empty_dir(self):
        module = self._module()
        empty = self.log_dir / "empty"
        empty.mkdir()
        report, summary = module.build_report(str(empty), days=0, top=20)
        self.assertEqual(summary["completed"], 0)
        self.assertIn("无分歧样例", report)



if __name__ == "__main__":
    unittest.main()

class FakeShadowJudge:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.payloads: List[Dict[str, Any]] = []

    def submit(self, payload: Dict[str, Any], priority: Optional[int] = None) -> bool:
        self.payloads.append(dict(payload))
        return True


class PipelineShadowWiringTest(unittest.TestCase):
    """pipeline 末尾投递：只读 entry/immediate 组装 payload，且异常不外抛。"""

    def _pipeline(self, judge: Any):
        from app.pipeline import CenterPipeline

        pipeline = object.__new__(CenterPipeline)
        pipeline._ctx_lock = threading.RLock()
        pipeline._ctx_sessions = {
            "node-1": {
                "entries": [
                    {"ts": 1000, "text": "前一句"},
                    {"ts": 2000, "text": "我想死", "acoustic_events": [{"event": "scream", "conf": 0.9}]},
                    {"ts": 3000, "text": "后一句"},
                ]
            }
        }
        pipeline.shadow_judge = judge
        pipeline._context_window_ms = lambda: 60000  # type: ignore[assignment]
        return pipeline

    def test_submit_builds_payload_from_entry(self):
        judge = FakeShadowJudge()
        pipeline = self._pipeline(judge)
        pipeline._submit_shadow_judge(
            event={"event_id": "EVT-1", "node_id": "node-1", "ts": 2000, "message_id": 42},
            session_id="node-1",
            text="我想死",
            entry={"ts": 2000, "node_id": "node-1", "event_id": "EVT-1", "acoustic_events": [{"event": "scream", "conf": 0.9}]},
            immediate={
                "clue_id": "C-1",
                "level": 1,
                "chair_summary": "条件化直通",
                "explain": {"fast_path": {"rule_id": "conditional_self_harm", "ai_called": False}},
            },
            candidate=True,
        )
        self.assertEqual(len(judge.payloads), 1)
        payload = judge.payloads[0]
        self.assertEqual(payload["message_id"], 42)
        self.assertEqual(payload["clue_id"], "C-1")
        self.assertEqual(payload["current_level"], 1)
        self.assertEqual(payload["current_rule"], "conditional_self_harm")
        self.assertFalse(payload["current_ai_called"])
        self.assertEqual(payload["priority"], 0)
        self.assertEqual([item["text"] for item in payload["context_prev"]], ["前一句"])
        self.assertEqual([item["text"] for item in payload["context_next"]], ["后一句"])
        self.assertEqual(payload["acoustic_events"][0]["event"], "scream")

    def test_disabled_judge_does_not_submit(self):
        judge = FakeShadowJudge(enabled=False)
        pipeline = self._pipeline(judge)
        pipeline._submit_shadow_judge(
            event={"event_id": "EVT-2", "node_id": "node-1", "ts": 2000},
            session_id="node-1",
            text="普通消息",
        )
        self.assertEqual(judge.payloads, [])

    def test_submit_never_raises_on_bad_payload(self):
        class BoomJudge(FakeShadowJudge):
            def submit(self, payload, priority=None):
                raise RuntimeError("judge broken")

        pipeline = self._pipeline(BoomJudge())
        pipeline._submit_shadow_judge(
            event={"event_id": "EVT-3", "node_id": "node-1", "ts": 2000},
            session_id="node-1",
            text="消息",
            immediate="bad-immediate",  # 脏类型也不能影响主流程
        )



if __name__ == "__main__":
    unittest.main()
