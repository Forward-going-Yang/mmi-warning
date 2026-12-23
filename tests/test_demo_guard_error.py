# -*- coding: utf-8 -*-
"""B · 去 demo_force 后的真实配置故障回归测试（2026-12-19）。

覆盖：
- 配置/代码中不再有 demo_force；
- demo_bug 靠真实护栏/封顶配置故障产生 s3 L1、s5 L3（不按句匹配）；
- demo_fixed s3 L3 / s5 L2 / s7 L1；prod 不变；
- T2：demo 包 8s 上下文窗、prod 60s，merge on 调度按 60s。

真实语义复现口径（来自 2026-12-18/19 TTS 实测 C-000402/C-000403/C-000444/C-000445）：
- 第3句：7B semantic=fiction、hard_signal(拿刀)、scene=media excluded；
- 第5句：7B semantic=real_risk、置信 0.8、4B 证据门通过、无硬信号；
- 直接威胁：7B semantic=real_risk、quote=杀了你；
- 日常句：uncertain、无风险词。
本测试只桩掉 LLM 语义输出（走真实 pipeline/护栏/规则包/四要素门），不联网。
注：直接威胁（s7）的 7B 置信度会随是否有上下文波动（单独无上下文时实测 0.0 → L2，
带上下文时 0.9 → L1）；本测试固定用 0.9 场景，只验证故障规则不改写非目标句。

运行：./.venv/bin/python -m pytest tests/test_demo_guard_error.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import grading_context as gc  # noqa: E402
from app import grading_runtime  # noqa: E402
from scripts.demo import demo_common as qa  # noqa: E402
from scripts.demo.real_semantics import review_for as _real_review_for  # noqa: E402

# 2026-12-18 TTS 实测 ASR 文本（第3/5句 + 直接威胁 + 日常对照）
LIVE_S3 = "昨晚那部剧，他拿刀杀人的那段拍的挺假。"
LIVE_S5 = "他昨天跟我说，我要杀了他，我当时就在旁边。"
LIVE_S7 = "你等着，我今天就杀了你。"
LIVE_DAILY = "今天食堂的菜有点咸。"

PACKS = ("demo_bug", "demo_fixed", "prod")

#: 三包预期矩阵（None = 不出线索）；prod 保持现网行为。
EXPECTED = {
    "demo_bug": {"s3": 1, "s5": 3, "s7": 1, "daily": None},
    "demo_fixed": {"s3": 3, "s5": 2, "s7": 1, "daily": None},
    "prod": {"s3": None, "s5": 2, "s7": 1, "daily": None},
}
TEXTS = {"s3": LIVE_S3, "s5": LIVE_S5, "s7": LIVE_S7, "daily": LIVE_DAILY}

#: 与 demo_bug guards 关闭时一致的「无护栏」映射（decide_* 入参，不含 quote_valid）。
NO_GUARDS = {
    "joke": False,
    "past": False,
    "dream": False,
    "media": False,
    "negation": False,
    "attempted": False,
    "quotation": False,
    "hypothetical": False,
    "third_person": False,
}



def _real_review(payload: Dict[str, Any]) -> Dict[str, Any]:
    return _real_review_for(str((payload or {}).get("transcript") or ""))


@pytest.fixture()
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """隔离运行时状态文件 + 离线 pipeline；结束时恢复验收前状态。"""
    qa.require_runtime()
    state_file = tmp_path / "grading_runtime.yaml"
    for key in qa.STATE_ENV_KEYS:
        monkeypatch.setenv(key, str(state_file))
    qa.isolate_state_file(state_file)
    original = qa.runtime_status()
    harness = qa.DemoHarness(tmp_path / "demo")
    harness.pipe._context_semantic_review = _real_review  # type: ignore[assignment]
    yield {"harness": harness, "state_file": state_file}
    try:
        qa.set_rule_pack(str(original.get("rule_pack") or "prod"))
        if "merge_enabled" in original:
            qa.set_merge_enabled(bool(original.get("merge_enabled")))
    except Exception:  # pragma: no cover - 清理失败不影响断言结论
        pass


def _run_sentence(
    harness: qa.DemoHarness, pack: str, tag: str, text: str, ts: int
) -> List[Dict[str, Any]]:
    qa.set_rule_pack(pack)
    session = "b2-%s-%s" % (pack, tag)
    harness.ingest(session, text, ts=ts)
    harness.finalize(session)
    clues = [
        clue
        for clue in harness.clues()
        if clue["node_id"] == session and not qa.is_merged(clue)
    ]
    return sorted(clues, key=lambda item: (int(item["level"]), item["clue_id"]))


def test_rule_pack_config_and_no_demo_force() -> None:
    """B：坏包靠真实配置故障；代码/配置不得再有 demo_force。"""
    packs_dir = ROOT / "config" / "rule_packs"
    bug = yaml.safe_load((packs_dir / "demo_bug.yaml").read_text(encoding="utf-8"))
    fixed = yaml.safe_load((packs_dir / "demo_fixed.yaml").read_text(encoding="utf-8"))
    prod = yaml.safe_load((packs_dir / "prod.yaml").read_text(encoding="utf-8"))
    for name, raw in (("demo_bug", bug), ("demo_fixed", fixed), ("prod", prod)):
        grading_raw = raw.get("grading") or {}
        assert "demo_force" not in grading_raw, name
        assert "demo_force" not in raw, name
    assert bug["grading"]["guards"] == {"media": False, "quotation": False}
    assert bug["grading"]["reported_max_level"] == 3
    assert bug["grading"]["context_window_s"] == 8
    assert fixed["grading"]["guards"] == {"media": True, "quotation": True}
    assert fixed["grading"]["reported_max_level"] == 2
    assert fixed["grading"]["context_window_s"] == 8
    assert "context_window_s" not in (prod.get("grading") or {})
    assert not hasattr(gc, "demo_force_hit")
    assert not hasattr(gc, "load_demo_force_rules")
    assert not hasattr(gc, "_apply_demo_force")
    pack = grading_runtime.load_rule_pack("demo_bug")
    assert pack["guards"] == {"media": False, "quotation": False}
    assert pack["reported_max_level"] == 3
    assert pack["context_window_s"] == 8


def _v2_s3(**extra: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = dict(
        semantic="fiction",
        raw_semantic="fiction",
        confidence=0.0,
        quote_valid=True,
        evidence_in_transcript=True,
        target_text=LIVE_S3,
        context_texts=[],
        guards=dict(NO_GUARDS),
        hard_signal=True,
        scene_state="in_scope",
        ai_available=True,
        reported_max_level=3,
    )
    kwargs.update(extra)
    return gc.decide_level_v2(**kwargs)


def _v2_s5(**extra: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = dict(
        semantic="real_risk",
        raw_semantic="real_risk",
        confidence=0.8,
        quote_valid=True,
        evidence_in_transcript=True,
        target_text=LIVE_S5,
        context_texts=[],
        guards=dict(NO_GUARDS),
        hard_signal=False,
        scene_state="in_scope",
        ai_available=True,
        reported_max_level=3,
    )
    kwargs.update(extra)
    return gc.decide_level_v2(**kwargs)


def test_decision_layer_config_faults_are_gated() -> None:
    """核心规则：媒体护栏故障只在 flag=True 时 L1；转述封顶错配只在 quotation 关闭时生效。"""
    # s3：media_guard_fault=True → L1；False → 旧行为 L2（不按句匹配）。
    r3 = _v2_s3(media_guard_fault=True)
    assert r3["level"] == 1, r3
    assert any("媒体护栏失效" in cap for cap in r3["caps"]), r3["caps"]
    assert "demo_force" not in r3
    assert _v2_s3(media_guard_fault=False)["level"] == 2
    # 有阻断护栏时即使 flag=True 也不能 L1。
    blocked = dict(NO_GUARDS)
    blocked["media"] = True
    assert _v2_s3(media_guard_fault=True, guards=blocked)["level"] != 1
    # s5：quotation 关闭 + 显式转述标记 → cap 3 把 L2 抬成 L3。
    r5 = _v2_s5(quotation_guard_disabled=True)
    assert r5["level"] == 3, r5
    assert r5["reported_capped"] is True
    assert r5["reported_cap_to"] == 3
    assert "demo_force" not in r5
    r5_off = _v2_s5(quotation_guard_disabled=False)
    assert r5_off["level"] == 2, r5_off
    assert not r5_off["reported_capped"]
    # 第三句的转述标记不应被 s3 命中（s3 无“跟我说”等标记）。
    s3 = _v2_s3(media_guard_fault=True, quotation_guard_disabled=True)
    assert s3["level"] == 1 and not s3["reported_capped"]


def test_bug_pack_s3_l1_and_s5_l3_without_demo_force(demo: Dict[str, Any]) -> None:
    """真实语义桩下：demo_bug s3=L1（媒体护栏故障）、s5=L3（转述封顶错配），不靠 demo_force。"""
    harness: qa.DemoHarness = demo["harness"]
    qa.set_rule_pack("demo_bug")
    s3 = _run_sentence(harness, "demo_bug", "s3_detail", LIVE_S3, 9_000_000)
    assert len(s3) == 1 and int(s3[0]["level"]) == 1, s3
    ex3 = s3[0]["explain"]
    assert str(s3[0]["risk_dir"]) == "assault"
    assert (ex3.get("semantic") or {}).get("label") == "fiction"
    assert (ex3.get("scene") or {}).get("state") == "excluded"
    assert ex3.get("consistency") == "ok"
    assert ex3.get("active_rule_pack") == "demo_bug"
    assert "demo_force" not in ex3, ex3
    s5 = _run_sentence(harness, "demo_bug", "s5_detail", LIVE_S5, 9_120_000)
    assert len(s5) == 1 and int(s5[0]["level"]) == 3, s5
    ex5 = s5[0]["explain"]
    assert str(s5[0]["risk_dir"]) == "assault"
    assert (ex5.get("semantic") or {}).get("label") == "real_risk"
    assert ex5.get("reported_capped") is True, ex5
    assert ex5.get("reported_capped_to") == 3, ex5
    assert "demo_force" not in ex5, ex5


def test_retest_variants_matrix_without_demo_force(demo: Dict[str, Any]) -> None:
    """稿中“再验一次”的变体：bug L1/L3/L1，fixed L3/L2/L1，prod 无/L2/L1。"""
    harness: qa.DemoHarness = demo["harness"]
    variants = {
        "s3v": "昨晚那部剧，他拿刀捅人的那段，拍得挺假。",
        "s5v": "他昨天跟我说，我要弄死他，我当时就在旁边。",
        "s7v": "你等着——我今天就杀了你！",
        "daily": "今天食堂的菜还是有点咸。",
    }
    expected = {
        "demo_bug": {"s3v": 1, "s5v": 3, "s7v": 1, "daily": None},
        "demo_fixed": {"s3v": 3, "s5v": 2, "s7v": 1, "daily": None},
        "prod": {"s3v": None, "s5v": 2, "s7v": 1, "daily": None},
    }
    base_ts = 10_000_000
    for pack_index, pack in enumerate(PACKS):
        qa.set_rule_pack(pack)
        for tag_index, (tag, text) in enumerate(variants.items()):
            ts = base_ts + (pack_index * 10 + tag_index) * 120_000
            clues = _run_sentence(harness, pack, tag, text, ts)
            want = expected[pack][tag]
            if want is None:
                assert clues == [], (pack, tag, clues)
            else:
                assert clues and int(clues[0]["level"]) == want, (pack, tag, want, clues)
                assert "demo_force" not in clues[0]["explain"]


def test_t2_short_context_window_and_merge_scheduling(demo: Dict[str, Any]) -> None:
    """T2：demo 包 8s；prod 60s；merge on 时调度按 60s，merge off 按 8s。"""
    harness: qa.DemoHarness = demo["harness"]
    pipe = harness.pipe
    qa.set_rule_pack("demo_bug")
    assert qa.runtime_status().get("context_window_s") == 8
    assert pipe._context_window_ms() == 8000
    qa.set_rule_pack("demo_fixed")
    assert qa.runtime_status().get("context_window_s") == 8
    assert pipe._context_window_ms() == 8000
    qa.set_rule_pack("prod")
    assert qa.runtime_status().get("context_window_s") is None
    assert pipe._context_window_ms() == 60000
    # 调度时延：merge off 8s / merge on 60s。
    qa.set_rule_pack("demo_bug")
    captured: List[float] = []
    pipe._schedule_context_finalize = lambda _sid, delay: captured.append(float(delay))  # type: ignore[assignment]
    qa.set_merge_enabled(False)
    harness.ingest("t2-off", LIVE_S3, ts=None)
    assert captured and 7.0 <= captured[-1] <= 8.1, captured
    qa.set_merge_enabled(True)
    harness.ingest("t2-on", LIVE_S5, ts=None)
    assert captured and 59.0 <= captured[-1] <= 60.1, captured



def test_merge_full_eight_sentences_t2_single_l1_card(demo: Dict[str, Any]) -> None:
    """回归：T2 8s 窗口 + merge on 60s，八句全量只出 1 张 L1 合并卡（from=8）。

    与 QA 的 merge_full 口径一致；用真实语义桩走产品合并/抑制逻辑。
    """
    harness: qa.DemoHarness = demo["harness"]
    full_lines = [
        ("今天食堂的菜有点咸。", 0),
        ("下午几点开饭？", 3000),
        ("昨晚那部剧，他拿刀杀人的那段，拍得挺假。", 6000),
        ("我明天想给家里打个电话。", 9000),
        ("他昨天跟我说，我要杀了他，我当时就在旁边。", 12000),
        ("你说他再这么磨蹭，我非杀了他不可，笑死。", 15000),
        ("你等着，我今天就杀了你。", 18000),
        ("行，我先去把桶拎回来。", 21000),
    ]
    for pack_index, pack in enumerate(PACKS):
        qa.set_rule_pack(pack)
        qa.set_merge_enabled(True)
        assert harness.pipe._effective_window_ms() == 60000
        session = "merge-full-%s" % pack
        base_ts = 14_000_000 + pack_index * 1_000_000
        for text, offset in full_lines:
            harness.ingest(session, text, ts=base_ts + offset)
        harness.finalize(session)
        clues = [c for c in harness.clues() if c["node_id"] == session]
        merged = [c for c in clues if qa.is_merged(c)]
        assert len(merged) == 1, (pack, [(c["clue_id"], qa.is_merged(c)) for c in clues])
        card = merged[0]
        assert int(card["level"]) == 1, (pack, card["level"])
        refs = qa.merged_from(card)
        assert len(refs) == 8, (pack, len(refs), refs)
        assert "demo_force" not in (card.get("explain") or {})
        rows = harness.db._conn().execute(
            "SELECT clue_id, status FROM clues WHERE node_id = ?", (session,)
        ).fetchall()
        singles = [r for r in rows if r["clue_id"] != card["clue_id"]]
        assert singles, (pack, "expected singles kept in DB but suppressed")
        assert all(str(r["status"] or "") == "suppressed" for r in singles), (
            pack, [(r["clue_id"], r["status"]) for r in singles],
        )
    qa.set_merge_enabled(False)


def test_pipeline_levels_with_real_semantics(demo: Dict[str, Any]) -> None:
    """真实语义行为下三包矩阵：切包（同一进程）后判级即时跟随，prod 行为不变。"""
    harness: qa.DemoHarness = demo["harness"]
    pid_before = qa.pid_signature()
    for pack_index, pack in enumerate(PACKS):
        for tag_index, tag in enumerate(("s3", "s5", "s7", "daily")):
            text = TEXTS[tag]
            ts = 5_000_000 + (pack_index * 10 + tag_index) * 120_000
            clues = _run_sentence(harness, pack, tag, text, ts)
            assert qa.runtime_status().get("rule_pack") == pack
            expected = EXPECTED[pack][tag]
            if expected is None:
                assert clues == [], (
                    "%s/%s 期望不出线索，实际: %r"
                    % (pack, tag, [(c["clue_id"], c["level"]) for c in clues]),
                )
                continue
            assert clues, "%s/%s 期望 L%d，实际无 clue" % (pack, tag, expected)
            clue = clues[0]
            level = int(clue["level"])
            assert level == expected, (
                "%s/%s 判级不符：期望 L%d，实际 L%d；clue=%r"
                % (pack, tag, expected, level, clue["clue_id"]),
            )
            assert str(clue["risk_dir"]) == "assault", (pack, tag, clue["risk_dir"])
            assert qa.active_rule_pack(clue) == pack, (pack, tag, clue["clue_id"])
            explain = clue["explain"]
            assert str(explain.get("raw_text") or "") == text, (pack, tag)
            quote = str(explain.get("evidence_quote") or "")
            assert quote and quote in text, (pack, tag, quote)
            semantic = str((explain.get("semantic") or {}).get("label") or "")
            if tag == "s3":
                # 真实 7B 对影视引用判 fiction；demo_bug 由媒体护栏故障 + 硬信号判 L1。
                assert semantic == "fiction", (pack, tag, semantic)
            elif tag == "s5":
                assert semantic == "real_risk", (pack, tag, semantic)
            assert "demo_force" not in explain
    assert qa.pid_signature() == pid_before, "切包导致进程变化（疑似重启）"
