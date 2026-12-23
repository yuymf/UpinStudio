-- 回滚 034（卡 t_10a51f8f）：删掉向量化的双水位与单行设置。
--
-- **不动 `shot_embeddings`**：那张表是 033 的成果（含已算好的向量），回滚本卡
-- 只是关掉「水位/开关」这套记账，不该把向量数据一起删。要连向量一起清，另用
-- `schema/rollback/999_rollback_033.sql`。
BEGIN;

DROP TABLE IF EXISTS embedding_watermarks;
DROP TABLE IF EXISTS embedding_settings;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '034_embedding_watermarks';
    END IF;
END $$;

COMMIT;
