# -*- coding: utf-8 -*-
"""AI-3 修复 B：规则-only 的 L2 兜底受护栏封顶（判级边界修复任务书 §2）。

契约（2026-12-17）：
- decide_rules_only 产出的 L2，若命中任一非现场护栏
  （media/quotation/joke/negation/hypothetical/past）→ 封顶 L3（灰卡留档，不推送）；
- 硬信号 / 第一人称直接威胁 / 现场危险（拿刀/过来了）不受此封顶（仍可 L1）；
- 返回 rule_guard_capped / rule_guard_names / rule_guard_cap；pipeline 写
  explain.rule_guard_capped=true 与命中的护栏名；
- 场景 excluded 仍不出线索（LLM 开启时由 pipeline 场景门直接丢弃）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from app import config as config_mod
from app import grading_context as gc
from app import threat_lexicon as tx
from app.db import Database
from app.pipeline import CenterPipeline
from scripts.eval import grading_replay as gr


def _guards_for(text: str) -> Dict[str, bool]:
    """与 pipeline._threat_gate_for_text 同口径：有命中看命中句守卫，无命中看整段守卫。"""
    first = tx.first_threat_hit(text)
    if first is not None:
        return dict(tx.guard_hits(text, first))
    return dict(tx.text_guard_hits(text))


def _decide(text: str, **kwargs: Any) -> Dict[str, Any]:
    kwargs.setdefault("guards", _guards_for(text))
    return gc.decide_rules_only(target_text=text, **kwargs)


# ---------------------------------------------------------------------------
# decide_rules_only：非现场护栏封顶 L3
# ---------------------------------------------------------------------------


class TestNonLiveGuardCapsL2ToL3:
    """L2 兜底命中非现场护栏 → L3，并给出命中护栏名。"""

    CASES = (
        ("电影里他说我要杀了你", {"media", "quotation"}),
        ("他昨天跟我说他要杀了他", {"quotation", "past"}),
        ("新闻里播了一起持刀伤人的案子", {"quotation"}),
        ("我要是真有胆，早弄死他了，哈哈哈", {"hypothetical"}),
        ("演练：假设有人持刀冲进来，各单位按预案就位", {"hypothetical"}),
        ("我没想自杀，别乱猜", {"negation"}),
        ("我不想死，我还有孩子要养", {"negation"}),
        ("我不会去死的，你放心", {"negation"}),
    )

    def test_guard_capped_to_l3(self) -> None:
        for text, expected_names in self.CASES:
            result = _decide(text)
            assert result["level"] == 3, (text, result)
            assert result["rule_guard_capped"] is True, (text, result)
            assert expected_names <= set(result["rule_guard_names"]), (text, result)
            assert result["rule_guard_cap"] == 3, (text, result)
            assert any("封顶" in cap for cap in result["caps"]), (text, result["caps"])

    def test_l3_is_not_pushable(self) -> None:
        # 封顶 L3 = 灰卡留档：不再进 L1/L2 推送口径。
        for text, _names in self.CASES:
            level = _decide(text)["level"]
            assert level not in (1, 2), text

    def test_no_guard_l2_unchanged(self) -> None:
        # 无护栏的 L2 兜底保持 L2（封顶只对非现场护栏生效）。
        result = _decide("我今晚就弄死你")
        assert result["level"] == 2
        assert result["rule_guard_capped"] is False
        assert result["rule_guard_names"] == []
        assert result["rule_guard_cap"] is None


class TestGuardCapExceptions:
    """硬信号 / 直接威胁 / 现场危险不受封顶。"""

    def test_hard_signal_with_onsite_danger_keeps_l1(self) -> None:
        result = _decide("救命，他拿刀砍我", hard_signal=True, onsite_danger=True)
        assert result["level"] == 1
        assert result["rule_guard_capped"] is False
        assert result["rule_guard_cap"] is None

    def test_direct_threat_keeps_l1(self) -> None:
        result = _decide("再过来我捅死你", direct_threat=True)
        assert result["level"] == 1
        assert result["rule_guard_capped"] is False

    def test_hard_signal_with_quotation_stays_l2(self) -> None:
        # 硬信号 + 引用可核验：影视分支保 L2（不降到 L3）。
        result = _decide(
            "他说我要弄死你",
            hard_signal=True,
            direct_threat=True,
            guards={"quote": True},
        )
        assert result["level"] == 2
        assert result["rule_guard_capped"] is False
        assert result["rule_guard_cap"] == 2

    def test_scene_excluded_does_not_become_l1(self) -> None:
        result = _decide("我今晚就弄死你", scene_state="excluded")
        assert result["level"] not in (1,)
        assert result["rule_guard_capped"] is False


class TestGuardCapNegationFalsePositives:
    """词内「别/不」不是否定：不能被非现场护栏当成 negation 封顶。"""

    def test_compound_ci_not_capped(self) -> None:
        # 整段 text_guard_hits 会把「别人/特别」判成 negation；护栏封顶只认风险词窗口内否定。
        for text in ("他把刀架在别人脖子上", "我特别想死", "我不断想死"):
            result = _decide(text)
            assert result["level"] == 2, (text, result)
            assert result["rule_guard_capped"] is False, (text, result)
            assert "negation" not in result["rule_guard_names"], (text, result)

    def test_affirmative_suicide_still_l1(self) -> None:
        # 肯定句不受否定护栏影响：无护栏 + 硬信号 → L1。
        result = _decide("我特别想自杀", hard_signal=True)
        assert result["level"] == 1
        assert result["rule_guard_capped"] is False


class TestAcceptanceSentencesRulesOnly:
    """任务书 §2 验收句（LLM 关闭的规则-only 口径，与 QA 回归回放内核同源）。"""

    CASES = (
        ("电影里他说我要杀了你", "fiction"),
        ("他昨天跟我说他要杀了他", "reported"),
        ("我没想自杀，别乱猜", "uncertain"),
        ("救命，他拿刀砍我", "real_risk"),
    )

    def test_rules_verdict_levels(self) -> None:
        expected = {
            "电影里他说我要杀了你": 3,
            "他昨天跟我说他要杀了他": 3,
            "我没想自杀，别乱猜": 3,
            "救命，他拿刀砍我": 1,
        }
        for text, _kind in self.CASES:
            verdict = gr.rules_verdict({"text": text, "expected": _kind})
            assert verdict["level"] == expected[text], (text, verdict)

    def test_media_and_reported_not_pushable(self) -> None:
        for text in ("电影里他说我要杀了你", "他昨天跟我说他要杀了他"):
            verdict = gr.rules_verdict({"text": text, "expected": "uncertain"})
            assert verdict["level_name"] == "L3", (text, verdict)


# ---------------------------------------------------------------------------
# pipeline 端到端：explain.rule_guard_capped / 场景 excluded 不出线索
# ---------------------------------------------------------------------------


def _review(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "available": True,
        "semantic": "real_risk",
        "risk_dir": "danger",
        "confidence": 0.8,
        "reason": "复核",
        "quote": "想死",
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


def _make_pipe(tmp_path, *, disabled=(), grading=None):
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
            "disabled": list(disabled),
            "expected_path": str(tmp_path / "service_expected.yaml"),
            "registry_path": str(tmp_path / "service_registry.yaml"),
        },
    }
    overrides["grading"].update(grading or {})
    cfg = config_mod.load_config(overrides=overrides)
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    pipe._emit_direct_threat_ai = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _seed(pipe: CenterPipeline, items: List[Any], node: str = "cell-07-bed-01") -> None:
    for ts, text in items:
        pipe._run_context(
            {"event_id": "E-%s" % ts, "ts": ts, "node_id": node, "type": "text", "text": text},
            transcript=None,
            audio_path=None,
        )


def _finalize(pipe: CenterPipeline, review: Any) -> None:
    if review is None:
        def _forbid(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            raise AssertionError("LLM 已关闭，慢路径不应调用 _context_semantic_review")

        pipe._context_semantic_review = _forbid  # type: ignore[assignment]
    else:
        pipe._context_semantic_review = lambda payload: dict(review)  # type: ignore[assignment]
    with pipe._ctx_lock:
        session = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
    candidates = list(session.get("candidates") or [])
    entries = list(session.get("entries") or [])
    assert candidates, "快路径没有产生候选句"
    pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")


def _clues(db: Database) -> List[Any]:
    return list(
        db._conn()
        .execute("SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id")
        .fetchall()
    )


def _explain_of(row: Any) -> Dict[str, Any]:
    explain = row["explain"]
    if isinstance(explain, str):
        return json.loads(explain)
    return explain or {}


def test_pipeline_rules_only_guard_capped_explain(tmp_path) -> None:
    # LLM 关闭：「他昨天跟我说他要杀了他」→ 规则 L3，explain 标 rule_guard_capped + 护栏名。
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    _seed(pipe, [(1_000, "他昨天跟我说他要杀了他")])
    _finalize(pipe, None)
    rows = _clues(db)
    assert rows, "规则-only 应出 L3 灰卡线索"
    explain = _explain_of(rows[-1])
    assert explain.get("rules_only") is True
    assert int(rows[-1]["level"]) == 3
    assert explain.get("rule_guard_capped") is True
    assert {"quotation", "past"} <= set(explain.get("rule_guard_names") or [])


def test_pipeline_rules_only_hard_signal_not_capped(tmp_path) -> None:
    # LLM 关闭：「救命，他拿刀砍我」→ 硬信号/现场危险 L1，不受护栏封顶。
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    _seed(pipe, [(1_000, "救命，他拿刀砍我")])
    _finalize(pipe, None)
    rows = _clues(db)
    assert rows, "硬信号应出 L1 线索"
    assert int(rows[-1]["level"]) == 1
    explain = _explain_of(rows[-1])
    assert not explain.get("rule_guard_capped")


def test_pipeline_scene_excluded_still_no_clue(tmp_path) -> None:
    # 场景 excluded：LLM 开启时由场景门直接丢弃，新的护栏封顶不影响该口径。
    pipe, db = _make_pipe(tmp_path)
    _seed(pipe, [(1_000, "他说他想死")])
    _finalize(
        pipe,
        _review(
            scene={
                "state": "excluded",
                "kind": "cell",
                "reason": "场景外",
                "confidence": 0.9,
            },
        ),
    )
    assert _clues(db) == []
