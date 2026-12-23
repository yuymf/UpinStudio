-- ============================================================================
-- 033b_shot_embeddings_hnsw_image.sql — 图像侧 HNSW（cosine），卡 t_2857ed17
--
-- ⚠ 本文件**只有一条语句**，这是刻意的（031b 同款约束）：
--   CREATE INDEX CONCURRENTLY 不能进事务块，而 migrate.py 是「整文件一次 execute」，
--   多语句会被包进同一个隐式事务 → ActiveSqlTransaction。单语句 = isTopLevel，放行。
--
-- partial WHERE kind='image'：图像与文本是两个语义空间，各用各的图，
-- 混在一张 HNSW 里会让跨模态近邻污染结果。表从空开始，建成成本≈0；
-- 后续 backfill 灌 17.3 万×768 时它就是 serving 索引，无需再建/重建。
-- ef 调优（search 端 SET hnsw.ef_search）由检索接线卡决定，不在这里钉参数。
--
-- 回滚：schema/rollback/999_rollback_033.sql
-- 幂等：IF NOT EXISTS（索引已存在时 no-op）。
-- ⚠ 刻意不写 COMMENT ON INDEX：那会变成第二条语句，把 CONCURRENTLY 拖回隐式事务。
-- ============================================================================
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_shot_embeddings_image_hnsw
    ON shot_embeddings USING hnsw (embedding vector_cosine_ops)
    WHERE kind = 'image';
