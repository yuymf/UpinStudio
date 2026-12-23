-- ============================================================================
-- 999_rollback_021.sql — 回滚 021_shot_search_facets.sql（人工执行，migrate.py 不跑）
--
-- 只删本迁移加的列。删列同样重写整表，代价与 021 的 ADD 同量级。
-- 回滚后 panel/db.py 若已改成读 f_* 列会立刻报错 —— 本文件只负责库侧，
-- 代码侧要走 git 回退（本卡的代码改动见 docs/t_783b8b87-shots-facets-perf.md）。
-- ============================================================================
BEGIN;

ALTER TABLE shots
    DROP COLUMN IF EXISTS f_search_text,
    DROP COLUMN IF EXISTS f_shot_scale,
    DROP COLUMN IF EXISTS f_camera,
    DROP COLUMN IF EXISTS f_direction,
    DROP COLUMN IF EXISTS f_usability,
    DROP COLUMN IF EXISTS f_mood_primary,
    DROP COLUMN IF EXISTS f_mood,
    DROP COLUMN IF EXISTS f_subject,
    DROP COLUMN IF EXISTS f_frame,
    DROP COLUMN IF EXISTS f_subject_class,
    DROP COLUMN IF EXISTS f_subject_subclass,
    DROP COLUMN IF EXISTS f_media_type,
    DROP COLUMN IF EXISTS f_semantic_tagged;

COMMIT;
