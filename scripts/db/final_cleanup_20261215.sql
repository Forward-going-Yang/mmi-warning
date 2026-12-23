\set ON_ERROR_STOP on
BEGIN;
-- 最终清理：只保留板子节点 cell-07-bed-01 的真实历史
CREATE TEMP TABLE test_clues AS
  SELECT clue_id FROM core.clues WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';

DELETE FROM core.acks;
DELETE FROM core.pushes;
DELETE FROM core.votes    WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.evidence WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.ledger   WHERE clue_id IN (SELECT clue_id FROM test_clues);
DELETE FROM core.clues    WHERE clue_id IN (SELECT clue_id FROM test_clues);

DELETE FROM public.verdict
 WHERE clue_id IN (SELECT clue_id FROM test_clues)
    OR NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = public.verdict.clue_id);

DELETE FROM public.message WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';
DELETE FROM public.message m
 WHERE m.source = 'clue' AND m.clue_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = m.clue_id);

DELETE FROM core.transcripts WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';
DELETE FROM core.events     WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';

-- 审计里指向已不存在线索的测试记录
DELETE FROM public.audit_log
 WHERE target LIKE 'C-%' AND target NOT IN (SELECT clue_id FROM core.clues);
DELETE FROM core.audit
 WHERE target LIKE 'C-%' AND target NOT IN (SELECT clue_id FROM core.clues);

COMMIT;
