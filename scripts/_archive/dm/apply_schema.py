#!/usr/bin/env python3
"""把 scripts/dm/schema_dm.sql 应用到达梦实例（幂等：先删后建，仅用于开发/迁移验证）。"""
import os
import sys
import dmPython

HOST = os.environ.get("DM_HOST", "127.0.0.1")
PORT = int(os.environ.get("DM_PORT", "5236"))
USER = os.environ.get("DM_USER", "SYSDBA")
PWD = os.environ.get("DM_PWD", "SYSDBA001")

TABLES = ["audit_log", "ingest_state", "model_service", "slang", "verdict", "message",
          "device", "inmate", "staff_area", "staff", "prison_area"]

def split_sql(text):
    lines, buf, stmts = [], [], []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmts.append("\n".join(buf).rstrip(";").strip())
            buf = []
    if buf:
        stmts.append("\n".join(buf).strip())
    return [s for s in stmts if s]

def main():
    conn = dmPython.connect(user=USER, password=PWD, server=HOST, port=PORT)
    cur = conn.cursor()
    for t in TABLES:
        try:
            cur.execute("DROP TABLE " + t)
            conn.commit()
        except Exception:
            conn.rollback()
    path = os.path.join(os.path.dirname(__file__), "schema_dm.sql")
    with open(path, "r", encoding="utf-8") as fh:
        stmts = split_sql(fh.read())
    ok = 0
    for stmt in stmts:
        label = stmt.splitlines()[0][:70]
        try:
            cur.execute(stmt)
            conn.commit()
            ok += 1
        except Exception as exc:
            conn.rollback()
            print("FAIL %s -> %s" % (label, str(exc).strip().splitlines()[0][:120]))
    print("建表/索引：%d/%d 成功" % (ok, len(stmts)))
    cur.execute("SELECT COUNT(*) FROM USER_TABLES")
    print("用户表数量:", cur.fetchall()[0][0])
    cur.execute("SELECT TABLE_NAME FROM USER_TABLES ORDER BY TABLE_NAME")
    print("表:", [r[0] for r in cur.fetchall()])
    cur.close(); conn.close()

if __name__ == "__main__":
    main()
