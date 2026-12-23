# -*- coding: utf-8 -*-
"""演示规则包验收（合同 §1.5 / §4）：坏包 -> 错误 L1/L3，好包 -> L3/L2，热切换不重启。

断言链路（全部离线、确定性、不碰生产）：
  app.grading_runtime 热切换规则包
    -> 文本注入 CenterPipeline（慢路径 review 用确定性假桩）
    -> 落库 clues 表
    -> 读真实 clue_id / level / risk_dir / explain
    -> 对比 §1.5 预期表 + 进程 PID/启动时刻。

运行：./.venv/bin/python -m pytest tests/test_demo_rules.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.demo import demo_common as qa  # noqa: E402


@pytest.fixture()
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """隔离运行时状态文件 + 离线 pipeline；结束时恢复验收前状态。"""
    qa.require_runtime()
    state_file = tmp_path / "grading_runtime.yaml"
    for key in qa.STATE_ENV_KEYS:
        monkeypatch.setenv(key, str(state_file))
    qa.isolate_state_file(state_file)
    original = qa.runtime_status()
    harness = qa.DemoHarness(tmp_path)
    yield {"harness": harness, "state_file": state_file}
    try:
        qa.set_rule_pack(str(original.get("rule_pack") or "prod"))
        if "merge_enabled" in original:
            qa.set_merge_enabled(bool(original.get("merge_enabled")))
    except Exception:  # pragma: no cover - 清理失败不影响断言结论
        pass


def _run_sentence(harness: qa.DemoHarness, pack: str, key: str, index: int) -> Any:
    session = "qa-%s-%s" % (pack, key)
    harness.run_sentence(key, session_id=session, ts=1_000_000 + index * 120_000)
    clues = [
        clue
        for clue in harness.clues()
        if clue["node_id"] == session and not qa.is_merged(clue)
    ]
    if not clues:
        return None
    return sorted(clues, key=lambda item: (int(item["level"]), item["clue_id"]))[0]


def _assert_pack_levels(demo: Dict[str, Any], pack: str) -> Dict[str, Any]:
    harness: qa.DemoHarness = demo["harness"]
    qa.set_rule_pack(pack)
    assert str(qa.runtime_status().get("rule_pack")) == pack
    actual: Dict[str, Any] = {}
    for index, key in enumerate(qa.SENTENCES):
        clue = _run_sentence(harness, pack, key, index)
        expected = qa.EXPECTED_LEVELS[pack][key]
        level = None if clue is None else int(clue["level"])
        assert level == expected, (
            "%s / %s 判级不符合同 §1.5：期望 %s，实际 %s；clue=%r"
            % (
                pack,
                qa.SENTENCE_LABELS[key],
                "-" if expected is None else "L%d" % expected,
                "-" if level is None else "L%d" % level,
                None if clue is None else {k: clue[k] for k in ("clue_id", "level", "risk_dir")},
            )
        )
        if clue is not None:
            assert qa.active_rule_pack(clue) == pack, (
                "clue %s 的 explain.active_rule_pack=%r，应为 %r"
                % (clue["clue_id"], qa.active_rule_pack(clue), pack)
            )
        actual[key] = clue
    return actual


def test_bug_pack_reproduces_wrong_levels(demo: Dict[str, Any]) -> None:
    """合同 §1.5：demo_bug -> 第 3 句错误 L1、第 5 句错误 L3，直接威胁仍 L1，日常句不出。"""
    actual = _assert_pack_levels(demo, "demo_bug")
    s3 = actual["s3_media"]
    s5 = actual["s5_reported"]
    assert s3 is not None and int(s3["level"]) == 1
    assert s5 is not None and int(s5["level"]) == 3
    # 错判方向 sanity：影视/转述两句都应是 assault 方向（不是 suicide 等）。
    assert str(s3["risk_dir"]) == "assault"
    assert str(s5["risk_dir"]) == "assault"
    # 日常句无卡，作为“正常句仍正常”的对照。
    assert actual["daily"] is None


def test_fixed_pack_restores_levels(demo: Dict[str, Any]) -> None:
    """合同 §1.5：demo_fixed -> 第 3 句 L3、第 5 句 L2，直接威胁仍 L1，日常句不出。"""
    actual = _assert_pack_levels(demo, "demo_fixed")
    s3 = actual["s3_media"]
    s5 = actual["s5_reported"]
    assert s3 is not None and int(s3["level"]) == 3
    assert s5 is not None and int(s5["level"]) == 2
    threat = actual["direct_threat"]
    assert threat is not None and int(threat["level"]) == 1
    assert actual["daily"] is None
    # 转述句修复后应记录 reported 封顶事实（AI-3 任务书 §1.3）。
    capped = qa.explain_field(s5, "reported_capped", "reported_cap")
    assert capped is not None, "demo_fixed 第 5 句缺少 explain.reported_capped（转述封顶证据）"


def test_hot_switch_between_packs_keeps_process(demo: Dict[str, Any]) -> None:
    """合同 §4.3：切包全过程进程不重启（PID/启动时刻/模块对象都不变）。"""
    module_before = qa.runtime_module()
    pid_before = qa.pid_signature()
    switch_bug = qa.timed_switch(qa.set_rule_pack, "demo_bug")
    switch_fixed = qa.timed_switch(qa.set_rule_pack, "demo_fixed")
    pid_after = qa.pid_signature()
    assert pid_after == pid_before, "切包导致进程变化（疑似重启）：%r -> %r" % (
        pid_before,
        pid_after,
    )
    assert qa.runtime_module() is module_before
    assert switch_bug["elapsed_ms"] < 1000.0
    assert switch_fixed["elapsed_ms"] < 1000.0
    assert str(qa.runtime_status().get("rule_pack")) == "demo_fixed"


def test_invalid_pack_rejected_and_state_kept(demo: Dict[str, Any]) -> None:
    """合同 §1.2 / §1.3：非法包必须拒绝并保留旧状态。"""
    qa.set_rule_pack("demo_fixed")
    before = qa.runtime_status()
    with pytest.raises(Exception):
        qa.set_rule_pack("demo_pack_not_exist")
    after = qa.runtime_status()
    assert after == before, "非法包改变了运行时状态：%r -> %r" % (before, after)
    # 旧状态仍可用：好包判定仍成立。
    clue = _run_sentence(demo["harness"], "demo_fixed", "s5_reported", 0)
    assert clue is not None and int(clue["level"]) == 2
