-- 2026-12-15 演示前数据清理：SIM/DEMO/测试数据全删 + 设备/人员/监室最小修复
-- 执行前已备份：/home/wscf/wscf-backups/db-20261215-1715/wscf_portal.dump
\set ON_ERROR_STOP on
BEGIN;

CREATE TEMP TABLE test_clues AS
  SELECT clue_id FROM core.clues
  WHERE node_id ~* '^(SIM|TEST|LAT2|CONF|DEMO)-'
     OR node_id ~ '^[0-9.]+$'
     OR clue_id ~* '^(DEMO|C-DW)';

-- 签收/推送（全部为测试推送）
DELETE FROM core.acks;
DELETE FROM core.pushes;

-- 测试线索的关联表
DELETE FROM core.votes    WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.evidence WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.ledger   WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.clues    WHERE clue_id IN (SELECT clue_id FROM test_clues);

-- 判决：测试线索 + 孤儿 + DEMO/C-DW
DELETE FROM public.verdict
 WHERE clue_id IN (SELECT clue_id FROM test_clues)
    OR clue_id ~* '^(DEMO|C-DW)'
    OR NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = public.verdict.clue_id);

-- 消息：测试节点 + test 源 + 测试线索消息 + 线索孤儿消息
DELETE FROM public.message
 WHERE node_id ~* '^(SIM|TEST|LAT2|CONF|DEMO)-'
    OR node_id ~ '^[0-9.]+$'
    OR source = 'test'
    OR clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM public.message m
 WHERE m.source = 'clue' AND m.clue_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = m.clue_id);

-- 转写/事件：测试节点
DELETE FROM core.transcripts
 WHERE node_id ~* '^(SIM|TEST|LAT2|CONF|DEMO)-' OR node_id ~ '^[0-9.]+$';
DELETE FROM core.events
 WHERE node_id ~* '^(SIM|TEST|LAT2|CONF|DEMO)-' OR node_id ~ '^[0-9.]+$';

-- 设备：只保留真实在用的 DV-008（07监室-01床）
DELETE FROM public.device WHERE device_id <> 'DV-008';
UPDATE public.device
   SET status = 'active', location = '07监室-01床', deleted_at = NULL
 WHERE device_id = 'DV-008';

-- 罪犯：删垃圾，补 cell_id
DELETE FROM public.inmate WHERE inmate_id IN ('P-007', 'P-008');
UPDATE public.cell SET name = '07监室', capacity = 4 WHERE cell_id = 'C-M712e39bb';
INSERT INTO public.cell (cell_id, area_id, name, capacity, status, created_at)
VALUES ('C-03', 'A-02', '03监室', 4, 'normal', extract(epoch from now())::bigint * 1000),
       ('C-01', 'A-03', '01监室', 4, 'normal', extract(epoch from now())::bigint * 1000)
ON CONFLICT (cell_id) DO NOTHING;
UPDATE public.inmate
   SET cell_id = CASE room
         WHEN '07监室' THEN 'C-M712e39bb'
         WHEN '03监室' THEN 'C-03'
         WHEN '01监室' THEN 'C-01'
       END
 WHERE room IN ('07监室', '03监室', '01监室');

-- 测试账号/登录设备
DELETE FROM core.devices;
DELETE FROM core.staff WHERE staff_id IN ('api-test-01', 'demo_ui_01');

-- 过期的边缘服务注册地址
UPDATE public.model_service
   SET endpoint = replace(endpoint, '192.168.1.164', '192.168.1.156')
 WHERE endpoint LIKE '%192.168.1.164%';

COMMIT;
