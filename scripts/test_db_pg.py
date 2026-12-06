"""PG P2 后端回归：同一套 CRUD 在 SQLite 与 PostgreSQL 上结果一致。

用法（在 .156 上跑，center-venv 含 psycopg）：
  python scripts/test_db_pg.py --dsn "postgresql://wscf:***@127.0.0.1:5432/wscf_portal" --schema p2test
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database, now_ms

PASS = 0
FAIL = 0


def check(name: str, left, right) -> None:
    global PASS, FAIL
    if left == right:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, "sqlite=", left, "pg=", right)


def _strip_volatile(clue):
    if not isinstance(clue, dict):
        return clue
    out = dict(clue)
    for key in ("ts", "created_at", "reviewed_at", "published_at"):
        out.pop(key, None)
    return out


def run(db: Database) -> dict:
    ts = now_ms()
    # 事件
    ev = {
        "event_id": "E-P2-1", "ts": ts, "node_id": "cell-07-bed-01", "box_id": "BOX01",
        "type": "keyword", "trigger": "救命", "score": 0.9,
        "audio": {"clip_ref": "BOX01/20261205/x.wav", "duration_ms": 4000, "energy_db": -20.0},
        "text": "救命啊", "meta": {},
    }
    inserted_first = db.insert_event(ev, raw=ev)
    inserted_again = db.insert_event(ev, raw=ev)
    # 转写
    db.add_transcript("cell-07-bed-01", ts, "救命啊快来人", "亢奋", 8.5, '{"primary":"愤怒"}')
    db.add_transcript("cell-07-bed-01", ts, "我要打他", "", 0.0, None)
    # 线索 + 证据 + 投票（L1 会写 ledger）
    clue = {
        "clue_id": "C-P2-1", "ts": ts, "node_id": "cell-07-bed-01", "room": "监室",
        "risk_dir": "assault", "confidence": "high", "level": 1, "status": "new",
        "suggested_action": "立即处置", "model_tag": "test", "chair_summary": "测试线索",
        "round": 1, "event_ids": ["E-P2-1"], "risk_bearing": True,
        "demo_score": 10, "demo_kw1": 10, "demo_kw2": 0, "demo_emo": 0,
    }
    evidence = [
        {"eid": "EV-P2-1", "modality": "text", "etype": "keyword", "proposition": "救命",
         "reliability": 0.9, "raw_ref": {"audio_seg": "a.wav"}},
    ]
    votes = [
        {"reviewer": "reviewer_a", "round": 1, "decision": "support", "conf": 0.9, "reason": "r1"},
        {"reviewer": "reviewer_b", "round": 1, "decision": "support", "conf": 0.8, "reason": "r2"},
        {"reviewer": "reviewer_c", "round": 1, "decision": "abstain", "conf": 0.5, "reason": "r3"},
    ]
    db.create_clue(clue, evidence, votes)
    db.add_ledger("C-P2-1", 1, "pushed", actor="pipeline", detail="推送")
    db.add_audit("tester", "p2.check", "C-P2-1", {"ok": True})
    db.review_clue("C-P2-1", "确认风险", "900001")
    # 规则 / 人员 / 设备 / 推送 / 留档
    db.seed_rules([{"version": "v1", "kind": "keyword", "content": {"a": 1}, "active": True}])
    db.publish_rules("v2", "keyword", {"a": 2}, note="p2", activate=True, actor="tester")
    db.add_or_update_staff("S-P2", "测试员", "duty_officer", "13800000000", True)
    dev = db.register_device("S-P2", "web")
    db.touch_device(dev["token"])
    push = db.create_push("C-P2-1", 1, "S-P2", {"msg": "x"})
    db.ack_push(push["push_id"], "S-P2", "accept")
    db.add_suppressed(ts=ts, node_id="cell-07-bed-01", room="监室", reason="语义正常",
                      terms=["开饭"], transcript="今天开饭了吗", kws=["开饭"])
    # 读取/统计
    out = {
        "events": db.get_event("E-P2-1") is not None,
        "event_dup": (inserted_first, inserted_again),
        "find_clue_by_event": db.find_clue_by_event("E-P2-1"),
        "clue": _strip_volatile(db.get_clue("C-P2-1", include_event_ids=True)),
        "clue_count": len(db.list_clues(limit=10)),
        "transcripts": len(db.list_recent_transcripts(10)),
        "count_like": db.count_transcripts_since("cell-07-bed-01", ts - 1000, "救命"),
        "sum_demo": db.sum_demo_points("cell-07-bed-01", ts - 1000),
        "demo_score": db.sum_demo_score("cell-07-bed-01", ts - 1000),
        "rules_active": db.get_active_rules("keyword")[0]["version"] if db.get_active_rules("keyword") else None,
        "staff": db.get_staff("S-P2")["name"] if db.get_staff("S-P2") else None,
        "device": bool(db.get_device_by_token(dev["token"])),
        "push_status": db.get_push(push["push_id"])["status"] if db.get_push(push["push_id"]) else None,
        "suppressed": len(db.list_suppressed(limit=10)),
        "ledger": len(db.list_ledger(limit=50)),
        "health": db.health(),
        "schema_version": db.schema_version(),
        "users": len(db.list_users()),
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--schema", default="p2test")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="wscf-p2-")
    schema = "%s_%d" % (args.schema, os.getpid())  # 每次运行独立 schema，避免残留锁
    sqlite_db = Database(os.path.join(tmp, "test.db"), backend="sqlite")
    pg_db = Database(path="", backend="postgres", dsn=args.dsn, schema=schema)

    left = run(sqlite_db)
    right = run(pg_db)
    sqlite_db.close()
    pg_db.close()
    for key in left:
        check(key, left[key], right[key])

    if not args.keep:
        import psycopg
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            conn.execute("SET statement_timeout = '30s'")
            conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)

    print("\n通过 %d 项，失败 %d 项" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
