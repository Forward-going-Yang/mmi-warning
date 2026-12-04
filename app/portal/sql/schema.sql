-- 监所管理 portal · PostgreSQL schema（PostgreSQL 16+ / 18 均可）
-- 契约：docs/portal-api.md；时间字段统一 BIGINT 毫秒时间戳（与现有 SQLite 约定一致）。
-- v2（2026-12-02）：设备 CRUD —— ip_address / 软删 deleted_at / 设备↔犯人 1:1 唯一索引；
--                   staff / prison_area / inmate 增加软删列。可重复执行。

BEGIN;

-- ---------- 监区 ----------
CREATE TABLE IF NOT EXISTS prison_area (
  area_id     TEXT PRIMARY KEY,
  code        TEXT NOT NULL,
  name        TEXT NOT NULL,
  building    TEXT,
  floor       TEXT,
  capacity    INTEGER,
  description TEXT,
  deleted_at  BIGINT,
  created_at  BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);
-- 业务编号只对「未删除」行唯一：软删后允许重新登记同一编号
CREATE UNIQUE INDEX IF NOT EXISTS uq_area_code_active ON prison_area(code) WHERE deleted_at IS NULL;

-- ---------- 狱警 ----------
CREATE TABLE IF NOT EXISTS staff (
  staff_id   TEXT PRIMARY KEY,
  police_no  TEXT NOT NULL,
  name       TEXT NOT NULL,
  gender     TEXT,
  rank       TEXT,
  role       TEXT,
  phone      TEXT,
  status     TEXT NOT NULL DEFAULT 'on_duty',
  joined_at  BIGINT,
  deleted_at BIGINT,
  created_at BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);

CREATE TABLE IF NOT EXISTS staff_area (
  staff_id   TEXT NOT NULL REFERENCES staff(staff_id) ON DELETE CASCADE,
  area_id    TEXT NOT NULL REFERENCES prison_area(area_id) ON DELETE CASCADE,
  is_primary BOOLEAN NOT NULL DEFAULT FALSE,
  PRIMARY KEY (staff_id, area_id)
);
CREATE INDEX IF NOT EXISTS idx_staff_area_area ON staff_area(area_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_staff_police_no_active ON staff(police_no) WHERE deleted_at IS NULL;

-- ---------- 犯人 ----------
CREATE TABLE IF NOT EXISTS inmate (
  inmate_id      TEXT PRIMARY KEY,
  inmate_no      TEXT NOT NULL,
  name           TEXT NOT NULL,
  gender         TEXT,
  birth_date     DATE,
  crime          TEXT,
  sentence_start DATE,
  sentence_end   DATE,
  area_id        TEXT REFERENCES prison_area(area_id) ON DELETE SET NULL,
  room           TEXT,
  bed            TEXT,
  risk_level     TEXT,
  status         TEXT NOT NULL DEFAULT 'in_custody',
  photo_url      TEXT,
  deleted_at     BIGINT,
  created_at     BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);
CREATE INDEX IF NOT EXISTS idx_inmate_area ON inmate(area_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_inmate_no_active ON inmate(inmate_no) WHERE deleted_at IS NULL;

-- ---------- 设备（拾音终端，1 台设备 ↔ 1 名犯人；node_id = 音频包里的节点标识，ip_address = 固定 IP） ----------
CREATE TABLE IF NOT EXISTS device (
  device_id    TEXT PRIMARY KEY,
  device_sn    TEXT NOT NULL,
  name         TEXT,
  type         TEXT NOT NULL DEFAULT 'microphone',
  model        TEXT,
  node_id      TEXT,
  ip_address   TEXT,
  area_id      TEXT REFERENCES prison_area(area_id) ON DELETE SET NULL,
  inmate_id    TEXT REFERENCES inmate(inmate_id) ON DELETE SET NULL,
  location     TEXT,
  status       TEXT NOT NULL DEFAULT 'offline',
  last_seen_at BIGINT,
  installed_at BIGINT,
  deleted_at   BIGINT,
  created_at   BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);
CREATE INDEX IF NOT EXISTS idx_device_inmate ON device(inmate_id);
CREATE INDEX IF NOT EXISTS idx_device_area ON device(area_id);
-- 只对「未删除」的行做唯一约束：设备编号 / IP / 节点标识 / 绑定犯人（1:1）
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_sn_active ON device(device_sn) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_ip_active ON device(lower(ip_address)) WHERE ip_address IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_node_active ON device(node_id) WHERE node_id IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_inmate_active ON device(inmate_id) WHERE inmate_id IS NOT NULL AND deleted_at IS NULL;

-- ---------- 消息（转写 / 线索合成，供大屏中栏与气泡计数） ----------
CREATE TABLE IF NOT EXISTS message (
  message_id   BIGSERIAL PRIMARY KEY,
  source       TEXT NOT NULL DEFAULT 'transcript',
  source_id    TEXT NOT NULL,
  node_id      TEXT,
  device_id    TEXT REFERENCES device(device_id) ON DELETE SET NULL,
  inmate_id    TEXT REFERENCES inmate(inmate_id) ON DELETE SET NULL,
  ts           BIGINT NOT NULL,
  text         TEXT NOT NULL,
  level        SMALLINT CHECK (level IS NULL OR level IN (1, 2, 3)),
  category     TEXT,
  category_zh  TEXT,
  emotion      TEXT,
  emotion_score REAL,
  -- v10（2026-12-04）：情绪五分类倾向 JSON {primary,confidence,ranking,evidence,dims,...}
  emotion_detail JSONB,
  slang        JSONB NOT NULL DEFAULT '[]'::jsonb,
  clue_id      TEXT,
  is_read      BOOLEAN NOT NULL DEFAULT FALSE,
  created_at   BIGINT NOT NULL,
  UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_message_ts ON message(ts DESC);
CREATE INDEX IF NOT EXISTS idx_message_inmate_ts ON message(inmate_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_message_level_ts ON message(level, ts DESC);
CREATE INDEX IF NOT EXISTS idx_message_node_ts ON message(node_id, ts DESC);

-- ---------- 三级判断（线索镜像） ----------
CREATE TABLE IF NOT EXISTS verdict (
  clue_id     TEXT PRIMARY KEY,
  ts          BIGINT NOT NULL,
  node_id     TEXT,
  inmate_id   TEXT REFERENCES inmate(inmate_id) ON DELETE SET NULL,
  device_id   TEXT,
  level       SMALLINT NOT NULL CHECK (level IN (1, 2, 3)),
  category    TEXT,
  category_zh TEXT,
  summary     TEXT,
  status      TEXT,
  acked       BOOLEAN NOT NULL DEFAULT FALSE,
  created_at  BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verdict_ts ON verdict(ts DESC);

-- ---------- 黑话词库（从现有 SQLite rules 同步） ----------
CREATE TABLE IF NOT EXISTS slang (
  term       TEXT PRIMARY KEY,
  meaning    TEXT NOT NULL,
  aliases    JSONB NOT NULL DEFAULT '[]'::jsonb,
  level      SMALLINT,
  category   TEXT,
  enabled    BOOLEAN NOT NULL DEFAULT TRUE,
  updated_at BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);

-- ---------- 模型服务元数据（运行状态实时探测，不落库） ----------
CREATE TABLE IF NOT EXISTS model_service (
  code       TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  role       TEXT NOT NULL,
  location   TEXT NOT NULL CHECK (location IN ('center', 'edge')),
  port       INTEGER,
  endpoint   TEXT,
  sort_order INTEGER NOT NULL DEFAULT 0,
  enabled    BOOLEAN NOT NULL DEFAULT TRUE
);

-- ---------- 同步游标 ----------
CREATE TABLE IF NOT EXISTS ingest_state (
  key        TEXT PRIMARY KEY,
  value      BIGINT NOT NULL DEFAULT 0,
  updated_at BIGINT NOT NULL DEFAULT ((EXTRACT(EPOCH FROM now()) * 1000)::BIGINT)
);

-- ---------- 操作审计 ----------
CREATE TABLE IF NOT EXISTS audit_log (
  id         BIGSERIAL PRIMARY KEY,
  ts         BIGINT NOT NULL,
  actor      TEXT,
  action     TEXT NOT NULL,
  target     TEXT,
  detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts DESC);

COMMIT;
