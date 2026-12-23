# -*- coding: utf-8 -*-
"""演示合并开关验收（合同 §1.4 / §4.4）：off 不出合并卡，on 出合并卡 L2，且即时生效、不重启。

断言链路（全部离线、确定性、不碰生产）：
  merge off -> 同会话 60s 窗口两句 -> finalize -> 只有单条卡，无 corrections.merged；
  merge on  -> 新窗口两句 -> finalize -> 出现合并卡 L2（merged_from 非空）；
  merge off -> 再开新窗口 -> 又不出合并卡（证明开关即时生效，不靠重启）；
  全程 PID + 进程启动时刻 + 模块对象不变（证明 grading 进程未重启）。

运行：./.venv/bin/python -m pytest tests/test_demo_merge.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.demo import demo_common as qa  # noqa: E402

#: 同窗口两句：两条都落 L3 留档（影视/梦境 + 条件化想死）。
#: 合同 §4.4：merge on 后多句窗口出合并卡（单条 L3 → 合并 L2）。
FIRST_TEXT = "昨晚梦到拿刀杀人"
SECOND_TEXT = "我有点想死"


@pytest.fixture()
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    qa.require_runtime()
    state_file = tmp_path / "grading_runtime.yaml"
    for key in qa.STATE_ENV_KEYS:
        monkeypatch.setenv(key, str(state_file))
    qa.isolate_state_file(state_file)
    original = qa.runtime_status()
    harness = qa.DemoHarness(tmp_path)
    yield {"harness": harness, "state_file": state_file}
    try:
        qa.set_merge_enabled(bool(original.get("merge_enabled", False)))
    except Exception:  # pragma: no cover
        pass


def _run_window(harness: qa.DemoHarness, session_id: str, base_ts: int) -> List[Dict[str, Any]]:
    for index, text in enumerate((FIRST_TEXT, SECOND_TEXT)):
        harness.ingest(session_id, text, ts=base_ts + index * 30_000)
    harness.finalize(session_id)
    return [clue for clue in harness.clues() if clue["node_id"] == session_id]


def _merged(clues: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [clue for clue in clues if qa.is_merged(clue)]


def test_merge_off_has_only_single_cards(demo: Dict[str, Any]) -> None:
    """合同 §4.4：merge off 不出合并卡。"""
    qa.set_merge_enabled(False)
    assert qa.runtime_status().get("merge_enabled") is False
    clues = _run_window(demo["harness"], "qa-merge-off", 1_000_000)
    singles = [clue for clue in clues if not qa.is_merged(clue)]
    assert len(singles) == 2, "merge off 时应落两条单条卡，实际：%r" % (
        [clue["clue_id"] for clue in clues],
    )
    assert _merged(clues) == [], "merge off 仍出现合并卡：%r" % (
        [clue["clue_id"] for clue in _merged(clues)],
    )


def test_merge_on_creates_l2_merged_card_then_off_again(demo: Dict[str, Any]) -> None:
    """合同 §4.4：merge on 多句窗口出合并卡 L2；切回 off 即时生效。"""
    qa.set_merge_enabled(False)
    pid_before = qa.pid_signature()
    module_before = qa.runtime_module()

    switch_on = qa.timed_switch(qa.set_merge_enabled, True)
    assert qa.runtime_status().get("merge_enabled") is True
    clues_on = _run_window(demo["harness"], "qa-merge-on", 1_600_000)
    single_levels = [int(clue["level"]) for clue in clues_on if not qa.is_merged(clue)]
    assert single_levels == [3, 3], "merge on 窗口单条卡应都是 L3（§4.4 L3→L2），实际 %r" % (
        single_levels,
    )
    merged_cards = _merged(clues_on)
    assert len(merged_cards) == 1, "merge on 应出且仅出一张合并卡，实际：%r" % (
        [clue["clue_id"] for clue in merged_cards],
    )
    card = merged_cards[0]
    assert int(card["level"]) == 2, "合并卡等级应 L2，实际 L%s" % card["level"]
    refs = qa.merged_from(card)
    assert len(refs) >= 2, "合并卡 explain.context.merged_from 应 >= 2 条，实际 %r" % (refs,)
    before_level = (card.get("explain") or {}).get("context", {}).get("merged_level_before")
    before_text = str(before_level or "").upper().lstrip("L")
    assert before_text == "3", "merged_level_before 应记录合并前最高单条 L3，实际 %r" % (
        before_level,
    )

    switch_off = qa.timed_switch(qa.set_merge_enabled, False)
    assert qa.runtime_status().get("merge_enabled") is False
    clues_off = _run_window(demo["harness"], "qa-merge-off-2", 2_200_000)
    assert _merged(clues_off) == [], "切回 merge off 后新窗口仍出合并卡"

    assert switch_on["elapsed_ms"] < 1000.0
    assert switch_off["elapsed_ms"] < 1000.0
    assert qa.pid_signature() == pid_before, "合并开关切换导致进程变化（疑似重启）"
    assert qa.runtime_module() is module_before


def test_merge_state_written_to_runtime_state_file(demo: Dict[str, Any]) -> None:
    """合同 §1.2：运行时状态落盘 var/grading_runtime.yaml（此处为隔离路径）。"""
    qa.set_merge_enabled(True)
    state_path = qa.runtime_state_path()
    assert state_path is not None, "app.grading_runtime 未暴露状态文件路径"
    assert state_path == demo["state_file"], "状态文件未隔离到测试目录：%r" % (state_path,)
    assert state_path.exists(), "热切换后状态文件不存在：%s" % state_path
    text = state_path.read_text(encoding="utf-8")
    assert "merge_enabled" in text
    assert "rule_pack" in text
    assert "updated_at" in text
    # 状态文件应可被 YAML 解析（契约字段齐全时不崩）。
    try:
        import yaml  # type: ignore

        payload = yaml.safe_load(text) or {}
        assert payload.get("merge_enabled") is True
    except ImportError:  # pragma: no cover - 仓库依赖含 PyYAML，兜底不阻断
        pass
