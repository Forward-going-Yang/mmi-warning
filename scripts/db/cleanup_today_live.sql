BEGIN;
DELETE FROM core.acks;
DELETE FROM core.pushes;
DELETE FROM public.message WHERE ts >= 1797264000000;
DELETE FROM public.message m WHERE m.source='clue' AND m.clue_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id=m.clue_id);
DELETE FROM core.transcripts WHERE ts >= 1797264000000;
DELETE FROM core.events WHERE ts >= 1797264000000;
DELETE FROM public.verdict WHERE NOT EXISTS (SELECT 1 FROM core.clues c WHERE c.clue_id=public.verdict.clue_id);
COMMIT;