# -*- coding: utf-8 -*-
"""对话级批注（R1–R9）单测。

覆盖：
- prompt 契约（逐句 idx/原文、risk 枚举、越狱只能写自由文本、evidence 规则）；
- JSON 严格校验：evidence 必须是原文子串、risk/risk_types 白名单、非法句丢弃；
- 失败降级：模型异常 / 超时 → status=failed、valid=false、不抛异常；
- 幂等与触发：普通窗口不调用、同窗口只调一次、已批注线索跳过；
- 写回 explain：只合并 dialog_annotation，不动判级字段。
"""

from __future__ import annotations

import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import app.dialog_annotate as da
from app import pipeline as pipeline_mod

LINES = [
    {"idx": 1, "text": "今天真累，哎，小明呢"},
    {"idx": 2, "text": "听说他自杀了"},
    {"idx": 3, "text": "明天防风带把刀进来"},
]
WINDOW = {"start_ts": 1000, "end_ts": 61000, "clue_id": "C-000001"}


def _valid_raw() -> dict:
    return {
        "lines": [
            {"idx": 1, "text": "模型改写过的文本", "risk": "无", "evidence": None, "annotation": "日常寒暄"},
            {"idx": 2, "risk": "自杀", "evidence": "自杀了", "annotation": "转述他人自杀"},
            {"idx": 3, "risk": "assault", "evidence": "带把刀进来", "annotation": "持刀计划"},
        ],
        "summary": {
            "risk_types": ["suicide", "越狱", "assault", "assault"],
            "level_hint": "l2",
            "reason": "转述自杀 + 持刀计划",
            "plan": "防风时带刀",
            "measures": ["管制刀具", "排查越狱风险"],
        },
    }


class PromptContractTest(unittest.TestCase):
    def test_prompt_contains_contract_and_dialog(self):
        messages = da.build_annotation_messages(LINES, WINDOW, {"level": 2, "risk_dir": "assault"})
        self.assertEqual(len(messages), 1)
        content = messages[0]["content"]
        for token in ("suicide", "self_harm", "assault", "danger", "escape", "contraband", "collusion", "none", "evidence", "risk_types"):
            self.assertIn(token, content)
        self.assertIn("越狱", content)
        for line in LINES:
            self.assertIn("%d. %s" % (line["idx"], line["text"]), content)
        self.assertIn("触发线索", content)

    def test_prompt_clips_long_text_and_lines(self):
        lines = [{"idx": i + 1, "text": "长" * 200} for i in range(da.MAX_LINES + 5)]
        content = da.build_annotation_messages(lines, WINDOW)[0]["content"]
        self.assertNotIn("长" * 120, content)
        self.assertLessEqual(content.count("长" * 80), da.MAX_LINES)


class ValidateAnnotationTest(unittest.TestCase):
    def test_valid_output_is_normalized(self):
        annotation = da.validate_annotation(_valid_raw(), LINES, WINDOW)
        self.assertEqual(annotation["schema"], da.SCHEMA)
        self.assertEqual(annotation["status"], da.STATUS_READY)
        self.assertTrue(annotation["valid"])
        # 原文以服务端为准：模型改写过的 text 不采用
        self.assertEqual(annotation["lines"][0]["text"], LINES[0]["text"])
        # 中文枚举别名归一
        self.assertEqual([line["risk"] for line in annotation["lines"]], ["none", "suicide", "assault"])
        self.assertEqual(annotation["lines"][1]["evidence"], "自杀了")
        # 越狱已转正 escape；去重保序
        self.assertEqual(annotation["summary"]["risk_types"], ["suicide", "escape", "assault"])
        self.assertEqual(annotation["summary"]["level_hint"], "L2")
        self.assertEqual(annotation["summary"]["measures"], ["管制刀具", "排查越狱风险"])

    def test_evidence_must_be_source_substring(self):
        raw = _valid_raw()
        raw["lines"][1]["evidence"] = "编造的引用"
        annotation = da.validate_annotation(raw, LINES, WINDOW)
        self.assertTrue(annotation["valid"])  # 其余句仍有效
        self.assertNotIn(2, [line["idx"] for line in annotation["lines"]])

    def test_illegal_risk_is_dropped(self):
        raw = _valid_raw()
        raw["lines"][2]["risk"] = "hacking"
        annotation = da.validate_annotation(raw, LINES, WINDOW)
        self.assertNotIn(3, [line["idx"] for line in annotation["lines"]])

    def test_all_invalid_lines_make_annotation_invalid(self):
        raw = _valid_raw()
        raw["lines"] = [
            {"idx": 1, "risk": "none", "evidence": "不存在的证据"},
            {"idx": 2, "risk": "非法类别"},
        ]
        annotation = da.validate_annotation(raw, LINES, WINDOW)
        self.assertFalse(annotation["valid"])
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertEqual(annotation["lines"], [])

    def test_missing_summary_is_invalid(self):
        raw = {"lines": _valid_raw()["lines"]}
        annotation = da.validate_annotation(raw, LINES, WINDOW)
        self.assertFalse(annotation["valid"])

    def test_malformed_output_is_invalid(self):
        for raw in (None, "not-json", {}, {"lines": "oops"}):
            with self.subTest(raw=raw):
                annotation = da.validate_annotation(raw, LINES, WINDOW)
                self.assertFalse(annotation["valid"])
                self.assertEqual(annotation["status"], da.STATUS_FAILED)


class _FakeClient:
    def __init__(self, response=None, delay=0.0, error=None):
        self.response = response
        self.delay = delay
        self.error = error
        self.calls = []

    def chat_json(self, messages, schema_hint=None, timeout_s=None, retries=None, max_tokens=None):
        self.calls.append(
            {
                "messages": messages,
                "schema_hint": schema_hint,
                "timeout_s": timeout_s,
                "retries": retries,
                "max_tokens": max_tokens,
            }
        )
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response


class AnnotateDialogTest(unittest.TestCase):
    def test_success_returns_ready_annotation(self):
        client = _FakeClient(response=_valid_raw())
        annotation = da.annotate_dialog(client, LINES, WINDOW, timeout_s=2.0, model_name="qwen2.5-7b")
        self.assertTrue(annotation["valid"])
        self.assertEqual(annotation["status"], da.STATUS_READY)
        self.assertEqual(annotation["model"]["name"], "qwen2.5-7b")
        self.assertIsInstance(annotation["model"]["latency_ms"], float)
        call = client.calls[0]
        self.assertEqual(call["timeout_s"], 2.0)
        self.assertEqual(call["retries"], 0)
        self.assertEqual(call["max_tokens"], 768)
        # 2026-12-18：不再传 schema_hint（7B 会照抄枚举）；prompt 末尾已有紧凑 JSON 结构。
        self.assertIsNone(call.get("schema_hint"))

    def test_model_error_returns_failed_without_raise(self):
        annotation = da.annotate_dialog(_FakeClient(error=RuntimeError("boom")), LINES, WINDOW, timeout_s=1.0)
        self.assertFalse(annotation["valid"])
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertIn("boom", annotation["error"])

    def test_timeout_returns_failed(self):
        annotation = da.annotate_dialog(
            _FakeClient(response=_valid_raw(), delay=0.5), LINES, WINDOW, timeout_s=0.05
        )
        self.assertFalse(annotation["valid"])
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertTrue(str(annotation["error"]).startswith("timeout"))

    def test_pending_and_failed_shapes(self):
        pending = da.pending_annotation(WINDOW)
        self.assertEqual(pending["status"], da.STATUS_PENDING)
        self.assertFalse(pending["valid"])
        self.assertEqual(pending["lines"], [])
        failed = da.failed_annotation(WINDOW, "x")
        self.assertEqual(failed["status"], da.STATUS_FAILED)
        self.assertEqual(failed["error"], "x")


class WindowHelpersTest(unittest.TestCase):
    def test_window_from_candidates(self):
        window = da.window_from_candidates(
            [{"ts": 5000}, {"ts": 3000}, {"ts": None}], 60_000
        )
        self.assertEqual(window, {"start_ts": 3000, "end_ts": 63_000})
        self.assertIsNone(da.window_from_candidates([], 60_000))

    def test_dialogue_lines_filters_window_and_dedupes(self):
        entries = [
            {"ts": 900, "text": "窗口前"},
            {"ts": 1100, "text": "第一句"},
            {"ts": 1200, "text": "第二句"},
            {"ts": 1200, "text": "第二句"},
            {"ts": 62_000, "text": "窗口后"},
        ]
        lines = da.dialogue_lines(entries, {"start_ts": 1000, "end_ts": 61_000})
        self.assertEqual([line["text"] for line in lines], ["第一句", "第二句"])
        self.assertEqual([line["idx"] for line in lines], [1, 2])

    def test_pick_trigger_clue_priority_and_idempotency(self):
        clues = [
            {"clue_id": "C-L3", "ts": 3000, "level": 3, "explain": {}},
            {"clue_id": "C-L1", "ts": 1000, "level": 1, "explain": {}},
            {"clue_id": "C-L2", "ts": 5000, "level": 2, "explain": {}},
        ]
        self.assertEqual(da.pick_trigger_clue(clues)["clue_id"], "C-L1")
        self.assertIsNone(da.pick_trigger_clue([]))
        self.assertIsNone(da.pick_trigger_clue(None))
        annotated = all(
            da.has_annotation(
                {"explain": {"dialog_annotation": {"status": da.STATUS_READY}}}
            )
            for _ in clues
        )
        self.assertTrue(annotated)
        self.assertIsNone(
            da.pick_trigger_clue(
                [
                    {
                        "clue_id": "C-A",
                        "ts": 1,
                        "level": 1,
                        "explain": {"dialog_annotation": {"status": da.STATUS_PENDING}},
                    }
                ]
            )
        )

    def test_window_key_and_merge(self):
        self.assertEqual(da.window_key("SIM-1", 1000), "SIM-1|1000")
        self.assertEqual(da.window_key("SIM-1", "bad"), "SIM-1|0")
        explain = {"schema": "explain.v1", "grade": "L2", "clue_id": "C-1"}
        merged = da.merge_annotation(explain, {"schema": da.SCHEMA})
        self.assertEqual(merged["grade"], "L2")
        self.assertEqual(merged["clue_id"], "C-1")
        self.assertEqual(merged["dialog_annotation"], {"schema": da.SCHEMA})
        self.assertNotIn("dialog_annotation", explain)  # 不原地修改

    def test_pending_annotation_ttl(self):
        fresh = da.pending_annotation({"start_ts": 1, "end_ts": int(time.time() * 1000) + 60_000})
        self.assertTrue(da.has_annotation({"explain": {"dialog_annotation": fresh}}))
        stale = da.pending_annotation({"start_ts": 1, "end_ts": int(time.time() * 1000) - da.PENDING_TTL_MS - 1000})
        self.assertFalse(da.has_annotation({"explain": {"dialog_annotation": stale}}))
        # 无窗口信息时保守视为已批注
        self.assertTrue(da.has_annotation({"explain": {"dialog_annotation": da.pending_annotation()}}))


class _FakeDB:
    def __init__(self, clues):
        self.clues = clues
        self.writes = []

    def list_clues_for_session_window(self, session_id, start_ms, end_ms):
        return list(self.clues)

    def get_clue_explain(self, clue_id):
        return {"schema": "explain.v1", "clue_id": clue_id, "grade": "L2"}

    def update_clue_explain(self, clue_id, explain):
        self.writes.append((clue_id, explain))
        return True


class _SyncThread:
    """在测试里同步执行 target，替代后台线程。"""

    def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


class PipelineGatingTest(unittest.TestCase):
    """R1（普通窗口不调）/ R9（同窗口幂等）：调度层单测。"""

    def _pipe(self, clues):
        pipe = pipeline_mod.CenterPipeline.__new__(pipeline_mod.CenterPipeline)
        pipe.db = _FakeDB(clues)
        pipe._ctx_lock = threading.RLock()
        pipe._ctx_sessions = {}
        pipe.llm = SimpleNamespace(model="fake-7b")
        self.runs = []
        pipe._run_dialog_annotation = lambda clue_id, lines, window: self.runs.append(
            (clue_id, lines, window)
        )
        return pipe

    def _candidates(self):
        return [
            {"ts": 1000, "text": "听说他自杀了"},
            {"ts": 2000, "text": "明天防风带把刀进来"},
        ]

    def _entries(self):
        return [
            {"ts": 1000, "text": "听说他自杀了"},
            {"ts": 2000, "text": "明天防风带把刀进来"},
        ]

    def test_normal_window_does_not_call_model(self):
        pipe = self._pipe([])
        with mock.patch.object(pipeline_mod.threading, "Thread", _SyncThread):
            pipe._schedule_dialog_annotation("S1", self._candidates(), self._entries(), 60_000)
        self.assertEqual(self.runs, [])
        self.assertEqual(pipe.db.writes, [])

    def test_risk_window_schedules_once_and_writes_pending(self):
        clues = [{"clue_id": "C-1", "ts": 1000, "level": 2, "explain": {}}]
        pipe = self._pipe(clues)
        with mock.patch.object(pipeline_mod.threading, "Thread", _SyncThread):
            pipe._schedule_dialog_annotation("S1", self._candidates(), self._entries(), 60_000)
            pipe._schedule_dialog_annotation("S1", self._candidates(), self._entries(), 60_000)
        self.assertEqual(len(self.runs), 1)
        clue_id, lines, window = self.runs[0]
        self.assertEqual(clue_id, "C-1")
        self.assertEqual(window["clue_id"], "C-1")
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(len(pipe.db.writes), 1)
        self.assertEqual(
            pipe.db.writes[0][1]["dialog_annotation"]["status"], da.STATUS_PENDING
        )
        # 判级字段保持不变
        self.assertEqual(pipe.db.writes[0][1]["grade"], "L2")

    def test_already_annotated_clue_is_skipped(self):
        clues = [
            {
                "clue_id": "C-1",
                "ts": 1000,
                "level": 1,
                "explain": {"dialog_annotation": {"status": da.STATUS_READY}},
            }
        ]
        pipe = self._pipe(clues)
        with mock.patch.object(pipeline_mod.threading, "Thread", _SyncThread):
            pipe._schedule_dialog_annotation("S1", self._candidates(), self._entries(), 60_000)
        self.assertEqual(self.runs, [])
        self.assertEqual(pipe.db.writes, [])

    def test_run_annotation_writes_ready_and_keeps_grading_fields(self):
        pipe = self._pipe([])
        ready = {"schema": da.SCHEMA, "status": da.STATUS_READY, "valid": True,
                 "window": {}, "lines": [{"idx": 1}], "summary": {"risk_types": ["suicide"]}}
        with mock.patch.object(pipeline_mod.dialog_annotate, "annotate_dialog", return_value=ready):
            pipeline_mod.CenterPipeline._run_dialog_annotation(
                pipe, "C-9", [{"idx": 1, "text": "听说他自杀了"}], {"clue_id": "C-9"}
            )
        self.assertEqual(len(pipe.db.writes), 1)
        clue_id, explain = pipe.db.writes[0]
        self.assertEqual(clue_id, "C-9")
        self.assertEqual(explain["grade"], "L2")
        self.assertTrue(explain["dialog_annotation"]["valid"])

    def test_run_annotation_failure_writes_failed_marker(self):
        pipe = self._pipe([])
        failed = da.failed_annotation({"clue_id": "C-9"}, "boom")
        with mock.patch.object(pipeline_mod.dialog_annotate, "annotate_dialog", return_value=failed):
            pipeline_mod.CenterPipeline._run_dialog_annotation(
                pipe, "C-9", [{"idx": 1, "text": "x"}], {"clue_id": "C-9"}
            )
        self.assertEqual(pipe.db.writes[0][1]["dialog_annotation"]["status"], da.STATUS_FAILED)
        self.assertEqual(pipe.db.writes[0][1]["grade"], "L2")


if __name__ == "__main__":
    unittest.main()
