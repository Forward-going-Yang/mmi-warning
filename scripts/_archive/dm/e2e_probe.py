#!/usr/bin/env python3
"""远程（开发机 -> uw:5236）端到端验证：模拟 portal 的真实写入/查询/upsert/JSON/软删重登。"""
import json
import dmPython

CONN = dict(user="SYSDBA", password="Wscf#2026Dm", server="192.168.1.164", port=5236)
conn = dmPython.connect(**CONN)
cur = conn.cursor()
ok = fail = 0
def step(label, sql, params=None, fetch=False):
    global ok, fail
    try:
        cur.execute(sql, params or []); rows = cur.fetchall() if fetch else None; conn.commit()
        ok += 1; print("PASS ", label, (rows[:2] if rows else ""))
        return rows
    except Exception as exc:
        fail += 1; conn.rollback(); print("FAIL ", label, str(exc).strip().splitlines()[0][:100]); return None

# 清场
for tb in ("MESSAGE", "DEVICE", "INMATE", "PRISON_AREA"):
    try: cur.execute("DELETE FROM " + tb); conn.commit()
    except Exception: conn.rollback()
now = 1796378000000
step("建监区", "INSERT INTO prison_area(area_id,code,name,created_at) VALUES (?,?,?,?)", ["A-01", "A", "一监区", now])
step("建犯人", "INSERT INTO inmate(inmate_id,inmate_no,name,area_id,room,created_at) VALUES (?,?,?,?,?,?)",
     ["P-001", "P-001", "张某某", "A-01", "07监室", now])
step("建设备", "INSERT INTO device(device_id,device_sn,name,node_id,ip_address,area_id,inmate_id,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
     ["DV-008", "XIAO-S3-001", "07监室-01床 拾音终端", "cell-07-bed-01", "192.168.1.100", "A-01", "P-001", "online", now])
detail = {"version": 1, "primary": "悲伤", "confidence": 90.5,
          "ranking": [{"state": "悲伤", "confidence": 90.5}],
          "evidence": ["音高显著降低", "语速降低"],
          "dims": {"pitch": {"z": -4.0, "level": "显著降低", "change": "-26.5%"}},
          "deviation": 12.97, "level": "alarm"}
step("写消息（JSON 存 CLOB + BIT 布尔）",
     "INSERT INTO message(source,source_id,node_id,device_id,inmate_id,ts,text,level,category_zh,emotion,emotion_score,emotion_detail,slang,is_read,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
     ["transcript", "1", "cell-07-bed-01", "DV-008", "P-001", now, "我不想活了，明天就上路。", 3, "声学偏离",
      "低落", 9.52, json.dumps(detail, ensure_ascii=False), json.dumps([{"term": "上路"}], ensure_ascii=False), 0, now])
rows = step("消息 + 设备 + 犯人联查（大屏口径）",
     """SELECT m.message_id, m.emotion, m.emotion_score, m.emotion_detail, d.device_sn, i.name
        FROM message m LEFT JOIN device d ON d.device_id=m.device_id
        LEFT JOIN inmate i ON i.inmate_id=m.inmate_id
        ORDER BY m.ts DESC LIMIT 5""", fetch=True)
if rows:
    r = rows[0]
    print("      emotion_detail 回读:", json.loads(r[3])["primary"], "| 设备:", r[4], "| 犯人:", r[5])
step("重复写入（唯一冲突应被捕获，等效 ON CONFLICT DO NOTHING）",
     "INSERT INTO message(source,source_id,node_id,ts,text,created_at) VALUES ('transcript','1','cell-07-bed-01',?, 'dup', ?)",
     [now, now])
step("分页（大屏 limit）", "SELECT message_id FROM message ORDER BY ts DESC, message_id DESC LIMIT 3 OFFSET 0", fetch=True)
step("软删设备（部分唯一索引等价用例）", "UPDATE device SET deleted_at=? WHERE device_id=?", [now, "DV-008"])
step("软删后重建设备（应成功）",
     "INSERT INTO device(device_id,device_sn,node_id,ip_address,inmate_id,status,created_at) VALUES (?,?,?,?,?,?,?)",
     ["DV-009", "XIAO-S3-001", "cell-07-bed-01", "192.168.1.100", "P-001", "online", now])
step("清理", "DELETE FROM message")
for tb in ("device", "inmate", "prison_area"):
    step("清理 " + tb, "DELETE FROM " + tb)
cur.close(); conn.close()
print("\n结果：%d 通过 / %d 失败" % (ok, fail))
