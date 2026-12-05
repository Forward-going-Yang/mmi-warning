#!/usr/bin/env python3
"""SQLite -> PostgreSQL(core schema) 数据迁移与校验。

用法：
  python scripts/pg/migrate_core.py --sqlite data/wscf.db --dsn postgresql://...
  可选：--truncate（先清空 core 表，默认不删）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from typing import Iterable

import psycopg

TABLES = [
    "events", "clues", "suppressed", "evidence", "votes", "ledger", "rules",
    "audit", "staff", "devices", "pushes", "acks", "users", "transcripts",
]
BATCH = 1000


def sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return [row[1] for row in rows]


def migrate_table(sqlite_conn: sqlite3.Connection, pg_conn: psycopg.Connection, table: str, truncate: bool) -> tuple[int, int]:
    cols = sqlite_columns(sqlite_conn, table)
    if not cols:
        return 0, 0
    rows = sqlite_conn.execute("SELECT %s FROM %s" % (", ".join(cols), table)).fetchall()
    if truncate:
        pg_conn.execute("TRUNCATE core.%s RESTART IDENTITY CASCADE" % table)
    sql = "INSERT INTO core.%s (%s) VALUES (%s) ON CONFLICT DO NOTHING" % (
        table, ", ".join(cols), ", ".join(["%s"] * len(cols)),
    )
    inserted = 0
    with pg_conn.cursor() as cur:
        for start in range(0, len(rows), BATCH):
            chunk = rows[start:start + BATCH]
            cur.executemany(sql, chunk)
            inserted += cur.rowcount
    return len(rows), inserted


def reset_sequences(pg_conn: psycopg.Connection) -> None:
    for table in ("suppressed", "ledger", "audit", "acks", "transcripts"):
        pg_conn.execute(
            "SELECT setval(pg_get_serial_sequence('core.%s', 'id'), "
            "COALESCE((SELECT MAX(id) FROM core.%s), 1))" % (table, table)
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--truncate", action="store_true")
    args = ap.parse_args()

    sqlite_conn = sqlite3.connect(args.sqlite)
    total_rows = total_inserted = 0
    with psycopg.connect(args.dsn, autocommit=False) as pg_conn:
        for table in TABLES:
            rows, inserted = migrate_table(sqlite_conn, pg_conn, table, args.truncate)
            total_rows += rows
            total_inserted += inserted
            print("  %-12s sqlite=%-7d inserted=%-7d" % (table, rows, inserted))
        reset_sequences(pg_conn)
        pg_conn.commit()

        print("\n=== 校验（行数）===")
        ok = True
        for table in TABLES:
            s = sqlite_conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            p = pg_conn.execute("SELECT COUNT(*) FROM core.%s" % table).fetchone()[0]
            flag = "OK" if s == p else "MISMATCH"
            if s != p:
                ok = False
            print("  %-12s sqlite=%-7d pg=%-7d %s" % (table, s, p, flag))

        print("\n=== 关键字段校验 ===")
        for expr in ("MAX(ts)", "COUNT(DISTINCT node_id)"):
            s = sqlite_conn.execute("SELECT %s FROM events" % expr).fetchone()[0]
            p = pg_conn.execute("SELECT %s FROM core.events" % expr).fetchone()[0]
            print("  events.%-20s sqlite=%s pg=%s %s" % (expr, s, p, "OK" if s == p else "MISMATCH"))
        s = sqlite_conn.execute("SELECT MAX(id) FROM transcripts").fetchone()[0]
        p = pg_conn.execute("SELECT MAX(id) FROM core.transcripts").fetchone()[0]
        print("  transcripts.MAX(id)      sqlite=%s pg=%s %s" % (s, p, "OK" if s == p else "MISMATCH"))

    sqlite_conn.close()
    print("\n迁移完成：sqlite=%d 行，inserted=%d 行，校验%s" % (total_rows, total_inserted, "通过" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
