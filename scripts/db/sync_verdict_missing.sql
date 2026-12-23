BEGIN;
INSERT INTO public.verdict (clue_id, ts, node_id, inmate_id, device_id, level, category, category_zh, summary, status, acked, created_at)
SELECT c.clue_id, c.ts, c.node_id,
       (SELECT d.inmate_id FROM public.device d WHERE d.node_id=c.node_id AND d.deleted_at IS NULL LIMIT 1),
       (SELECT d.device_id FROM public.device d WHERE d.node_id=c.node_id AND d.deleted_at IS NULL LIMIT 1),
       c.level, c.risk_dir,
       CASE c.risk_dir WHEN 'suicide' THEN '自杀风险' WHEN 'self_harm' THEN '自伤风险' WHEN 'assault' THEN '伤人风险'
            WHEN 'escape' THEN '越狱风险' WHEN 'contraband' THEN '违禁品' WHEN 'collusion' THEN '串供风险' ELSE '危险' END,
       coalesce(c.chair_summary, ''), coalesce(c.grade_status, '待复核'), FALSE, c.created_at
FROM core.clues c
WHERE NOT EXISTS (SELECT 1 FROM public.verdict v WHERE v.clue_id=c.clue_id);
COMMIT;