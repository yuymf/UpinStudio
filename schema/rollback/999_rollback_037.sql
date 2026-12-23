-- 回滚 037（卡 t_ac759aac）：撤掉「输入变更水位」的三根列。
--
-- **不动 `prompt_image_tpl` / `prompt_video_tpl` / `prompt_tpl_version`**：那三列是
-- 024 的成果（存量技法版文本），回滚本卡只是取消「行级输入指纹」这套判据。
-- 生成列里没有独立信息（正本仍是 `tags` 与那几个属性列）⇒ DROP COLUMN 零数据损失。
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    DROP COLUMN IF EXISTS tpl_inputs_sig,
    DROP COLUMN IF EXISTS tpl_rendered_key,
    DROP COLUMN IF EXISTS tpl_rendered_at;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '037_tpl_inputs_watermark';
    END IF;
END $$;

COMMIT;
