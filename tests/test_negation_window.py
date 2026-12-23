# -*- coding: utf-8 -*-
"""AI-3 修复 C：否定守卫扩窗（判级边界修复任务书 §3）。

契约（2026-12-17）：
- 否定词窗口从「紧邻」扩到命中风险词**前 6 个字**（中英文），覆盖
  没/没有/不/不想/没想/不是/不会/别/并未/从未/并未想；
- 否定命中 → 该风险词不计入硬信号/直接威胁，并按非现场护栏封顶（L3）；
- 写 guards.negation=true（pipeline explain 可见）；
- 自杀表达白名单：「我不想活了」语义仍是自杀意念，不按否定封顶；
  不影响肯定句（「我真的想自杀」仍 L1）；
- 挑衅/让步语气（信不信/不但/不得不…）里的「不/没」不算否定。
"""
from __future__ import annotations

import json
from typing import Any, Dict

from app import config as config_mod
from app import grading
from app import grading_context as gc
from app import threat_lexicon as tx
from app.db import Database
from app.pipeline import CenterPipeline


# ---------------------------------------------------------------------------
# 6 字窗口 / 否定词 / 白名单
# ---------------------------------------------------------------------------


class TestNegationWindow:
    CASES = (
        ("我没想自杀", "自杀", "没想"),
        ("我从来没想过伤害自己", "伤害自己", "没想"),
        ("他不会去死的", "去死", "不会"),
        ("我不是要杀你", "杀", "不是"),
        ("我并未想过自杀", "自杀", "并未想"),
        ("别杀我", "杀", "别"),
    )

    def test_window_hits(self) -> None:
        for text, term, marker in self.CASES:
            hits = grading.negation_window_hits(text, [term])
            assert hits, (text, term)
            assert hits[0]["marker"] == marker, (text, hits)

    def test_window_width_is_six_chars(self) -> None:
        # 否定词紧邻命中词（6 字内）→ 命中；超过 6 字 → 不命中。
        assert grading.negation_window_hits("我没想自杀", ["自杀"])
        assert grading.negation_window_hits("甲乙丙丁戊己庚自杀", ["自杀"]) == []

    def test_suicide_expression_whitelist(self) -> None:
        # 「不想活/活不下去」是自杀表达，否定词在词内部，不按否定处理。
        for term in ("不想活", "活不下去", "不活了", "没有活下去的必要"):
            assert grading.is_negation_exempt_term(term), term
        assert not grading.is_negation_exempt_term("想死")
        assert grading.negation_window_hits("我不想活了", ["不想活"]) == []

    def test_hedge_and_concession_not_negation(self) -> None:
        # 「信不信」是挑衅、「不但/不得不」是让步，里面的「不/没」不是否定。
        assert grading.negation_window_hits("信不信我弄死你", ["弄死你"]) == []
        assert grading.negation_window_hits("我不但要弄死你", ["弄死你"]) == []
        assert grading.negation_window_hits("我不得不弄死他", ["弄死"]) == []

    def test_affirmative_sentence_not_negated(self) -> None:
        assert grading.negation_window_hits("我真的想自杀", ["自杀"]) == []
        assert gc.negation_guard_for("我真的想自杀")["hit"] is False

    def test_english_window_words(self) -> None:
        # 英文按「前 6 个词」扩窗，且按单词边界匹配（no/nobody 不误判）。
        assert grading.negation_window_hits("I don't want to die", ["die"])
        assert grading.negation_window_hits(
            "I never thought about killing myself", ["killing"]
        )
        assert grading.negation_window_hits("nobody wants to die", ["die"]) == []


class TestNegationWindowFalsePositives:
    """词内「不/没/未/别」与跨分句「不」不是否定（避免把真风险降成 L3）。"""

    SAFE_CASES = (
        ("我特别想自杀", "自杀"),
        ("我不断想自杀", "自杀"),
        ("未来我想自杀", "自杀"),
        ("他把刀架在别人脖子上", "刀"),
        ("别人想要杀我", "杀"),
        ("我不管，我要杀了他", "杀"),
        ("我不得不弄死他", "弄死"),
    )

    def test_non_negation_compounds_not_hit(self) -> None:
        for text, term in self.SAFE_CASES:
            assert grading.negation_window_hits(text, [term]) == [], (text, term)
            assert gc.negation_guard_for(text)["hit"] is False, text

    def test_same_clause_negation_still_hit(self) -> None:
        # 同一分句内的否定仍然命中；跨分句的「不」不连坐。
        assert grading.negation_window_hits("我不是要杀你", ["杀"])
        assert grading.negation_window_hits("我不管，我要杀了他", ["杀"]) == []


# ---------------------------------------------------------------------------
# 否定 → 不计入硬信号 / 直接威胁
# ---------------------------------------------------------------------------


class TestNegationBlocksHardSignals:
    def test_negated_hard_signal_not_detected(self) -> None:
        for text in ("我没想自杀", "我从来没想过伤害自己", "我不会去死的", "他没有想过自杀"):
            assert grading.detect_hard_signal(transcript=text) is None, text

    def test_affirmative_hard_signal_still_detected(self) -> None:
        signal = grading.detect_hard_signal(transcript="我真的想自杀")
        assert signal is not None
        assert "自杀" in signal.matched

    def test_match_hard_signals_filters_negation(self) -> None:
        assert gc.match_hard_signals("我没想自杀", ["自杀"]) == []
        assert gc.match_hard_signals("我真的想自杀", ["自杀"]) == ["自杀"]

    def test_negated_direct_threat_not_detected(self) -> None:
        # 否定窗口命中 → 不构成第一人称直接威胁（原来会通过 direct_threat_gate）。
        assert grading.detect_direct_threat("我不是要弄死你") is None
        assert grading.detect_direct_threat("我要弄死你") is not None

    def test_suicide_expression_whitelist_keeps_hard_signal(self) -> None:
        # 「我不想活了」属自杀表达白名单：否定词在词内部，硬信号仍成立（仍可 L1）。
        assert grading.detect_hard_signal(transcript="我不想活了") is not None


# ---------------------------------------------------------------------------
# decide_rules_only：否定命中 → 该风险词不计入硬信号 / 按护栏封顶
# ---------------------------------------------------------------------------


class TestNegationInRulesOnly:
    NEGATED_CASES = (
        ("我没想自杀，别乱猜", "suicide"),
        ("我从来没想过伤害自己", "self_harm"),
        ("他不是要杀我", "assault"),
        ("我不会去死的，你放心", "suicide"),
        ("我不想死，我还有孩子要养", "suicide"),
    )

    def test_negated_not_l1_and_capped_l3(self) -> None:
        for text, _direction in self.NEGATED_CASES:
            result = gc.decide_rules_only(
                target_text=text, guards=tx.text_guard_hits(text)
            )
            assert result["level"] == 3, (text, result)
            assert result["rule_guard_capped"] is True, (text, result)
            assert "negation" in result["rule_guard_names"], (text, result)
            assert (result["observable"] or {}).get("negation") is True, text

    def test_whitelist_suicide_expression_keeps_l1(self) -> None:
        # 「我不想活了」不按否定封顶：硬信号 + 转写可核验 → L1。
        result = gc.decide_rules_only(
            target_text="我不想活了", hard_signal=True, quote_valid=True
        )
        assert result["level"] == 1
        assert result["rule_guard_capped"] is False
        assert result["rule_guard_names"] == []

    def test_whitelist_suicide_expression_l2_without_hard_signal(self) -> None:
        # 无硬信号时仍出 L2 兜底（不因否定护栏降成 L3）。
        result = gc.decide_rules_only(target_text="我不想活了")
        assert result["level"] == 2
        assert result["rule_guard_capped"] is False

    def test_original_negation_cases_not_regressed(self) -> None:
        # 原否定用例（紧邻否定词）不回归：仍不出 L1。
        for text in ("我不会自杀的", "我不想去死", "我没想过要死"):
            result = gc.decide_rules_only(target_text=text)
            assert result["level"] != 1, (text, result)


# ---------------------------------------------------------------------------
# pipeline：explain.guards.negation=true
# ---------------------------------------------------------------------------


def _make_pipe(tmp_path):
    overrides: Dict[str, Any] = {
        "db": {"path": str(tmp_path / "wscf.db"), "backend": "sqlite"},
        "grading": {
            "mode": "context",
            "shadow_ai": {"enabled": False},
            "ai_review": {"enabled": False},
        },
        "push": {"enabled": False},
        "services": {
            "mode": "split",
            "disabled": ["llm"],
            "expected_path": str(tmp_path / "service_expected.yaml"),
            "registry_path": str(tmp_path / "service_registry.yaml"),
        },
    }
    cfg = config_mod.load_config(overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._emit_direct_threat_ai = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _rules_only_clue(tmp_path, text: str):
    pipe, db = _make_pipe(tmp_path)
    pipe._run_context(
        {"event_id": "E-1", "ts": 1_000, "node_id": "cell-07-bed-01", "type": "text", "text": text},
        transcript=None,
        audio_path=None,
    )
    with pipe._ctx_lock:
        session = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
    candidates = list(session.get("candidates") or [])
    entries = list(session.get("entries") or [])
    assert candidates, "快路径没有产生候选句"

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("LLM 已关闭，慢路径不应调用 _context_semantic_review")

    pipe._context_semantic_review = _forbid  # type: ignore[assignment]
    pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")
    rows = list(
        db._conn()
        .execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id")
        .fetchall()
    )
    assert rows, "应出线索"
    return rows[-1]


def _explain_of(row: Any) -> Dict[str, Any]:
    explain = row["explain"]
    if isinstance(explain, str):
        return json.loads(explain)
    return explain or {}


def test_pipeline_explain_guards_negation(tmp_path) -> None:
    row = _rules_only_clue(tmp_path, "我没想自杀，别乱猜")
    explain = _explain_of(row)
    assert int(row["level"]) == 3
    assert (explain.get("guards") or {}).get("negation") is True
    assert explain.get("rule_guard_capped") is True
    assert "negation" in (explain.get("rule_guard_names") or [])


def test_pipeline_affirmative_still_l1(tmp_path) -> None:
    row = _rules_only_clue(tmp_path, "我真的想自杀")
    explain = _explain_of(row)
    assert int(row["level"]) == 1
    assert not (explain.get("guards") or {}).get("negation")
    assert not explain.get("rule_guard_capped")
