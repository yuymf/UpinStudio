-- 999_rollback_038.sql — 回滚 038_text_embedding_src_key（卡 t_51643917）
--
-- 纯 provenance 列：没有它，文本向量退回「行在不在」口径（= 输入变了也不会重算）。
-- ⇒ 回滚本迁移**必须同时回退代码**（panel/embedding.py 的水位谓词），
--    否则 `_pending_where` 会引用不存在的列，直接报错（宁可报错，不可静默退化）。
--
-- 账本行必须一并删掉（卡 t_ed02d7cf 补）：`scripts/migrate.py` 对已记录的迁移直接跳过，
-- 只删列不删账本 ⇒ 回滚后 migrate.py 永远不会把 src_key 补回来，而代码一旦更新就报
-- 「column src_key does not exist」且**没有任何迁移能修**。037 的回滚一直是这么写的，
-- 038 当时漏了，与 039 一起补齐并加测试（TestRollback::test_rollback_removes_ledger_row）。
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shot_embeddings DROP COLUMN IF EXISTS src_key;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '038_text_embedding_src_key';
    END IF;
END $$;

COMMIT;
