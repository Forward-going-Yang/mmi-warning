# -*- coding: utf-8 -*-
"""判级口径统一 A（2026-12-18）：四条路径一致性验证。

合同（总计划 §1.2）：同一 text + context + evidence，在以下四条路径结果必须一致：
  1) 文本注入（/v1/ingest，event.text）
  2) 音频（/v1/audio，中心 ASR 假桩返回同一 text）
  3) 规则-only（LLM 关闭）
  4) legacy（services.mode=legacy，同一条 context 链路）
断言 level / risk_dirs[0] / reason_standard / evidence_quote 相同；
explain.policy_version 全量存在且等于 grading_decision.POLICY_VERSION；
允许差异仅限 standard_version / degraded_reason（规则-only 降级标记）。
"""
from __future__ import annotations

import itertools
import json
from typing import Any, Dict, List, Optional

import pytest

from app import config as config_mod
from app import grading_context as gc
from app import grading_decision as gd
from app.db import Database
from app.pipeline import CenterPipeline

_COUNTER = itertools.count()


class _FakeASR:
    """音频路径假 ASR：返回与文本路径完全相同的转写（离线、确定性）。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def transcribe(self, audio_path: Optional[str] = None) -> Dict[str, Any]:
        self.calls += 1
        return {"text": self.text}


def _make_pipe(
    tmp_path: Any,
    *,
    disabled: tuple = (),
    services_mode: str = "split",
    extra_grading: Optional[Dict[str, Any]] = None,
):
    """建一条离线 center pipeline（sqlite 临时库，不联网、不调真实 LLM/ASR）。"""
    root = tmp_path / ("pipe-%d" % next(_COUNTER))
    root.mkdir(parents=True, exist_ok=True)
    grading_overrides: Dict[str, Any] = {
        "mode": "context",
        "shadow_ai": {"enabled": False},
        "ai_review": {"enabled": False},
    }
    grading_overrides.update(extra_grading or {})
    cfg = config_mod.load_config(
        overrides={
            "db": {"path": str(root / "wscf.db"), "backend": "sqlite"},
            "grading": grading_overrides,
            "push": {"enabled": False},
            "services": {
                "mode": services_mode,
                "disabled": list(disabled),
                "expected_path": str(root / "service_expected.yaml"),
                "registry_path": str(root / "service_registry.yaml"),
            },
        }
    )
    db = Database(path=cfg.db.path, backend="sqlite")
    pipe = CenterPipeline(cfg, db)
    # 不跑慢路径定时器：测试里显式调用 _finalize_candidate。
    pipe._schedule_context_finalize = lambda *args, **kwargs: None  # type: ignore[assignment]
    return pipe, db


def _event(
    text: Optional[str],
    ts: int = 1_000,
    *,
    node: str = "cell-07-bed-01",
    audio: bool = False,
) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "event_id": "E-%s-%s" % (node, ts),
        "ts": ts,
        "node_id": node,
        "type": "audio" if audio else "text",
        "aed": [],
        "kws": [],
    }
    if text is not None:
        event["text"] = text
    if audio:
        event["audio"] = {"clip_ref": "clip.wav"}
    return event


_REVIEW_TEMPLATE: Dict[str, Any] = {
    "available": True,
    "semantic": "real_risk",
    "risk_dir": "suicide",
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


def _review(**overrides: Any) -> Dict[str, Any]:
    review = dict(_REVIEW_TEMPLATE)
    review.update(overrides)
    return review


def _last_clue(db: Database) -> Optional[Dict[str, Any]]:
    row = db._conn().execute(
        "SELECT clue_id, level, risk_dir, explain FROM clues ORDER BY clue_id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row is not None else None


def _explain_of(clue: Dict[str, Any]) -> Dict[str, Any]:
    explain = clue.get("explain")
    if isinstance(explain, str):
        return json.loads(explain)
    return dict(explain or {})


def _finalize(pipe: CenterPipeline, db: Database, review: Optional[Dict[str, Any]], session: str = "cell-07-bed-01"):
    """跑慢路径单条判级；review=None 时要求 LLM 关闭（调用即失败）。"""
    if review is None:

        def _forbid(payload: Dict[str, Any]) -> Dict[str, Any]:
            raise AssertionError("LLM 已关闭，慢路径不应调用 _context_semantic_review")

        pipe._context_semantic_review = _forbid  # type: ignore[assignment]
    else:
        pipe._context_semantic_review = (  # type: ignore[assignment]
            lambda payload: dict(review)
        )
    with pipe._ctx_lock:
        data = dict(pipe._ctx_sessions.get(session) or {})
    candidates = list(data.get("candidates") or [])
    entries = list(data.get("entries") or [])
    if candidates:
        pipe._finalize_candidate(session, candidates[-1], entries, [], 0, "")
    return _last_clue(db)


def _run_text(tmp_path: Any, text: str, review: Optional[Dict[str, Any]]):
    pipe, db = _make_pipe(tmp_path)
    immediate = pipe._run_context(_event(text), transcript=None, audio_path=None)
    if immediate is not None:
        return immediate
    return _finalize(pipe, db, review)


def _run_audio(tmp_path: Any, text: str, review: Optional[Dict[str, Any]]):
    pipe, db = _make_pipe(tmp_path)
    pipe.asr = _FakeASR(text)
    immediate = pipe._run_context(
        _event(None, audio=True), transcript=None, audio_path=str(tmp_path / "clip.wav")
    )
    if immediate is not None:
        return immediate
    return _finalize(pipe, db, review)


def _run_rules_only(tmp_path: Any, text: str):
    pipe, db = _make_pipe(tmp_path, disabled=("llm",))
    immediate = pipe._run_context(_event(text), transcript=None, audio_path=None)
    if immediate is not None:
        return immediate
    return _finalize(pipe, db, None)


def _run_legacy(tmp_path: Any, text: str, review: Optional[Dict[str, Any]]):
    pipe, db = _make_pipe(tmp_path, services_mode="legacy")
    immediate = pipe._run_context(_event(text), transcript=None, audio_path=None)
    if immediate is not None:
        return immediate
    return _finalize(pipe, db, review)


def _four_elements(clue: Dict[str, Any]) -> Dict[str, Any]:
    """四要素（主方向取 risk_dirs[0]，与 core.clues.risk_dir 对齐校验）。"""
    explain = _explain_of(clue)
    dirs = list(explain.get("risk_dirs") or [])
    return {
        "level": int(clue.get("level") or 0),
        "risk_dir": str(clue.get("risk_dir") or ""),
        "risk_dirs_first": str(dirs[0]) if dirs else "",
        "reason_standard": str(explain.get("reason_standard") or ""),
        "evidence_quote": str(explain.get("evidence_quote") or ""),
        "policy_version": str(explain.get("policy_version") or ""),
    }


#: 四类样例 + 四路径真实运行得到的期望四要素（与任务书「L1 硬信号 / L2 单路 / L3 / 转述」对应）。
CASES = [
    (
        "L1-hard-signal",
        "救命",
        None,
        {"level": 1, "risk_dir": "danger", "reason_standard": "现场危险事件", "evidence_quote": "救命"},
    ),
    (
        "L2-single-route",
        "信不信我弄死你",
        _review(risk_dir="assault", quote="弄死你"),
        {"level": 2, "risk_dir": "assault", "reason_standard": "第一人称/现场直接人身威胁", "evidence_quote": "弄死你"},
    ),
    (
        "L3-normal",
        "我想死",
        _review(risk_dir="suicide", quote="想死"),
        {"level": 3, "risk_dir": "suicide", "reason_standard": "明确自我伤害意图", "evidence_quote": "想死"},
    ),
    (
        "reported",
        "他想死",
        _review(semantic="reported", risk_dir="suicide", quote="想死"),
        {"level": 2, "risk_dir": "suicide", "reason_standard": "明确自我伤害意图", "evidence_quote": "想死"},
    ),
]


@pytest.mark.parametrize("name,text,review,expected", CASES, ids=[case[0] for case in CASES])
def test_four_paths_same_four_elements(tmp_path, name, text, review, expected) -> None:
    """同一 text+evidence 走文本/音频/规则-only/legacy，四要素完全一致。"""
    clues = {
        "text": _run_text(tmp_path, text, review),
        "audio": _run_audio(tmp_path, text, review),
        "rules_only": _run_rules_only(tmp_path, text),
        "legacy": _run_legacy(tmp_path, text, review),
    }
    for path, clue in clues.items():
        assert clue is not None, "%s 路径未出线索：%s" % (path, name)
    base = _four_elements(clues["text"])
    for path in ("audio", "rules_only", "legacy"):
        current = _four_elements(clues[path])
        assert current == base, "%s 路径四要素不一致：%r != %r" % (path, current, base)
    # 四要素真实值（不是只比较相等）
    assert base["level"] == expected["level"], base
    assert base["risk_dir"] == expected["risk_dir"], base
    assert base["risk_dirs_first"] == base["risk_dir"], base
    assert base["reason_standard"] == expected["reason_standard"], base
    assert base["evidence_quote"] == expected["evidence_quote"], base
    # 口径版本全量写入（任务书 A §4）
    assert base["policy_version"] == gd.POLICY_VERSION, base


@pytest.mark.parametrize("name,text,review,expected", CASES, ids=[case[0] for case in CASES])
def test_policy_version_on_every_clue_output(tmp_path, name, text, review, expected) -> None:
    """所有 context 线索出口（含规则-only/legacy）explain.policy_version 全量存在。"""
    clues = [
        ("text", _run_text(tmp_path, text, review)),
        ("audio", _run_audio(tmp_path, text, review)),
        ("rules_only", _run_rules_only(tmp_path, text)),
        ("legacy", _run_legacy(tmp_path, text, review)),
    ]
    for path, clue in clues:
        assert clue is not None, (name, path)
        explain = _explain_of(clue)
        assert explain.get("policy_version") == gd.POLICY_VERSION, (name, path, explain.get("policy_version"))
        assert explain.get("evidence_quote", None) is not None, (name, path)
        assert explain.get("reason_standard"), (name, path)
        assert isinstance(explain.get("risk_dirs"), list) and explain["risk_dirs"], (name, path)


def test_rules_only_allowed_difference_is_degradation_only(tmp_path) -> None:
    """允许差异仅限降级标记：规则-only 的 standard_version/degraded_reason，四要素仍相同。"""
    text = "信不信我弄死你"
    review = _review(risk_dir="assault", quote="弄死你")
    normal = _run_text(tmp_path, text, review)
    rules = _run_rules_only(tmp_path, text)
    assert normal is not None and rules is not None
    normal_explain = _explain_of(normal)
    rules_explain = _explain_of(rules)
    assert normal_explain.get("standard_version") == "v2"
    assert rules_explain.get("standard_version") == "rules-only"
    assert any("规则判级" in item for item in (rules_explain.get("degraded_reason") or []))
    assert _four_elements(normal) == _four_elements(rules)


def test_explain_policy_version_sample(tmp_path) -> None:
    """抽样：explain.policy_version / evidence_quote / reason_standard 真实落库值。"""
    clue = _run_text(tmp_path, "救命", None)
    assert clue is not None
    explain = _explain_of(clue)
    assert explain["policy_version"] == gd.POLICY_VERSION
    assert explain["evidence_quote"] == "救命"
    assert explain["reason_standard"] == "现场危险事件"
    print(
        "POLICY_VERSION_SAMPLE",
        json.dumps(
            {
                "clue_id": clue.get("clue_id"),
                "level": clue.get("level"),
                "risk_dir": clue.get("risk_dir"),
                "risk_dirs": explain.get("risk_dirs"),
                "reason_standard": explain.get("reason_standard"),
                "evidence_quote": explain.get("evidence_quote"),
                "policy_version": explain.get("policy_version"),
            },
            ensure_ascii=False,
        ),
    )


class _FakeModel:
    """离线模型桩：返回固定 review JSON，记录调用。"""

    def __init__(self, answer: Dict[str, Any], model: str) -> None:
        self.answer = answer
        self.model = model
        self.calls = []

    def chat_json(self, messages, schema_hint=None, attempts=1, max_tokens=None, timeout_s=None, retries=None):
        self.calls.append({"messages": messages, "schema_hint": schema_hint})
        return dict(self.answer)


def _model_answer(semantic: str, risk_dir: str = "none", quote: str = "") -> Dict[str, Any]:
    return {
        "semantic": semantic,
        "risk_dir": risk_dir,
        "evidence_quote": quote,
        "confidence": 0.8,
        "reason": "复核",
        "plan": False,
        "scene": {"state": "in_scope", "kind": "cell", "reason": "监室", "confidence": 0.9},
    }


def _finalize_with_models(
    pipe: CenterPipeline, db: Database, text: str
) -> Optional[Dict[str, Any]]:
    """不替换 _context_semantic_review：用假 7B/4B 客户端走真实委员会+证据门。"""
    immediate = pipe._run_context(_event(text), transcript=None, audio_path=None)
    if immediate is None:
        with pipe._ctx_lock:
            data = dict(pipe._ctx_sessions.get("cell-07-bed-01") or {})
        candidates = list(data.get("candidates") or [])
        entries = list(data.get("entries") or [])
        if candidates:
            pipe._finalize_candidate("cell-07-bed-01", candidates[-1], entries, [], 0, "")
    return _last_clue(db)


def test_p0_4b_gate_e2e_adopts_4b_direction_l2(tmp_path) -> None:
    """P0 §1.1：7B uncertain + 4B real_risk 引用/方向齐全 → real_risk + 4B 方向 + 最高 L2。"""
    pipe, db = _make_pipe(tmp_path)
    pipe.llm = _FakeModel(_model_answer("uncertain", "none", ""), "fake-7b")
    pipe.llm_secondary = _FakeModel(
        _model_answer("real_risk", "assault", "别打我了"), "qwen3-4b-awq"
    )
    clue = _finalize_with_models(pipe, db, "别打我了，我错了")
    assert clue is not None
    explain = _explain_of(clue)
    assert int(clue["level"]) == 2
    assert clue["risk_dir"] == "assault"
    assert explain["semantic"]["label"] == "real_risk"
    assert explain["committee"]["evidence_gate"]["passed"] is True
    assert explain["committee"]["escalated_by_4b"] is True
    assert explain["level_capped_reason"] is None
    assert explain["policy_version"] == gd.POLICY_VERSION
    # 生产 system 仅带紧凑场景 schema；判级 schema 在 prompt 尾块。
    assert pipe.llm.calls[0]["schema_hint"] == gc.CONTEXT_SCENE_SCHEMA_HINT
    prompt = pipe.llm.calls[0]["messages"][0]["content"]
    assert "只输出 JSON" in prompt and "复核目标句" in prompt


def test_p0_4b_unquoted_never_upgrades_to_l12(tmp_path) -> None:
    pipe, db = _make_pipe(tmp_path)
    pipe.llm = _FakeModel(_model_answer("uncertain", "none", ""), "fake-7b")
    pipe.llm_secondary = _FakeModel(
        _model_answer("real_risk", "assault", ""), "qwen3-4b-awq"
    )
    clue = _finalize_with_models(pipe, db, "别打我了，我错了")
    if clue is not None:
        explain = _explain_of(clue)
        assert int(clue["level"]) == 3
        assert clue["risk_dir"] == "none"
        assert explain["committee"]["evidence_gate"]["passed"] is False
        assert explain["committee"]["escalated_by_4b"] is False
        assert explain["level_capped_reason"] is None


def test_p0_no_risk_dir_slow_path_caps_l3_with_reason(tmp_path) -> None:
    """P0 §1.2：reported 无方向原 L2 → 封顶 L3 + explain.level_capped_reason=no_risk_dir。"""
    review = _review(
        semantic="reported",
        risk_dir="none",
        quote="队长说上个月",
        quote_valid=True,
    )
    clue = _run_text(tmp_path, "队长说上个月有人打架被记过", review)
    assert clue is not None
    explore = _explain_of(clue)
    assert int(clue["level"]) == 3
    assert clue["risk_dir"] == "none"
    assert explore["level_capped_reason"] == "no_risk_dir"
    assert explore["risk_dirs"] == ["none"]
    assert explore["consistency"] == "ok"
    assert explore["policy_version"] == gd.POLICY_VERSION


def test_p0_fast_hard_signal_without_direction_gets_concrete_l1(tmp_path) -> None:
    """P0 §1.2 例外：硬信号「约死」无规则方向 → 归因 suicide，L1 且 risk_dir 非 none。"""
    pipe, db = _make_pipe(tmp_path)
    immediate = pipe._run_context(_event("约死"), transcript=None, audio_path=None)
    assert immediate is not None
    clue = _last_clue(db)
    assert clue is not None
    assert int(clue["level"]) == 1
    assert clue["risk_dir"] == "suicide"
    explore = _explain_of(clue)
    assert explore["level_capped_reason"] is None
    assert explore["evidence_quote"] == "约死"


if __name__ == "__main__":
    import unittest

    unittest.main()
