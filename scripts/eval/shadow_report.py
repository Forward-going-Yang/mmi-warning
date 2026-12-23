#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 语义模型影子报告：只读 data/shadow/*.jsonl，生成 Markdown 报告。

用法：
    python scripts/eval/shadow_report.py --log-dir data/shadow --days 1
    python scripts/eval/shadow_report.py --log-dir data/shadow --out /tmp/shadow.md

统计口径（需求 §4）：
- 覆盖率 = 已完成影子结果数 / 投递数（metrics.json 的 submitted；缺失时退回已完成数）；
- 一致率 = shadow_level 与 current_level 相同的条数 / 两边都有等级的条数；
- 影子更重 = shadow L1/L2 而 current 为 L3/无；影子更轻 = 反之；
- 延迟 P50/P95、invalid 率、队列丢弃数；
- Top 20 分歧样例（原文/两边等级与理由/引用证据）。
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

LEVEL_RANK = {"L1": 0, "L2": 1, "L3": 2}


def _level_name(value: Any) -> Optional[str]:
    if value is None or value == "" or str(value).lower() == "none":
        return None
    if isinstance(value, int):
        return "L%d" % value if value in (1, 2, 3) else None
    text = str(value).strip().upper()
    if text in ("L1", "L2", "L3"):
        return text
    if text in ("1", "2", "3"):
        return "L" + text
    return None


def _percentile(values: Sequence[int], percentile: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(int(item) for item in values)
    index = max(0, min(len(ordered) - 1, int(math.ceil(percentile / 100.0 * len(ordered))) - 1))
    return ordered[index]


def _fmt_ms(value: Optional[int]) -> str:
    return "—" if value is None else "%dms" % value


def _row_ts(row: Dict[str, Any]) -> int:
    try:
        return int(row.get("ts") or 0)
    except (TypeError, ValueError):
        return 0


def _file_days_ago(path: Path) -> Optional[int]:
    try:
        day = time.mktime(time.strptime(path.stem, "%Y%m%d"))
    except (ValueError, OSError):
        return None
    return int((time.time() - day) // 86400)


def load_rows(log_dir: str, days: int = 0) -> Tuple[List[Dict[str, Any]], List[str]]:
    """读取 JSONL 行；days>0 时只读最近 N 天（按文件名日期）。坏行跳过。"""
    directory = Path(log_dir)
    rows: List[Dict[str, Any]] = []
    files: List[str] = []
    if not directory.is_dir():
        return rows, files
    for path in sorted(directory.glob("*.jsonl")):
        if days > 0:
            age = _file_days_ago(path)
            if age is not None and age > days:
                continue
        files.append(str(path))
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        value = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(value, dict):
                        rows.append(value)
        except OSError:
            continue
    return rows, files


def load_metrics(log_dir: str) -> Dict[str, Any]:
    path = Path(log_dir) / "metrics.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, TypeError, ValueError):
        return {}


def _is_heavier(row: Dict[str, Any], shadow: str, current: Optional[str]) -> bool:
    return shadow in ("L1", "L2") and (current is None or current == "L3")


def _is_lighter(row: Dict[str, Any], shadow: Optional[str], current: Optional[str]) -> bool:
    return (shadow is None or shadow == "L3") and current in ("L1", "L2")


def summarize(
    rows: Sequence[Dict[str, Any]], metrics: Optional[Dict[str, Any]] = None, top: int = 20
) -> Dict[str, Any]:
    """聚合统计（纯函数，离线单测直接覆盖）。"""
    metrics = metrics or {}
    completed = len(rows)
    # metrics 是进程内计数：服务重启后 counter 归零，但 JSONL 仍保留历史行；
    # 用 max(completed, metric_submitted) 防止覆盖率因重启算成 >100%。
    submitted = max(completed, int(metrics.get("submitted") or 0))
    dropped = int(metrics.get("dropped") or 0)
    invalid = sum(1 for row in rows if not row.get("valid"))
    latencies = [
        int(row.get("latency_ms"))
        for row in rows
        if isinstance(row.get("latency_ms"), (int, float))
    ]
    comparable = 0
    consistent = 0
    heavier: List[Dict[str, Any]] = []
    lighter: List[Dict[str, Any]] = []
    other_divergence: List[Dict[str, Any]] = []
    matrix: Dict[str, Dict[str, int]] = {
        "L1": {"L1": 0, "L2": 0, "L3": 0, "none": 0},
        "L2": {"L1": 0, "L2": 0, "L3": 0, "none": 0},
        "L3": {"L1": 0, "L2": 0, "L3": 0, "none": 0},
        "none": {"L1": 0, "L2": 0, "L3": 0, "none": 0},
    }
    for row in rows:
        shadow = _level_name(row.get("shadow_level"))
        current = _level_name(row.get("current_level"))
        matrix[current or "none"][shadow or "none"] += 1
        if current is not None and shadow is not None:
            comparable += 1
            if current == shadow:
                consistent += 1
        if _is_heavier(row, shadow or "", current):
            heavier.append(row)
        elif _is_lighter(row, shadow, current):
            lighter.append(row)
        elif current != shadow:
            other_divergence.append(row)
    divergences: List[Dict[str, Any]] = []
    seen = set()
    for bucket in (heavier, lighter, other_divergence):
        for row in bucket:
            key = (row.get("message_id"), row.get("clue_id"), row.get("text"))
            if key in seen:
                continue
            seen.add(key)
            divergences.append(row)
    divergences.sort(
        key=lambda row: (
            0 if _is_heavier(row, _level_name(row.get("shadow_level")) or "", _level_name(row.get("current_level"))) else 1,
            -_row_ts(row),
        )
    )
    return {
        "files": [],
        "completed": completed,
        "submitted": submitted,
        "dropped": dropped,
        "coverage": (completed / submitted) if submitted else 0.0,
        "drop_rate": (dropped / submitted) if submitted else 0.0,
        "invalid": invalid,
        "invalid_rate": (invalid / completed) if completed else 0.0,
        "latency_p50": _percentile(latencies, 50),
        "latency_p95": _percentile(latencies, 95),
        "latency_max": max(latencies) if latencies else None,
        "comparable": comparable,
        "consistent": consistent,
        "consistency": (consistent / comparable) if comparable else 0.0,
        "heavier": len(heavier),
        "lighter": len(lighter),
        "matrix": matrix,
        "divergences": divergences[: max(0, int(top))],
        "divergence_total": len(divergences),
    }


def _cell(text: Any, limit: int = 80) -> str:
    value = " ".join(str(text or "").split())
    if len(value) > limit:
        value = value[:limit] + "…"
    return value.replace("|", "\\|")


def render_report(summary: Dict[str, Any], files: Optional[Sequence[str]] = None) -> str:
    """汇总 -> Markdown 报告。"""
    files = list(files or [])
    lines: List[str] = []
    lines.append("# 语义模型影子判级报告")
    lines.append("")
    lines.append("- 生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 日志文件：%d 个%s" % (len(files), ("（" + "、".join(Path(f).name for f in files) + "）") if files else ""))
    lines.append("")
    lines.append("## 总览")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("|---|---|")
    lines.append("| 投递 / 完成 / 丢弃 | %d / %d / %d |" % (
        summary.get("submitted", 0), summary.get("completed", 0), summary.get("dropped", 0)))
    lines.append("| 覆盖率（完成/投递） | %.1f%% |" % (float(summary.get("coverage") or 0) * 100))
    lines.append("| 队列丢弃率 | %.2f%% |" % (float(summary.get("drop_rate") or 0) * 100))
    lines.append("| invalid 率 | %.2f%%（%d 条） |" % (
        float(summary.get("invalid_rate") or 0) * 100, int(summary.get("invalid") or 0)))
    lines.append("| 延迟 P50 / P95 / max | %s / %s / %s |" % (
        _fmt_ms(summary.get("latency_p50")), _fmt_ms(summary.get("latency_p95")),
        _fmt_ms(summary.get("latency_max"))))
    lines.append("| 等级一致率（两边都有等级） | %.1f%%（%d/%d） |" % (
        float(summary.get("consistency") or 0) * 100,
        int(summary.get("consistent") or 0), int(summary.get("comparable") or 0)))
    lines.append("| 影子更重（L1/L2 vs L3/无） | %d 条 |" % int(summary.get("heavier") or 0))
    lines.append("| 影子更轻（L3/无 vs L1/L2） | %d 条 |" % int(summary.get("lighter") or 0))
    lines.append("| 分歧样例总数 | %d 条 |" % int(summary.get("divergence_total") or 0))
    lines.append("")
    lines.append("## 等级分布（行=当前，列=影子）")
    lines.append("")
    lines.append("| 当前 \\ 影子 | L1 | L2 | L3 | 无 |")
    lines.append("|---|---|---|---|---|")
    matrix = summary.get("matrix") or {}
    for current in ("L1", "L2", "L3", "none"):
        row = matrix.get(current) or {}
        lines.append("| %s | %d | %d | %d | %d |" % (
            current,
            int(row.get("L1") or 0), int(row.get("L2") or 0),
            int(row.get("L3") or 0), int(row.get("none") or 0)))
    lines.append("")
    lines.append("## Top 分歧样例")
    lines.append("")
    divergences = list(summary.get("divergences") or [])
    if not divergences:
        lines.append("（无分歧样例）")
    for index, row in enumerate(divergences, start=1):
        shadow_level = _level_name(row.get("shadow_level"))
        current_level = _level_name(row.get("current_level"))
        shadow = shadow_level or "无"
        current = current_level or "无"
        kind = "影子更重" if _is_heavier(row, shadow_level or "", current_level) else (
            "影子更轻" if _is_lighter(row, shadow_level, current_level) else "等级不同"
        )
        if kind == "影子更重":
            tag = "影子更重（可能漏判）"
        elif kind == "影子更轻":
            tag = "影子更轻（可能误报）"
        else:
            tag = "等级不同"
        lines.append("### %d. [%s] %s" % (index, tag, _cell(row.get("text"), 120)))
        lines.append("")
        lines.append("- 当前：%s · rule=%s · ai_called=%s · reason=%s" % (
            current, _cell(row.get("current_rule"), 40) or "—",
            bool(row.get("current_ai_called")), _cell(row.get("current_reason"), 120) or "—"))
        lines.append("- 影子：%s · risk=%s · semantic=%s · conf=%.2f · %s" % (
            shadow, _cell(row.get("shadow_risk"), 20) or "—",
            _cell(row.get("shadow_semantic"), 20) or "—",
            float(row.get("shadow_confidence") or 0),
            _fmt_ms(row.get("latency_ms") if isinstance(row.get("latency_ms"), (int, float)) else None)))
        lines.append("- 影子理由：%s" % (_cell(row.get("shadow_reason"), 160) or "—"))
        if row.get("evidence_quote"):
            lines.append("- 证据引用：%s" % _cell(row.get("evidence_quote"), 120))
        if not row.get("valid"):
            lines.append("- 校验：invalid（%s）" % _cell(row.get("error"), 120))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_report(log_dir: str, days: int = 0, top: int = 20) -> Tuple[str, Dict[str, Any]]:
    rows, files = load_rows(log_dir, days=days)
    metrics = load_metrics(log_dir)
    summary = summarize(rows, metrics, top=top)
    summary["files"] = files
    return render_report(summary, files), summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="语义模型影子报告（只读 JSONL）")
    parser.add_argument("--log-dir", default="data/shadow", help="影子日志目录")
    parser.add_argument("--days", type=int, default=0, help="只统计最近 N 天；0=全部")
    parser.add_argument("--top", type=int, default=20, help="分歧样例条数")
    parser.add_argument("--out", default="", help="输出 Markdown 路径（默认写日志目录）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report, summary = build_report(args.log_dir, days=args.days, top=args.top)
    out_path = args.out
    if not out_path:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_path = str(Path(args.log_dir) / ("shadow_report_%s.md" % stamp))
    try:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(report, encoding="utf-8")
    except OSError as exc:
        print("写报告失败：%s" % exc)
        return 1
    print("报告已写入：%s" % out_path)
    print(
        "投递=%d 完成=%d 覆盖=%.1f%% 丢弃=%d(%.2f%%) invalid=%.2f%% 一致=%.1f%% 更重=%d 更轻=%d"
        % (
            summary.get("submitted", 0),
            summary.get("completed", 0),
            float(summary.get("coverage") or 0) * 100,
            summary.get("dropped", 0),
            float(summary.get("drop_rate") or 0) * 100,
            float(summary.get("invalid_rate") or 0) * 100,
            float(summary.get("consistency") or 0) * 100,
            summary.get("heavier", 0),
            summary.get("lighter", 0),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
