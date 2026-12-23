-- ============================================================================
-- 025_sfx_library_rights.rollback —— 回滚 025_sfx_library_rights.sql（人工执行，migrate.py 不跑）
--
-- 只撤本迁移加的东西：4 个 CHECK 约束、3 个索引、12 个权利列。
-- 命名沿 999_rollback_021.sql 的写法，按本卡指定的文件名落地（025_*）。
--
-- ⚠ 这是一次**降级**：撤销后库里不再有任何「权利」字段，
--   panel 侧若已开始读取 source / license / redistributable 等列，
--   回滚后会立刻报 column does not exist —— 本文件只负责库侧，
--   代码侧要走 git 回退。
-- ⚠ 列里的数据（许可、署名串）会随 DROP COLUMN 一起消失，事前请先导出：
--     \copy (SELECT * FROM sfx_library) TO 'sfx_library_before_rollback.csv' CSV HEADER
-- ============================================================================
BEGIN;

-- 约束：显式先删（DROP COLUMN 也会连带删，写出来是为了 README 级可读性）
ALTER TABLE sfx_library
    DROP CONSTRAINT IF EXISTS sfx_library_source_chk,
    DROP CONSTRAINT IF EXISTS sfx_library_license_chk,
    DROP CONSTRAINT IF EXISTS sfx_library_redistributable_chk,
    DROP CONSTRAINT IF EXISTS sfx_library_attribution_chk;

-- 索引
DROP INDEX IF EXISTS sfx_library_content_hash_key;
DROP INDEX IF EXISTS idx_sfx_library_source;
DROP INDEX IF EXISTS idx_sfx_library_license;

-- 列（逆序删除，回到 015_audio_library.sql 的 6 列形态）
ALTER TABLE sfx_library
    DROP COLUMN IF EXISTS rights_verified_at,
    DROP COLUMN IF EXISTS content_hash,
    DROP COLUMN IF EXISTS attribution_text,
    DROP COLUMN IF EXISTS attribution_required,
    DROP COLUMN IF EXISTS redistributable,
    DROP COLUMN IF EXISTS license_snapshot_path,
    DROP COLUMN IF EXISTS license_url,
    DROP COLUMN IF EXISTS license,
    DROP COLUMN IF EXISTS creator,
    DROP COLUMN IF EXISTS source_url,
    DROP COLUMN IF EXISTS source_ref,
    DROP COLUMN IF EXISTS source;

COMMIT;
