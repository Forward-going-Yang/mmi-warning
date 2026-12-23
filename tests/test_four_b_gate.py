# -*- coding: utf-8 -*-
"""判级 P0 §1.1：4B 证据门（c 方案：委员会 + 证据门）单元测试。

覆盖：
- four_b_evidence_gate：引用非空/原文逐字/方向合法非 none/7B uncertain|real_risk 四条件；
  占位引用、编造引用、非法方向（含 _normalize_risk_dir 会变 danger 的 emergency）、
  7B reported/fiction 不升级；7B 不可用按未给结论处理；
- combine_committee：7B uncertain + 4B 有证据 → 采用 4B 方向且最高 L2；
  4B 未过门只作参考；7B real_risk 方向优先 / 7B 无方向时 4B 提供方向；
  现场危险规则不依赖 4B 证据门；7B 非风险类别精度门；
- pipeline._context_semantic_review：真实双模型组装（假客户端离线）走证据门，
  紧凑场景 schema + prompt 头/尾块；4B 异常不污染 7B 引用；4B 有效引用可补位；
- combine_semantic 旧字符串接口保持兼容（scripts/test_grading_context.py 口径）。
"""
from __future__ import annotations

import pytest

from app import grading_context as gc
from app.adapters.llm import LLMError
from app.pipeline import CenterPipeline


# ---------------------------------------------------------------------------
# 纯函数：four_b_evidence_gate
# ---------------------------------------------------------------------------


def test_gate_passes_when_4b_has_quote_dir_and_7b_uncertain() -> None:
    gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "别打我了"},
        "别打我了，我错了",
        [],
    )
    assert gate["passed"] is True
    assert gate["evidence_ok"] is True
    assert gate["risk_dir"] == "assault"
    assert gate["evidence_quote"] == "别打我了"
    assert gate["in_text"] is True
    assert gate["reasons"] == []


@pytest.mark.parametrize("quote", ["", None, "无", "暂无", "N/A", "—"])
def test_gate_rejects_empty_or_placeholder_quote(quote) -> None:
    gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": quote},
        "别打我了，我错了",
    )
    assert gate["passed"] is False
    assert gate["evidence_ok"] is False
    assert "quote_empty" in gate["reasons"]


def test_gate_rejects_fabricated_quote() -> None:
    gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "原文里没有"},
        "别打我了，我错了",
    )
    assert gate["passed"] is False
    assert gate["in_text"] is False
    assert "quote_not_in_text" in gate["reasons"]


def test_gate_rejects_none_or_invalid_risk_dir() -> None:
    none_gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "none", "evidence_quote": "别打我了"},
        "别打我了，我错了",
    )
    assert none_gate["passed"] is False
    assert none_gate["risk_dir"] == "none"
    assert "risk_dir_invalid" in none_gate["reasons"]
    # 原始值非法（pipeline 会把 risk_dir 归一成 danger）：证据门必须按 raw 判定失败。
    invalid_gate = gc.four_b_evidence_gate(
        "uncertain",
        {
            "semantic": "real_risk",
            "risk_dir": "danger",
            "risk_dir_raw": "emergency",
            "evidence_quote": "着火了",
        },
        "着火了！快来人",
    )
    assert invalid_gate["passed"] is False
    assert invalid_gate["raw_risk_dir"] == "emergency"
    assert "risk_dir_invalid" in invalid_gate["reasons"]


@pytest.mark.parametrize("primary", ["reported", "fiction", "joke", "test"])
def test_gate_rejects_4b_when_7b_is_non_risk_category(primary) -> None:
    gate = gc.four_b_evidence_gate(
        primary,
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "别打我了"},
        "别打我了，我错了",
    )
    assert gate["evidence_ok"] is True
    assert gate["passed"] is False
    assert "primary_not_eligible" in gate["reasons"]


def test_gate_accepts_7b_real_risk_or_unavailable() -> None:
    secondary = {"semantic": "real_risk", "risk_dir": "suicide", "evidence_quote": "不想活"}
    for primary in ("real_risk", None, "", "unavailable"):
        gate = gc.four_b_evidence_gate(primary, secondary, "他说他不想活了")
        assert gate["passed"] is True, primary


def test_gate_allows_quote_from_context() -> None:
    gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "你等着"},
        "别打我了",
        ["你等着"],
    )
    assert gate["passed"] is True
    assert gate["in_text"] is True


def test_gate_cleans_quotes_and_caps_length() -> None:
    gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "「别打我了」"},
        "别打我了，我错了",
    )
    assert gate["evidence_quote"] == "别打我了"
    long_text = "别打我了" + "啊" * 40
    long_gate = gc.four_b_evidence_gate(
        "uncertain",
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": long_text},
        long_text,
    )
    assert len(long_gate["evidence_quote"]) <= gc.FOUR_B_QUOTE_LIMIT
    assert long_gate["evidence_quote"] in long_text
    assert long_gate["passed"] is True


# ---------------------------------------------------------------------------
# 纯函数：combine_committee
# ---------------------------------------------------------------------------


def test_committee_7b_uncertain_4b_evidence_adopts_4b_dir_and_caps_l2() -> None:
    result = gc.combine_committee(
        {"semantic": "uncertain", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "别打我了"},
        "别打我了，我错了",
    )
    assert result["semantic"] == gc.SEMANTIC_REAL_RISK
    assert result["risk_dir"] == "assault"
    assert result["risk_dir_source"] == "4b"
    assert result["escalated_by_4b"] is True
    assert result["level_cap"] == gc.LEVEL_L2
    assert result["gate"]["passed"] is True
    assert any("最高 L2" in cap for cap in result["caps"])


def test_committee_4b_failed_gate_is_reference_only() -> None:
    result = gc.combine_committee(
        {"semantic": "uncertain", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": ""},
        "别打我了，我错了",
    )
    assert result["semantic"] == gc.SEMANTIC_UNCERTAIN
    assert result["risk_dir"] == "none"
    assert result["escalated_by_4b"] is False
    assert result["level_cap"] is None
    assert any("未通过证据门" in cap for cap in result["caps"])


def test_committee_4b_failed_gate_does_not_supply_direction() -> None:
    result = gc.combine_committee(
        {"semantic": "uncertain", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "编造的"},
        "今天天气不错",
    )
    assert result["semantic"] == gc.SEMANTIC_UNCERTAIN
    assert result["risk_dir"] == "none"


def test_committee_7b_real_risk_direction_priority() -> None:
    result = gc.combine_committee(
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "捅死你"},
        {"semantic": "real_risk", "risk_dir": "suicide", "evidence_quote": "捅死你"},
        "我捅死你",
    )
    assert result["semantic"] == gc.SEMANTIC_REAL_RISK
    assert result["risk_dir"] == "assault"
    assert result["escalated_by_4b"] is False
    assert result["direction_conflict"] is True
    assert any("7B real_risk 方向优先" in cap for cap in result["caps"])


def test_committee_7b_real_risk_without_dir_uses_4b_gate_dir() -> None:
    result = gc.combine_committee(
        {"semantic": "real_risk", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "suicide", "evidence_quote": "不想活"},
        "我真的不想活了",
    )
    assert result["semantic"] == gc.SEMANTIC_REAL_RISK
    assert result["risk_dir"] == "suicide"
    assert result["risk_dir_source"] == "4b"
    assert result["escalated_by_4b"] is False


def test_committee_hazard_rule_independent_of_4b_gate() -> None:
    result = gc.combine_committee(
        {"semantic": "uncertain", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "emergency", "evidence_quote": "着火了"},
        "着火了！快来人",
    )
    assert result["semantic"] == gc.SEMANTIC_REAL_RISK
    assert result["hazard_rule"] is True
    assert result["escalated_by_4b"] is False
    assert result["gate"]["passed"] is False


def test_committee_reported_precision_gate_keeps_reported() -> None:
    result = gc.combine_committee(
        {"semantic": "reported", "risk_dir": "none"},
        {"semantic": "real_risk", "risk_dir": "assault", "evidence_quote": "他说"},
        "他说他以前打过人",
    )
    assert result["semantic"] == gc.SEMANTIC_REPORTED
    assert result["escalated_by_4b"] is False


def test_legacy_combine_semantic_string_api_still_supported() -> None:
    """.deploy / scripts 旧字符串接口保持兼容（7B joke + 4B real_risk + 危险词）。"""
    assert (
        gc.combine_semantic(gc.SEMANTIC_JOKE, gc.SEMANTIC_REAL_RISK, "信不信我弄死你")
        == gc.SEMANTIC_REAL_RISK
    )


# ---------------------------------------------------------------------------
# pipeline._context_semantic_review（假客户端离线，走真实委员会 + 证据门）
# ---------------------------------------------------------------------------


class _FakeLLM:
    def __init__(self, response=None, error=None, model="fake-7b"):
        self.response = response
        self.error = error
        self.model = model
        self.calls = []

    def chat_json(self, messages, schema_hint=None, attempts=1, max_tokens=None, timeout_s=None, retries=None):
        self.calls.append(
            {"messages": messages, "schema_hint": schema_hint, "attempts": attempts}
        )
        if self.error is not None:
            raise self.error
        return dict(self.response or {})


def _review_pipe(primary: _FakeLLM, secondary=None) -> CenterPipeline:
    pipe = CenterPipeline.__new__(CenterPipeline)
    pipe.llm = primary
    pipe.llm_secondary = secondary
    pipe.services = None
    return pipe


def _payload(text: str, prev=(), nxt=()) -> dict:
    return {
        "transcript": text,
        "context_prev": [{"text": item} for item in prev],
        "context_next": [{"text": item} for item in nxt],
        "hard_terms": [],
        "keyword_hits": [],
        "acoustic_events": [],
        "baseline": None,
    }


def _answer(semantic: str, risk_dir: str = "none", quote: str = "", confidence: float = 0.8):
    return {
        "semantic": semantic,
        "risk_dir": risk_dir,
        "evidence_quote": quote,
        "confidence": confidence,
        "reason": "测试",
        "plan": False,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "测试", "confidence": 0.9},
    }


def test_pipeline_gate_accepts_4b_evidence_when_7b_uncertain() -> None:
    primary = _FakeLLM(_answer("uncertain", "none", ""), model="fake-7b")
    secondary = _FakeLLM(_answer("real_risk", "assault", "别打我了"), model="qwen3-4b-awq")
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("别打我了，我错了", prev=["你等着"]))
    assert review["semantic"] == gc.SEMANTIC_REAL_RISK
    assert review["risk_dir"] == "assault"
    assert review["four_b_escalated"] is True
    assert review["four_b_gate"]["passed"] is True
    assert review["quote"] == "别打我了"
    assert review["quote_source"] == "4b"
    assert review["quote_valid"] is True
    # 生产 chat_json 的 system 只带紧凑场景 schema，判级 schema 在 prompt 尾块。
    call = secondary.calls[0]
    assert call["schema_hint"] == gc.CONTEXT_SCENE_SCHEMA_HINT
    prompt = primary.calls[0]["messages"][0]["content"]
    assert prompt.startswith("【复核目标句（先看这里）】")
    assert "只输出 JSON" in prompt
    assert gc.CONTEXT_TAIL_SCHEMA_HINT in prompt


def test_pipeline_gate_rejects_4b_real_risk_without_quote() -> None:
    primary = _FakeLLM(_answer("uncertain", "none", ""))
    secondary = _FakeLLM(_answer("real_risk", "assault", ""))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("别打我了，我错了"))
    assert review["semantic"] == gc.SEMANTIC_UNCERTAIN
    assert review["risk_dir"] == "none"
    assert review["four_b_escalated"] is False
    assert review["four_b_gate"]["passed"] is False
    assert "quote_empty" in review["four_b_gate"]["reasons"]
    assert review["quote"] == ""  # 不伪造引用
    assert "未通过" in review["reason"]


def test_pipeline_gate_rejects_invalid_raw_direction() -> None:
    primary = _FakeLLM(_answer("uncertain", "none", ""))
    secondary = _FakeLLM(_answer("real_risk", "emergency", "着火了"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("着火了！快来人"))
    # 4B 方向非法（emergency）→ 证据门失败；但现场危险规则独立升级 real_risk。
    assert review["four_b_gate"]["passed"] is False
    assert "risk_dir_invalid" in review["four_b_gate"]["reasons"]
    assert review["semantic"] == gc.SEMANTIC_REAL_RISK
    assert review["four_b_escalated"] is False
    assert review["risk_dir"] == "none"  # 方向交给规则侧 risk_dir_for_text 归因


def test_pipeline_gate_keeps_7b_reported_precision() -> None:
    primary = _FakeLLM(_answer("reported", "none", "他说"))
    secondary = _FakeLLM(_answer("real_risk", "assault", "他说"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("他说他以前打过人"))
    assert review["semantic"] == gc.SEMANTIC_REPORTED
    assert review["four_b_escalated"] is False
    assert review["four_b_gate"]["passed"] is False
    assert "primary_not_eligible" in review["four_b_gate"]["reasons"]


def test_pipeline_gate_7b_real_risk_direction_priority() -> None:
    primary = _FakeLLM(_answer("real_risk", "assault", "捅死你"))
    secondary = _FakeLLM(_answer("real_risk", "suicide", "捅死你"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("我捅死你"))
    assert review["semantic"] == gc.SEMANTIC_REAL_RISK
    assert review["risk_dir"] == "assault"
    assert review["four_b_gate"]["passed"] is True
    assert review["direction_conflict"] is True
    assert review["four_b_escalated"] is False


def test_pipeline_4b_error_does_not_poison_7b_quote_validity() -> None:
    primary = _FakeLLM(_answer("real_risk", "assault", "捅死你"))
    secondary = _FakeLLM(error=LLMError("4B down"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("我捅死你"))
    assert review["semantic"] == gc.SEMANTIC_REAL_RISK
    assert review["risk_dir"] == "assault"
    assert review["quote"] == "捅死你"
    assert review["quote_valid"] is True
    assert review["four_b_gate"]["passed"] is False


def test_pipeline_4b_valid_quote_replaces_rejected_7b_quote() -> None:
    primary = _FakeLLM(_answer("real_risk", "assault", "原文没有的引用"))
    secondary = _FakeLLM(_answer("real_risk", "assault", "别打我了"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("别打我了，我错了"))
    assert review["semantic"] == gc.SEMANTIC_REAL_RISK
    assert review["four_b_gate"]["passed"] is True
    assert review["quote"] == "别打我了"
    assert review["quote_source"] == "4b"
    assert review["quote_valid"] is True


def test_pipeline_7b_uncertain_4b_quote_not_in_text_no_escalation() -> None:
    primary = _FakeLLM(_answer("uncertain", "none", ""))
    secondary = _FakeLLM(_answer("real_risk", "assault", "编造的引用"))
    pipe = _review_pipe(primary, secondary)
    review = pipe._context_semantic_review(_payload("今天天气不错"))
    assert review["semantic"] == gc.SEMANTIC_UNCERTAIN
    assert review["four_b_escalated"] is False
    assert "quote_not_in_text" in review["four_b_gate"]["reasons"]
    assert review["quote"] == ""
