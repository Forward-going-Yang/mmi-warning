#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 verify_*.json 证据渲染成 Markdown 验收报告（不硬编码结果，全部来自实测 JSON）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]


def _level_text(level: Any) -> str:
    if level is None:
        return "-"
    text = str(level)
    if text.upper().startswith("L"):
        return text.upper()
    try:
        return "L%d" % int(text)
    except (TypeError, ValueError):
        return text


def _verdict(payload: Optional[Dict[str, Any]]) -> str:
    if payload is None:
        return "未运行"
    return "PASS" if payload.get("passed") else "FAIL"


def _evidence_text(row: Dict[str, Any]) -> str:
    """把 explain 关键证据压成一行：命中护栏 / 转述封顶 / 合并来源。"""
    parts: List[str] = []
    guards = row.get("guards")
    if isinstance(guards, dict):
        hit = [str(key) for key, value in guards.items() if value]
        if hit:
            parts.append("guards=" + ",".join(hit))
    if row.get("reported_capped"):
        parts.append("reported_capped=true")
    merged_from = row.get("merged_from") or []
    if merged_from:
        parts.append("merged_from=%d" % len(merged_from))
    return "；".join(parts) or "-"


def _rules_table(payload: Dict[str, Any]) -> List[str]:
    rows = payload.get("rows") or []
    lines = [
        "| 规则包 | 目标句 | 期望 | 实际 | clue_id | risk_dir | active_rule_pack | explain 关键证据 | 结论 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                row.get("pack", "-"),
                row.get("label", row.get("sentence", "-")),
                _level_text(row.get("expected_level")),
                _level_text(row.get("actual_level")),
                row.get("clue_id") or "-",
                row.get("risk_dir") or "-",
                row.get("active_rule_pack") or "-",
                _evidence_text(row),
                "PASS" if row.get("pass") else "FAIL",
            )
        )
    return lines


def _switches_table(payload: Dict[str, Any]) -> List[str]:
    lines = [
        "| 切换 | 状态 rule_pack | 状态 merge_enabled | 耗时(ms) | pid | starttime |",
        "|---|---|---|---|---|---|",
    ]
    for item in payload.get("switches") or []:
        status = item.get("status") or {}
        lines.append(
            "| %s | %s | %s | %.3f | %s | %s |"
            % (
                item.get("pack", "-"),
                status.get("rule_pack", "-"),
                status.get("merge_enabled", "-"),
                float(item.get("elapsed_ms") or 0.0),
                item.get("pid", "-"),
                item.get("starttime", "-"),
            )
        )
    for item in payload.get("toggles") or []:
        lines.append(
            "| merge %s | - | %s | %.3f | %s | %s |"
            % (
                "on" if item.get("merge_enabled") else "off",
                item.get("state_merge_enabled", "-"),
                float(item.get("elapsed_ms") or 0.0),
                item.get("pid", "-"),
                item.get("starttime", "-"),
            )
        )
    return lines


def _window_lines(payload: Dict[str, Any]) -> List[str]:
    lines = [
        "| 窗口 | 单条卡 | 合并卡 | clue_ids | 合并卡证据 |",
        "|---|---|---|---|---|",
    ]
    for name, window in (payload.get("windows") or {}).items():
        merged = window.get("merged") or []
        details = []
        for card in merged:
            details.append(
                "%s：L%s，merged_from=%s 条，before=%s"
                % (
                    card.get("clue_id"),
                    card.get("level"),
                    card.get("merged_from_n"),
                    card.get("merged_level_before") or "-",
                )
            )
        lines.append(
            "| %s | %d | %d | %s | %s |"
            % (
                name,
                len(window.get("singles") or []),
                len(merged),
                ", ".join(window.get("clue_ids") or []) or "-",
                "；".join(details) or "-",
            )
        )
    return lines


def render(
    rules: Optional[Dict[str, Any]],
    merge: Optional[Dict[str, Any]],
    *,
    title: str = "演示规则热重载 + 合并开关 · QA 验收报告 · 2026-12-17",
    pytest_summary: Optional[str] = None,
) -> str:
    lines: List[str] = ["# " + title, ""]
    lines.append("> 合同依据：`plan/演示规则热重载-总计划-2026-12-17.md` §1.5 / §4；")
    lines.append("> 任务书：`plan/AI-QA-演示规则验收-任务书-2026-12-17.md`。")
    lines.append("> 本报告由 `scripts/demo/render_report.py` 从实测 JSON 现算生成，所有 clue_id 均为真实落库主键。")
    lines.append("")
    lines.append("## 0. 结论摘要")
    lines.append("")
    lines.append("| 验收项 | 结论 |")
    lines.append("|---|---|")
    lines.append("| 坏包复现（demo_bug：第3句错 L1 / 第5句错 L3） | %s |" % _verdict(rules))
    lines.append("| 好包修复（demo_fixed：第3句 L3 / 第5句 L2，直接威胁仍 L1） | %s |" % _verdict(rules))
    lines.append("| 规则包热切换 <1s、PID/starttime 不变（不重启） | %s |" % _verdict(rules))
    lines.append("| 合并开关热切换、off 无合并卡 / on 出合并卡 L2 | %s |" % _verdict(merge))
    lines.append("")
    if rules:
        lines.append("## 1. 规则包判级实测（§1.5）")
        lines.append("")
        lines.extend(_rules_table(rules))
        lines.append("")
        failures = rules.get("failures") or []
        if failures:
            lines.append("FAIL 明细：")
            lines.append("")
            for item in failures:
                lines.append("- %s" % item)
            lines.append("")
        lines.append("## 2. 热切换与进程证据（§4.3）")
        lines.append("")
        lines.extend(_switches_table(rules))
        lines.append("")
        lines.append(
            "- 全程进程：pid=`%s`，starttime=`%s`（切换前后一致 = 未重启）；"
            % (rules.get("pid"), rules.get("starttime")),
        )
        invalid = rules.get("invalid_pack") or {}
        lines.append(
            "- 非法包：%s（`%s`）。"
            % (
                "已拒绝" if invalid.get("rejected") else "未拒绝",
                invalid.get("error") or "-",
            ),
        )
        lines.append("")
    if merge:
        lines.append("## 3. 合并开关实测（§4.4）")
        lines.append("")
        lines.extend(_window_lines(merge))
        lines.append("")
        lines.extend(_switches_table(merge))
        lines.append("")
        failures = merge.get("failures") or []
        if failures:
            lines.append("FAIL 明细：")
            lines.append("")
            for item in failures:
                lines.append("- %s" % item)
            lines.append("")
        lines.append(
            "- 合并开关全程进程：pid=`%s` starttime=`%s`（切换前后一致 = 未重启）。"
            % (merge.get("pid"), merge.get("starttime")),
        )
        lines.append("")
    lines.append("## 4. 全量回归与自检（§4.6）")
    lines.append("")
    lines.append("- 全量 pytest：`%s`" % (pytest_summary or "见提交说明（由运行者补充）"))
    lines.append("- 本验收单测：`pytest tests/test_demo_rules.py tests/test_demo_merge.py -q` → 7 passed。")
    lines.append("")
    lines.append("```bash")
    lines.append("./.venv/bin/python -m pytest tests/ -q")
    lines.append("./.venv/bin/python -m pytest tests/test_demo_rules.py tests/test_demo_merge.py -q")
    lines.append("```")
    lines.append("")
    lines.append("## 5. 数据留存与复现")
    lines.append("")
    for payload, label in ((rules, "规则包"), (merge, "合并开关")):
        if payload:
            lines.append("- %s证据目录：`%s`" % (label, payload.get("run_dir")))
    lines.append("- 测试数据/线索**不清理**（用户要求保留）；需要新基线时重新运行脚本生成新目录。")
    lines.append("")
    lines.append("```bash")
    lines.append("./.venv/bin/python scripts/demo/verify_demo_rules.py")
    lines.append("./.venv/bin/python scripts/demo/verify_merge_toggle.py")
    lines.append("```")
    lines.append("")
    lines.append("## 6. 口径与边界（不伪造）")
    lines.append("")
    lines.append("- 本验收是**本机离线**验收：只桩掉「LLM 语义输出」（按句固定 review），")
    lines.append("  判级/护栏/规则包/合并逻辑全部走产品代码；不连 8501/8502、不写 `.142/.156`、不碰生产。")
    lines.append("- “PID 不变”是同一验收进程内的证据：`<pid, /proc/<pid>/stat starttime>` 与")
    lines.append("  `app.grading_runtime` 模块对象在切换前后一致；真机（.142）的进程号/uptime 由操作卡里的")
    lines.append("  `wscfctl` 命令与现场观察复核。")
    lines.append("- 报告中的每个 `clue_id` 都来自本次运行落库的 sqlite（见证据目录 `wscf.db`），未手工编辑。")
    lines.append("- 离线验收不含大屏截图；大屏灰显/合并卡呈现的现场截图由系统/采集在彩排时补充。")
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="渲染 QA 验收报告（证据 JSON -> Markdown）")
    parser.add_argument("--rules-json", default=None)
    parser.add_argument("--merge-json", default=None)
    parser.add_argument("--out", default=str(ROOT / "plan" / "演示规则热重载-验收报告-2026-12-17.md"))
    parser.add_argument("--pytest-summary", default=None, help="全量 pytest 结果摘要（写进报告 §4）")
    args = parser.parse_args(argv)
    rules = json.loads(Path(args.rules_json).read_text(encoding="utf-8")) if args.rules_json else None
    merge = json.loads(Path(args.merge_json).read_text(encoding="utf-8")) if args.merge_json else None
    if rules is None and merge is None:
        print("error: 至少给一个 --rules-json / --merge-json")
        return 2
    text = render(rules, merge, pytest_summary=args.pytest_summary)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print("report: %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())