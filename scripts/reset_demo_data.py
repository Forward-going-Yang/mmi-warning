#!/usr/bin/env python3
"""一键把中心业务数据清空到"全新测试起点"。

清空：events / clues / evidence / votes / pushes / acks / suppressed /
      transcripts / ledger / audit（与线索、推送、研判相关的全部业务数据）。
保留：users / staff / devices / rules（账号、人员、设备、黑话词库等配置）。

用法（中心机 ~/wscf 下）：
    .venv/bin/python scripts/reset_demo_data.py            # 交互确认后执行
    .venv/bin/python scripts/reset_demo_data.py --yes      # 跳过确认直接执行
    .venv/bin/python scripts/reset_demo_data.py --db /path/to/wscf.db

执行步骤：
    1. 先备份 wscf.db -> 同目录 wscf.db.bak-reset-<年月日-时分>
    2. 清空上表、重置自增序列、保留配置表
    3. 打印清空前/后的行数
"""
from __future__ import annotations

import argparse
import sqlite3
import shutil
import sys
import time
from pathlib import Path

BUSINESS_TABLES = [
    "events", "clues", "evidence", "votes", "pushes", "acks",
    "suppressed", "transcripts", "ledger", "audit",
]
KEEP_TABLES = ["users", "staff", "devices", "rules"]


def resolve_db_path(arg_db: str | None) -> str:
    if arg_db:
        return arg_db
    # 1) 用 WSCF_CONFIG 指向的 config.yaml 里的 db.path（依赖 PyYAML，可选）
    cfg_path = __import__("os").environ.get("WSCF_CONFIG")
    if cfg_path and Path(cfg_path).is_file():
        try:
            import yaml  # type: ignore

            with open(cfg_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            db = (data.get("db") or {}).get("path")
            if db:
                return __import__("os").path.expanduser(db)
        except Exception:
            pass
    # 2) 默认中心部署位置
    return __import__("os").path.expanduser("~/wscf/data/wscf.db")


def main() -> int:
    ap = argparse.ArgumentParser(description="清空中心业务数据（保留配置）")
    ap.add_argument("--db", default=None, help="SQLite 路径（缺省读 WSCF_CONFIG 或 ~/wscf/data/wscf.db）")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    args = ap.parse_args()

    db = resolve_db_path(args.db)
    if not Path(db).is_file():
        print("数据库不存在: %s" % db, file=sys.stderr)
        return 2

    if not args.yes:
        print("即将清空数据库业务数据：%s" % db)
        print("  清空：%s" % ", ".join(BUSINESS_TABLES))
        print("  保留：%s" % ", ".join(KEEP_TABLES))
        answer = input("确认清空？输入 YES 继续：").strip()
        if answer != "YES":
            print("已取消。")
            return 1

    stamp = time.strftime("%Y%m%d-%H%M")
    backup = "%s.bak-reset-%s" % (db, stamp)
    shutil.copy2(db, backup)
    print("备份: %s" % backup)

    con = sqlite3.connect(db, timeout=30)
    cur = con.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")
        for t in BUSINESS_TABLES:
            try:
                n = cur.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                cur.execute("DELETE FROM %s" % t)
                print("  清空 %-12s %d 行" % (t, n))
            except sqlite3.OperationalError:
                print("  跳过 %-12s（表不存在）" % t)
        try:
            cur.execute("DELETE FROM sqlite_sequence")
            print("  序号已重置（新线索从 C-000001 / 推送从 P-000001 起）")
        except sqlite3.OperationalError:
            pass
        con.commit()
    finally:
        con.close()

    print("完成。配置表保留：")
    con = sqlite3.connect(db, timeout=30)
    cur = con.cursor()
    for t in KEEP_TABLES:
        try:
            n = cur.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            print("  %-12s %d 行" % (t, n))
        except sqlite3.OperationalError:
            print("  %s（表不存在）" % t)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
