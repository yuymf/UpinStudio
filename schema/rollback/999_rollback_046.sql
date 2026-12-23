-- 999_rollback_046.sql — 回滚 046_shot_selects（卡 t_92d24a8e）
--
-- 四列都是派生结果，删掉无数据损失（正本仍是可重算的 owned 原片）。
-- 账本行必须一并删：migrate.py 对已记录的版本直接跳过，只删列不删账本会让
-- 046 永远补不回来。
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    DROP COLUMN IF EXISTS select_in_sec,
    DROP COLUMN IF EXISTS select_out_sec,
    DROP COLUMN IF EXISTS select_score,
    DROP COLUMN IF EXISTS select_reason;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '046_shot_selects';
    END IF;
END $$;

COMMIT;
