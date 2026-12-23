-- ============================================================================
-- 031_search_ngram_index.sql 的回滚（人工执行，migrate.py 不跑）
--
-- ⚠ 顺序：先 DROP INDEX CONCURRENTLY（不在事务块里），再 DROP FUNCTION。
--   函数先删会让索引表达式失效（索引会变成「指向不存在函数」的坏索引）。
-- ⚠ 回滚后必须同时把 env 切到 `INSP_SEARCH_ENGINE=strpos`（或重启面板前先设），
--   否则检索层会拼出 `insp_ngram_tsv(...)` 而函数已不存在 → 查询报错。
--   （panel/search.py 对「函数不存在」有兜底：会退化成纯 strpos，但仍建议显式切 env。）
--
-- 数据无损失：只删函数与索引，`shots` 一列没动。
-- ============================================================================

DROP INDEX CONCURRENTLY IF EXISTS idx_shots_ngram_search_v1;

DROP FUNCTION IF EXISTS insp_ngram_query(text);
DROP FUNCTION IF EXISTS insp_ngram_tsv(text);
DROP FUNCTION IF EXISTS insp_ngram_grams(text);
