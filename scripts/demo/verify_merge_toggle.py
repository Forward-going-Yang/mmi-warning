#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示合并开关验收：merge off 不出合并卡，on 后多句窗口出合并卡 L2，且不重启。

合同依据：plan/演示规则热重载-总计划-2026-12-17.md §1.4 / §4.4、
plan/AI-QA-演示规则验收-任务书-2026-12-17.md §1（verify_merge_toggle.py）
及 AI-3 任务书 §1.4（合并开关运行时生效，只影响后续窗口）。

做法（离线、确定性、不碰生产）：
  1. 同会话 60s 窗口内注入两句（第 5 句转述 + 一句明确威胁），窗口结束 finalize；
  2. merge=off 时断言：只有单条卡，没有 corrections.merged=true 的合并卡；
  3. merge=on 热切换后同一链路再跑一个窗口：断言出现合并卡、等级 L2、
     explain.context.merged_from 非空、merged_level_before 记录合并前最高等级；
  4. 再切回 off 跑第三个窗口：断言又不出合并卡（证明开关即时生效，不是重启生效）；
  5. 每次切换记录耗时与 PID + 进程启动时刻，证明进程未重启。

数据保留：sqlite/报告写入 data/demo_verify/<时间戳>/（--run-dir 可指定），不清理。

用法：
    ./.venv/bin/python scripts/demo/verify_merge_toggle.py
    ./.venv/bin/python scripts/demo/verify_merge_toggle.py --run-dir data/demo_verify/merge-1

退出码：0 PASS；1 FAIL；2 参数/环境错误（运行时未交付等）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.demo import demo_common as qa  # noqa: E402

#: 合并窗口内的两句：两条都是 L3 留档（影视/梦境 + 条件化想死）。
#: 合同 §4.4 口径：单条 L3 + 合并卡 L2（L3 → L2 升级复核）。
WINDOW_TEXTS: List[str] = ["昨晚梦到拿刀杀人", "我有点想死"]
WINDOW_SECONDS = 30


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="演示合并开关验收（merge off/on 即时生效 + 进程不重启）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--data-dir", default=None, help="运行数据根目录（默认 data/demo_verify）")
    parser.add_argument("--run-dir", default=None, help="直接指定本次运行目录")
    parser.add_argument("--json-out", default=None, help="额外导出报告 JSON 的路径")
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="结束后不恢复验收前的合并开关",
    )
    return parser


def _window_clues(harness: qa.DemoHarness, session_id: str) -> List[Dict[str, Any]]:
    return [clue for clue in harness.clues() if clue["node_id"] == session_id]


def _run_window(harness: qa.DemoHarness, session_id: str, base_ts: int) -> None:
    """同一会话 30s 内两句 + 一次 finalize（窗口合并只在本窗口内生效）。"""
    for index, text in enumerate(WINDOW_TEXTS):
        harness.ingest(session_id, text, ts=base_ts + index * WINDOW_SECONDS * 1000)
    harness.finalize(session_id)


def _summarize(clues: List[Dict[str, Any]]) -> Dict[str, Any]:
    merged = [clue for clue in clues if qa.is_merged(clue)]
    singles = [clue for clue in clues if not qa.is_merged(clue)]
    return {
        "clue_ids": [clue["clue_id"] for clue in clues],
        "singles": [
            {
                "clue_id": clue["clue_id"],
                "level": clue["level"],
                "risk_dir": clue["risk_dir"],
                "active_rule_pack": qa.active_rule_pack(clue),
            }
            for clue in singles
        ],
        "merged": [
            {
                "clue_id": clue["clue_id"],
                "level": clue["level"],
                "risk_dir": clue["risk_dir"],
                "merged_from": qa.merged_from(clue),
                "merged_from_n": len(qa.merged_from(clue)),
                "merged_level_before": (clue.get("explain") or {}).get("context", {}).get("merged_level_before"),
                "active_rule_pack": qa.active_rule_pack(clue),
            }
            for clue in merged
        ],
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        qa.require_runtime()
    except qa.RuntimeUnavailable as exc:
        print("error: %s" % exc)
        print("提示：该验收依赖 AI-3 的 app/grading_runtime.py + 运行时合并开关交付。")
        return 2

    if args.run_dir:
        run_dir = Path(args.run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        data_dir = Path(args.data_dir) if args.data_dir else (ROOT / "data" / "demo_verify")
        run_dir = qa.new_run_dir(data_dir)
    state_file = qa.isolate_state_file(run_dir / "grading_runtime.yaml")

    original = qa.runtime_status()
    pid_before = qa.pid_signature()
    print("运行目录：%s" % run_dir)
    print("状态文件：%s" % state_file)
    print("验收前状态：%s" % json.dumps(original, ensure_ascii=False))
    print("验收前进程：pid=%s starttime=%s" % (pid_before[0], pid_before[1]))

    harness = qa.DemoHarness(run_dir)
    failures: List[str] = []
    windows: Dict[str, Any] = {}
    toggles: List[Dict[str, Any]] = []
    base_ts = int(time.time() * 1000) - 30 * 60_000

    def _toggle(enabled: bool, label: str) -> bool:
        try:
            switch = qa.timed_switch(qa.set_merge_enabled, enabled)
        except Exception as exc:
            failures.append("%s：切换 merge=%s 失败：%s" % (label, enabled, exc))
            return False
        status = qa.runtime_status()
        pid_now = qa.pid_signature()
        toggles.append({
            "label": label,
            "merge_enabled": bool(enabled),
            "elapsed_ms": round(float(switch["elapsed_ms"]), 3),
            "state_merge_enabled": status.get("merge_enabled"),
            "pid": pid_now[0],
            "starttime": pid_now[1],
        })
        if bool(status.get("merge_enabled")) is not bool(enabled):
            failures.append("%s：状态未即时生效（期望 merge_enabled=%s）" % (label, enabled))
        if switch["elapsed_ms"] >= 1000.0:
            failures.append("%s：切换耗时 %.1fms，超过 1 秒" % (label, switch["elapsed_ms"]))
        if pid_now != pid_before:
            failures.append("%s：进程变化 %r -> %r（疑似重启）" % (label, pid_before, pid_now))
        return True

    # ---- 窗口 1：merge off，不出合并卡 ----
    if _toggle(False, "off-1"):
        session = "qa-merge-off-1"
        _run_window(harness, session, base_ts)
        windows["off_1"] = _summarize(_window_clues(harness, session))
        if windows["off_1"]["merged"]:
            failures.append("merge=off 窗口仍出合并卡：%r" % windows["off_1"]["merged"])
        if len(windows["off_1"]["singles"]) != len(WINDOW_TEXTS):
            failures.append(
                "merge=off 窗口单条卡应 %d 条，实际 %r"
                % (len(WINDOW_TEXTS), windows["off_1"]["singles"])
            )

    # ---- 窗口 2：merge on，出合并卡 L2 ----
    if _toggle(True, "on"):
        session = "qa-merge-on-1"
        _run_window(harness, session, base_ts + 3 * 60_000)
        windows["on_1"] = _summarize(_window_clues(harness, session))
        merged_cards = windows["on_1"]["merged"]
        if not merged_cards:
            failures.append("merge=on 窗口没有合并卡")
        else:
            card = merged_cards[0]
            windows["on_1"]["merged_card"] = card
            single_levels = [int(item["level"]) for item in windows["on_1"]["singles"]]
            if single_levels != [3, 3]:
                failures.append(
                    "merge=on 窗口单条卡应都是 L3（§4.4 L3→L2），实际 %r"
                    % (single_levels,)
                )
            if int(card["level"]) != 2:
                failures.append("合并卡等级 L%s，合同 §4.4 要求 L2" % card["level"])
            if int(card["merged_from_n"]) < 2:
                failures.append("合并卡 merged_from 只有 %s 条，应 >= 2" % card["merged_from_n"])
            before_text = str(card.get("merged_level_before") or "").upper().lstrip("L")
            if before_text != "3":
                failures.append(
                    "合并卡 merged_level_before 应记录合并前最高单条 L3，实际 %r"
                    % (card.get("merged_level_before"),)
                )

    # ---- 窗口 3：切回 merge off，即时生效，不再出合并卡 ----
    if _toggle(False, "off-2"):
        session = "qa-merge-off-2"
        _run_window(harness, session, base_ts + 6 * 60_000)
        windows["off_2"] = _summarize(_window_clues(harness, session))
        if windows["off_2"]["merged"]:
            failures.append("切回 merge=off 后新窗口仍出合并卡：%r" % windows["off_2"]["merged"])

    pid_after = qa.pid_signature()
    if pid_after != pid_before:
        failures.append("全程进程发生变化：%r -> %r" % (pid_before, pid_after))

    if not args.no_restore:
        try:
            qa.set_merge_enabled(bool(original.get("merge_enabled", False)))
        except Exception as exc:
            print("warn: 恢复验收前合并开关失败：%s" % exc)

    print("")
    print("窗口结果：")
    for name, payload in windows.items():
        print(
            "  %-8s 单条=%d 合并=%d  clue_ids=%s"
            % (name, len(payload["singles"]), len(payload["merged"]), payload["clue_ids"])
        )
        for card in payload["merged"]:
            print(
                "           合并卡 %s level=L%s merged_from=%s（%s 条） before=%s"
                % (
                    card["clue_id"],
                    card["level"],
                    card["merged_from_n"],
                    card["merged_from_n"],
                    card["merged_level_before"] or "-",
                )
            )
    print("")
    print("开关切换：")
    for item in toggles:
        print(
            "  %-8s merge=%s %7.3f ms  state.merge_enabled=%s  pid=%s"
            % (
                item["label"],
                item["merge_enabled"],
                item["elapsed_ms"],
                item["state_merge_enabled"],
                item["pid"],
            )
        )
    print("进程：pid=%s starttime=%s（全程不变）" % (pid_after[0], pid_after[1]))

    report = {
        "schema": "demo-merge-verify.v1",
        "contract": "plan/演示规则热重载-总计划-2026-12-17.md §1.4/§4.4",
        "run_dir": str(run_dir),
        "state_file": str(state_file),
        "original_state": original,
        "final_state": qa.runtime_status(),
        "pid": pid_after[0],
        "starttime": pid_after[1],
        "windows": windows,
        "toggles": toggles,
        "failures": failures,
        "passed": not failures,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    report_path = run_dir / "verify_merge_toggle.json"
    qa.dump_json(report_path, report)
    if args.json_out:
        qa.dump_json(Path(args.json_out), report)
    print("")
    print("报告：%s" % report_path)
    if failures:
        print("FAIL（%d 项）：" % len(failures))
        for item in failures:
            print("  - %s" % item)
        return 1
    print("PASS：merge off/on 即时生效，on 出合并卡 L2，进程未重启。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())