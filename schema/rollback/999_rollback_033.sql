-- ============================================================================
-- 999_rollback_033.sql — 回滚 033/033b/033c（卡 t_2857ed17）
--
-- 范围：只删本卡落的对象 + 账本行。
--   * schema_migrations 表本身**保留**——它是迁移器的基础设施，删了会把
--     其他版本的记账一起烧掉；向量行数据不可再生（要重算 embedding），
--     DROP shot_embeddings 前确认已有备份（davinci-pgbackups）。
--   * vector 扩展保留（卸载扩展不影响任何现有功能，但留着零成本）。
--   * DROP INDEX 用普通 DROP：回滚是计划内操作，可接受短暂 ACCESS EXCLUSIVE；
--     若要在线删，手动执行 DROP INDEX CONCURRENTLY（不可进事务，与 031b 同理）。
--
-- 用法：psql -f schema/rollback/999_rollback_033.sql
-- 回滚后 migrate.py 会视 033 为未应用，可直接重放。
-- ============================================================================
BEGIN;

DROP INDEX IF EXISTS idx_shot_embeddings_text_hnsw;
DROP INDEX IF EXISTS idx_shot_embeddings_image_hnsw;
DROP TABLE IF EXISTS shot_embeddings;

DELETE FROM schema_migrations
 WHERE version IN ('033_shot_embeddings',
                   '033b_shot_embeddings_hnsw_image',
                   '033c_shot_embeddings_hnsw_text');

COMMIT;
