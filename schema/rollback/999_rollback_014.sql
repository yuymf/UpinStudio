-- ============================================================================
-- 999_rollback_014.sql
-- 回滚 014_storage_tier.sql
--
-- 注意：回滚只删列，不动任何文件。已 prune 的本地原片不会因为回滚回来，
-- 远端文件也保持原样（回滚是 schema 操作，不是存储迁移的反向操作）。
-- ============================================================================
BEGIN;

DROP INDEX IF EXISTS idx_assets_remote_path;
DROP INDEX IF EXISTS idx_assets_storage_tier;

ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_remote_requires_verification_chk;
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_storage_tier_chk;

ALTER TABLE assets DROP COLUMN IF EXISTS remote_error;
ALTER TABLE assets DROP COLUMN IF EXISTS remote_size;
ALTER TABLE assets DROP COLUMN IF EXISTS remote_verified_at;
ALTER TABLE assets DROP COLUMN IF EXISTS storage_tier;
ALTER TABLE assets DROP COLUMN IF EXISTS remote_path;

COMMIT;
