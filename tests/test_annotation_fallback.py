# -*- coding: utf-8 -*-
"""判级 P0 §1.3：对话批注 7B → 4B 兜底（dialog_annotate.annotate_dialog）。

覆盖 Lead 契约：
- 7B 成功不调 4B，model 含 fallback=False（name/latency_ms 原字段保留）；
- 7B 校验失败 / 非 dict / 异常 / 超时 → 同一 messages/window/lines/risk_dir 调 4B 恰一次；
- 4B 成功：status=ready、valid=True、role=explain_only、model.name=qwen3-4b-awq、
  model.fallback=True、primary_model、primary_error；4B 输出同样经 validate_annotation；
- 两者都失败：status=failed、valid=False、lines=[]、summary={}，error 保留主/4B 原因；
  ai_unavailable：任一侧调用异常/超时为 True，两侧都只是非法 JSON 为 False；
- 无 fallback_client 时保持旧行为（error/ai_unavailable/model.name 原样）；
- 批注只解释不判方向/等级：risk 后端强制覆盖主判 risk_dir 的语义在 7B/4B 两侧都保留；
- 4B 模型名解析：fallback_client.model → fallback_model_name → qwen3-4b-awq。

运行：./.venv/bin/python -m pytest tests/test_annotation_fallback.py -q
"""

from __future__ import annotations

import time
import unittest

import app.dialog_annotate as da
from app.adapters.llm import LLMClient

LINES = [
    {"idx": 1, "text": "今天真累，哎，小明呢"},
    {"idx": 2, "text": "听说他自杀了"},
    {"idx": 3, "text": "明天翻墙跑出去"},
]
WINDOW = {"start_ts": 1000, "end_ts": 61000, "clue_id": "C-000001"}
PRIMARY_MODEL = "qwen2.5-7b-instruct-awq"
FALLBACK_MODEL = "qwen3-4b-awq"


def _primary_raw() -> dict:
    """7B 正常输出（自判 suicide/escape，用于验证主判 risk_dir 覆盖）。"""
    return {
        "lines": [
            {"idx": 1, "risk": "none", "evidence": None, "annotation": "7B-日常寒暄"},
            {"idx": 2, "risk": "suicide", "evidence": "自杀了", "annotation": "7B-转述自杀"},
            {"idx": 3, "risk": "escape", "evidence": "翻墙", "annotation": "7B-越狱计划"},
        ],
        "summary": {
            "risk_types": ["suicide", "escape"],
            "level_hint": "L2",
            "reason": "7B总结",
            "plan": "7B计划",
            "measures": ["加强巡查"],
        },
    }


def _fallback_raw() -> dict:
    """4B 正常输出：annotation/reason 与 7B 不同，便于断言返回的是 4B 批注。"""
    return {
        "lines": [
            {"idx": 1, "risk": "none", "evidence": None, "annotation": "4B-日常寒暄"},
            {"idx": 2, "risk": "suicide", "evidence": "自杀了", "annotation": "4B-转述自杀"},
            {"idx": 3, "risk": "escape", "evidence": "翻墙跑出去", "annotation": "4B-越狱计划"},
        ],
        "summary": {
            "risk_types": ["suicide", "escape"],
            "level_hint": "L2",
            "reason": "4B总结",
            "plan": "4B计划",
            "measures": ["4B措施"],
        },
    }


def _partial_invalid_raw() -> dict:
    """有合法句但缺 summary：validate valid=False；旧实现会把已验证句留在 lines 里。"""
    return {"lines": _primary_raw()["lines"]}


def _all_invalid_lines_raw() -> dict:
    """4B 输出全非法：编造 evidence + 非法 risk，无任何合法句。"""
    return {
        "lines": [
            {"idx": 1, "risk": "none", "evidence": "编造的引用"},
            {"idx": 2, "risk": "hacking", "evidence": None},
        ],
        "summary": {"risk_types": ["suicide"], "reason": "x"},
    }


class _FakeClient:
    """离线确定性桩：可配置返回 / 异常 / 延迟 / model 名；记录每次 chat_json 调用。"""

    def __init__(self, response=None, error=None, delay=0.0, model=None):
        self.response = response
        self.error = error
        self.delay = delay
        if model is not None:
            self.model = model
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


def _assert_same_request(test: unittest.TestCase, primary: _FakeClient, fallback: _FakeClient) -> None:
    """断言 4B 只调 1 次且与 7B 使用同一 prompt/请求参数。"""
    test.assertEqual(len(primary.calls), 1)
    test.assertEqual(len(fallback.calls), 1)
    test.assertEqual(fallback.calls[0]["messages"], primary.calls[0]["messages"])
    for key in ("schema_hint", "timeout_s", "retries", "max_tokens"):
        test.assertEqual(fallback.calls[0][key], primary.calls[0][key], key)


class PrimarySuccessTest(unittest.TestCase):
    """7B 成功：不调 4B，model.fallback=False，保留 name/latency_ms。"""

    def test_primary_success_skips_4b_and_marks_fallback_false(self):
        primary = _FakeClient(response=_primary_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
            fallback_model_name=FALLBACK_MODEL,
        )
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(fallback.calls, [])  # 7B 成功不调 4B
        self.assertEqual(ann["status"], da.STATUS_READY)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertFalse(ann["ai_unavailable"])
        self.assertEqual(ann["lines"][0]["annotation"], "7B-日常寒暄")
        self.assertEqual(ann["model"]["name"], PRIMARY_MODEL)
        self.assertIs(ann["model"]["fallback"], False)
        self.assertIsInstance(ann["model"]["latency_ms"], float)
        # 只解释：risk 仍由主判覆盖
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"assault"})
        self.assertEqual(ann["summary"]["risk_types"], ["assault"])

    def test_primary_success_never_calls_broken_4b(self):
        primary = _FakeClient(response=_primary_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(error=RuntimeError("4b down"), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertTrue(ann["valid"])
        self.assertEqual(fallback.calls, [])
        self.assertIs(ann["model"]["fallback"], False)

    def test_primary_success_without_fallback_param_keeps_old_fields_and_fallback_false(self):
        client = _FakeClient(response=_primary_raw())
        ann = da.annotate_dialog(client, LINES, WINDOW, timeout_s=1.0, model_name="7b")
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], "7b")
        self.assertIsInstance(ann["model"]["latency_ms"], float)
        self.assertIs(ann["model"]["fallback"], False)


class ValidationFailureFallbackTest(unittest.TestCase):
    """7B 返回非 dict/校验失败 → 同一 prompt 调 4B 恰一次。"""

    def test_primary_validation_failure_falls_back_to_4b_once(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
        )
        _assert_same_request(self, primary, fallback)
        self.assertEqual(ann["status"], da.STATUS_READY)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertFalse(ann["ai_unavailable"])  # 两侧都只是非法 JSON/无异常
        self.assertEqual(ann["model"]["name"], FALLBACK_MODEL)
        self.assertIs(ann["model"]["fallback"], True)
        self.assertEqual(ann["model"]["primary_model"], PRIMARY_MODEL)
        self.assertEqual(ann["model"]["primary_error"], "empty_or_invalid_annotation")
        self.assertIsInstance(ann["model"]["latency_ms"], float)
        # 返回的是 4B 批注，不是 7B 校验半成品
        self.assertEqual([line["annotation"] for line in ann["lines"]], ["4B-日常寒暄", "4B-转述自杀", "4B-越狱计划"])
        self.assertEqual(ann["summary"]["reason"], "4B总结")
        # 同一 prompt：只解释口径 + 主判方向 + 原文/末尾 schema 都在
        content = fallback.calls[0]["messages"][0]["content"]
        self.assertIn("只解释", content)
        self.assertIn("不判方向", content)
        self.assertIn("explain_only", content)
        self.assertIn("主判风险方向为 assault", content)
        self.assertIn("听说他自杀了", content)
        self.assertIn("只输出 JSON", content)
        # 4B 自判 suicide/escape，仍被主判 assault 覆盖；window 透传
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"assault"})
        self.assertEqual(ann["summary"]["risk_types"], ["assault"])
        self.assertEqual(ann["window"]["clue_id"], "C-000001")

    def test_primary_malformed_or_non_dict_triggers_fallback(self):
        cases = [
            (None, "empty_or_malformed_output"),
            ("not-json", "empty_or_malformed_output"),
            (["oops"], "empty_or_malformed_output"),
            ({}, "empty_or_invalid_annotation"),
        ]
        for raw, expected_error in cases:
            with self.subTest(raw=raw):
                primary = _FakeClient(response=raw, model=PRIMARY_MODEL)
                fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
                ann = da.annotate_dialog(
                    primary,
                    LINES,
                    WINDOW,
                    timeout_s=1.0,
                    model_name=PRIMARY_MODEL,
                    fallback_client=fallback,
                )
                self.assertEqual(len(fallback.calls), 1)
                self.assertEqual(ann["status"], da.STATUS_READY)
                self.assertTrue(ann["valid"])
                self.assertTrue(ann["model"]["fallback"])
                self.assertFalse(ann["ai_unavailable"])
                self.assertEqual(ann["model"]["primary_error"], expected_error)


class CallFailureFallbackTest(unittest.TestCase):
    """7B 异常/超时 → 4B 成功，4B 只调一次。"""

    def test_primary_exception_falls_back_to_4b(self):
        primary = _FakeClient(error=RuntimeError("7b boom"), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
        )
        _assert_same_request(self, primary, fallback)
        self.assertEqual(ann["status"], da.STATUS_READY)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(ann["model"]["name"], FALLBACK_MODEL)
        self.assertIs(ann["model"]["fallback"], True)
        self.assertEqual(ann["model"]["primary_model"], PRIMARY_MODEL)
        self.assertIn("RuntimeError", ann["model"]["primary_error"])
        self.assertIn("7b boom", ann["model"]["primary_error"])
        # 4B 兜底成功 → 批注可用，不标 AI 不可用（即使 7B 异常；primary_error 供追溯）
        self.assertFalse(ann["ai_unavailable"])
        self.assertEqual(ann["lines"][0]["annotation"], "4B-日常寒暄")
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"assault"})

    def test_primary_timeout_falls_back_to_4b(self):
        primary = _FakeClient(response=_primary_raw(), delay=0.5, model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        started = time.monotonic()
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=0.05,  # 夹到 0.1s；主模型延迟 0.5s → 触发外层超时
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
        )
        elapsed = time.monotonic() - started
        _assert_same_request(self, primary, fallback)
        self.assertEqual(ann["status"], da.STATUS_READY)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(ann["model"]["name"], FALLBACK_MODEL)
        self.assertIs(ann["model"]["fallback"], True)
        self.assertEqual(ann["model"]["primary_model"], PRIMARY_MODEL)
        self.assertEqual(ann["model"]["primary_error"], "timeout>0.1s")
        self.assertFalse(ann["ai_unavailable"])  # 4B 兜底成功 → 批注可用
        self.assertEqual(ann["lines"][0]["annotation"], "4B-日常寒暄")
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"assault"})
        self.assertLess(elapsed, 1.0)  # 4B 成功即返回，不等待 20s 级超时

    def test_primary_client_timeout_exception_falls_back_to_4b(self):
        primary = _FakeClient(error=TimeoutError("read timed out"), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(len(fallback.calls), 1)
        self.assertTrue(ann["valid"])
        self.assertTrue(ann["model"]["fallback"])
        self.assertFalse(ann["ai_unavailable"])  # 4B 兜底成功 → 批注可用
        # 客户端自抛 TimeoutError 与新/旧超时语义一致：error 以 timeout 开头（旧行为兼容）
        self.assertTrue(ann["model"]["primary_error"].startswith("timeout"))
        self.assertEqual(ann["model"]["primary_error"], "timeout>1.0s")


class BothFailTest(unittest.TestCase):
    """两者都失败：failed、不伪造、error 含两侧原因、ai_unavailable 语义。"""

    def test_both_exception_fail_without_fabrication(self):
        primary = _FakeClient(error=RuntimeError("7b boom"), model=PRIMARY_MODEL)
        fallback = _FakeClient(error=RuntimeError("4b down"), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
        )
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)  # 只重试一次，不循环
        _assert_same_request(self, primary, fallback)
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertTrue(ann["ai_unavailable"])
        self.assertIn("7b boom", ann["error"])
        self.assertIn("4b down", ann["error"])
        self.assertIn("primary(7B)", ann["error"])
        self.assertIn("fallback(4B)", ann["error"])
        self.assertIn("7b boom", ann["model"]["primary_error"])
        self.assertIn("4b down", ann["model"]["fallback_error"])
        self.assertEqual(ann["model"]["primary_model"], PRIMARY_MODEL)
        self.assertEqual(ann["model"]["fallback_model"], FALLBACK_MODEL)
        self.assertEqual(ann["window"]["clue_id"], "C-000001")

    def test_both_invalid_json_fail_with_ai_unavailable_false(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_all_invalid_lines_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback,
        )
        self.assertEqual(len(fallback.calls), 1)
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual(ann["lines"], [])  # 7B 的校验半成品也不能带出
        self.assertEqual(ann["summary"], {})
        self.assertFalse(ann["ai_unavailable"])  # 两侧都只是非法 JSON
        self.assertIn("primary(7B): empty_or_invalid_annotation", ann["error"])
        self.assertIn("fallback(4B): empty_or_invalid_annotation", ann["error"])
        self.assertEqual(ann["model"]["primary_error"], "empty_or_invalid_annotation")
        self.assertEqual(ann["model"]["fallback_error"], "empty_or_invalid_annotation")

    def test_both_malformed_non_dict_fail_with_ai_unavailable_false(self):
        primary = _FakeClient(response=None, model=PRIMARY_MODEL)
        fallback = _FakeClient(response="not-json", model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertFalse(ann["ai_unavailable"])
        self.assertIn("primary(7B): empty_or_malformed_output", ann["error"])
        self.assertIn("fallback(4B): empty_or_malformed_output", ann["error"])

    def test_primary_invalid_and_fallback_exception_marks_ai_unavailable(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(error=RuntimeError("4b down"), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertTrue(ann["ai_unavailable"])
        self.assertIn("empty_or_invalid_annotation", ann["error"])
        self.assertIn("4b down", ann["error"])

    def test_primary_exception_and_fallback_invalid_marks_ai_unavailable(self):
        primary = _FakeClient(error=RuntimeError("7b boom"), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_all_invalid_lines_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertTrue(ann["ai_unavailable"])
        self.assertIn("7b boom", ann["error"])
        self.assertIn("empty_or_invalid_annotation", ann["error"])

    def test_both_timeout_fail_after_single_retry(self):
        primary = _FakeClient(response=_primary_raw(), delay=0.5, model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), delay=0.5, model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=0.05,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(len(fallback.calls), 1)
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertTrue(ann["ai_unavailable"])
        self.assertEqual(ann["error"].count("timeout>0.1s"), 2)
        self.assertEqual(ann["model"]["primary_error"], "timeout>0.1s")
        self.assertEqual(ann["model"]["fallback_error"], "timeout>0.1s")

    def test_fallback_malformed_output_fails(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=None, model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})
        self.assertFalse(ann["ai_unavailable"])  # 4B 返回 None 不是调用异常
        self.assertIn("empty_or_malformed_output", ann["error"])
        self.assertIn("empty_or_invalid_annotation", ann["error"])


class NoFallbackOldBehaviorTest(unittest.TestCase):
    """不传 fallback_client：旧失败文案/字段/ai_unavailable 语义保持。"""

    def test_no_fallback_exception_keeps_old_error(self):
        ann = da.annotate_dialog(
            _FakeClient(error=RuntimeError("boom")),
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name="7b",
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertTrue(ann["ai_unavailable"])
        self.assertEqual(ann["error"], "RuntimeError: boom")
        self.assertEqual(ann["model"]["name"], "7b")
        self.assertIsInstance(ann["model"]["latency_ms"], float)
        self.assertNotIn("fallback", ann["model"])  # 旧失败 model 字段保持

    def test_no_fallback_timeout_keeps_old_error(self):
        ann = da.annotate_dialog(
            _FakeClient(response=_primary_raw(), delay=0.5),
            LINES,
            WINDOW,
            timeout_s=0.05,
            model_name="7b",
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertTrue(ann["ai_unavailable"])
        self.assertEqual(ann["error"], "timeout>0.1s")
        self.assertTrue(str(ann["error"]).startswith("timeout"))
        self.assertNotIn("fallback", ann["model"])

    def test_no_fallback_validation_failure_keeps_old_result(self):
        ann = da.annotate_dialog(
            _FakeClient(response=_partial_invalid_raw()),
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name="7b",
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertFalse(ann["ai_unavailable"])  # 旧语义：校验失败不算 AI 不可用
        self.assertEqual(ann["error"], "empty_or_invalid_annotation")
        # 旧行为：校验失败的半成品句仍保留在返回值中（valid=False 不上屏）
        self.assertEqual([line["idx"] for line in ann["lines"]], [1, 2, 3])
        self.assertEqual(ann["summary"], {})
        self.assertEqual(ann["model"]["name"], "7b")
        self.assertNotIn("fallback", ann["model"])

    def test_no_fallback_malformed_keeps_old_error(self):
        ann = da.annotate_dialog(
            _FakeClient(response=None),
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name="7b",
        )
        self.assertEqual(ann["status"], da.STATUS_FAILED)
        self.assertFalse(ann["valid"])
        self.assertFalse(ann["ai_unavailable"])
        self.assertEqual(ann["error"], "empty_or_malformed_output")
        self.assertEqual(ann["lines"], [])
        self.assertEqual(ann["summary"], {})

    def test_old_positional_arguments_still_work(self):
        client = _FakeClient(response=_primary_raw())
        ann = da.annotate_dialog(client, LINES, WINDOW, None, 1.0, "7b", "assault")
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], "7b")
        self.assertIs(ann["model"]["fallback"], False)
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"assault"})
        self.assertIn("主判风险方向为 assault", client.calls[0]["messages"][0]["content"])


class ExplainOnlyRiskOverrideTest(unittest.TestCase):
    """批注只解释不判方向/等级：7B/4B 输出都由主判 risk_dir 强制覆盖。"""

    def test_fallback_4b_risk_overridden_by_primary_risk_dir(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="danger",
            fallback_client=fallback,
        )
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"danger"})
        self.assertEqual(ann["summary"]["risk_types"], ["danger"])
        # level_hint 不参与判级，保持模型值；批注不返回 grade/level/risk_dir 顶层字段
        self.assertEqual(ann["summary"]["level_hint"], "L2")
        self.assertNotIn("grade", ann)
        self.assertNotIn("level", ann)
        self.assertNotIn("risk_dir", ann)
        content = fallback.calls[0]["messages"][0]["content"]
        self.assertIn("主判风险方向为 danger", content)
        self.assertIn("只解释", content)

    def test_fallback_risk_dir_resolved_from_clue_and_window(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        window = dict(WINDOW, risk_dir="self_harm")
        ann = da.annotate_dialog(
            primary,
            LINES,
            window,
            clue={"risk_dir": "danger"},
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            fallback_client=fallback,
        )
        self.assertTrue(ann["valid"])
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"danger"})
        self.assertEqual(ann["summary"]["risk_types"], ["danger"])
        self.assertIn(
            "主判风险方向为 danger",
            fallback.calls[0]["messages"][0]["content"],
        )

    def test_fallback_risk_dir_none_gives_none_risk(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="none",
            fallback_client=fallback,
        )
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["role"], da.ROLE_EXPLAIN_ONLY)
        self.assertEqual({line["risk"] for line in ann["lines"]}, {"none"})
        self.assertEqual(ann["summary"]["risk_types"], [])


class FallbackModelNameTest(unittest.TestCase):
    """4B 模型名解析：fallback_client.model → fallback_model_name → qwen3-4b-awq。"""

    def _annotate(self, fallback_client, fallback_model_name=""):
        primary = _FakeClient(response=_partial_invalid_raw(), model=PRIMARY_MODEL)
        return da.annotate_dialog(
            primary,
            LINES,
            WINDOW,
            timeout_s=1.0,
            model_name=PRIMARY_MODEL,
            risk_dir="assault",
            fallback_client=fallback_client,
            fallback_model_name=fallback_model_name,
        )

    def test_client_model_wins_over_explicit_fallback_model_name(self):
        fb = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = self._annotate(fb, "other-4b")
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], FALLBACK_MODEL)
        self.assertEqual(ann["model"]["name"], "qwen3-4b-awq")

    def test_explicit_fallback_model_name_used_when_client_model_empty(self):
        fb = _FakeClient(response=_fallback_raw(), model="")
        ann = self._annotate(fb, "custom-4b")
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], "custom-4b")

    def test_defaults_to_qwen3_4b_awq_when_no_model_info(self):
        fb = _FakeClient(response=_fallback_raw())  # 无 .model 属性
        ann = self._annotate(fb)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], "qwen3-4b-awq")
        self.assertEqual(da.DEFAULT_FALLBACK_MODEL, "qwen3-4b-awq")

    def test_explicit_fallback_model_name_for_production_client_without_attr(self):
        fb = _FakeClient(response=_fallback_raw())
        ann = self._annotate(fb, FALLBACK_MODEL)
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], "qwen3-4b-awq")

    def test_primary_model_metadata_falls_back_to_primary_client_model(self):
        primary = _FakeClient(response=_partial_invalid_raw(), model="client-7b-name")
        fallback = _FakeClient(response=_fallback_raw(), model=FALLBACK_MODEL)
        ann = da.annotate_dialog(
            primary, LINES, WINDOW, timeout_s=1.0, fallback_client=fallback,
        )
        self.assertTrue(ann["valid"])
        self.assertEqual(ann["model"]["name"], FALLBACK_MODEL)
        self.assertEqual(ann["model"]["primary_model"], "client-7b-name")


def _long_dialog_lines():
    """30 行夹具：idx15「听说他自杀了」/idx20「明天翻墙跑出去」，其余为长句。"""
    lines = [
        {"idx": i, "text": "第%02d句：" % i + "闲聊内容" * 18}
        for i in range(1, 31)
    ]
    lines[14]["text"] = "听说他自杀了"
    lines[19]["text"] = "明天翻墙跑出去"
    return lines


def _short_dialog_lines():
    return [
        {"idx": 1, "text": "今天真累，哎，小明呢"},
        {"idx": 2, "text": "听说他自杀了"},
        {"idx": 3, "text": "明天翻墙跑出去"},
    ]


def _fitted_via_chat_json(messages, max_tokens=1024, context_limit=2048):
    """离线复刻 chat_json：真实 system 组装 + LLMClient._fit_messages，返回 fitted messages。"""
    client = LLMClient(
        base_url="http://127.0.0.1:1/v1",
        model="qwen2.5-7b-instruct-awq",
        max_tokens=max_tokens,
        context_limit=context_limit,
    )
    captured = []

    def _fake_request(method, path, payload=None, timeout=None):
        captured.append(payload or {})
        return {"choices": [{"message": {"content": '{"lines":[],"summary":{}}'}}]}

    client._request = _fake_request
    client.chat_json(
        messages,
        schema_hint=da.ANNOTATION_SCHEMA_HINT,
        attempts=1,
        max_tokens=768,
        retries=0,
    )
    return captured[-1].get("messages") or []


class PromptHardeningStructureTest(unittest.TestCase):
    """prompt 裁剪加固：schema 压缩、头块风险句/首句、尾块风险句/末句 + 只输出 JSON。"""

    def test_schema_hint_compressed_and_keeps_required_keys(self):
        hint = da.ANNOTATION_SCHEMA_HINT
        self.assertGreaterEqual(len(hint), 180)
        self.assertLessEqual(len(hint), 200)
        for token in (
            "lines", "idx", "risk", "evidence", "annotation", "summary",
            "risk_types", "reason", "plan", "measures",
            "suicide", "self_harm", "assault", "danger", "escape", "contraband", "collusion",
        ):
            self.assertIn(token, hint)

    def test_header_tail_selection_clip_and_priority(self):
        lines = [
            {"idx": 1, "text": "今天天气不错"},
            {"idx": 2, "text": "把手机藏进鞋里，" + "很长的细节" * 20},  # contraband 词
            {"idx": 3, "text": "普通闲聊一句"},
            {"idx": 4, "text": "统一口径"},  # collusion 词
            {"idx": 5, "text": "翻墙"},  # escape 词
            {"idx": 6, "text": "想死"},  # threat_lexicon.scan 命中
            {"idx": 7, "text": "晚安"},
        ]
        content = da.build_annotation_messages(lines, WINDOW)[0]["content"]
        header = content.split("\n\n", 1)[0]
        self.assertTrue(header.startswith("【对话原文（起始）】\n"))
        self.assertLessEqual(len(header), da.PROMPT_HEADER_BUDGET)
        for token in ("1. 今天天气不错", "2. 把手机藏进鞋里", "4. 统一口径", "5. 翻墙", "6. 想死"):
            self.assertIn(token, header)
        self.assertNotIn("7. 晚安", header)
        header_rows = header.splitlines()[1:]
        self.assertEqual([row.split(".", 1)[0] for row in header_rows], ["1", "2", "4", "5", "6"])
        row2 = next(row for row in header_rows if row.startswith("2. "))
        self.assertEqual(len(row2) - len("2. "), da.PROMPT_HEADER_LINE_CLIP)
        # 正文保留全部行（长句 clip 80）
        body = content.split("\n\n【对话原文（末尾）】", 1)[0]
        for line in lines:
            self.assertIn("%d. %s" % (line["idx"], line["text"][:80]), body)
        # 尾块：风险句 + 末句（clip 40，预算约 80）+ 只输出 JSON + schema 收尾
        tail = content[content.rfind("【对话原文（末尾）】"):]
        self.assertTrue(tail.startswith("【对话原文（末尾）】\n"))
        self.assertTrue(content.endswith("只输出 JSON：" + da.ANNOTATION_SCHEMA_HINT))
        tail_rows_text = tail[len("【对话原文（末尾）】\n"):].split("\n只输出 JSON：", 1)[0]
        self.assertLessEqual(len(tail_rows_text), da.PROMPT_TAIL_BUDGET)
        tail_rows = tail_rows_text.splitlines()
        self.assertEqual([row.split(".", 1)[0] for row in tail_rows], ["2", "4", "5", "6", "7"])
        for token in ("2. 把手机藏进鞋里", "4. 统一口径", "5. 翻墙", "6. 想死", "7. 晚安"):
            self.assertIn(token, tail_rows_text)
        tail_row2 = next(row for row in tail_rows if row.startswith("2. "))
        self.assertEqual(len(tail_row2) - len("2. "), da.PROMPT_TAIL_LINE_CLIP)

    def test_excerpt_budget_limits_risk_lines(self):
        lines = [{"idx": 1, "text": "普通首句"}]
        for idx in range(2, 9):
            lines.append({"idx": idx, "text": "风险%d：" % idx + "手机" + "长" * 80})
        content = da.build_annotation_messages(lines, WINDOW)[0]["content"]
        header = content.split("\n\n", 1)[0]
        self.assertLessEqual(len(header), da.PROMPT_HEADER_BUDGET)
        self.assertTrue(header.startswith("【对话原文（起始）】\n"))
        self.assertIn("1. 普通首句", header)  # 风险句后仍有余量则加首句
        tail = content[content.rfind("【对话原文（末尾）】"):]
        tail_rows_text = tail[len("【对话原文（末尾）】\n"):].split("\n只输出 JSON：", 1)[0]
        self.assertLessEqual(len(tail_rows_text), da.PROMPT_TAIL_BUDGET)
        self.assertTrue(tail_rows_text)  # 至少保留最高优先级风险句
        self.assertNotIn("普通首句", tail_rows_text)  # 尾块只取风险句/末句

    def test_long_uniform_lines_keep_old_clip_assertion(self):
        lines = [{"idx": i + 1, "text": "长" * 200} for i in range(da.MAX_LINES + 5)]
        content = da.build_annotation_messages(lines, WINDOW)[0]["content"]
        # 头/尾块用短 clip（60/40），80 连字只出现在正文 30 行（原断言恢复）
        self.assertEqual(content.count("长" * 80), da.MAX_LINES)
        self.assertLessEqual(content.count("长" * 80), da.MAX_LINES)
        self.assertNotIn("长" * 120, content)


class PromptFitLongLinesTest(unittest.TestCase):
    """30 行长对话 / 3 行短对话经真实 chat_json system + _fit_messages 后关键内容仍在。"""

    def test_long_lines_survive_fit_for_1024_and_768_max_tokens(self):
        messages = da.build_annotation_messages(_long_dialog_lines(), WINDOW)
        self.assertTrue(messages[0]["content"].startswith("【对话原文（起始）】\n"))
        for max_tokens in (1024, 768):
            with self.subTest(max_tokens=max_tokens):
                fitted = _fitted_via_chat_json(messages, max_tokens=max_tokens)
                self.assertTrue(fitted[0]["content"].startswith("你是结构化输出模块"))
                self.assertIn("JSON 结构：" + da.ANNOTATION_SCHEMA_HINT, fitted[0]["content"])
                user = fitted[-1]["content"]
                self.assertTrue(user.startswith("【对话原文（起始）】"))
                self.assertIn("15. 听说他自杀了", user)
                self.assertIn("20. 明天翻墙跑出去", user)
                self.assertIn("只输出 JSON", user)
                for key in (
                    "lines", "idx", "risk", "evidence", "annotation",
                    "summary", "risk_types", "reason", "plan", "measures",
                ):
                    self.assertIn(key, user)
                self.assertTrue(user.endswith(da.ANNOTATION_SCHEMA_HINT))
                self.assertIn("只输出 JSON：" + da.ANNOTATION_SCHEMA_HINT, user)

    def test_short_lines_all_present_in_fitted(self):
        lines = _short_dialog_lines()
        messages = da.build_annotation_messages(lines, WINDOW)
        for max_tokens in (1024, 768):
            with self.subTest(max_tokens=max_tokens):
                user = _fitted_via_chat_json(messages, max_tokens=max_tokens)[-1]["content"]
                self.assertTrue(user.startswith("【对话原文（起始）】"))
                for line in lines:
                    self.assertIn("%d. %s" % (line["idx"], line["text"]), user)
                self.assertIn("只输出 JSON", user)
                self.assertTrue(user.endswith(da.ANNOTATION_SCHEMA_HINT))


if __name__ == "__main__":
    unittest.main()
