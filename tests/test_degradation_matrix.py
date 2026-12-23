# -*- coding: utf-8 -*-
"""降级矩阵测试（合同 §8）：服务开关 → 判级降级 + 卡片标记注入。

覆盖 plan/服务拆分-接口合同-2026-12-16.md §8 每一行：
- llm 关闭：规则-only 出 L1/L2/L3，慢路径不调用 LLM，explain.standard_version=="rules-only"；
- asr 关闭：无转写证据，最高 L2，mark「无转写证据」；
- emotion / vector / kws / aed 关闭：不崩、对应证据关闭、卡片标记正确；
- grading 关闭：pipe.run 抛 GradingUnavailable(503/E_GRADING_OFFLINE)，转写落库、不出线索；
- ingest 关闭：全停，标记「服务不可用」；
- 全关 optional：不崩、标记齐全；基线全开：standard_version=="v2"、degraded_reason==[]。

所有用例离线、确定性：不真实调用 LLM / 网络（LLM 慢路径一律 patch 或走规则-only 分支）。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional

from app import config as config_mod
from app import pipeline as pipeline_mod
from app.db import Database
from app.pipeline import CenterPipeline


#: 合同 §8 卡片标记逐字（与 SERVICE_CARD_MARKERS 对照）。
CONTRACT_CARD_MARKERS = {
    "llm": "规则判级（无 LLM）",
    "asr": "无转写证据",
    "emotion": "情绪未启用",
    "vector": "黑话未启用",
    "kws": "声学未启用",
    "aed": "声学未启用",
    "grading": "只存不判",
    "ingest": "服务不可用",
}


def _reason_text(value: Any) -> str:
    """把 degraded_reason / card_block 等（str/list/dict/嵌套）拍平成文本，便于断言标记。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join("%s %s" % (key, _reason_text(item)) for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_reason_text(item) for item in value)
    return str(value)


def _review(**overrides: Any) -> Dict[str, Any]:
    """慢路径假 review（不联网）：默认 real_risk + 有效引用。"""
    base: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "danger",
        "confidence": 0.8,
        "reason": "复核",
        "quote": "弄死你",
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


class _PipelineBase(unittest.TestCase):
    """建一条离线 center pipeline；子类用 disabled 指定关闭的服务列表。"""

    disabled: tuple = ()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = config_mod.load_config(
            overrides={
                "db": {
                    "path": os.path.join(self._tmp.name, "wscf.db"),
                    "backend": "sqlite",
                },
                "grading": {
                    "mode": "context",
                    "shadow_ai": {"enabled": False},
                    "ai_review": {"enabled": False},
                },
                "push": {"enabled": False},
                # 隔离仓库里的 service_expected.yaml/registry：用例只由 disabled 决定，
                # 避免演示切套餐（preset small/...) 后测试被动漂移。缺文件=全部可用。
                "services": {
                    "mode": "split",
                    "disabled": list(self.disabled),
                    "expected_path": os.path.join(self._tmp.name, "service_expected.yaml"),
                    "registry_path": os.path.join(self._tmp.name, "service_registry.yaml"),
                },
            }
        )
        self.db = Database(path=self.cfg.db.path, backend="sqlite")
        self.pipe = CenterPipeline(self.cfg, self.db)
        self.pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]

    # ---------- 事件 / 运行 / 落库读取 ----------

    def _event(
        self,
        text: str = "",
        *,
        trigger: str = "",
        ts: int = 1797300000000,
        node: str = "cell-07-bed-01",
        type_: Optional[str] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        event: Dict[str, Any] = {
            "event_id": "E-%s-%s" % (node, ts),
            "ts": ts,
            "node_id": node,
            "type": type_ or ("keyword" if trigger else "text"),
            "trigger": trigger,
            "kws": [{"word": trigger}] if trigger else [],
            "aed": [],
            "text": text,
        }
        event.update(extra)
        return event

    def _run(self, event: Dict[str, Any], transcript: str = "") -> Any:
        return self.pipe._run_context(event, transcript=transcript or None, audio_path=None)

    def _candidates(self, session_id: str) -> List[Dict[str, Any]]:
        with self.pipe._ctx_lock:
            session = self.pipe._ctx_sessions.get(session_id) or {}
            return list(session.get("candidates") or [])

    def _entries(self, session_id: str) -> List[Dict[str, Any]]:
        with self.pipe._ctx_lock:
            session = self.pipe._ctx_sessions.get(session_id) or {}
            return list(session.get("entries") or [])

    def _finalize(self, session_id: str, review: Optional[Dict[str, Any]] = None) -> None:
        """直接调用慢路径 finalize；review=None 时要求走规则-only（调用 LLM 即失败）。"""
        if review is None:
            def _forbid(*args: Any, **kwargs: Any) -> Dict[str, Any]:
                raise AssertionError("LLM 已关闭，慢路径不应调用 _context_semantic_review")

            self.pipe._context_semantic_review = _forbid  # type: ignore[assignment]
        else:
            calls = {"n": 0}

            def _fake(payload: Dict[str, Any]) -> Dict[str, Any]:
                calls["n"] += 1
                return review

            self.pipe._context_semantic_review = _fake  # type: ignore[assignment]
            self._review_calls = calls
        candidates = self._candidates(session_id)
        self.assertTrue(candidates, "快路径没有产生候选句")
        self.pipe._finalize_candidate(
            session_id, candidates[-1], self._entries(session_id), [], 0, ""
        )

    def _clue_rows(self, node_id: Optional[str] = None) -> List[Any]:
        rows = self.db._conn().execute(
            "SELECT clue_id, level, node_id, explain FROM clues ORDER BY clue_id"
        ).fetchall()
        if node_id is None:
            return list(rows)
        return [row for row in rows if row["node_id"] == node_id]

    def _explain(self, node_id: str) -> Dict[str, Any]:
        rows = self._clue_rows(node_id)
        self.assertTrue(rows, "没有落库线索，无法读取 explain")
        explain = rows[-1]["explain"]
        if isinstance(explain, str):
            return json.loads(explain)
        return explain or {}

    def _table_count(self, table: str) -> int:
        row = self.db._conn().execute("SELECT COUNT(*) AS n FROM %s" % table).fetchone()
        return int(row["n"])

    def _assert_marker(
        self, explain: Dict[str, Any], capability: str, marker: str
    ) -> None:
        caps = explain.get("capabilities") or {}
        self.assertIs(
            caps.get(capability),
            False,
            "explain.capabilities[%r] 应为 False：%r" % (capability, caps),
        )
        self.assertIn(
            marker,
            _reason_text(explain.get("degraded_reason")),
            "explain.degraded_reason 缺少标记 %r：%r" % (marker, explain.get("degraded_reason")),
        )

    def _flags(self) -> Any:
        flags = getattr(self.pipe, "services", None)
        self.assertIsNotNone(flags, "CenterPipeline 缺少 services(ServiceFlags) 属性")
        return flags


class LlmDisabledTest(_PipelineBase):
    disabled = ("llm",)

    def test_fast_l1_still_emits_and_marks_degraded(self) -> None:
        event = self._event("救命")
        immediate = self._run(event)
        self.assertIsNotNone(immediate, "关 LLM 后快通道 L1 仍应出线索")
        self.assertEqual(int(immediate.get("level") or 0), 1)
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "llm", "规则判级（无 LLM）")

    def test_slow_l2_rules_only_without_llm(self) -> None:
        event = self._event("信不信我弄死你")
        self.assertIsNone(self._run(event))
        self._finalize("cell-07-bed-01")  # review=None → 调 LLM 即 AssertionError
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain.get("grade"), "L2")
        self.assertEqual(explain.get("standard_version"), "rules-only")
        self._assert_marker(explain, "llm", "规则判级（无 LLM）")

    def test_slow_l3_vague_rules_only(self) -> None:
        event = self._event("活着没意思")
        self.assertIsNone(self._run(event))
        self._finalize("cell-07-bed-01")
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain.get("grade"), "L3")
        self.assertEqual(explain.get("standard_version"), "rules-only")
        self._assert_marker(explain, "llm", "规则判级（无 LLM）")

    def test_service_status_rules_only(self) -> None:
        status = self.pipe.service_status()
        self.assertEqual(status.get("mode"), "split")
        self.assertTrue(status.get("rules_only"), "关 LLM 时 service_status.rules_only 应为 True")
        self.assertIs(status.get("capabilities", {}).get("llm"), False)
        self.assertIn("规则判级（无 LLM）", _reason_text(status.get("degraded_reason")))


class AsrDisabledTest(_PipelineBase):
    disabled = ("asr",)

    def _run_trigger_only(self) -> Dict[str, Any]:
        event = self._event(trigger="救命")
        self.assertIsNone(self._run(event))
        return event

    def test_trigger_only_never_l1_and_marked(self) -> None:
        event = self._run_trigger_only()
        # 无转写证据：即使慢路径模型判 real_risk，最高也只能 L2。
        self._finalize("cell-07-bed-01", _review(quote="救命", quote_valid=True))
        rows = self._clue_rows("cell-07-bed-01")
        levels = [int(row["level"]) for row in rows]
        self.assertNotIn(1, levels, "关 ASR 后不得出 L1：%r" % (levels,))
        if rows:
            self.assertTrue(all(level >= 2 for level in levels), levels)
            explain = self._explain("cell-07-bed-01")
            self._assert_marker(explain, "asr", "无转写证据")

    def test_service_status_asr_unavailable(self) -> None:
        status = self.pipe.service_status()
        self.assertIs(status.get("capabilities", {}).get("asr"), False)
        self.assertIn("无转写证据", _reason_text(status.get("degraded_reason")))


class EmotionDisabledTest(_PipelineBase):
    disabled = ("emotion",)

    def test_l1_marks_emotion_off(self) -> None:
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "emotion", "情绪未启用")


class VectorDisabledTest(_PipelineBase):
    disabled = ("vector",)

    def test_l1_marks_vector_off(self) -> None:
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "vector", "黑话未启用")


class KwsDisabledTest(_PipelineBase):
    disabled = ("kws",)

    def test_l1_marks_kws_off(self) -> None:
        # 单关 kws：acoustic 聚合模块仍可用（aed 还开着），但 kws 单证据关闭 + 标记「声学未启用」。
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "kws", "声学未启用")


class AedDisabledTest(_PipelineBase):
    disabled = ("aed",)

    def test_l1_marks_aed_off(self) -> None:
        # 单关 aed：acoustic 聚合模块仍可用（kws 还开着），但 aed 单证据关闭 + 标记「声学未启用」。
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "aed", "声学未启用")


class AcousticAllDisabledTest(_PipelineBase):
    disabled = ("kws", "aed")

    def test_both_off_disables_acoustic_module(self) -> None:
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self._assert_marker(explain, "acoustic", "声学未启用")


class GradingDisabledTest(_PipelineBase):
    disabled = ("grading",)

    def test_run_raises_503_and_stores_transcript_only(self) -> None:
        exc_cls = getattr(pipeline_mod, "GradingUnavailable", None)
        self.assertIsNotNone(exc_cls, "app.pipeline 缺少 GradingUnavailable")
        event = self._event("救命", node="cell-09-bed-02")
        clues_before = self._table_count("clues")
        with self.assertRaises(exc_cls):  # type: ignore[misc]
            self.pipe.run(event)
        # 只存不判：转写已落库，线索不增。
        self.assertGreaterEqual(
            self._table_count("transcripts"), 1,
            "grading 关闭时 run() 前/内仍应把转写落库（只存不判）",
        )
        self.assertEqual(self._table_count("clues"), clues_before)

    def test_exception_status_code_and_code(self) -> None:
        exc_cls = getattr(pipeline_mod, "GradingUnavailable", None)
        self.assertIsNotNone(exc_cls, "app.pipeline 缺少 GradingUnavailable")
        with self.assertRaises(exc_cls) as ctx:  # type: ignore[misc]
            self.pipe.run(self._event("救命", node="cell-09-bed-03"))
        exc = ctx.exception
        self.assertEqual(getattr(exc, "status_code", None), 503)
        self.assertEqual(getattr(exc, "code", None), "E_GRADING_OFFLINE")


class IngestDisabledTest(_PipelineBase):
    disabled = ("ingest",)

    def test_flags_mark_service_unavailable(self) -> None:
        flags = self._flags()
        text = _reason_text(flags.degraded_text()) + " " + _reason_text(flags.card_block())
        self.assertIn("服务不可用", text)
        self.assertFalse(flags.available("ingest"))

    def test_service_status_marks_service_unavailable(self) -> None:
        status = self.pipe.service_status()
        self.assertIn("服务不可用", _reason_text(status))


class AllOptionalDisabledTest(_PipelineBase):
    disabled = ("llm", "asr", "emotion", "vector", "kws", "aed")

    def test_no_crash_and_all_markers(self) -> None:
        # 关 ASR 时 event 自带文本也不再走快通道 L1（合同 §8：无转写证据最高 L2），
        # 只进候选 → 规则-only 慢路径（review=None，调用 LLM 即 AssertionError）。
        self.assertIsNone(self._run(self._event("救命")))
        self._finalize("cell-07-bed-01")
        explain = self._explain("cell-07-bed-01")
        for capability, marker in (
            ("llm", "规则判级（无 LLM）"),
            ("asr", "无转写证据"),
            ("emotion", "情绪未启用"),
            ("vector", "黑话未启用"),
            ("acoustic", "声学未启用"),
        ):
            self._assert_marker(explain, capability, marker)

    def test_flags_all_markers_present(self) -> None:
        flags = self._flags()
        text = _reason_text(flags.degraded_text()) + " " + _reason_text(flags.card_block())
        for marker in (
            "规则判级（无 LLM）",
            "无转写证据",
            "情绪未启用",
            "黑话未启用",
            "声学未启用",
        ):
            self.assertIn(marker, text)


class BaselineAllEnabledTest(_PipelineBase):
    disabled = ()

    def test_fast_l1_keeps_standard_version_v2(self) -> None:
        self._run(self._event("救命"))
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain.get("standard_version"), "v2")
        self.assertIs((explain.get("capabilities") or {}).get("llm"), True)
        self.assertEqual(list(explain.get("degraded_reason") or []), [])

    def test_slow_path_keeps_standard_version_v2(self) -> None:
        self._run(self._event("信不信我弄死你"))
        self._finalize("cell-07-bed-01", _review())
        explain = self._explain("cell-07-bed-01")
        self.assertEqual(explain.get("standard_version"), "v2")
        self.assertIs((explain.get("capabilities") or {}).get("llm"), True)
        self.assertEqual(list(explain.get("degraded_reason") or []), [])

    def test_service_status_baseline(self) -> None:
        status = self.pipe.service_status()
        self.assertEqual(status.get("mode"), "split")
        self.assertFalse(status.get("rules_only"))
        self.assertIs(status.get("capabilities", {}).get("llm"), True)
        self.assertEqual(list(status.get("degraded_reason") or []), [])


class CardMarkerMatrixTest(_PipelineBase):
    """合同 §8 每行卡片标记 + ServiceFlags 派生表核对。"""

    disabled = ()

    def test_contract_card_markers_verbatim(self) -> None:
        markers = getattr(config_mod, "SERVICE_CARD_MARKERS", None)
        self.assertIsNotNone(markers, "app.config 缺少 SERVICE_CARD_MARKERS")
        for service_id, marker in CONTRACT_CARD_MARKERS.items():
            self.assertIn(service_id, markers)
            self.assertEqual(markers[service_id], marker, "SERVICE_CARD_MARKERS[%r] 与合同 §8 不符" % service_id)

    def test_each_service_disabled_derives_flags_and_marker(self) -> None:
        cases = [
            ("llm", "llm", "规则判级（无 LLM）"),
            ("asr", "asr", "无转写证据"),
            ("emotion", "emotion", "情绪未启用"),
            ("vector", "vector", "黑话未启用"),
            ("kws", "kws", "声学未启用"),
            ("aed", "aed", "声学未启用"),
            ("grading", "grading", "只存不判"),
        ]
        for service_id, capability, marker in cases:
            with self.subTest(service=service_id):
                flags = config_mod.resolve_service_flags(
                    self.cfg, mode="split", disabled=[service_id]
                )
                self.assertFalse(flags.available(service_id), "%s 应 unavailable" % service_id)
                self.assertIs(
                    flags.capabilities().get(capability),
                    False,
                    "%s 关闭应使 capabilities[%r] False" % (service_id, capability),
                )
                text = _reason_text(flags.degraded_text()) + " " + _reason_text(flags.card_block())
                self.assertIn(marker, text, "%s 关闭后标记缺失：%r" % (service_id, marker))

    def test_ingest_disabled_all_stop(self) -> None:
        flags = config_mod.resolve_service_flags(self.cfg, mode="split", disabled=["ingest"])
        self.assertFalse(flags.available("ingest"))
        text = _reason_text(flags.degraded_text()) + " " + _reason_text(flags.card_block())
        self.assertIn("服务不可用", text)

    def test_service_flags_api_surface(self) -> None:
        flags = config_mod.resolve_service_flags(self.cfg, mode="split", disabled=[])
        for name in (
            "available", "enabled", "module", "modules", "capabilities",
            "rules_only", "degraded_ids", "degraded_reasons", "degraded_text",
            "card_block", "is_split", "refresh", "to_dict",
        ):
            self.assertTrue(hasattr(flags, name), "ServiceFlags 缺少方法/属性 %s" % name)
        self.assertTrue(flags.available("llm"))
        self.assertFalse(flags.rules_only())
        self.assertTrue(flags.is_split())
        data = flags.to_dict()
        self.assertIsInstance(data, dict)
        self.assertIn("capabilities", data)


if __name__ == "__main__":
    unittest.main()
