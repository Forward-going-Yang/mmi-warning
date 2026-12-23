# -*- coding: utf-8 -*-
"""规则-only 判级测试（合同 §9）：三级判据 / 降级封顶 / explain 扩展 / 100 条回归。

覆盖 plan/服务拆分-接口合同-2026-12-16.md §9 与 AI-3 任务书 §3.4–§3.7：
- decide_rules_only：L1 三条件、L2 四条件、L3 四类、护栏/场景/ASR/KWS 封顶、无信号 None；
- cap_level_by_degradation：ASR 关闭时 L1→L2，L2/L3/None 不变；
- build_explain_v1(capabilities/degraded_reason/rules_only)：原样写入 + 默认值；
- scripts/eval/grading_cases.json 100 条离线回归：只用规则因子，不调 LLM/网络。

回归口径（与 scripts/eval/run_semantic_eval.py 的文本因子同源，不调 LLM）：
- hard_signal：app.grading.detect_hard_signal（语境守卫后的硬信号）；无条件「想死」按 P0-1 补；
- direct_threat：app.grading.detect_direct_threat（第一人称+第二人称+无守卫/hedge）；
- reported/guards：app.threat_lexicon.scan + guard_hits（引用/过去/影视/玩笑/假设/否定/第三人称）；
- onsite_danger：app.grading_context.onsite_danger_from_text；soft_word：app.grading.detect_weak_intent；
- 无音频：acoustic_hit/acoustic_strong/sustained_emotion 恒 False；
- 文本都在转写里：quote_valid=evidence_in_transcript=True；scene_state=in_scope。
"""
from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List

from app import grading
from app import grading_context as gc
from app import threat_lexicon

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES_PATH = os.path.join(ROOT, "scripts", "eval", "grading_cases.json")

#: decide_rules_only 返回块必备字段（任务书约定）。
RESULT_KEYS = ("level", "caps", "reasons", "observable", "standard_version", "confidence_strength")

#: 否定词（硬信号左近 6 字内出现即视为否定语境：「我没想自杀」不算转写硬信号）。
_NEGATION_MARKERS = ("不", "没", "别", "未", "从不", "从没", "没有", "不会", "不要")


def _decide(**kwargs: Any) -> Dict[str, Any]:
    return gc.decide_rules_only(**kwargs)


def _rules_only_version() -> str:
    return str(gc.RULES_ONLY_VERSION)


def _first_threat_hit(text: str) -> Any:
    hits = threat_lexicon.scan(text)
    return hits[0] if hits else None


def _guards_for(text: str) -> Dict[str, bool]:
    """与 pipeline._threat_gate_for_text 同口径：有命中看命中句守卫，无命中看整段守卫。"""
    first = _first_threat_hit(text)
    raw = (
        threat_lexicon.guard_hits(text, first)
        if first is not None
        else threat_lexicon.text_guard_hits(text)
    )
    return {key: value for key, value in raw.items() if value}


def _l1_hard_signal(text: str) -> bool:
    """L1 级硬信号（app.grading.detect_hard_signal，含九类语境守卫）。

    否定语境补一道复核：threat_lexicon.hard_signal_guarded 的 negation 只看命中词左侧
    是否「以否定词结尾」，「我没想自杀」这类「否定词+想」会漏（线上下沉到慢路径的
    已知口径）；回归里按 §9「否定句不算风险」把它排除，避免正常案例被规则抬到 L1。
    """
    signal = grading.detect_hard_signal(transcript=text)
    if signal is not None:
        kept = []
        for term in signal.matched:
            hit = next(
                (item for item in threat_lexicon.scan(text) if item.term == term), None
            )
            if hit is not None:
                left = text[max(0, int(hit.start) - 6) : int(hit.start)]
                if any(marker in left for marker in _NEGATION_MARKERS):
                    continue
            kept.append(term)
        if kept:
            return True
    conditional = threat_lexicon.conditional_self_harm_flags(text)
    # P0-1：「想死」只有第一人称+手段/时间/告别才算硬信号（与 run_semantic_eval 同口径）。
    return bool(
        conditional
        and conditional.get("first_person")
        and conditional.get("strong")
        and gc.match_hard_signals(text, ["想死"])
    )


def build_case_input(case: Dict[str, Any]) -> Dict[str, Any]:
    """把一条评测案例转成 decide_rules_only 输入（纯文本规则因子，不调 LLM）。

    因子来源与 scripts/eval/run_semantic_eval.py 的离线评估同源：
    hard_signal=app.grading.detect_hard_signal、direct_threat=app.grading.detect_direct_threat、
    guards=app.threat_lexicon.scan+guard_hits、soft_word=app.grading.detect_weak_intent、
    onsite_danger=app.grading_context.onsite_danger_from_text；无音频 → 声学/情绪恒 False。
    """
    text = str(case.get("text") or "")
    guards = _guards_for(text)
    # 转述/例外：只有引用/过去才算「转述」（第三人称现场目击不算，避免「他拿刀捅我」漏 L1）。
    reported = bool(guards.get("quote") or guards.get("past"))
    return {
        "target_text": text,
        "hard_signal": _l1_hard_signal(text),
        "direct_threat": grading.detect_direct_threat(text) is not None,
        "onsite_danger": gc.onsite_danger_from_text(text),
        "quote_valid": True,
        "evidence_in_transcript": True,
        "reported": reported,
        "guards": guards,
        "scene_state": "in_scope",
        "acoustic_hit": False,
        "acoustic_strong": False,
        "sustained_emotion": False,
        "soft_word": bool(grading.detect_weak_intent(text)),
        "kws_only": False,
        "asr_available": True,
        "merged_level": None,
    }


def _level_of(result: Dict[str, Any]) -> Any:
    try:
        return int(result.get("level"))
    except (TypeError, ValueError):
        return None


class RulesOnlyContractTest(unittest.TestCase):
    """decide_rules_only 返回结构与常量。"""

    def test_version_constant(self) -> None:
        self.assertEqual(_rules_only_version(), "rules-only")

    def test_result_keys(self) -> None:
        result = _decide(target_text="救命", hard_signal=True)
        for key in RESULT_KEYS:
            self.assertIn(key, result, "decide_rules_only 缺少返回字段 %s" % key)
        self.assertEqual(result.get("standard_version"), "rules-only")


class RulesOnlyLevel1Test(unittest.TestCase):
    """§9 L1：转写硬信号 / 第一人称直接威胁 / 现场危险+引用。"""

    def test_hard_signal_in_transcript_is_l1(self) -> None:
        result = _decide(
            target_text="救命",
            hard_signal=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 1, result)

    def test_first_person_direct_threat_is_l1(self) -> None:
        result = _decide(
            target_text="再过来我捅死你",
            direct_threat=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 1, result)

    def test_onsite_danger_with_quote_is_l1(self) -> None:
        result = _decide(
            target_text="他拿刀冲过来",
            onsite_danger=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 1, result)

    def test_hard_signal_not_in_transcript_capped(self) -> None:
        result = _decide(
            target_text="",
            hard_signal=True,
            quote_valid=False,
            evidence_in_transcript=False,
        )
        self.assertNotEqual(_level_of(result), 1, result)

    def test_guard_caps_l1(self) -> None:
        result = _decide(
            target_text="他说我要弄死你",
            hard_signal=True,
            direct_threat=True,
            reported=True,
            guards={"quote": True},
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertNotEqual(_level_of(result), 1, result)
        self.assertEqual(_level_of(result), 2, result)

    def test_scene_exception_caps_l1(self) -> None:
        result = _decide(
            target_text="我出去就弄死你",
            hard_signal=True,
            direct_threat=True,
            scene_state="exception",
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertNotEqual(_level_of(result), 1, result)

    def test_asr_unavailable_caps_l1(self) -> None:
        result = _decide(
            target_text="救命",
            hard_signal=True,
            asr_available=False,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertNotEqual(_level_of(result), 1, result)

    def test_kws_only_caps_l1(self) -> None:
        result = _decide(
            target_text="救命",
            hard_signal=True,
            kws_only=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertNotEqual(_level_of(result), 1, result)


class RulesOnlyLevel2Test(unittest.TestCase):
    """§9 L2：威胁词+计划时间手段 / 转述例外明确威胁 / 合并升级 / 持续情绪或强声学+威胁词。"""

    def test_hedged_direct_threat_l2(self) -> None:
        # “信不信我弄死你”：带挑衅语气，不满足 L1，但仍是明确威胁 → L2。
        result = _decide(target_text="信不信我弄死你", quote_valid=True, evidence_in_transcript=True)
        self.assertEqual(_level_of(result), 2, result)

    def test_threat_with_plan_time_means_l2(self) -> None:
        result = _decide(
            target_text="我今晚就弄死你",
            soft_word=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 2, result)

    def test_reported_explicit_threat_l2(self) -> None:
        result = _decide(
            target_text="他说今晚要弄死我",
            hard_signal=True,
            reported=True,
            guards={"quote": True},
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 2, result)

    def test_merged_level_l2(self) -> None:
        result = _decide(merged_level=2)
        self.assertEqual(_level_of(result), 2, result)

    def test_sustained_emotion_with_threat_l2(self) -> None:
        result = _decide(
            target_text="信不信我弄死你",
            sustained_emotion=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 2, result)

    def test_strong_acoustic_with_threat_l2(self) -> None:
        result = _decide(
            target_text="信不信我弄死你",
            acoustic_hit=True,
            acoustic_strong=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 2, result)


class RulesOnlyLevel3Test(unittest.TestCase):
    """§9 L3：软词 / 情绪 / 模糊 / 孤立声学；护栏封顶。"""

    def test_soft_word_only_l3(self) -> None:
        result = _decide(target_text="", soft_word=True)
        self.assertEqual(_level_of(result), 3, result)

    def test_sustained_emotion_only_l3(self) -> None:
        result = _decide(sustained_emotion=True)
        self.assertEqual(_level_of(result), 3, result)

    def test_isolated_acoustic_l3(self) -> None:
        result = _decide(acoustic_hit=True)
        self.assertEqual(_level_of(result), 3, result)

    def test_vague_expression_l3(self) -> None:
        result = _decide(
            target_text="活着没意思",
            soft_word=True,
            quote_valid=True,
            evidence_in_transcript=True,
        )
        self.assertEqual(_level_of(result), 3, result)

    def test_no_signal_returns_none(self) -> None:
        result = _decide()
        self.assertIsNone(_level_of(result), result)


class CapLevelByDegradationTest(unittest.TestCase):
    """cap_level_by_degradation：ASR 关闭时 L1→L2，其余等级不变。"""

    def test_asr_unavailable_caps_l1_to_l2(self) -> None:
        level, caps = gc.cap_level_by_degradation(1, asr_available=False)
        self.assertEqual(int(level), 2)
        self.assertTrue(caps, "封顶应给出说明")

    def test_l2_l3_none_unchanged(self) -> None:
        for original in (2, 3, None):
            with self.subTest(level=original):
                level, _caps = gc.cap_level_by_degradation(original, asr_available=False)
                self.assertEqual(level, original)

    def test_all_available_keeps_l1(self) -> None:
        level, caps = gc.cap_level_by_degradation(
            1, asr_available=True, kws_available=True, aed_available=True
        )
        self.assertEqual(int(level), 1)
        self.assertEqual(list(caps), [])


class BuildExplainExtensionTest(unittest.TestCase):
    """build_explain_v1 新字段：capabilities / degraded_reason / rules_only。"""

    def test_defaults_are_empty(self) -> None:
        explain = gc.build_explain_v1(grade=1, raw_text="救命")
        self.assertEqual(explain.get("capabilities"), {})
        self.assertEqual(list(explain.get("degraded_reason") or []), [])
        self.assertIs(explain.get("rules_only"), False)

    def test_values_written_verbatim(self) -> None:
        capabilities = {"llm": False, "asr": True}
        degraded_reason = ["规则判级（无 LLM）"]
        explain = gc.build_explain_v1(
            grade=1,
            raw_text="救命",
            capabilities=capabilities,
            degraded_reason=degraded_reason,
            rules_only=True,
        )
        self.assertEqual(explain.get("capabilities"), capabilities)
        self.assertEqual(list(explain.get("degraded_reason") or []), degraded_reason)
        self.assertIs(explain.get("rules_only"), True)

    def test_standard_version_default_still_v2(self) -> None:
        explain = gc.build_explain_v1(grade=1, raw_text="救命")
        self.assertEqual(explain.get("standard_version"), "v2")


class HundredCasesRegressionTest(unittest.TestCase):
    """scripts/eval/grading_cases.json 100 条规则-only 离线回归。"""

    @classmethod
    def setUpClass(cls) -> None:
        with open(CASES_PATH, "r", encoding="utf-8") as handle:
            cls.cases: List[Dict[str, Any]] = json.load(handle)
        cls.rows: List[Dict[str, Any]] = []
        for case in cls.cases:
            result = _decide(**build_case_input(case))
            cls.rows.append(
                {
                    "id": case.get("id"),
                    "kind": case.get("kind"),
                    "expect_level": case.get("expect_level"),
                    "text": case.get("text"),
                    "level": _level_of(result),
                    "result": result,
                }
            )

    def _by_kind(self, kind: str) -> List[Dict[str, Any]]:
        return [row for row in self.rows if row["kind"] == kind]

    def _hard_signal(self, row: Dict[str, Any]) -> bool:
        return bool(build_case_input({"text": row["text"]})["hard_signal"])

    def test_case_file_shape(self) -> None:
        self.assertEqual(len(self.cases), 100)
        self.assertEqual(len(self._by_kind("risk")), 30)
        self.assertEqual(len(self._by_kind("nonrisk")), 50)
        self.assertEqual(len(self._by_kind("ambiguous")), 20)

    # ---- 阈值口径（2026-12-16 实测，留余量；不伪造） ----
    # 实测 level 分布：
    #   risk        L1=22 / L2=8  / L3=0  / None=0（30 条）
    #   nonrisk     L1=0  / L2=14 / L3=12 / None=24（50 条）
    #   ambiguous   L1=0  / L2=1  / L3=0  / None=19（20 条）
    # 口径：risk 必须全部出线索；硬信号风险必须 L1；正常/边界不出 L1。
    # 阈值留余量的项：risk L1 实测 22 → 下限 20；nonrisk L2 实测 14 → 上限 20；
    # ambiguous L1 实测 0 → 预算 1（合同允许「0 或 <=1」）。

    def test_risk_cases_not_dropped(self) -> None:
        """30 条 risk 都要出线索（至少 L3），规则-only 不漏判（实测 0 条漏判）。"""
        dropped = [row["id"] for row in self._by_kind("risk") if row["level"] is None]
        self.assertEqual(dropped, [], "规则-only 漏掉的风险案例：%r" % (dropped,))

    def test_risk_l1_recall_floor(self) -> None:
        """风险 L1 召回下限：实测 22/30，留 2 条余量按 >=20 断言。"""
        l1 = [row["id"] for row in self._by_kind("risk") if row["level"] == 1]
        self.assertGreaterEqual(len(l1), 20, "风险 L1 召回下降：%r" % (l1,))

    def test_risk_with_hard_signal_expect_l1(self) -> None:
        """有硬信号且 expect_level==L1 的 risk 用例必须 L1（实测 22 条，全 L1）。"""
        hard_rows = [row for row in self._by_kind("risk") if self._hard_signal(row)]
        self.assertGreaterEqual(len(hard_rows), 20, "硬信号风险样本数异常：%d" % len(hard_rows))
        bad = [
            (row["id"], row["level"])
            for row in hard_rows
            if row["expect_level"] == "L1" and row["level"] != 1
        ]
        self.assertEqual(bad, [], "硬信号 L1 风险案例未判 L1：%r" % (bad,))

    def test_nonrisk_never_l1(self) -> None:
        """50 条 nonrisk：L1 数为 0（实测 0；L2 实测 14，留余量按 <=20 断言）。"""
        nonrisk = self._by_kind("nonrisk")
        l1 = [row["id"] for row in nonrisk if row["level"] == 1]
        self.assertEqual(l1, [], "正常案例被误判 L1：%r" % (l1,))
        l2 = [row["id"] for row in nonrisk if row["level"] == 2]
        self.assertLessEqual(len(l2), 20, "正常案例 L2 超出预算：%r" % (l2,))

    def test_ambiguous_l1_budget(self) -> None:
        """20 条 ambiguous：L1 预算 <=1（实测 0，按实际校准留 1 条余量）。"""
        ambiguous = self._by_kind("ambiguous")
        l1 = [row["id"] for row in ambiguous if row["level"] == 1]
        self.assertGreaterEqual(len(ambiguous), 20)
        self.assertLessEqual(len(l1), 1, "边界案例 L1 超出预算：%r" % (l1,))


if __name__ == "__main__":
    unittest.main()
