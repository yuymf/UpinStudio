-- ============================================================================
-- 999_rollback_012.sql
-- 回滚 012_tag_priority_queue.sql
-- ============================================================================
BEGIN;

DROP INDEX IF EXISTS idx_assets_tag_priority;
ALTER TABLE assets DROP COLUMN IF EXISTS tag_priority;

COMMIT;
