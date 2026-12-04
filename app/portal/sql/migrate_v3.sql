-- v3 迁移（2026-12-04，可重复执行）
-- 1) message.emotion_detail：情绪五分类倾向（大屏展示主分类+置信度+依据）
ALTER TABLE message ADD COLUMN IF NOT EXISTS emotion_detail JSONB;
