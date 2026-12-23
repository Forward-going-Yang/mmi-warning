-- 设备/罪犯绑定规则（plan/设备绑定规则-需求-2026-12-15.md）§4 迁移脚本。
-- 可重复执行；不改旧数据、不做回填（旧设备 cell_id 允许为空，校验时按
-- node_id / location 尽力解析监室与床位）。

BEGIN;

-- 1) 设备所在监室（床位级设备；node_id 仍是物理安装标识，换监时不变）
ALTER TABLE device ADD COLUMN IF NOT EXISTS cell_id TEXT;
CREATE INDEX IF NOT EXISTS idx_device_cell ON device(cell_id);

-- 2) node_id 未删除内唯一（§2.1 / §4：软删的不算）
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_node_active
  ON device(node_id) WHERE node_id IS NOT NULL AND deleted_at IS NULL;

COMMIT;
