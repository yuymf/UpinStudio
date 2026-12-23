-- ============================================================================
-- 999_rollback_009.sql — 回滚 009_favorites.sql
-- ============================================================================
BEGIN;

DROP INDEX IF EXISTS idx_shots_is_favorite;
ALTER TABLE shots DROP COLUMN IF EXISTS favorited_at;
ALTER TABLE shots DROP COLUMN IF EXISTS is_favorite;

COMMIT;
