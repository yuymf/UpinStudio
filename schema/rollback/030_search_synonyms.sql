-- ============================================================================
-- 030_search_synonyms.sql 的回滚（人工执行，migrate.py 不跑）
--
-- 只删本迁移建的表与索引。**代码侧要一起回退**，或者先把
-- `INSP_SEARCH_SYNONYMS=0` 打开：panel/search.py 读不到表时会退化成
-- 纯字面匹配（不报错），但删表后仍想保留同义能力就只能改代码。
--
-- ⚠ 「数据无损失」只对**由 030 新建这张表的库**成立。如果这张表在 030 之前就已经存在
--   （老形状 term/canonical/direction，卡 t_aacf0c3f 的升级路径），下面的 DROP TABLE 会
--   把用户自己攒的词条一起删掉 —— 那种库请改用下面第二段「只回退升级分支」。
-- ============================================================================
BEGIN;

DROP INDEX IF EXISTS idx_search_synonyms_concept;
DROP TABLE IF EXISTS search_synonyms;

COMMIT;

-- ---------------------------------------------------------------------------
-- 只回退升级分支（老形状库：删掉 030 补上来的三列 + 删掉 030 播下的种子行）。
--
-- ⚠ 光删列是**半截回退**（本卡实测）：030 的种子 INSERT 会往用户的老表里插 24 行，
--   删掉 concept/expand_as_query/kind 之后这些行留在库里，canonical / direction 全 NULL
--   —— 老代码读到的是 21 条「无 canonical 的同义词」，运维在词表面板上看到一堆自己没写过的
--   词，还得手删。回退必须把种子行一起带走。
--
--   判别口径（由升级分支自己保证的不变量）：**030 之前存在的行必然带 `【legacy 030】` 留痕**
--   —— 留痕 UPDATE 的条件是 `concept IS NULL OR btrim(concept)=''`，老表补出可空 concept
--   后所有既有行一次全中；而 030 的种子行走 INSERT，note 是自己那句「××簇」。
--   所以 `note NOT LIKE '%【legacy 030】%'` = 「不是用户的行」，可整批删。
--   （代价：升级**之后**用户新加的词也缺留痕，会被一起删。那些行本来就没有
--     canonical / direction，回到老形状也是废行；要保就先手把它们补上 canonical。）
--
-- 老列 canonical / direction 本来就没被删，回退后仍是完整的老形状；老值的原样
-- （canonical/direction/越界 weight）都在留痕文本里，note 留着不影响老代码。
-- 同样人工执行；跑之前先 `INSP_SEARCH_SYNONYMS=0`（老形状里没有 concept 列，
-- panel/search.py 读表会异常退化成纯字面匹配，但把索引/列删干净再放开更稳）。
-- ---------------------------------------------------------------------------
-- BEGIN;
--
-- DELETE FROM search_synonyms
--   WHERE note IS NULL OR note NOT LIKE '%【legacy 030】%';
--
-- DROP INDEX IF EXISTS idx_search_synonyms_concept;
-- ALTER TABLE search_synonyms DROP COLUMN IF EXISTS concept;
-- ALTER TABLE search_synonyms DROP COLUMN IF EXISTS expand_as_query;
-- ALTER TABLE search_synonyms DROP COLUMN IF EXISTS kind;
--
-- COMMIT;

