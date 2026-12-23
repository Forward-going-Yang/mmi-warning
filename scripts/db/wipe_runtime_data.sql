\set ON_ERROR_STOP on
BEGIN;
TRUNCATE core.acks, core.pushes, core.votes, core.evidence, core.ledger, core.clues, core.events, core.transcripts;
TRUNCATE public.message, public.verdict;
DELETE FROM public.audit_log WHERE target LIKE 'C-%';
DELETE FROM core.audit WHERE target LIKE 'C-%';
COMMIT;