import dmPython
conn = dmPython.connect(user="SYSDBA", password="SYSDBA001", server="127.0.0.1", port=5236)
cur = conn.cursor()
def step(label, sql, params=None, fetch=False):
    try:
        cur.execute(sql, params or []); rows = cur.fetchall() if fetch else None; conn.commit()
        print("PASS ", label, rows if rows else "")
    except Exception as exc:
        conn.rollback(); print("FAIL ", label, str(exc).strip().splitlines()[0][:100])
try:
    cur.execute("DROP TABLE partial_t"); conn.commit()
except Exception: conn.rollback()
step("建表", "CREATE TABLE partial_t (id BIGINT IDENTITY(1,1) PRIMARY KEY, sn VARCHAR(64), deleted_at BIGINT)")
step("表达式唯一索引（模拟部分唯一索引）",
     "CREATE UNIQUE INDEX uq_partial_sn ON partial_t(CASE WHEN deleted_at IS NULL THEN sn ELSE NULL END)")
step("插 A1", "INSERT INTO partial_t(sn, deleted_at) VALUES (?,?)", ["A1", None])
step("再插 A1（应报唯一冲突）", "INSERT INTO partial_t(sn, deleted_at) VALUES (?,?)", ["A1", None])
step("软删 A1", "UPDATE partial_t SET deleted_at=123 WHERE sn='A1'")
step("软删后再插 A1（应成功）", "INSERT INTO partial_t(sn, deleted_at) VALUES (?,?)", ["A1", None])
step("校验行数", "SELECT COUNT(*) FROM partial_t", fetch=True)
step("再插第 3 个 A1（应冲突）", "INSERT INTO partial_t(sn, deleted_at) VALUES (?,?)", ["A1", None])
try:
    cur.execute("DROP TABLE partial_t"); conn.commit()
except Exception: conn.rollback()
cur.close(); conn.close()
