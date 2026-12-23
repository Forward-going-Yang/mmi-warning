# -*- coding: utf-8 -*-
"""判级收口 §1.3/§1.4：对话批注「只解释」+ AI 不可用标记。

覆盖：
- prompt 口径：只解释 / 不判方向 / 主判 risk_dir / explain_only，且保留原契约 token；
- validate_annotation：主判 risk_dir 强制覆盖 lines[].risk、summary.risk_types 收敛；
  非法/空 risk_dir 不覆盖；evidence 原文子串校验不被破坏；
- pending/ready/failed 三类批注均带 role=explain_only；AI 异常/超时 ai_unavailable=true，
  正常返回但校验失败 ai_unavailable=false；
- pipeline 写回：只写 explain.dialog_annotation（+AI 不可用标记），grade/risk_dir/level 不变；
  主判 risk_dir 透传后 ready 批注 risk 全部等于主判方向；LLM 关闭预置 failed（未集成时 skip）。

运行：.venv/bin/python -m pytest tests/test_annotation_explain.py -q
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
    {"idx": 3, "text": "明天翻墙跑出去"},
]
WINDOW = {"start_ts": 1000, "end_ts": 61000, "clue_id": "C-000001"}


def _model_raw() -> dict:
    """模型自判方向与主判不同（suicide/escape），用于验证后端强制覆盖。"""
    return {
        "lines": [
            {"idx": 1, "risk": "none", "evidence": None, "annotation": "日常寒暄"},
            {"idx": 2, "risk": "suicide", "evidence": "自杀了", "annotation": "转述他人自杀"},
            {"idx": 3, "risk": "escape", "evidence": "翻墙", "annotation": "越狱计划"},
        ],
        "summary": {
            "risk_types": ["suicide", "escape"],
            "level_hint": "L1",
            "reason": "转述自杀 + 越狱计划",
            "plan": "明天翻墙",
            "measures": ["加强巡查"],
        },
    }


class _FakeClient:
    """离线确定性 7B 桩：可返回固定 JSON / 抛异常 / 延迟（超时用）。"""

    def __init__(self, response=None, delay=0.0, error=None):
        self.response = response
        self.delay = delay
        self.error = error
        self.calls = []
        self.model = "fake-7b"

    def chat_json(self, messages, schema_hint=None, timeout_s=None, retries=None, max_tokens=None):
        self.calls.append(messages)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.response


class PromptExplainOnlyTest(unittest.TestCase):
    """合同 §1.3：prompt 明确「只解释，不判方向」，risk 一律填主判方向。"""

    def test_prompt_declares_explain_only_and_keeps_contract_tokens(self):
        content = da.build_annotation_messages(
            LINES, WINDOW, {"level": 2, "risk_dir": "assault"}
        )[0]["content"]
        for token in ("只解释", "不判方向", "explain_only", "主判风险方向为 assault"):
            self.assertIn(token, content)
        # 原 prompt 契约 token 不能删（已有测试依赖）
        for token in (
            "suicide", "self_harm", "assault", "danger", "escape", "contraband",
            "collusion", "none", "evidence", "risk_types", "触发线索", "越狱",
        ):
            self.assertIn(token, content)
        for line in LINES:
            self.assertIn("%d. %s" % (line["idx"], line["text"]), content)

    def test_prompt_reflects_primary_risk_dir_from_window(self):
        for risk in ("suicide", "self_harm", "assault", "danger", "escape", "contraband", "collusion", "none"):
            with self.subTest(risk=risk):
                content = da.build_annotation_messages(
                    LINES, dict(WINDOW, risk_dir=risk)
                )[0]["content"]
                self.assertIn("主判风险方向为 %s" % risk, content)

    def test_prompt_reflects_primary_risk_dir_from_clue_and_param(self):
        from_clue = da.build_annotation_messages(
            LINES, {"start_ts": 1, "end_ts": 2}, {"risk_dir": "self_harm"}
        )[0]["content"]
        self.assertIn("主判风险方向为 self_harm", from_clue)
        from_param = da.build_annotation_messages(
            LINES, dict(WINDOW, risk_dir="escape"), None, risk_dir="danger"
        )[0]["content"]
        self.assertIn("主判风险方向为 danger", from_param)


class ValidateRiskOverrideTest(unittest.TestCase):
    """合同 §1.3：校验后逐条 risk 覆盖为主判方向，summary.risk_types 收敛。"""

    def test_primary_risk_dir_overrides_model_direction(self):
        annotation = da.validate_annotation(_model_raw(), LINES, WINDOW, risk_dir="assault")
        self.assertTrue(annotation["valid"])
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual({line["risk"] for line in annotation["lines"]}, {"assault"})
        self.assertEqual(annotation["summary"]["risk_types"], ["assault"])
        # 只收敛方向，其它 summary 字段保留（level_hint 不参与判级，保持模型值）
        self.assertEqual(annotation["summary"]["level_hint"], "L1")
        self.assertEqual(annotation["summary"]["measures"], ["加强巡查"])

    def test_primary_risk_dir_none_gives_empty_risk_types(self):
        annotation = da.validate_annotation(_model_raw(), LINES, WINDOW, risk_dir="none")
        self.assertTrue(annotation["valid"])
        self.assertEqual({line["risk"] for line in annotation["lines"]}, {"none"})
        self.assertEqual(annotation["summary"]["risk_types"], [])

    def test_invalid_risk_dir_keeps_validated_model_values(self):
        annotation = da.validate_annotation(_model_raw(), LINES, WINDOW, risk_dir="bogus")
        self.assertTrue(annotation["valid"])
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(
            [line["risk"] for line in annotation["lines"]], ["none", "suicide", "escape"]
        )
        self.assertEqual(annotation["summary"]["risk_types"], ["suicide", "escape"])

    def test_empty_risk_dir_keeps_validated_model_values(self):
        for value in (None, "", "未知方向"):
            with self.subTest(value=value):
                annotation = da.validate_annotation(_model_raw(), LINES, WINDOW, risk_dir=value)
                self.assertEqual(annotation["summary"]["risk_types"], ["suicide", "escape"])

    def test_evidence_substring_validation_still_applies(self):
        raw = _model_raw()
        raw["lines"][1]["evidence"] = "编造的引用"
        annotation = da.validate_annotation(raw, LINES, WINDOW, risk_dir="assault")
        self.assertTrue(annotation["valid"])  # 其余句仍有效
        self.assertEqual([line["idx"] for line in annotation["lines"]], [1, 3])
        self.assertEqual({line["risk"] for line in annotation["lines"]}, {"assault"})

    def test_malformed_output_keeps_role_and_invalid(self):
        for raw in (None, "not-json", {}):
            with self.subTest(raw=raw):
                annotation = da.validate_annotation(raw, LINES, WINDOW, risk_dir="assault")
                self.assertFalse(annotation["valid"])
                self.assertEqual(annotation["status"], da.STATUS_FAILED)
                self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)


class AnnotationRoleAndUnavailableTest(unittest.TestCase):
    """pending/ready/failed 都带 role；AI 不可用只由异常/超时触发。"""

    def test_pending_annotation_has_role(self):
        annotation = da.pending_annotation(WINDOW)
        self.assertEqual(annotation["status"], da.STATUS_PENDING)
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(annotation["lines"], [])

    def test_ready_annotation_has_role(self):
        annotation = da.validate_annotation(_model_raw(), LINES, WINDOW, risk_dir="assault")
        self.assertEqual(annotation["status"], da.STATUS_READY)
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)

    def test_failed_annotation_role_and_ai_unavailable_flag(self):
        annotation = da.failed_annotation(WINDOW, "boom")
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertFalse(annotation["ai_unavailable"])
        unavailable = da.failed_annotation(WINDOW, "AI 不可用", ai_unavailable=True)
        self.assertTrue(unavailable["ai_unavailable"])
        self.assertEqual(unavailable["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(unavailable["lines"], [])  # 不伪造批注

    def test_annotate_dialog_exception_marks_ai_unavailable_without_raise(self):
        annotation = da.annotate_dialog(
            _FakeClient(error=RuntimeError("llm down")),
            LINES, WINDOW, timeout_s=1.0, risk_dir="assault",
        )
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertFalse(annotation["valid"])
        self.assertTrue(annotation["ai_unavailable"])
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertIn("llm down", annotation["error"])

    def test_annotate_dialog_timeout_marks_ai_unavailable(self):
        annotation = da.annotate_dialog(
            _FakeClient(response=_model_raw(), delay=0.5),
            LINES, WINDOW, timeout_s=0.05, risk_dir="assault",
        )
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertTrue(annotation["ai_unavailable"])

    def test_annotate_dialog_success_overrides_and_marks_available(self):
        client = _FakeClient(response=_model_raw())
        annotation = da.annotate_dialog(
            client, LINES, WINDOW, timeout_s=2.0, model_name="7b", risk_dir="assault",
        )
        self.assertTrue(annotation["valid"])
        self.assertFalse(annotation["ai_unavailable"])
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual({line["risk"] for line in annotation["lines"]}, {"assault"})
        self.assertEqual(annotation["summary"]["risk_types"], ["assault"])
        # prompt 里带主判方向
        self.assertIn("主判风险方向为 assault", client.calls[0][0]["content"])

    def test_annotate_dialog_risk_dir_falls_back_to_window_then_clue(self):
        ann_window = da.annotate_dialog(
            _FakeClient(response=_model_raw()), LINES,
            {"start_ts": 1, "end_ts": 2, "risk_dir": "self_harm"}, timeout_s=1.0,
        )
        self.assertEqual({line["risk"] for line in ann_window["lines"]}, {"self_harm"})
        ann_clue = da.annotate_dialog(
            _FakeClient(response=_model_raw()), LINES,
            {"start_ts": 1, "end_ts": 2}, clue={"risk_dir": "danger"}, timeout_s=1.0,
        )
        self.assertEqual({line["risk"] for line in ann_clue["lines"]}, {"danger"})


class _JudgeDB:
    """假库：get_clue_explain 返回带判级字段的 explain（每次副本），记录写回。"""

    def __init__(self, explain, clues=None):
        self.explain = dict(explain)
        self.clues = list(clues or [])
        self.writes = []

    def list_clues_for_session_window(self, session_id, start_ms, end_ms):
        return list(self.clues)

    def get_clue_explain(self, clue_id):
        return dict(self.explain)

    def update_clue_explain(self, clue_id, explain):
        self.writes.append((clue_id, explain))
        return True


class _SyncThread:
    """同步执行 target，替代后台线程（确定性）。"""

    def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


def _pipe(db, llm=None):
    pipe = pipeline_mod.CenterPipeline.__new__(pipeline_mod.CenterPipeline)
    pipe.db = db
    pipe._ctx_lock = threading.RLock()
    pipe._ctx_sessions = {}
    pipe.llm = llm
    return pipe


EXPLAIN_GRADING = {
    "schema": "explain.v1",
    "clue_id": "C-9",
    "grade": "L2",
    "risk_dir": "assault",
    "level": 2,
    "reason": "后端主判理由",
    "factors": {"hard_signal": {"risk_dir": "assault"}},
}
PIPE_WINDOW = {"clue_id": "C-9", "risk_dir": "assault", "level": 2}


class PipelineExplainOnlyWritebackTest(unittest.TestCase):
    """pipeline 写回：只动 explain.dialog_annotation，判级字段（grade/risk_dir/level）不变。"""

    def test_pending_annotation_has_role_and_window_risk_dir(self):
        clue = {"clue_id": "C-9", "ts": 1000, "level": 2, "risk_dir": "assault", "explain": {}}
        db = _JudgeDB(EXPLAIN_GRADING, clues=[clue])
        pipe = _pipe(db)
        runs = []
        pipe._run_dialog_annotation = lambda clue_id, lines, window: runs.append(
            (clue_id, lines, window)
        )
        with mock.patch.object(pipeline_mod.threading, "Thread", _SyncThread):
            pipe._schedule_dialog_annotation(
                "S1",
                [{"ts": 1000, "text": "听说他自杀了"}, {"ts": 2000, "text": "明天翻墙跑出去"}],
                [{"ts": 1000, "text": "听说他自杀了"}, {"ts": 2000, "text": "明天翻墙跑出去"}],
                60_000,
            )
        self.assertEqual(len(runs), 1)
        clue_id, _lines, window = runs[0]
        self.assertEqual(clue_id, "C-9")
        # 合同 §1.3：主判 risk_dir/level 放进窗口，供后台批注透传
        self.assertEqual(window["risk_dir"], "assault")
        self.assertEqual(window["level"], 2)
        self.assertEqual(len(db.writes), 1)
        written = db.writes[0][1]
        annotation = written["dialog_annotation"]
        self.assertEqual(annotation["status"], da.STATUS_PENDING)
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        # 判级字段不变
        self.assertEqual(written["grade"], "L2")
        self.assertEqual(written["risk_dir"], "assault")
        self.assertEqual(written["level"], 2)

    def test_ready_annotation_overrides_risk_and_keeps_grading_fields(self):
        client = _FakeClient(response=_model_raw())
        db = _JudgeDB(EXPLAIN_GRADING)
        pipe = _pipe(db, llm=client)
        pipe._run_dialog_annotation("C-9", LINES, dict(PIPE_WINDOW))
        self.assertEqual(len(db.writes), 1)
        written = db.writes[0][1]
        annotation = written["dialog_annotation"]
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertTrue(annotation["valid"])
        self.assertFalse(annotation["ai_unavailable"])
        # 模型自判 suicide/escape，写回后全部被覆盖为主判 assault
        self.assertEqual({line["risk"] for line in annotation["lines"]}, {"assault"})
        self.assertEqual(annotation["summary"]["risk_types"], ["assault"])
        self.assertIn("主判风险方向为 assault", client.calls[0][0]["content"])
        # 判级字段一个不动
        for key, value in EXPLAIN_GRADING.items():
            self.assertEqual(written[key], value)

    def test_ai_unavailable_marks_explain_but_keeps_grading_fields(self):
        client = _FakeClient(error=RuntimeError("llm down"))
        db = _JudgeDB(EXPLAIN_GRADING)
        pipe = _pipe(db, llm=client)
        pipe._run_dialog_annotation("C-9", LINES, dict(PIPE_WINDOW))
        self.assertEqual(len(db.writes), 1)
        written = db.writes[0][1]
        annotation = written["dialog_annotation"]
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertTrue(annotation["ai_unavailable"])
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(annotation["lines"], [])  # 不伪造批注
        # 合同 §1.4：AI 不可用标记写进 explain
        self.assertTrue(written.get("ai_unavailable"))
        self.assertTrue(written.get("reason_model_hidden"))
        for key in ("grade", "risk_dir", "level"):
            self.assertEqual(written[key], EXPLAIN_GRADING[key])

    def test_llm_disabled_marks_ai_unavailable_without_fabricating(self):
        """合同 §1.4：LLM 关闭 → explain 预置 failed/role/ai_unavailable，不伪造批注。

        pipeline._persist_context_clue 的端到端触发由 Lead 的
        tests/test_ai3_pipeline_integration.py::test_ai_unavailable_marks_explain 覆盖；
        这里锁定收口 helper 的字段契约（LLM 关闭 → 标记，判级字段不动）。
        """
        pipe = _pipe(_JudgeDB(EXPLAIN_GRADING))
        pipe.services = SimpleNamespace(module=lambda name: False, rules_only=lambda: True)
        self.assertFalse(pipe._module_enabled("llm"))
        explain = pipe._mark_ai_unavailable(dict(EXPLAIN_GRADING), error="AI 不可用")
        annotation = explain["dialog_annotation"]
        self.assertEqual(annotation["status"], da.STATUS_FAILED)
        self.assertEqual(annotation["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertTrue(annotation["ai_unavailable"])
        self.assertEqual(annotation["lines"], [])  # 不伪造批注
        self.assertEqual(annotation["summary"], {})
        self.assertTrue(explain["ai_unavailable"])
        self.assertTrue(explain["reason_model_hidden"])
        for key in ("grade", "risk_dir", "level"):
            self.assertEqual(explain[key], EXPLAIN_GRADING[key])


if __name__ == "__main__":
    unittest.main()