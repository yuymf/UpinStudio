-- ============================================================================
-- 999_rollback_010.sql — 回滚 010_prompts_pipeline_bgm.sql
-- ============================================================================
BEGIN;

ALTER TABLE shots DROP COLUMN IF EXISTS prompt_image;
ALTER TABLE shots DROP COLUMN IF EXISTS prompt_video;
ALTER TABLE assets DROP COLUMN IF EXISTS bgm_info;
ALTER TABLE assets DROP COLUMN IF EXISTS pipeline_status;

COMMIT;
