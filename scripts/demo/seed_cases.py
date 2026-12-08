#!/usr/bin/env python3
"""种入判级 v3 演示案例（只读演示数据，标 demo=1）。

用法（.156）：
  /home/wscf/center-venv/bin/python scripts/demo/seed_cases.py \
      --dsn 'postgresql://wscf:***@127.0.0.1:5432/wscf_portal'

幂等：先删 clue_id LIKE 'DEMO-%' 的旧案例，再插入 5 条。
这些案例只用于"案例回放"演示，不影响生产统计（demo=1）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


def ts_of(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp() * 1000)


CASES = [
    {
        "clue_id": "DEMO-0001",
        "ts": ts_of("2027-02-10 23:41"),
        "room": "07监室",
        "risk_dir": "escape",
        "level": 2,
        "confidence": "medium",
        "suggested_action": "立即核查同室人员与门窗",
        "chair_summary": "【案例回放】春节前夜间，语义=实时风险 + 季节性黑话「回家」+ 同现「门/看守」：按 L2 逃跑风险复核。",
        "context_refs": [
            {"role": "prev", "ts": ts_of("2027-02-10 23:39"), "text": "门那边你看过没有？看守刚过去。"},
            {"role": "current", "ts": ts_of("2027-02-10 23:41"), "text": "今年回家过年，门那边我看过了。"},
            {"role": "next", "ts": ts_of("2027-02-10 23:42"), "text": "小声点，别让他听见。"},
        ],
    },
    {
        "clue_id": "DEMO-0002",
        "ts": ts_of("2026-09-25 22:10"),
        "room": "禁闭室",
        "risk_dir": "contraband",
        "level": 2,
        "confidence": "medium",
        "suggested_action": "核查违禁品来源",
        "chair_summary": "【案例回放】中秋夜，语义=实时风险 + 季节性黑话「月饼」+ 禁闭室：按 L2 违禁品交易复核。",
        "context_refs": [
            {"role": "prev", "ts": ts_of("2026-09-25 22:08"), "text": "东西带进来了吗？"},
            {"role": "current", "ts": ts_of("2026-09-25 22:10"), "text": "月饼到了，先藏在铺板下面。"},
            {"role": "next", "ts": ts_of("2026-09-25 22:11"), "text": "别放太明显。"},
        ],
    },
    {
        "clue_id": "DEMO-0003",
        "ts": ts_of("2027-03-02 03:10"),
        "room": "07监室",
        "risk_dir": "none",
        "level": 3,
        "confidence": "low",
        "suggested_action": "留档观察",
        "chair_summary": "【案例回放】凌晨 3 点，语义=不确定 + 黑话「查房」+ 夜间：按 L3 留档观察（不推送）。",
        "context_refs": [
            {"role": "current", "ts": ts_of("2027-03-02 03:10"), "text": "快起来，查房了，小声点。"},
        ],
    },
    {
        "clue_id": "DEMO-0004",
        "ts": ts_of("2027-02-11 00:05"),
        "room": "07监室",
        "risk_dir": "self_harm",
        "level": 1,
        "confidence": "high",
        "suggested_action": "立即处置并现场核查",
        "chair_summary": "【案例回放】硬信号快通道命中「我不行了」：立即 L1 告警，待上下文复核。",
        "context_refs": [
            {"role": "prev", "ts": ts_of("2027-02-11 00:03"), "text": "你别这样，有事好好说。"},
            {"role": "current", "ts": ts_of("2027-02-11 00:05"), "text": "我不行了，真的撑不住了。"},
        ],
    },
    {
        "clue_id": "DEMO-0005",
        "ts": ts_of("2027-02-11 00:12"),
        "room": "07监室",
        "risk_dir": "assault",
        "level": 1,
        "confidence": "high",
        "suggested_action": "立即处置",
        "chair_summary": "【案例回放】语义=实时风险 + 硬信号「别打了」+ 声学尖叫：按 L1 暴力冲突处置。",
        "context_refs": [
            {"role": "prev", "ts": ts_of("2027-02-11 00:11"), "text": "你再动我一下试试。"},
            {"role": "current", "ts": ts_of("2027-02-11 00:12"), "text": "别打了！救命！"},
        ],
        "acoustic": [{"event": "scream", "conf": 0.82}],
    },
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="种入判级 v3 演示案例")
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--schema", default="core")
    parser.add_argument("--node-id", default="cell-07-bed-01")
    args = parser.parse_args(argv)

    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(args.dsn, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DELETE FROM core.clues WHERE clue_id LIKE 'DEMO-%%'")
        for item in CASES:
            created = int(datetime.now(TZ).timestamp() * 1000)
            conn.execute(
                """INSERT INTO core.clues
                   (clue_id, ts, node_id, room, risk_dir, confidence, level, status,
                    suggested_action, is_conclusion, model_tag, chair_summary, round,
                    event_ids, review_result, risk_bearing, demo_score, demo_kw1, demo_kw2,
                    demo_emo, reviewed_by, reviewed_at, created_at,
                    context_refs, audio_ref, grade_status, session_id, demo)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s,1,%s,NULL,0,0,0,0,0,NULL,NULL,%s,
                           %s,NULL,%s,%s,1)""",
                (
                    item["clue_id"], item["ts"], args.node_id, item["room"],
                    item["risk_dir"], item["confidence"], item["level"], "new",
                    item["suggested_action"], "demo-case", item["chair_summary"],
                    json.dumps([], ensure_ascii=False),
                    created,
                    json.dumps(item["context_refs"], ensure_ascii=False),
                    "待复核", "demo-" + item["clue_id"],
                ),
            )
        rows = conn.execute(
            "SELECT clue_id, level, risk_dir FROM core.clues WHERE clue_id LIKE 'DEMO-%%' ORDER BY clue_id"
        ).fetchall()
    for row in rows:
        print("seeded", row["clue_id"], "L%d" % row["level"], row["risk_dir"])
    print("共 %d 条演示案例（demo=1）" % len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
