-- 达梦 DM8 版 portal schema（由 PostgreSQL schema.sql 翻译，2026-12-04）
-- 差异：TEXT->VARCHAR/CLOB；BIGSERIAL->IDENTITY；BOOLEAN->BIT；JSONB->CLOB(JSON 文本)
--      部分唯一索引（WHERE deleted_at IS NULL）达梦不支持 -> 改为普通索引 + 应用层唯一校验

CREATE TABLE prison_area (
  area_id     VARCHAR(64) PRIMARY KEY,
  code        VARCHAR(64) NOT NULL,
  name        VARCHAR(128) NOT NULL,
  building    VARCHAR(64),
  floor       VARCHAR(32),
  capacity    INTEGER,
  description CLOB,
  deleted_at  BIGINT,
  created_at  BIGINT NOT NULL
);

CREATE TABLE staff (
  staff_id   VARCHAR(64) PRIMARY KEY,
  police_no  VARCHAR(64) NOT NULL,
  name       VARCHAR(128) NOT NULL,
  gender     VARCHAR(16),
  rank       VARCHAR(32),
  role       VARCHAR(32),
  phone      VARCHAR(32),
  status     VARCHAR(32) NOT NULL DEFAULT 'on_duty',
  joined_at  BIGINT,
  deleted_at BIGINT,
  created_at BIGINT NOT NULL
);

CREATE TABLE staff_area (
  staff_id   VARCHAR(64) NOT NULL REFERENCES staff(staff_id) ON DELETE CASCADE,
  area_id    VARCHAR(64) NOT NULL REFERENCES prison_area(area_id) ON DELETE CASCADE,
  is_primary BIT NOT NULL DEFAULT 0,
  PRIMARY KEY (staff_id, area_id)
);

CREATE TABLE inmate (
  inmate_id      VARCHAR(64) PRIMARY KEY,
  inmate_no      VARCHAR(64) NOT NULL,
  name           VARCHAR(128) NOT NULL,
  gender         VARCHAR(16),
  birth_date     DATE,
  crime          CLOB,
  sentence_start DATE,
  sentence_end   DATE,
  area_id        VARCHAR(64) REFERENCES prison_area(area_id) ON DELETE SET NULL,
  room           VARCHAR(32),
  bed            VARCHAR(32),
  risk_level     VARCHAR(32),
  status         VARCHAR(32) NOT NULL DEFAULT 'in_custody',
  photo_url      VARCHAR(512),
  deleted_at     BIGINT,
  created_at     BIGINT NOT NULL
);

CREATE TABLE device (
  device_id    VARCHAR(64) PRIMARY KEY,
  device_sn    VARCHAR(64) NOT NULL,
  name         VARCHAR(128),
  type         VARCHAR(32) NOT NULL DEFAULT 'microphone',
  model        VARCHAR(128),
  node_id      VARCHAR(128),
  ip_address   VARCHAR(64),
  area_id      VARCHAR(64) REFERENCES prison_area(area_id) ON DELETE SET NULL,
  inmate_id    VARCHAR(64) REFERENCES inmate(inmate_id) ON DELETE SET NULL,
  location     VARCHAR(256),
  status       VARCHAR(32) NOT NULL DEFAULT 'offline',
  last_seen_at BIGINT,
  installed_at BIGINT,
  deleted_at   BIGINT,
  created_at   BIGINT NOT NULL
);

CREATE TABLE message (
  message_id     BIGINT IDENTITY(1,1) PRIMARY KEY,
  source         VARCHAR(32) NOT NULL DEFAULT 'transcript',
  source_id      VARCHAR(64) NOT NULL,
  node_id        VARCHAR(128),
  device_id      VARCHAR(64),
  inmate_id      VARCHAR(64),
  ts             BIGINT NOT NULL,
  text           CLOB NOT NULL,
  level          SMALLINT CHECK (level IS NULL OR level IN (1,2,3)),
  category       VARCHAR(64),
  category_zh    VARCHAR(128),
  emotion        VARCHAR(64),
  emotion_score  REAL,
  emotion_detail CLOB,
  slang          CLOB,
  clue_id        VARCHAR(64),
  is_read        BIT NOT NULL DEFAULT 0,
  created_at     BIGINT NOT NULL,
  CONSTRAINT uq_message_source UNIQUE (source, source_id)
);

CREATE TABLE verdict (
  clue_id     VARCHAR(64) PRIMARY KEY,
  ts          BIGINT NOT NULL,
  node_id     VARCHAR(128),
  inmate_id   VARCHAR(64) REFERENCES inmate(inmate_id) ON DELETE SET NULL,
  device_id   VARCHAR(64),
  level       SMALLINT NOT NULL CHECK (level IN (1,2,3)),
  category    VARCHAR(64),
  category_zh VARCHAR(128),
  summary     CLOB,
  status      VARCHAR(32),
  acked       BIT NOT NULL DEFAULT 0,
  created_at  BIGINT NOT NULL
);

CREATE TABLE slang (
  term       VARCHAR(128) PRIMARY KEY,
  meaning    CLOB NOT NULL,
  aliases    CLOB,
  level      SMALLINT,
  category   VARCHAR(64),
  enabled    BIT NOT NULL DEFAULT 1,
  updated_at BIGINT NOT NULL
);

CREATE TABLE model_service (
  code       VARCHAR(64) PRIMARY KEY,
  name       VARCHAR(128) NOT NULL,
  role       VARCHAR(128) NOT NULL,
  location   VARCHAR(16) NOT NULL CHECK (location IN ('center','edge')),
  port       INTEGER,
  endpoint   VARCHAR(512),
  sort_order INTEGER NOT NULL DEFAULT 0,
  enabled    BIT NOT NULL DEFAULT 1
);

CREATE TABLE ingest_state (
  key        VARCHAR(64) PRIMARY KEY,
  value      BIGINT NOT NULL DEFAULT 0,
  updated_at BIGINT NOT NULL
);

CREATE TABLE audit_log (
  id     BIGINT IDENTITY(1,1) PRIMARY KEY,
  ts     BIGINT NOT NULL,
  actor  VARCHAR(64),
  action VARCHAR(128) NOT NULL,
  target VARCHAR(128),
  detail CLOB
);

-- 索引（达梦不支持 DESC 索引语法差异时用普通索引可接受）
CREATE INDEX idx_staff_area_area ON staff_area(area_id);
CREATE INDEX idx_inmate_area ON inmate(area_id);
CREATE INDEX idx_device_inmate ON device(inmate_id);
CREATE INDEX idx_device_area ON device(area_id);
CREATE INDEX idx_message_ts ON message(ts);
CREATE INDEX idx_message_inmate_ts ON message(inmate_id, ts);
CREATE INDEX idx_message_level_ts ON message(level, ts);
CREATE INDEX idx_message_node_ts ON message(node_id, ts);
CREATE INDEX idx_verdict_ts ON verdict(ts);
CREATE INDEX idx_audit_log_ts ON audit_log(ts);
