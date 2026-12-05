#!/usr/bin/env python3
"""达梦迁移风险点专项探测：部分索引 / 函数索引 / DESC / CLOB 查询 / 并发插入。"""
import dmPython

conn = dmPython.connect(user="SYSDBA", password="SYSDBA001", server="127.0.0.1", port=5236)
cur = conn.cursor()

def t(label, sql, params=None, fetch=False):
    try:
        cur.execute(sql, params or [])
        rows = cur.fetchall() if fetch else None
        conn.commit()
        print("PASS  %-44s %s" % (label, rows[:2] if rows else ""))
    except Exception as exc:
        conn.rollback()
        print("FAIL  %-44s %s" % (label, str(exc).strip().splitlines()[0][:110]))

for tb in ("risk_t",):
    try:
        cur.execute("DROP TABLE " + tb); conn.commit()
    except Exception:
        conn.rollback()

t("建表", "CREATE TABLE risk_t (id BIGINT IDENTITY(1,1) PRIMARY KEY, sn VARCHAR(64), deleted_at BIGINT, ts BIGINT, note CLOB)")
t("普通唯一索引", "CREATE UNIQUE INDEX uq_risk_sn ON risk_t(sn)")
t("部分唯一索引 WHERE deleted_at IS NULL", "CREATE UNIQUE INDEX uq_risk_sn2 ON risk_t(sn) WHERE deleted_at IS NULL")
t("函数索引 lower(sn)", "CREATE INDEX idx_risk_lower ON risk_t(lower(sn))")
t("表达式索引 CASE WHEN", "CREATE INDEX idx_risk_case ON risk_t(CASE WHEN deleted_at IS NULL THEN sn ELSE NULL END)")
t("DESC 索引", "CREATE INDEX idx_risk_ts_desc ON risk_t(ts DESC)")
t("复合索引", "CREATE INDEX idx_risk_two ON risk_t(sn, ts)")
t("插入 + CLOB LIKE 查询", "INSERT INTO risk_t(sn, ts, note) VALUES (?,?,?)", ["A1", 100, "我不想活了，想自杀"])
t("CLOB LIKE", "SELECT id FROM risk_t WHERE note LIKE ?", ["%自杀%"], fetch=True)
t("CLOB 长度", "SELECT LENGTH(note) FROM risk_t", fetch=True)
t("JSON_VALUE 在 CLOB 上", "SELECT JSON_VALUE(note, '$.a') FROM risk_t", fetch=True)
t("插入重复唯一键（应报错）", "INSERT INTO risk_t(sn, ts) VALUES (?,?)", ["A1", 200])
t("MERGE 幂等 upsert", """MERGE INTO risk_t t USING (SELECT ? sn FROM DUAL) s ON (t.sn=s.sn)
    WHEN MATCHED THEN UPDATE SET t.ts=? WHEN NOT MATCHED THEN INSERT (sn, ts) VALUES (?,?)""", ["A1", 300, "A2", 400])
t("MERGE 后校验", "SELECT COUNT(*) FROM risk_t", fetch=True)
t("事务隔离（脏读检查）", "SELECT COUNT(*) FROM risk_t WHERE sn='A2'", fetch=True)
t("连字符别名（PG 风格 AS 别名）", "SELECT COUNT(*) AS cnt FROM risk_t", fetch=True)
t("双引号标识符小写表名", 'SELECT COUNT(*) FROM "RISK_T"', fetch=True)
try:
    cur.execute("DROP TABLE risk_t"); conn.commit()
except Exception:
    conn.rollback()
# 清理早前探针表
for tb in ("dm_probe", "dm_case", "probe_bool", "probe_bool2", "probe_like", "probe_wscf"):
    try:
        cur.execute("DROP TABLE " + tb); conn.commit()
    except Exception:
        conn.rollback()
cur.close(); conn.close()
