-- ============================================================================
-- rollback/999_rollback_007.sql — 回滚 007_search.sql（人工执行，不进 migrate.py）
--
-- 为什么单独放：migrate.py 按文件名顺序跑 schema/*.sql，回滚脚本放进去会被
-- 当成正向迁移执行，把检索层拆掉。回滚必须是人的决定，所以文件名以 999_ 开头
-- 且放在 rollback/ 子目录（glob 只收 schema/*.sql，不收子目录）。
--
-- 顺序不能反：索引依赖视图，视图依赖扩展。
-- 全部 IF EXISTS：没建全也能跑，重复跑也安全。
-- ============================================================================
BEGIN;

-- 1) 索引（scripts/build_search_indexes.py 建的 5 个）
DROP INDEX IF EXISTS shots_frame_trgm;
DROP INDEX IF EXISTS shots_subject_trgm;
DROP INDEX IF EXISTS shots_mood_trgm;
DROP INDEX IF EXISTS shots_ostext_trgm;
DROP INDEX IF EXISTS assets_title_trgm;
-- 上一版遗留（若曾建过）
DROP INDEX IF EXISTS shots_search_text_trgm;

-- 2) 视图
DROP VIEW IF EXISTS v_shots_searchable;

-- 3) 上一版遗留的函数
DROP FUNCTION IF EXISTS fn_shots_search_text(jsonb);

-- 4) 扩展。执行前先确认没有别的对象依赖它：
--    select * from pg_depend d join pg_extension e on e.oid = d.refobjid
--     where e.extname = 'pg_trgm' and d.deptype = 'n';
DROP EXTENSION IF EXISTS pg_trgm;

COMMIT;
