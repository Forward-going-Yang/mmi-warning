#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0「现状基线」：用当前线上代码已产生的 PG 真实数据离线回放判级呈现。

只读脚本：只 SELECT core.transcripts / core.clues，不写库、不改仓库。
目标：量化 v2（当前线上代码）判级的呈现问题，为 v3 改造提供同一批真实数据的
对照基线，而不是设想值。

用法（在 wscf-node 192.168.1.156 上执行）：
  /home/wscf/center-venv/bin/python scripts/replay_current_grading.py \
      --dsn 'postgresql://wscf:***@127.0.0.1:5432/wscf_portal' \
      --days 30 --out /tmp/replay_current.json

输出：
  1) JSON 报告（--out）；
  2) Markdown 摘要到 stdout。

口径说明
--------
* 时间窗：以数据库当前时间 clock_timestamp() 为右端，往前 --days 天；
  ts 为毫秒 epoch，与库内一致。
* 句子与线索关联：core.clues 与 core.transcripts 都按“事件 ts”落库，且同一
  事件的 node_id 相同；因此用 (node_id, ts) 精确关联（2026-12-06 实测
  397/397 条线索均可精确关联；关联不上的线索单独计数）。
* 「疑似转述/影视/玩笑」是关键词启发式，不是语义判定：命中任一 marker 即
  归入该类，用于暴露“当前按单句判级把转述/测试当实时风险”的规模。
* 「硬信号召回」是召回代理指标：含硬信号词的句子中出 L1 的比例，不等于
  真实警情召回（后者需人工标注）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime

# ---------------------------------------------------------------------------
# 词表 / 常量（P0 口径，来自任务定义）
# ---------------------------------------------------------------------------

# 任务给定的「疑似转述/影视/玩笑」核心词
NARRATIVE_CORE = [
    "他说", "她说", "以前", "电影", "电视", "剧情",
    "假如", "如果", "测试", "玩笑", "故事",
]

# 扩展词：仅用于“扩展口径”二次统计，核心口径仍以上表为准
NARRATIVE_EXTRA = [
    "听说", "据说", "开玩笑", "小说", "演戏", "节目", "新闻",
    "短视频", "抖音", "游戏", "假设", "要是", "做梦", "之前", "上次",
    "别人说", "朋友说",
]

NARRATIVE_EXTENDED = NARRATIVE_CORE + NARRATIVE_EXTRA

# 任务给定的硬信号词表
HARD_SIGNAL_WORDS = [
    "救命", "我不行了", "别打了", "打死",
    "捅死", "流血", "自杀", "想死",
]

# 文档中写死的 v2 实测样例（2026-12-06，PG 真实数据），用于对照/标注来源；
# 本报告其余数字全部由本次回放实时计算。
BASELINE_REFERENCES = {
    "corpus": {
        "value": "现有 930+ 条真实转写",
        "source": "docs/grading-model.md 第 9 节（P0 校准与验收）",
    },
    "v2_measured_examples": [
        {
            "text": "那个人拿着刀把人打死了。",
            "level": 2,
            "risk_dir": "assault",
            "note": "上下文是转述/影视，当前按实时风险判 L2",
            "source": "docs/grading-model.md 顶部「当前代码（v2）实测行为」",
        },
        {
            "text": "他说以前看见过有人在街上打叫。",
            "level": 3,
            "note": "转述句仍出 L3 线索",
            "source": "docs/grading-model.md 顶部「当前代码（v2）实测行为」",
        },
        {
            "text": "我不行了",
            "level": 1,
            "note": "硬信号快通道，属正确行为",
            "source": "docs/grading-model.md 顶部「当前代码（v2）实测行为」",
        },
    ],
    "note": "以上为文档写死的 v2 实测样例；本脚本同口径用真实 PG 数据重算，可逐条核对。",
}

# v3 门禁（目标值，不是现状），来源 docs/grading-model.md 第 9 节
V3_TARGETS = [
    ("每 100 条转写出线索数", "≤ 5", "docs/grading-model.md 第 9 节"),
    ("转述/影视/玩笑类误报", "相对 v2 下降 ≥ 50%", "docs/grading-model.md 第 9 节"),
    ("硬信号（C 类真实报警）召回", "100% 不降", "docs/grading-model.md 第 9 节"),
    ("L1 精确率", "≥ 80%", "docs/grading-model.md 第 9 节"),
    ("L2 精确率", "≥ 60%", "docs/grading-model.md 第 9 节"),
]


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def connect(dsn: str):
    """优先 psycopg3（.156 的 center-venv 已装），回退 psycopg2。"""
    try:
        import psycopg  # type: ignore

        return psycopg.connect(dsn), "psycopg3"
    except ImportError:
        import psycopg2  # type: ignore

        return psycopg2.connect(dsn), "psycopg2"


def fetch_rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        cols = [getattr(d, "name", d[0]) for d in (cur.description or [])]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        cur.close()


def fetch_one(conn, sql: str, params=()):
    rows = fetch_rows(conn, sql, params)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def redact_dsn(dsn: str) -> str:
    """隐藏 DSN 里的密码，避免报告带明文口令。"""
    if "@" not in dsn:
        return dsn
    head, tail = dsn.split("@", 1)
    if "://" in head:
        scheme, rest = head.split("://", 1)
        if ":" in rest:
            user = rest.split(":", 1)[0]
            head = "%s://%s:***" % (scheme, user)
    return head + "@" + tail


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fmt_ts(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "-"


def pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 2) if den else 0.0


def matched(text: str, words) -> list[str]:
    return [w for w in words if w and w in text]


def hist_levels(clues) -> dict:
    hist = {"1": 0, "2": 0, "3": 0}
    for c in clues:
        key = str(int(c.get("level") or 0))
        if key in hist:
            hist[key] += 1
    return hist


def hist_attr(rows, attr: str) -> dict:
    counter = Counter(str(r.get(attr) or "") for r in rows)
    return {k: v for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))}


def md_table(headers, rows) -> str:
    def cell(value) -> str:
        text = "" if value is None else str(value)
        return text.replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(cell(h) for h in headers) + " |"]
    lines.append("|" + "|".join(["---"] * len(headers)) + "|")
    for row in rows:
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
    return "\n".join(lines)


def truncate(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 核心分析
# ---------------------------------------------------------------------------


def load_data(conn, start_ms: int, end_ms: int):
    transcripts = fetch_rows(
        conn,
        """
        SELECT id, node_id, ts, text, emotion_label, emotion_score
        FROM core.transcripts
        WHERE ts >= %s AND ts <= %s
        ORDER BY ts ASC, id ASC
        """,
        (start_ms, end_ms),
    )
    clues = fetch_rows(
        conn,
        """
        SELECT clue_id, node_id, ts, level, risk_dir, confidence,
               chair_summary, status, is_conclusion
        FROM core.clues
        WHERE ts >= %s AND ts <= %s
        ORDER BY ts DESC
        """,
        (start_ms, end_ms),
    )
    return transcripts, clues


def build_records(transcripts, clues):
    """把线索按 (node_id, ts) 挂到句子上，并标注启发式命中。"""
    clue_index: dict[tuple, list[dict]] = defaultdict(list)
    for clue in clues:
        clue_index[(str(clue["node_id"]), int(clue["ts"]))].append(clue)

    records = []
    for tr in transcripts:
        text = str(tr.get("text") or "")
        key = (str(tr.get("node_id")), int(tr.get("ts")))
        attached = clue_index.get(key, [])
        levels = [int(c["level"]) for c in attached if c.get("level") is not None]
        records.append(
            {
                "id": tr.get("id"),
                "node_id": key[0],
                "ts": key[1],
                "text": text,
                "emotion_label": tr.get("emotion_label"),
                "emotion_score": tr.get("emotion_score"),
                "clues": attached,
                "has_clue": bool(attached),
                "level": min(levels) if levels else None,
                "narrative_core": matched(text, NARRATIVE_CORE),
                "narrative_ext": matched(text, NARRATIVE_EXTENDED),
                "hard": matched(text, HARD_SIGNAL_WORDS),
            }
        )

    # 关联不上的线索（如纯声学事件、无文本事件）
    matched_keys = {(r["node_id"], r["ts"]) for r in records}
    unmatched_clues = [
        c for key, cs in clue_index.items() if key not in matched_keys for c in cs
    ]
    return records, clue_index, unmatched_clues


def group_stats(records_list):
    """对一组句子统计：句数、出线索数/比例、级别分布。"""
    n = len(records_list)
    hit = [r for r in records_list if r["has_clue"]]
    hist = {"1": 0, "2": 0, "3": 0}
    for r in hit:
        key = str(int(r["level"])) if r["level"] is not None else "0"
        if key in hist:
            hist[key] += 1
    return {
        "sentences": n,
        "with_clue": len(hit),
        "clue_sentence_pct": pct(len(hit), n),
        "no_clue": n - len(hit),
        "level_distribution": hist,
        "L1": hist["1"],
        "L2": hist["2"],
        "L3": hist["3"],
    }


def analyze_narrative(records, clues):
    per_marker = []
    for marker in NARRATIVE_EXTENDED:
        subset = [r for r in records if marker in r["text"]]
        per_marker.append(
            {
                "marker": marker,
                "in_core": marker in NARRATIVE_CORE,
                **group_stats(subset),
            }
        )

    core_subset = [r for r in records if r["narrative_core"]]
    ext_subset = [r for r in records if r["narrative_ext"]]
    core_clue_ids = {c["clue_id"] for r in core_subset for c in r["clues"]}
    ext_clue_ids = {c["clue_id"] for r in ext_subset for c in r["clues"]}
    return {
        "definition": "文本包含任一 marker 的句子；关键词启发式，非语义判定",
        "core_markers": NARRATIVE_CORE,
        "extended_markers": NARRATIVE_EXTRA,
        "core": group_stats(core_subset),
        "extended": group_stats(ext_subset),
        "clues_on_core_sentences": len(core_clue_ids),
        "clues_on_extended_sentences": len(ext_clue_ids),
        "share_of_all_clues_core_pct": pct(len(core_clue_ids), len(clues)),
        "per_marker": per_marker,
    }


def analyze_hard(records):
    per_word = []
    for word in HARD_SIGNAL_WORDS:
        subset = [r for r in records if word in r["text"]]
        per_word.append({"word": word, **group_stats(subset)})

    subset = [r for r in records if r["hard"]]
    stats = group_stats(subset)
    l1 = stats["L1"]
    misses = [
        {
            "ts": r["ts"],
            "time": fmt_ts(r["ts"]),
            "text": r["text"],
            "level": r["level"],
            "hard_words": r["hard"],
            "with_clue": r["has_clue"],
        }
        for r in subset
        if r["level"] != 1
    ]
    misses.sort(key=lambda x: (x["level"] is not None, x["level"] or 0, -x["ts"]))
    return {
        "definition": "含硬信号词的句子中出 L1 的比例（召回代理，非真实警情召回）",
        "hard_words": HARD_SIGNAL_WORDS,
        "aggregate": {
            **stats,
            "L1_recall_pct": pct(l1, stats["sentences"]),
            "clue_recall_pct": stats["clue_sentence_pct"],
        },
        "per_word": per_word,
        "non_L1_examples": misses[:10],
    }


def pick_typical_samples(clues, records, limit=20):
    """按 L1/L2/L3 配额挑选典型线索，保证三级都可见。"""
    by_ts = {}
    for r in records:
        by_ts.setdefault((r["node_id"], r["ts"]), r)

    quotas = {1: 8, 2: 6, 3: 6}
    picked = []
    for level in (1, 2, 3):
        bucket = [c for c in clues if int(c.get("level") or 0) == level]
        picked.extend(bucket[: quotas.get(level, 0)])
    if len(picked) < limit:
        chosen = {c["clue_id"] for c in picked}
        for c in clues:
            if c["clue_id"] not in chosen:
                picked.append(c)
                chosen.add(c["clue_id"])
                if len(picked) >= limit:
                    break

    samples = []
    for clue in picked[:limit]:
        rec = by_ts.get((str(clue["node_id"]), int(clue["ts"])))
        samples.append(
            {
                "ts": int(clue["ts"]),
                "time": fmt_ts(clue["ts"]),
                "clue_id": clue["clue_id"],
                "level": int(clue.get("level") or 0),
                "risk_dir": clue.get("risk_dir"),
                "confidence": clue.get("confidence"),
                "chair_summary": clue.get("chair_summary") or "",
                "text": rec["text"] if rec else "",
                "matched_narrative": rec["narrative_core"] if rec else [],
                "matched_hard": rec["hard"] if rec else [],
                "has_transcript": bool(rec),
            }
        )
    samples.sort(key=lambda x: -x["ts"])
    return samples


def pick_narrative_clue_examples(clues, records, limit=12):
    """转述/影视/玩笑类句子上仍出线索的样例（误判候选）。"""
    by_ts = {}
    for r in records:
        by_ts.setdefault((r["node_id"], r["ts"]), r)
    out = []
    for clue in clues:
        rec = by_ts.get((str(clue["node_id"]), int(clue["ts"])))
        if not rec or not rec["narrative_core"]:
            continue
        out.append(
            {
                "ts": int(clue["ts"]),
                "time": fmt_ts(clue["ts"]),
                "level": int(clue.get("level") or 0),
                "risk_dir": clue.get("risk_dir"),
                "chair_summary": clue.get("chair_summary") or "",
                "text": rec["text"],
                "matched_narrative": rec["narrative_core"],
                "matched_hard": rec["hard"],
            }
        )
    out.sort(key=lambda x: (x["level"], -x["ts"]))
    return out[:limit]


def build_report(conn, dsn, days, top_samples):
    row = fetch_one(
        conn,
        "SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint AS now_ms",
    )
    end_ms = int(row["now_ms"])
    start_ms = end_ms - int(days) * 86400000

    db_meta = fetch_one(
        conn,
        "SELECT current_database() AS db, current_user AS usr, version() AS version",
    )

    transcripts, clues = load_data(conn, start_ms, end_ms)
    records, _clue_index, unmatched_clues = build_records(transcripts, clues)

    n_tr = len(transcripts)
    n_clue = len(clues)
    clue_sentence_count = sum(1 for r in records if r["has_clue"])
    level_hist = hist_levels(clues)
    risk_hist = hist_attr(clues, "risk_dir")

    totals = {
        "transcripts": n_tr,
        "clues": n_clue,
        "clues_per_100_transcripts": round(100.0 * n_clue / n_tr, 2) if n_tr else 0.0,
        "transcripts_with_clue": clue_sentence_count,
        "transcript_clue_coverage_pct": pct(clue_sentence_count, n_tr),
        "clues_matched_to_transcript": n_clue - len(unmatched_clues),
        "clues_unmatched_to_transcript": len(unmatched_clues),
        "clue_join_rate_pct": pct(n_clue - len(unmatched_clues), n_clue),
        "clue_level_counts": level_hist,
        "clue_level_pct": {
            "1": pct(level_hist["1"], n_clue),
            "2": pct(level_hist["2"], n_clue),
            "3": pct(level_hist["3"], n_clue),
        },
        "risk_dir_distribution": risk_hist,
        "nodes": {
            "transcripts": len({str(r["node_id"]) for r in records}),
            "clues": len({str(c["node_id"]) for c in clues}),
        },
        "data_span": {
            "transcript_min": fmt_ts(min((r["ts"] for r in records), default=0)),
            "transcript_max": fmt_ts(max((r["ts"] for r in records), default=0)),
            "clue_min": fmt_ts(min((int(c["ts"]) for c in clues), default=0)),
            "clue_max": fmt_ts(max((int(c["ts"]) for c in clues), default=0)),
        },
    }

    narrative = analyze_narrative(records, clues)
    hard = analyze_hard(records)
    samples = pick_typical_samples(clues, records, top_samples)
    narrative_examples = pick_narrative_clue_examples(clues, records, 12)

    per100 = totals["clues_per_100_transcripts"]
    comparison = [
        {
            "metric": "每 100 条转写出线索数",
            "v2_live": per100,
            "v3_target": "≤ 5",
            "status": "超标 %.1f 倍" % (per100 / 5.0) if per100 > 5 else "达标",
            "source": "docs/grading-model.md 第 9 节",
        },
        {
            "metric": "转述/影视/玩笑类句子出线索比例",
            "v2_live": "%s%%（%d/%d 句）"
            % (
                narrative["core"]["clue_sentence_pct"],
                narrative["core"]["with_clue"],
                narrative["core"]["sentences"],
            ),
            "v3_target": "相对 v2 下降 ≥ 50%（本项即基线）",
            "status": "基线；改造后用同一批数据复测",
            "source": "本脚本启发式口径 + docs/grading-model.md 第 9 节",
        },
        {
            "metric": "硬信号句子 L1 召回（代理）",
            "v2_live": "%s%%（%d/%d 句）"
            % (
                hard["aggregate"]["L1_recall_pct"],
                hard["aggregate"]["L1"],
                hard["aggregate"]["sentences"],
            ),
            "v3_target": "100% 不降",
            "status": "现状即基线；改造后不得低于此值",
            "source": "本脚本硬信号词表 + docs/grading-model.md 第 9 节",
        },
        {
            "metric": "L1 线索数 / 占比",
            "v2_live": "%d 条 / %s%%" % (level_hist["1"], pct(level_hist["1"], n_clue)),
            "v3_target": "只出需复核线索（无固定配额）",
            "status": "观察项",
            "source": "本脚本实时统计",
        },
        {
            "metric": "L3 线索数 / 占比",
            "v2_live": "%d 条 / %s%%" % (level_hist["3"], pct(level_hist["3"], n_clue)),
            "v3_target": "实时消息不再带等级；L3 不刷屏",
            "status": "v3 呈现目标（文档 8.5 节）",
            "source": "docs/grading-model.md 第 8.5 节",
        },
        {
            "metric": "线索可回查到原句比例",
            "v2_live": "%s%%（%d/%d）"
            % (
                totals["clue_join_rate_pct"],
                totals["clues_matched_to_transcript"],
                n_clue,
            ),
            "v3_target": "点击线索可定位原句（100%）",
            "status": "现状已可精确关联（按 node_id+ts）",
            "source": "本脚本关联结果",
        },
    ]

    return {
        "schema_version": 1,
        "generated_at": now_iso(),
        "script": {
            "path": os.path.abspath(__file__),
            "argv": [
                (arg.replace(dsn, redact_dsn(dsn)) if dsn and dsn in arg else arg)
                for arg in sys.argv
            ],
        },
        "dataset": {
            "dsn": redact_dsn(dsn),
            "database": db_meta.get("db") if db_meta else None,
            "db_user": db_meta.get("usr") if db_meta else None,
            "pg_version": str(db_meta.get("version", "")).split(" on ")[0] if db_meta else None,
            "tables": ["core.transcripts", "core.clues"],
        },
        "window": {
            "days": int(days),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start": fmt_ts(start_ms),
            "end": fmt_ts(end_ms),
        },
        "definitions": {
            "transcript": "core.transcripts 一行 = 一个 4s 片段的 ASR 转写",
            "clue": "core.clues 一行 = 当前流水线判级后落库的一条线索",
            "join": "按 (node_id, ts) 精确关联；ts 为该事件毫秒 epoch",
            "narrative_heuristic": {
                "core_markers": NARRATIVE_CORE,
                "extended_markers": NARRATIVE_EXTRA,
                "note": "关键词启发式，只用于暴露规模，不是语义结论",
            },
            "hard_signal_recall": {
                "words": HARD_SIGNAL_WORDS,
                "note": "含硬信号词的句子中出 L1 的比例；召回代理指标",
            },
        },
        "totals": totals,
        "level_distribution": level_hist,
        "risk_dir_distribution": risk_hist,
        "narrative_heuristic": narrative,
        "hard_signal_recall": hard,
        "typical_clue_samples": samples,
        "narrative_clue_examples": narrative_examples,
        "comparison_table": comparison,
        "v3_targets": [{"metric": m, "target": t, "source": s} for m, t, s in V3_TARGETS],
        "baseline_references": BASELINE_REFERENCES,
    }


# ---------------------------------------------------------------------------
# Markdown 摘要
# ---------------------------------------------------------------------------


def render_markdown(report: dict) -> str:
    w = report["window"]
    t = report["totals"]
    lv = report["level_distribution"]
    lines = []

    lines.append("# 现状基线回放：v2 判级呈现问题（真实 PG 数据）")
    lines.append("")
    lines.append("> 只读回放；数据源 core.transcripts + core.clues，时间窗以数据库当前时间为右端。")
    lines.append("")
    lines.append("- 生成时间：%s" % report["generated_at"])
    lines.append("- 数据窗口：%s ~ %s（%s 天）" % (w["start"], w["end"], w["days"]))
    lines.append(
        "- 数据库：%s（用户 %s，%s）"
        % (report["dataset"]["database"], report["dataset"]["db_user"], report["dataset"]["pg_version"])
    )
    lines.append(
        "- 句子与线索关联：按 (node_id, ts) 精确关联，命中率 %s%%（%d/%d）"
        % (t["clue_join_rate_pct"], t["clues_matched_to_transcript"], t["clues"])
    )
    lines.append("")

    lines.append("## 1. 总量与密度")
    lines.append("")
    lines.append(
        md_table(
            ["指标", "数值"],
            [
                ["转写句数", t["transcripts"]],
                ["线索数", t["clues"]],
                ["**每 100 条转写的线索数**", "**%s**" % t["clues_per_100_transcripts"]],
                ["出线索的句子数", t["transcripts_with_clue"]],
                ["句子出线索覆盖率", "%s%%" % t["transcript_clue_coverage_pct"]],
                ["未关联到句子的线索", t["clues_unmatched_to_transcript"]],
                ["节点数（转写/线索）", "%d / %d" % (t["nodes"]["transcripts"], t["nodes"]["clues"])],
                [
                    "实际数据跨度",
                    "%s ~ %s" % (t["data_span"]["transcript_min"], t["data_span"]["transcript_max"]),
                ],
            ],
        )
    )
    lines.append("")

    lines.append("## 2. 等级与风险方向分布")
    lines.append("")
    lines.append(
        md_table(
            ["level", "线索数", "占比"],
            [["L%s" % k, lv[k], "%s%%" % t["clue_level_pct"][k]] for k in ("1", "2", "3")],
        )
    )
    lines.append("")
    lines.append(
        md_table(
            ["risk_dir", "线索数"],
            [[k or "(空)", v] for k, v in t["risk_dir_distribution"].items()],
        )
    )
    lines.append("")

    nar = report["narrative_heuristic"]
    lines.append("## 3. 「疑似转述/影视/玩笑」启发式")
    lines.append("")
    lines.append("命中词表：%s" % "、".join(nar["core_markers"]))
    lines.append("")
    lines.append(
        md_table(
            ["口径", "句数", "出线索", "出线索比例", "L1", "L2", "L3"],
            [
                [
                    "核心词（任一命中）",
                    nar["core"]["sentences"],
                    nar["core"]["with_clue"],
                    "%s%%" % nar["core"]["clue_sentence_pct"],
                    nar["core"]["L1"],
                    nar["core"]["L2"],
                    nar["core"]["L3"],
                ],
                [
                    "扩展词（任一命中）",
                    nar["extended"]["sentences"],
                    nar["extended"]["with_clue"],
                    "%s%%" % nar["extended"]["clue_sentence_pct"],
                    nar["extended"]["L1"],
                    nar["extended"]["L2"],
                    nar["extended"]["L3"],
                ],
            ],
        )
    )
    lines.append("")
    marker_rows = []
    for item in nar["per_marker"]:
        if item["sentences"] == 0:
            continue
        marker_rows.append(
            [
                item["marker"] + ("（核心）" if item["in_core"] else "（扩展）"),
                item["sentences"],
                item["with_clue"],
                "%s%%" % item["clue_sentence_pct"],
                item["L1"],
                item["L2"],
                item["L3"],
            ]
        )
    lines.append("<details><summary>逐词命中明细</summary>")
    lines.append("")
    lines.append(md_table(["marker", "句数", "出线索", "比例", "L1", "L2", "L3"], marker_rows))
    lines.append("")
    lines.append("</details>")
    lines.append("")
    lines.append(
        "> 核心类句子上的线索占全部线索 %s%%（%d/%d 条）。当前 v2 未区分转述/测试与实时风险。"
        % (
            nar["share_of_all_clues_core_pct"],
            nar["clues_on_core_sentences"],
            t["clues"],
        )
    )
    lines.append("")

    hard = report["hard_signal_recall"]
    ag = hard["aggregate"]
    lines.append("## 4. 硬信号召回（含硬信号词的句子 → L1）")
    lines.append("")
    lines.append("硬信号词表：%s" % "、".join(hard["hard_words"]))
    lines.append("")
    lines.append(
        md_table(
            ["指标", "数值"],
            [
                ["含硬信号词的句子", ag["sentences"]],
                ["其中出线索", "%d（%s%%）" % (ag["with_clue"], ag["clue_sentence_pct"])],
                ["其中出 L1", "%d（**%s%%**）" % (ag["L1"], ag["L1_recall_pct"])],
                ["L2 / L3 / 无线索", "%d / %d / %d" % (ag["L2"], ag["L3"], ag["no_clue"])],
            ],
        )
    )
    lines.append("")
    word_rows = [
        [item["word"], item["sentences"], item["with_clue"], item["L1"], item["L2"], item["L3"]]
        for item in hard["per_word"]
        if item["sentences"]
    ]
    lines.append(md_table(["硬信号词", "句数", "出线索", "L1", "L2", "L3"], word_rows))
    lines.append("")
    if hard["non_L1_examples"]:
        lines.append("硬信号句但**未出 L1** 的样例：")
        lines.append("")
        for item in hard["non_L1_examples"][:5]:
            lines.append(
                "- %s ｜ L%s ｜ %s ｜ %s"
                % (
                    item["time"],
                    item["level"] if item["level"] is not None else "无",
                    "、".join(item["hard_words"]),
                    truncate(item["text"], 70),
                )
            )
        lines.append("")

    lines.append(
        "## 5. 典型线索样例（前 %d 条，三级均覆盖）" % len(report["typical_clue_samples"])
    )
    lines.append("")
    sample_rows = []
    for s in report["typical_clue_samples"]:
        flags = []
        if s["matched_narrative"]:
            flags.append("转述类:" + "/".join(s["matched_narrative"][:3]))
        if s["matched_hard"]:
            flags.append("硬信号:" + "/".join(s["matched_hard"][:3]))
        sample_rows.append(
            [
                s["time"],
                "L%d" % s["level"],
                s["risk_dir"] or "",
                truncate(s["text"], 46) or "(无转写)",
                truncate(s["chair_summary"], 34),
                "；".join(flags),
            ]
        )
    lines.append(
        md_table(["时间", "级别", "risk_dir", "文本", "主席摘要", "启发式命中"], sample_rows)
    )
    lines.append("")

    if report["narrative_clue_examples"]:
        lines.append("## 6. 转述/影视/玩笑类句子上仍出线索（误判候选）")
        lines.append("")
        lines.append(
            md_table(
                ["时间", "级别", "risk_dir", "文本", "主席摘要"],
                [
                    [
                        x["time"],
                        "L%d" % x["level"],
                        x["risk_dir"] or "",
                        truncate(x["text"], 52),
                        truncate(x["chair_summary"], 40),
                    ]
                    for x in report["narrative_clue_examples"][:8]
                ],
            )
        )
        lines.append("")

    lines.append("## 7. 每 100 句线索数等指标：v2 现状 vs v3 门禁")
    lines.append("")
    lines.append(
        md_table(
            ["指标", "v2 本次回放", "v3 目标", "结论", "来源"],
            [
                [c["metric"], c["v2_live"], c["v3_target"], c["status"], c["source"]]
                for c in report["comparison_table"]
            ],
        )
    )
    lines.append("")
    lines.append("### 写死的 v2 实测参考（文档来源）")
    lines.append("")
    lines.append(
        "- 语料：%s（来源：%s）"
        % (
            report["baseline_references"]["corpus"]["value"],
            report["baseline_references"]["corpus"]["source"],
        )
    )
    for ex in report["baseline_references"]["v2_measured_examples"]:
        lines.append(
            "- 「%s」→ L%s（%s；来源：%s）"
            % (ex["text"], ex["level"], ex.get("note", ""), ex["source"])
        )
    lines.append("")

    lines.append("## 8. 口径与局限")
    lines.append("")
    lines.append(
        "- 转述/影视/玩笑为**关键词启发式**（含「如果/测试」等高频词），只用于量化规模，不代表语义判定准确率。"
    )
    lines.append("- 硬信号召回是**召回代理**：分母是含词的 ASR 句子，不是人工标注的真实警情。")
    lines.append("- L1/L2 精确率需人工标注 50~100 条后另行评估，本报告不臆造。")
    lines.append("- 全量 JSON（含逐词明细、误判候选、门禁对照）见 --out 指定文件。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        description="P0 现状基线：用真实 PG 数据离线回放当前（v2）判级呈现",
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("WSCF_PG_DSN", ""),
        help="PostgreSQL DSN（默认读环境变量 WSCF_PG_DSN）",
    )
    parser.add_argument("--days", type=int, default=30, help="回放时间窗天数（默认 30）")
    parser.add_argument(
        "--out",
        default="/tmp/replay_current.json",
        help="JSON 报告输出路径（默认 /tmp/replay_current.json）",
    )
    parser.add_argument(
        "--top-samples", type=int, default=20, help="典型线索样例条数（默认 20）"
    )
    args = parser.parse_args()

    if not args.dsn:
        parser.error("必须提供 --dsn 或设置 WSCF_PG_DSN")
    if args.days <= 0:
        parser.error("--days 必须为正整数")

    started = time.time()
    conn, driver = connect(args.dsn)
    try:
        report = build_report(conn, args.dsn, args.days, max(1, args.top_samples))
    finally:
        try:
            conn.close()
        except Exception:
            pass

    report["dataset"]["driver"] = driver
    report["elapsed_s"] = round(time.time() - started, 3)

    out_path = os.path.abspath(args.out)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    markdown = render_markdown(report)
    print(markdown)
    print(
        "\n---\nJSON 报告已写入：%s（%.2fs，驱动 %s）"
        % (out_path, report["elapsed_s"], driver)
    )

    try:
        print("JSON 大小：%d bytes" % os.path.getsize(out_path))
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
