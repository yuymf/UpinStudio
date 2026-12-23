-- ============================================================================
-- 031_search_ngram_index.sql — n-gram 表达式索引：函数部分（卡 t_18406740）
--
-- 为什么需要它（同义词展开的代价，实测 2026-10-29）：
--   同义词展开把 WHERE 从「1 个 strpos」变成「N 个 OR」。雨簇 7 词实测：
--     单 strpos 全表 77 ms → 7 个 OR 全表 150–175 ms（只是 count 一条查询）。
--   `/api/search` 还要再取页（count ∥ 取页各扫一遍），留的余量不够。
--   n-gram 索引把「每词一次全表 strpos」换成「一次 GIN 位图 → 只在候选集上算 strpos/score」。
--
-- 为什么是**表达式索引**而不是给 shots 加 STORED tsvector 列：
--   `shots` 已经 1.06 GB / 5.5 KB 行宽，上一轮检索变慢的根因就是行宽（逐行 detoast）。
--   再加一个 fat tsvector 列 = 每行再涨 1–2 KB，等于自毁。表达式索引不占堆、只占索引空间，
--   且 `shots` / `assets` **零 DDL**（本文件只有 CREATE FUNCTION，索引在 031b）。
--
-- ## 为什么 gram 是「每个字」而不是「字 + 双字」（这是实测推翻的方案）
--
--   GIN 位图扫描**必须 recheck** 索引条件，而表达式索引的 recheck = **逐候选行重算表达式**。
--   雨簇查询的候选集 1215 行，于是「单行成本 × 1215」就是整个查询的地板：
--
--   | 形态（同一批 4000 行真实 f_search_text，取 3 轮最小值） | 单行 | 1215 候选 |
--   |---|---|---|
--   | 字+双字，generate_series + array_agg + to_tsvector（SQL 函数含聚合 ⇒ **不能内联**） | 286 µs | 348 ms |
--   | 字+双字，纯 regexp（偶/奇对齐两组覆盖全部 bigram，可内联） | 89–123 µs | 108–150 ms |
--   | **字（1-gram）纯 regexp，可内联** | **19–37 µs** | **24–45 ms** |
--
--   结论：双字把 recheck 成本抬到 3–6 倍，而它对 ≤2 字的中文词**并不能减少候选集**
--   （「城市」的双字过滤与「城 & 市」两字过滤命中同一批行）—— 只对 3 字以上的词更selective。
--   而 3 字以上的口语词（强运镜/特写/游戏）在库里都是**受控值**，文本分支本来就命中 0 行，
--   根本用不上预过滤。所以按「字」建索引：候选集一样、recheck 便宜 3–6 倍。
--   （原始实测见 var/evidence/t_syn_ngram/probe_micro_bench2.out 与 explain_ngram.txt。）
--
--   PG 自带的 `simple` 解析器把一整串连续 CJK 当成**一个** token
--   （`to_tsvector('simple','下雨天')` = `'下雨天':1`），所以先把每个字用空格分开再喂进去，
--   每个字才成为独立 lexeme：
--       下雨天 → '下' '雨' '天'
--   查询侧同理：token 的每个字都命中 ⇒「文本包含该 token」的**必要条件**，
--   于是可以当候选集预过滤（可能多召回、绝不漏召回；漏召回由单测逐词钉死）。
--   单字 token 也天然走索引（雨簇里的「雨」就是 1 字）。
--
--   ⚠ 三个函数都写成**单表达式**（没有子查询/聚合）是刻意的：PG 只能内联这种 SQL 函数，
--     内联后 recheck 直接跑裸表达式，省掉每次调用的 executor 启动开销（36.7 → 19.4 µs/行）。
--     往里加 `array_agg` / `generate_series` 会同时失去内联和 10 倍性能。
--
-- 零扩展：只用 PG 自带的 `to_tsvector` / `plainto_tsquery` / GIN / `regexp_replace`，
--   不装 pg_trgm / zhparser / pg_jieba（本库现有扩展只有 pg_trgm + plpgsql，前后逐行一致）。
--
-- ⚠ 为什么索引在**另一个文件**（031b）：
--   `CREATE INDEX CONCURRENTLY` 不能在事务块里跑，而 `scripts/migrate.py` 是「整文件一次
--   execute」—— 多语句在简单查询协议下会被包进同一个隐式事务，CONCURRENTLY 当场报
--   `ActiveSqlTransaction`（本机实测，见 var/evidence/t_syn_ngram/probe_ddl_semantics.out）。
--   所以 031 只放事务安全的函数/DO，031b 只有**一条**语句（单语句 = isTopLevel，放行）。
--
-- ⚠ 改这三个函数的函数体 = 换算法：表达式索引存的是函数 OID + 参数，函数体变了索引
--   **不会自动重建**，查询用新表达式、索引还是旧的 → 索引静默失效（不报错，只是变慢）。
--   正确做法：版本号 +1（索引名 idx_shots_ngram_search_v1 → _v2），建新索引，再 DROP 旧的。
--
-- 幂等：CREATE OR REPLACE FUNCTION，可反复执行。
-- 依赖：021（f_search_text 生成列）
-- 回滚：schema/rollback/031_search_ngram_index.sql
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. gram 文本：每个字后面插一个空格（唯一实现，索引侧与查询侧共用）
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION insp_ngram_text(txt text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
    SELECT regexp_replace(lower(coalesce(txt, '')), '(.)', '\1 ', 'g')
$fn$;

COMMENT ON FUNCTION insp_ngram_text(text) IS
    '文本 → 每字后插空格的 gram 串（"下雨天" → "下 雨 天 "）。索引侧 insp_ngram_tsv 与查询侧 insp_ngram_query 共用本函数，两侧 gram 口径不可能漂。单表达式（可内联）是性能要求，见文件头。';

-- ---------------------------------------------------------------------------
-- 2. 索引表达式：文本 → tsvector
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION insp_ngram_tsv(txt text) RETURNS tsvector
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
    SELECT to_tsvector('simple'::regconfig, insp_ngram_text(txt))
$fn$;

COMMENT ON FUNCTION insp_ngram_tsv(text) IS
    '表达式索引 idx_shots_ngram_search_v1 的索引表达式：f_search_text → 逐字 tsvector。禁止改成 STORED 生成列（shots 行宽 5.5 KB 已是上一轮变慢的根因）。单表达式可内联：GIN 的 recheck 逐候选行重算本表达式，单行成本直接决定查询地板。';

-- ---------------------------------------------------------------------------
-- 3. 查询侧：token → 同构 tsquery（plainto_tsquery 把各字 AND 起来）
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION insp_ngram_query(txt text) RETURNS tsquery
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
    SELECT plainto_tsquery('simple'::regconfig, insp_ngram_text(txt))
$fn$;

COMMENT ON FUNCTION insp_ngram_query(text) IS
    'token → 同构 tsquery（各字 AND）。只作候选集预过滤：可能多召回、绝不漏召回，score 仍在 f_search_text 上算。返回空 tsquery 表示该 token 没有可用字（纯标点/空白），调用方必须跳过预过滤。';

-- ---------------------------------------------------------------------------
-- 4. 清掉上一版遗留的 `insp_ngram_grams`（字+双字版本，已被「逐字」版取代）
--    留着它会让人以为索引还在用双字，且它含聚合、不可内联，误用会让 recheck 慢 3–6 倍。
-- ---------------------------------------------------------------------------
DROP FUNCTION IF EXISTS insp_ngram_grams(text);

-- ---------------------------------------------------------------------------
-- 5. 清掉 INVALID 残留索引
--    CONCURRENTLY 失败会留下 indisvalid=false 的索引，而 IF NOT EXISTS 会把它当
--    「已存在」直接跳过 → 索引永久缺失且无人发现。
--    ⚠ 这里只能普通 DROP INDEX：`DROP INDEX CONCURRENTLY` 不允许出现在函数/DO 里
--    （实测 ActiveSqlTransaction）。无效索引没人用，拿锁代价可忽略。
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    bad text;
BEGIN
    FOR bad IN
        SELECT c.relname
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public'
           AND c.relname = 'idx_shots_ngram_search_v1'
           AND NOT i.indisvalid
    LOOP
        RAISE NOTICE 'DROP 无效残留索引 %', bad;
        EXECUTE format('DROP INDEX IF EXISTS public.%I', bad);
    END LOOP;
END
$$;
