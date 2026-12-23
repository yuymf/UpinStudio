-- ============================================================================
-- 026_sfx_external.rollback — 回滚 026_sfx_external.sql（人工执行，migrate.py 不跑）
--
-- 只撤本迁移加的东西：表 sfx_external、所有索引、所有约束。
-- ⚠ 这是一次降级：撤销后库里不再有 sfx_external 表。
--   panel/sfx_external.py 等若已读取该表会立刻报错 —— 本文件只负责库侧，
--   代码侧要走 git 回退。
-- ============================================================================
BEGIN;

-- 索引（IF NOT EXISTS 保证幂等）
DROP INDEX IF EXISTS idx_sfx_external_source;
DROP INDEX IF EXISTS idx_sfx_external_source_ref;
DROP INDEX IF EXISTS idx_sfx_external_license;
DROP INDEX IF EXISTS idx_sfx_external_labels;
DROP INDEX IF EXISTS idx_sfx_external_search_blob;

-- 约束（显式先删）
ALTER TABLE sfx_external
    DROP CONSTRAINT IF EXISTS sfx_external_license_chk,
    DROP CONSTRAINT IF EXISTS sfx_external_external_url_chk,
    DROP CONSTRAINT IF EXISTS sfx_external_split_chk,
    DROP CONSTRAINT IF EXISTS sfx_external_redistributable_chk;

-- 表
DROP TABLE IF EXISTS sfx_external;

-- 生成列用的 IMMUTABLE 包装函数（本迁移引入，回滚时一并撤掉）
DROP FUNCTION IF EXISTS sfx_array_text(text[]);

COMMIT;