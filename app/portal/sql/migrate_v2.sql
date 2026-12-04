-- v2 迁移：设备 CRUD / 软删 / 1:1 绑定（可重复执行，只归一一次种子数据）。
-- 用法：psql -h 127.0.0.1 -U wscf -d wscf_portal -v ON_ERROR_STOP=1 -f app/portal/sql/migrate_v2.sql
BEGIN;

ALTER TABLE device      ADD COLUMN IF NOT EXISTS ip_address TEXT;
ALTER TABLE device      ADD COLUMN IF NOT EXISTS deleted_at BIGINT;
ALTER TABLE staff       ADD COLUMN IF NOT EXISTS deleted_at BIGINT;
ALTER TABLE prison_area ADD COLUMN IF NOT EXISTS deleted_at BIGINT;
ALTER TABLE inmate      ADD COLUMN IF NOT EXISTS deleted_at BIGINT;
ALTER TABLE device      ALTER COLUMN type SET DEFAULT 'microphone';

-- 旧的硬唯一约束换成「未删除行」的部分唯一索引，允许软删后重新登记
ALTER TABLE device DROP CONSTRAINT IF EXISTS device_device_sn_key;
ALTER TABLE device DROP CONSTRAINT IF EXISTS device_node_id_key;

-- 种子设备一次性归一：统一拾音终端 + 固定 IP + 1:1 绑定 + 名称/位置对齐监室。
-- 仅对 ip_address 为空的旧种子行执行，之后用户的编辑不会被覆盖。
UPDATE device SET
  type = 'microphone',
  ip_address = CASE device_id
    WHEN 'DV-001' THEN '192.168.1.101'
    WHEN 'DV-002' THEN '192.168.1.102'
    WHEN 'DV-003' THEN '192.168.1.103'
    WHEN 'DV-004' THEN '192.168.1.104'
    WHEN 'DV-005' THEN '192.168.1.105'
    WHEN 'DV-006' THEN '192.168.1.106'
  END,
  name = CASE device_id
    WHEN 'DV-001' THEN '07监室-01床 拾音终端'
    WHEN 'DV-002' THEN '07监室-02床 拾音终端'
    WHEN 'DV-003' THEN '03监室-01床 拾音终端'
    WHEN 'DV-004' THEN '03监室-02床 拾音终端'
    WHEN 'DV-005' THEN '01监室-01床 拾音终端'
    WHEN 'DV-006' THEN '01监室-02床 拾音终端'
  END,
  location = CASE device_id
    WHEN 'DV-001' THEN '07监室-01床'
    WHEN 'DV-002' THEN '07监室-02床'
    WHEN 'DV-003' THEN '03监室-01床'
    WHEN 'DV-004' THEN '03监室-02床'
    WHEN 'DV-005' THEN '01监室-01床'
    WHEN 'DV-006' THEN '01监室-02床'
  END,
  device_sn = CASE device_id
    WHEN 'DV-001' THEN 'XIAO-S3-001' WHEN 'DV-002' THEN 'XIAO-S3-002' WHEN 'DV-003' THEN 'XIAO-S3-003'
    WHEN 'DV-004' THEN 'XIAO-S3-004' WHEN 'DV-005' THEN 'XIAO-S3-005' WHEN 'DV-006' THEN 'XIAO-S3-006'
  END,
  area_id = CASE device_id
    WHEN 'DV-001' THEN 'A-01' WHEN 'DV-002' THEN 'A-01' WHEN 'DV-003' THEN 'A-02'
    WHEN 'DV-004' THEN 'A-02' WHEN 'DV-005' THEN 'A-03' WHEN 'DV-006' THEN 'A-03'
  END,
  inmate_id = CASE device_id
    WHEN 'DV-001' THEN 'P-001' WHEN 'DV-002' THEN 'P-002' WHEN 'DV-003' THEN 'P-003'
    WHEN 'DV-004' THEN 'P-004' WHEN 'DV-005' THEN 'P-005' WHEN 'DV-006' THEN 'P-006'
  END,
  status = CASE device_id
    WHEN 'DV-001' THEN 'online' WHEN 'DV-002' THEN 'online' WHEN 'DV-003' THEN 'online'
    ELSE 'offline'
  END
WHERE device_id IN ('DV-001','DV-002','DV-003','DV-004','DV-005','DV-006')
  AND ip_address IS NULL;

-- 1:1 唯一索引（若历史库仍有重复绑定，先跑 DELETE/解绑再执行本段会报错，属预期保护）
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_sn_active ON device(device_sn) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_ip_active ON device(lower(ip_address)) WHERE ip_address IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_node_active ON device(node_id) WHERE node_id IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_inmate_active ON device(inmate_id) WHERE inmate_id IS NOT NULL AND deleted_at IS NULL;

-- staff / prison_area / inmate 的业务唯一键同样改为「仅未删除行」部分唯一索引，
-- 允许软删后重新登记同一警号/监区编号/犯人编号（与设备 SN/IP 语义一致）。
ALTER TABLE staff       DROP CONSTRAINT IF EXISTS staff_police_no_key;
ALTER TABLE prison_area DROP CONSTRAINT IF EXISTS prison_area_code_key;
ALTER TABLE inmate      DROP CONSTRAINT IF EXISTS inmate_inmate_no_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_staff_police_no_active ON staff(police_no) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_area_code_active ON prison_area(code) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_inmate_no_active ON inmate(inmate_no) WHERE deleted_at IS NULL;

COMMIT;