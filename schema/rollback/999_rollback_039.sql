-- 999_rollback_039.sql — 回滚 039_text_inputs_sig（卡 t_ed02d7cf）
--
-- 撤掉「文本载荷专用输入指纹」这根生成列。生成列里没有独立信息（正本仍是 `tags` 与那几个
-- 属性列）⇒ DROP COLUMN 零数据损失，`shot_embeddings.src_key` 的存量值也原样留着
-- （它们只是再也比不出「输入变没变」，退回 038 的 tpl 口径）。
--
-- **必须同时回退代码**（`panel/embedding.py` 里把期望键改回 `tpl_inputs_sig`）：
-- 否则谓词引用不存在的列，查询直接报错（宁可报错，不可静默退化成「行在不在」）。
--
-- 账本行必须一并删掉：`scripts/migrate.py` 对**已记录**的迁移直接跳过，只删列不删账本 ⇒
-- 回滚后 `migrate.py` 永远不会把 039 重新补上，库里永久缺列（037 的回滚是这么写的，
-- 038 漏了，本卡一并补上）。
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    DROP COLUMN IF EXISTS text_inputs_sig;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '039_text_inputs_sig';
    END IF;
END $$;

COMMIT;
