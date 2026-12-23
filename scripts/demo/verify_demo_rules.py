#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示规则包热重载验收：坏包复现错误 L1/L3，好包恢复 L3/L2，且进程不重启。

合同依据：plan/演示规则热重载-总计划-2026-12-17.md §1.5 / §4、
plan/AI-QA-演示规则验收-任务书-2026-12-17.md §1。

做法（不依赖真人录音、不联网、不碰生产）：
  1. 用“文本注入”把 §1.5 的四句目标句逐句送进离线 center pipeline；
  2. 通过 app.grading_runtime 热切换规则包（进程内原子替换，不重启）；
  3. 从本次运行落库的 clues 表读真实 clue_id / level / risk_dir / explain；
  4. 断言 §1.5 预期表；同时记录 PID + 进程启动时刻，证明全程进程不变；
  5. 验证非法包被拒绝且旧状态保留；验证切换在 1 秒内完成。

数据保留：默认把 sqlite 与报告写到 data/demo_verify/<时间戳>/，不清理；
报告中的 clue_id 就是该目录 wscf.db 里的真实主键。

用法：
    ./.venv/bin/python scripts/demo/verify_demo_rules.py
    ./.venv/bin/python scripts/demo/verify_demo_rules.py --packs demo_bug,demo_fixed
    ./.venv/bin/python scripts/demo/verify_demo_rules.py --run-dir data/demo_verify/manual-1

退出码：0 全部 PASS；1 存在 FAIL；2 参数/环境错误（如运行时未交付）。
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


EXPECTED_STATE: Dict[str, Dict[str, Any]] = {
    "demo_bug": {
        "rule_pack": "demo_bug",
        "merge_enabled": False,
        "guards": {"media": False, "quotation": False},
        "reported_max_level": 3,
    },
    "demo_fixed": {
        "rule_pack": "demo_fixed",
        "merge_enabled": False,
        "guards": {"media": True, "quotation": True},
        "reported_max_level": 2,
    },
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="演示规则包热重载验收（离线文本注入，断言 §1.5 / §4）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--packs",
        default="demo_bug,demo_fixed",
        help="要验收的规则包（逗号分隔）",
    )
    parser.add_argument(
        "--pack",
        action="append",
        default=[],
        choices=list(qa.EXPECTED_LEVELS),
        help="只验收单个规则包（可重复；等价于 --packs 的子集）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="运行数据根目录（默认 data/demo_verify）",
    )
    parser.add_argument(
        "--run-dir",
        default=None,
        help="直接指定本次运行目录（默认按时间戳新建）",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="额外导出报告 JSON 的路径",
    )
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="结束后不恢复验收前的规则包/合并开关",
    )
    return parser


def _level_text(level: Optional[int]) -> str:
    return "-" if level is None else "L%d" % int(level)


def _sentence_clues(harness: qa.DemoHarness, session_id: str) -> List[Dict[str, Any]]:
    return [
        clue
        for clue in harness.clues()
        if clue["node_id"] == session_id and not qa.is_merged(clue)
    ]


def _pick_clue(clues: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """同句可能快慢两条：取等级最严重（数字最小）的一条作为主线索。"""
    if not clues:
        return None
    return sorted(clues, key=lambda item: (int(item["level"]), item["clue_id"]))[0]


def _row_detail(clue: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if clue is None:
        return {
            "clue_id": None,
            "level": None,
            "risk_dir": None,
            "active_rule_pack": None,
            "reported_capped": None,
            "guards": None,
            "merged": False,
            "merged_from": [],
        }
    explain = clue.get("explain") or {}
    return {
        "clue_id": clue["clue_id"],
        "level": clue["level"],
        "risk_dir": clue["risk_dir"],
        "active_rule_pack": qa.active_rule_pack(clue),
        "reported_capped": qa.explain_field(clue, "reported_capped", "reported_cap"),
        "guards": explain.get("guards"),
        "merged": qa.is_merged(clue),
        "merged_from": qa.merged_from(clue),
    }


def _check_pack(
    harness: qa.DemoHarness,
    pack: str,
    records: List[Dict[str, Any]],
    failures: List[str],
) -> None:
    """断开重来地跑四句目标句（每句独立 session + 独立 2 分钟窗口）。"""
    base_ts = int(time.time() * 1000) - 30 * 60_000
    for index, key in enumerate(qa.SENTENCES):
        session_id = "qa-%s-%s" % (pack, key)
        expected = qa.EXPECTED_LEVELS[pack][key]
        harness.run_sentence(
            key,
            session_id=session_id,
            ts=base_ts + index * 120_000,
        )
        sentence_clues = _sentence_clues(harness, session_id)
        clue = _pick_clue(sentence_clues)
        detail = _row_detail(clue)
        actual = detail["level"]
        passed = (actual == expected)
        if not passed:
            failures.append(
                "%s / %s：期望 %s，实际 %s（clue_id=%s）"
                % (pack, qa.SENTENCE_LABELS[key], _level_text(expected), _level_text(actual), detail["clue_id"])
            )
        if clue is not None and detail["active_rule_pack"] != pack:
            failures.append(
                "%s / %s：explain.active_rule_pack=%r，应为 %r"
                % (pack, qa.SENTENCE_LABELS[key], detail["active_rule_pack"], pack)
            )
        if key == "s5_reported" and clue is not None and detail["reported_capped"] is None:
            failures.append(
                "%s / 第5句：缺少 explain.reported_capped（转述封顶证据）" % pack
            )
        records.append({
            "pack": pack,
            "sentence": key,
            "label": qa.SENTENCE_LABELS[key],
            "text": qa.SENTENCES[key],
            "expected_level": expected,
            "actual_level": actual,
            "pass": passed,
            "clue_ids": [item["clue_id"] for item in sentence_clues],
            **detail,
        })


def _print_table(records: List[Dict[str, Any]]) -> None:
    header = "%-10s %-14s %-8s %-8s %-12s %-10s %-8s" % (
        "pack",
        "句子",
        "期望",
        "实际",
        "clue_id",
        "risk_dir",
        "结论",
    )
    print(header)
    print("-" * 78)
    for row in records:
        print(
            "%-10s %-14s %-8s %-8s %-12s %-10s %-8s"
            % (
                row["pack"],
                row["label"],
                _level_text(row["expected_level"]),
                _level_text(row["actual_level"]),
                str(row["clue_id"] or "-"),
                str(row["risk_dir"] or "-"),
                "PASS" if row["pass"] else "FAIL",
            )
        )


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    packs = [part.strip() for part in str(args.packs).split(",") if part.strip()]
    if args.pack:
        packs = list(dict.fromkeys(list(args.pack)))
    unknown = [pack for pack in packs if pack not in qa.EXPECTED_LEVELS]
    if unknown:
        print("error: 未知规则包 %r（仅支持 %s）" % (unknown, list(qa.EXPECTED_LEVELS)))
        return 2

    try:
        qa.require_runtime()
    except qa.RuntimeUnavailable as exc:
        print("error: %s" % exc)
        print("提示：该验收依赖 AI-3 的 app/grading_runtime.py + config/rule_packs/* 交付。")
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

    records: List[Dict[str, Any]] = []
    failures: List[str] = []
    switches: List[Dict[str, Any]] = []
    harness = qa.DemoHarness(run_dir)

    # 预热一次切换，避免首次 import/IO 计时影响“1 秒内生效”判定。
    try:
        qa.set_merge_enabled(False)
    except Exception as exc:  # pragma: no cover - 运行时实现差异
        print("warn: merge off 预热失败：%s" % exc)

    for pack in packs:
        try:
            switch = qa.timed_switch(qa.set_rule_pack, pack)
        except Exception as exc:
            failures.append("切换 %s 失败：%s" % (pack, exc))
            continue
        status = qa.runtime_status()
        pid_after = qa.pid_signature()
        active = str(status.get("rule_pack") or "")
        if active != pack:
            failures.append("切换 %s 后状态 rule_pack=%r" % (pack, active))
        if switch["elapsed_ms"] >= 1000.0:
            failures.append(
                "切换 %s 耗时 %.1fms，超过合同 §1.4 的 1 秒"
                % (pack, switch["elapsed_ms"])
            )
        if pid_after != pid_before:
            failures.append("切换 %s 后进程变化：%r -> %r" % (pack, pid_before, pid_after))
        expected_state = EXPECTED_STATE[pack]
        for field, expected_value in expected_state.items():
            actual_value = status.get(field)
            if isinstance(expected_value, dict):
                actual_value = actual_value if isinstance(actual_value, dict) else {}
                for sub_field, sub_expected in expected_value.items():
                    if actual_value.get(sub_field) is not sub_expected:
                        failures.append(
                            "%s：状态 %s.%s=%r，应为 %r"
                            % (pack, field, sub_field, actual_value.get(sub_field), sub_expected)
                        )
            elif actual_value != expected_value:
                failures.append(
                    "%s：状态 %s=%r，应为 %r" % (pack, field, actual_value, expected_value)
                )
        switches.append({
            "pack": pack,
            "elapsed_ms": round(float(switch["elapsed_ms"]), 3),
            "status": status,
            "pid": pid_after[0],
            "starttime": pid_after[1],
        })
        _check_pack(harness, pack, records, failures)

        # 每切一次都核对 PID，证明“切包不重启 grading”。
        if qa.pid_signature() != pid_before:
            failures.append("执行 %s 判定后进程变化" % pack)

    # 非法包：必须拒绝且保留旧状态（合同 §1.2 / §1.3）。
    state_before_invalid = qa.runtime_status()
    invalid_rejected = False
    invalid_error = ""
    try:
        qa.set_rule_pack("demo_not_exist")
    except Exception as exc:
        invalid_rejected = True
        invalid_error = "%s: %s" % (type(exc).__name__, exc)
    state_after_invalid = qa.runtime_status()
    if not invalid_rejected:
        failures.append("非法包 demo_not_exist 未被拒绝")
    if state_after_invalid != state_before_invalid:
        failures.append("非法包改变了现有状态：%r -> %r" % (state_before_invalid, state_after_invalid))

    pid_after_all = qa.pid_signature()
    if pid_after_all != pid_before:
        failures.append("全程进程发生变化：%r -> %r" % (pid_before, pid_after_all))

    if not args.no_restore:
        try:
            qa.set_rule_pack(str(original.get("rule_pack") or "prod"))
            if "merge_enabled" in original:
                qa.set_merge_enabled(bool(original.get("merge_enabled")))
        except Exception as exc:
            print("warn: 恢复验收前状态失败：%s" % exc)

    _print_table(records)
    print("")
    print("热切换：")
    for item in switches:
        print(
            "  %-10s %7.3f ms  rule_pack=%s merge=%s  pid=%s"
            % (
                item["pack"],
                item["elapsed_ms"],
                item["status"].get("rule_pack"),
                item["status"].get("merge_enabled"),
                item["pid"],
            )
        )
    print("非法包：%s（%s）" % ("已拒绝" if invalid_rejected else "未拒绝", invalid_error or "-"))
    print("进程：pid=%s starttime=%s（全程不变）" % (pid_after_all[0], pid_after_all[1]))

    report = {
        "schema": "demo-rules-verify.v1",
        "contract": "plan/演示规则热重载-总计划-2026-12-17.md §1.5/§4",
        "run_dir": str(run_dir),
        "state_file": str(state_file),
        "original_state": original,
        "final_state": qa.runtime_status(),
        "pid": pid_after_all[0],
        "starttime": pid_after_all[1],
        "rows": records,
        "switches": switches,
        "invalid_pack": {"rejected": invalid_rejected, "error": invalid_error},
        "failures": failures,
        "passed": not failures,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    report_path = run_dir / "verify_demo_rules.json"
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
    print("PASS：§1.5 预期表全部命中，热切换即时生效且进程未重启。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())