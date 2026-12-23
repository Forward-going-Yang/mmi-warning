\set ON_ERROR_STOP on
BEGIN;
CREATE TEMP TABLE test_clues2 AS
  SELECT clue_id FROM core.clues WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';

DELETE FROM core.votes    WHERE clue_id IN (SELECT clue_id FROM test_clues2);
DELETE FROM core.evidence WHERE clue_id IN (SELECT clue_id FROM test_clues2);
DELETE FROM core.ledger   WHERE clue_id IN (SELECT clue_id FROM test_clues2);
DELETE FROM core.clues    WHERE clue_id IN (SELECT clue_id FROM test_clues2);

DELETE FROM public.verdict
 WHERE clue_id IN (SELECT clue_id FROM test_clues2)
    OR NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = public.verdict.clue_id);

DELETE FROM public.message
 WHERE node_id IS DISTINCT FROM 'cell-07-bed-01'
    OR clue_id IN (SELECT clue_id FROM test_clues2);
DELETE FROM public.message m
 WHERE m.source = 'clue' AND m.clue_id IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id = m.clue_id);

DELETE FROM core.transcripts WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';
DELETE FROM core.events     WHERE node_id IS DISTINCT FROM 'cell-07-bed-01';
COMMIT;
