-- ============================================================================
-- 033c_shot_embeddings_hnsw_text.sql — 文本侧 HNSW（cosine），卡 t_2857ed17
--
-- 单语句文件的原因与 033b 完全相同（CONCURRENTLY 不能进事务）。
-- partial WHERE kind='text'：以文搜镜走这张图；与 033b 的图像图互不污染。
--
-- 回滚：schema/rollback/999_rollback_033.sql
-- 幂等：IF NOT EXISTS。
-- ============================================================================
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_shot_embeddings_text_hnsw
    ON shot_embeddings USING hnsw (embedding vector_cosine_ops)
    WHERE kind = 'text';
