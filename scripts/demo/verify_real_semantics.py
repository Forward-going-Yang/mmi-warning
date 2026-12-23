# -*- coding: utf-8 -*-
"""隔离真语义矩阵：去 demo_force + 真实配置故障 + T2 的本地验收脚本。

只桩 LLM 语义输出（scripts/demo/real_semantics.py，来自真实 7B/4B 输出）；
护栏、规则包、封顶、决策、落库、窗口全部走产品代码；临时 sqlite；
不联网、不写生产库、不调用 .142/.156。

运行：./.venv/bin/python scripts/demo/verify_real_semantics.py
报告：data/demo_verify/<timestamp>-real-semantics/（保留，不清理）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.demo import demo_common as qa  # noqa: E402
from app import grading_context as gc  # noqa: E402
from scripts.demo.real_semantics import (  # noqa: E402
    LIVE_DAILY,
    LIVE_S3,
    LIVE_S5,
    LIVE_S7,
    VARIANTS,
    review_for,
)

PACKS = ("demo_bug", "demo_fixed", "prod")

CASES = [
    ("s3", LIVE_S3),
    ("s5", LIVE_S5),
    ("s7", LIVE_S7),
    ("daily", LIVE_DAILY),
    ("s3v", VARIANTS["s3v"]),
    ("s5v", VARIANTS["s5v"]),
    ("s7v", VARIANTS["s7v"]),
]

EXPECTED: Dict[str, Dict[str, Optional[int]]] = {
    "demo_bug": {"s3": 1, "s5": 3, "s7": 1, "daily": None, "s3v": 1, "s5v": 3, "s7v": 1},
    "demo_fixed": {"s3": 3, "s5": 2, "s7": 1, "daily": None, "s3v": 3, "s5v": 2, "s7v": 1},
    "prod": {"s3": None, "s5": 2, "s7": 1, "daily": None, "s3v": None, "s5v": 2, "s7v": 1},
}


def _clues_for(harness: qa.DemoHarness, session: str) -> List[Dict[str, Any]]:
    rows = [
        c
        for c in harness.clues()
        if c["node_id"] == session and not qa.is_merged(c)
    ]
    return sorted(rows, key=lambda item: (int(item["level"]), item["clue_id"]))


def _explain_view(clue: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not clue:
        return {}
    ex = clue.get("explain") or {}
    return {
        "clue_id": clue.get("clue_id"),
        "level": clue.get("level"),
        "risk_dir": clue.get("risk_dir"),
        "semantic": (ex.get("semantic") or {}).get("label"),
        "scene": (ex.get("scene") or {}).get("state"),
        "reported_capped": ex.get("reported_capped"),
        "reported_capped_to": ex.get("reported_capped_to"),
        "consistency": ex.get("consistency"),
        "active_rule_pack": ex.get("active_rule_pack"),
        "raw_text": ex.get("raw_text"),
        "evidence_quote": ex.get("evidence_quote"),
    }


def main() -> int:
    qa.require_runtime()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_dir = ROOT / "data" / "demo_verify" / (stamp + "-real-semantics")
    run_dir.mkdir(parents=True, exist_ok=True)
    state_file = run_dir / "grading_runtime.yaml"
    for key in qa.STATE_ENV_KEYS:
        __import__("os").environ[key] = str(state_file)
    qa.isolate_state_file(state_file)
    harness = qa.DemoHarness(run_dir / "demo")
    harness.pipe._context_semantic_review = (  # type: ignore[assignment]
        lambda payload: review_for(str((payload or {}).get("transcript") or ""))
    )

    checks: List[Dict[str, Any]] = []
    failures: List[str] = []

    def check(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            failures.append("%s: %r" % (name, detail))

    # 1) 配置/代码：没有 demo_force；上下文窗与预期一致。
    bug_pack = qa.runtime_module().load_rule_pack("demo_bug")
    fixed_pack = qa.runtime_module().load_rule_pack("demo_fixed")
    prod_pack = qa.runtime_module().load_rule_pack("prod")
    check("config.demo_bug.no_force", "demo_force" not in bug_pack)
    check("config.demo_fixed.no_force", "demo_force" not in fixed_pack)
    check("config.demo_bug.window", bug_pack.get("context_window_s") == 8, bug_pack.get("context_window_s"))
    check("config.demo_fixed.window", fixed_pack.get("context_window_s") == 8, fixed_pack.get("context_window_s"))
    check("config.prod.window", prod_pack.get("context_window_s") is None, prod_pack.get("context_window_s"))
    check("code.no_demo_force_attr", not hasattr(gc, "demo_force_hit") and not hasattr(gc, "load_demo_force_rules"))

    # 2) T2：上下文窗与 merge 调度窗口。
    qa.set_rule_pack("demo_bug")
    qa.set_merge_enabled(False)
    check("t2.demo_bug.window_ms", harness.pipe._context_window_ms() == 8000, harness.pipe._context_window_ms())
    check("t2.demo_bug.merge_off", harness.pipe._effective_window_ms() == 8000, harness.pipe._effective_window_ms())
    qa.set_merge_enabled(True)
    check("t2.demo_bug.merge_on", harness.pipe._effective_window_ms() == 60000, harness.pipe._effective_window_ms())
    qa.set_merge_enabled(False)
    qa.set_rule_pack("demo_fixed")
    check("t2.demo_fixed.window_ms", harness.pipe._context_window_ms() == 8000, harness.pipe._context_window_ms())
    check("t2.demo_fixed.merge_off", harness.pipe._effective_window_ms() == 8000, harness.pipe._effective_window_ms())
    qa.set_rule_pack("prod")
    check("t2.prod.window_ms", harness.pipe._context_window_ms() == 60000, harness.pipe._context_window_ms())
    check("t2.prod.merge_off", harness.pipe._effective_window_ms() == 60000, harness.pipe._effective_window_ms())

    # 3) 三包 × 7 句（含稿中复测变体）矩阵。
    matrix: List[Dict[str, Any]] = []
    base_ts = 20_000_000
    for p_index, pack in enumerate(PACKS):
        qa.set_rule_pack(pack)
        qa.set_merge_enabled(False)
        for c_index, (tag, text) in enumerate(CASES):
            session = "rs-%s-%s" % (pack, tag)
            ts = base_ts + (p_index * 10 + c_index) * 120_000
            harness.ingest(session, text, ts=ts)
            harness.finalize(session)
            clues = _clues_for(harness, session)
            clue = clues[0] if clues else None
            want = EXPECTED[pack][tag]
            actual = int(clue["level"]) if clue else None
            ok = actual == want
            row = {
                "pack": pack,
                "tag": tag,
                "text": text,
                "expected": want,
                "actual": actual,
                "clue": _explain_view(clue),
                "clue_count": len(clues),
            }
            matrix.append(row)
            check("%s/%s.level" % (pack, tag), ok, {"expected": want, "actual": actual, "clue_id": clue and clue.get("clue_id")})
            if clue is not None:
                dump = json.dumps(clue.get("explain") or {}, ensure_ascii=False)
                check("%s/%s.no_demo_force" % (pack, tag), "demo_force" not in dump)
                check("%s/%s.risk_dir" % (pack, tag), str(clue.get("risk_dir")) == "assault", clue.get("risk_dir"))
            if pack == "demo_bug" and tag == "s3":
                ex = clue.get("explain") if clue else {}
                check("demo_bug/s3.semantic_fiction", (ex.get("semantic") or {}).get("label") == "fiction", ex.get("semantic"))
                check("demo_bug/s3.scene_excluded", (ex.get("scene") or {}).get("state") == "excluded", ex.get("scene"))
                check("demo_bug/s3.consistency_ok", ex.get("consistency") == "ok", ex.get("consistency"))
            if pack == "demo_bug" and tag == "s5":
                ex = clue.get("explain") if clue else {}
                check("demo_bug/s5.reported_capped", ex.get("reported_capped") is True, ex.get("reported_capped"))
                check("demo_bug/s5.capped_to_3", ex.get("reported_capped_to") == 3, ex.get("reported_capped_to"))

    # 4) 落盘 + 终端表格。
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scope": "isolated DemoHarness + real-semantics stubs; no production/network",
        "checks": checks,
        "matrix": matrix,
        "failures": failures,
        "pass": not failures,
    }
    (run_dir / "real_semantics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md: List[str] = []
    md.append("# 隔离真语义矩阵 · 去 demo_force · %s" % stamp)
    md.append("")
    md.append("方法：真实 7B/4B 语义桩 + 产品判级/护栏/规则包/落库/窗口；临时 sqlite；不联网、不写生产。")
    md.append("")
    md.append("| 包 | 句 | 期望 | 实际 | clue_id | semantic | scene | reported_capped_to |")
    md.append("|---|---|---|---|---|---|---|---|")
    for row in matrix:
        c = row["clue"] or {}
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            row["pack"], row["tag"],
            "-" if row["expected"] is None else "L%d" % row["expected"],
            "-" if row["actual"] is None else "L%d" % row["actual"],
            c.get("clue_id") or "-", c.get("semantic") or "-", c.get("scene") or "-",
            c.get("reported_capped_to") if c.get("reported_capped_to") is not None else "-",
        ))
    md.append("")
    md.append("## 检查")
    md.append("PASS %d / FAIL %d" % (len([c for c in checks if c["ok"]]), len(failures)))
    for f in failures:
        md.append("- FAIL %s" % f)
    (run_dir / "real_semantics.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print("运行目录：%s" % run_dir)
    print("%-10s %-6s %-5s %-5s %-9s %-9s %-9s %-8s %s" % ("pack", "tag", "want", "got", "clue_id", "semantic", "scene", "cap_to", "verdict"))
    for row in matrix:
        c = row["clue"] or {}
        print("%-10s %-6s %-5s %-5s %-9s %-9s %-9s %-8s %s" % (
            row["pack"], row["tag"],
            "-" if row["expected"] is None else "L%d" % row["expected"],
            "-" if row["actual"] is None else "L%d" % row["actual"],
            c.get("clue_id") or "-", c.get("semantic") or "-", c.get("scene") or "-",
            c.get("reported_capped_to") if c.get("reported_capped_to") is not None else "-",
            "PASS" if row["expected"] == row["actual"] else "FAIL",
        ))
    print("")
    print("checks: PASS %d / FAIL %d" % (len([c for c in checks if c["ok"]]), len(failures)))
    for f in failures:
        print("FAIL", f)
    print("报告：%s" % (run_dir / "real_semantics.json"))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
