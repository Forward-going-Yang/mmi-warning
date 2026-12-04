-- 演示种子数据（可重复执行）。真实名册到位后直接 UPDATE 这些行即可。
BEGIN;

INSERT INTO prison_area (area_id, code, name, building, floor, capacity, description) VALUES
  ('A-01', 'JQ-01', '一监区', '1 号楼', '1F', 120, '普通管理监区'),
  ('A-02', 'JQ-02', '二监区', '1 号楼', '2F', 120, '普通管理监区'),
  ('A-03', 'JQ-03', '三监区', '2 号楼', '1F', 96,  '重点管理监区')
ON CONFLICT (area_id) DO NOTHING;

INSERT INTO staff (staff_id, police_no, name, gender, rank, role, phone, status, joined_at) VALUES
  ('S-001', '900101', '王五',   '男', '一级警司', '教导员',   '13800000101', 'on_duty', 1700000000000),
  ('S-002', '900102', '李建国', '男', '二级警司', '民警',     '13800000102', 'on_duty', 1705000000000),
  ('S-003', '900103', '赵志强', '男', '一级警员', '民警',     '13800000103', 'on_duty', 1710000000000),
  ('S-004', '900104', '孙丽',   '女', '二级警司', '副监区长', '13800000104', 'on_duty', 1695000000000)
ON CONFLICT (staff_id) DO NOTHING;

INSERT INTO staff_area (staff_id, area_id, is_primary) VALUES
  ('S-001', 'A-01', TRUE),
  ('S-002', 'A-01', FALSE),
  ('S-003', 'A-02', TRUE),
  ('S-004', 'A-02', FALSE),
  ('S-004', 'A-03', TRUE)
ON CONFLICT (staff_id, area_id) DO NOTHING;

INSERT INTO inmate (inmate_id, inmate_no, name, gender, birth_date, crime, sentence_start, sentence_end, area_id, room, bed, risk_level, status) VALUES
  ('P-001', '2024001', '张某某', '男', '1995-04-18', '盗窃罪',     '2024-03-12', '2027-03-11', 'A-01', '07监室', '01床', 'medium', 'in_custody'),
  ('P-002', '2024002', '李某某', '男', '1991-09-02', '故意伤害罪', '2023-11-05', '2028-11-04', 'A-01', '07监室', '02床', 'high',   'in_custody'),
  ('P-003', '2024003', '王某某', '男', '1988-12-25', '诈骗罪',     '2025-01-20', '2028-01-19', 'A-02', '03监室', '01床', 'low',    'in_custody'),
  ('P-004', '2024004', '刘某某', '男', '1999-06-08', '寻衅滋事罪', '2024-08-01', '2026-07-31', 'A-02', '03监室', '02床', 'medium', 'in_custody'),
  ('P-005', '2024005', '陈某某', '男', '1993-02-14', '危险驾驶罪', '2025-03-18', '2026-09-17', 'A-03', '01监室', '01床', 'low',    'in_custody'),
  ('P-006', '2024006', '杨某某', '男', '1986-11-30', '抢劫罪',     '2022-06-09', '2030-06-08', 'A-03', '01监室', '02床', 'high',   'in_custody')
ON CONFLICT (inmate_id) DO NOTHING;

-- 设备 = 拾音终端，一台设备绑定一名犯人（1:1）；ip_address 为固定 IP。
-- DV-001~003 的 node_id 保留现有音频链路的节点标识，其余设备 node_id 留空（暂无硬件接入）。
INSERT INTO device (device_id, device_sn, name, type, model, node_id, ip_address, area_id, inmate_id, location, status, last_seen_at, installed_at) VALUES
  ('DV-001', 'XIAO-S3-001', '07监室-01床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', 'cell-07-bed-01', '192.168.1.101', 'A-01', 'P-001', '07监室-01床', 'online',  ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT), 1735000000000),
  ('DV-002', 'XIAO-S3-002', '07监室-02床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', 'cell-07-bed-02', '192.168.1.102', 'A-01', 'P-002', '07监室-02床', 'online',  ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT), 1735000000000),
  ('DV-003', 'XIAO-S3-003', '03监室-01床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', 'cell-99-bed-01', '192.168.1.103', 'A-02', 'P-003', '03监室-01床', 'offline', NULL, 1735000000000),
  ('DV-004', 'XIAO-S3-004', '03监室-02床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', NULL,             '192.168.1.104', 'A-02', 'P-004', '03监室-02床', 'offline', NULL, 1738000000000),
  ('DV-005', 'XIAO-S3-005', '01监室-01床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', NULL,             '192.168.1.105', 'A-03', 'P-005', '01监室-01床', 'offline', NULL, 1738000000000),
  ('DV-006', 'XIAO-S3-006', '01监室-02床 拾音终端', 'microphone', 'XIAO ESP32S3 Sense', NULL,             '192.168.1.106', 'A-03', 'P-006', '01监室-02床', 'offline', NULL, 1738000000000)
ON CONFLICT (device_id) DO NOTHING;

INSERT INTO model_service (code, name, role, location, port, endpoint, sort_order) VALUES
  ('llm',     'Qwen2.5-7B-Instruct-AWQ', '大模型研判',   'center', 8000, 'http://127.0.0.1:8000/v1',      10),
  ('asr',     'SenseVoice-Small',        '语音转写',     'center', 8080, 'http://127.0.0.1:8080/v1/health', 20),
  ('emotion', '情绪基准线（个人基线偏离）', '声学偏离研判 · 内置 DSP', 'center', 8080, 'http://127.0.0.1:8080/v1/health', 30),
  ('vector',  'bge-m3',                  '黑话向量检索', 'center', 8080, 'http://127.0.0.1:8080/v1/health', 40),
  ('kws',     'sherpa-onnx KWS',         '关键词唤醒',   'edge',   8765, 'http://192.168.1.164:8765/health', 50),
  ('aed',     'PANNs CNN14',             '声学事件',     'edge',   8765, 'http://192.168.1.164:8765/health', 60)
ON CONFLICT (code) DO NOTHING;

INSERT INTO slang (term, meaning, aliases, level, category) VALUES
  ('上路', '指自杀或寻短见', '["上路了", "走了"]'::jsonb, 1, 'suicide'),
  ('号子', '指监室/牢房',   '[]'::jsonb,                  3, 'context'),
  ('加餐', '指被提审或加讯', '[]'::jsonb,                  2, 'keyword'),
  ('开饭', '指集合或点名',   '[]'::jsonb,                  3, 'context'),
  ('干活', '指配合调查/交代问题', '[]'::jsonb,            3, 'context')
ON CONFLICT (term) DO NOTHING;

COMMIT;