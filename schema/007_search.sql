-- ============================================================================
-- 007_search.sql — 检索层：pg_trgm + v_shots_searchable（卡 t_586bb655）
--
-- 背景：100,556 镜、subject_class 100% 覆盖，但面板只能按 quality_status /
--       motion_band / tagged 筛，README §11.6 自己写着「无全文检索」。分类做了
--       100% 却搜不出来，等于没做。本迁移补上检索层的库侧底座。
--
-- 只做两件事，全部幂等、可反复执行：
--   1. pg_trgm 扩展（PG 13+ trusted，连接用户 postgres，零新增进程/备份面）
--   2. v_shots_searchable：镜头 × 资产的可检索投影，物理上排除
--      quality_status IN ('rejected','duplicate') 的资产
--
-- 不做什么：
--   * 不改 shots / assets 任何一列（打标作业正在并发写，DDL 越少越好）
--   * 不建索引——CREATE INDEX CONCURRENTLY 不能在事务块里跑，而 migrate.py
--     是整个文件一条 execute；索引交给 scripts/build_search_indexes.py（幂等）
--   * 不建 SQL 版 search_shots()：统一实现在 panel/search.py。相关度打分要读
--     taxonomies 词表做中文别名解析（「特写」→ shot_scale=close），放库里就得
--     每次查询都多扫一张表；Python 侧词表是进程内 lru_cache。
--
-- 为什么没有「拼接可搜索文本」的表达式/索引（曾有过，已删）：
--   实测 `concat_ws(...)` 每行要新建一个字符串，10 万行 = 84 ms；而 8 个字段各自
--   `tags->>'x'` 取出来做 `strpos` 只要 32 ms，且**每个字段各自可建索引**。
--   拼接串还让「按字段加权排序」没法做（拼完就分不清命中在哪一列）。
--   结论：per-field 胜出，函数 `fn_shots_search_text()` 与 `shots_search_text_trgm`
--   索引一并删除，不留没人用的对象。
--
-- 依赖：001_init.sql … 006_data_layer.sql
-- 回滚：schema/rollback/999_rollback_007.sql（人工执行，不被 migrate.py 自动跑）
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 1. 扩展
-- IF NOT EXISTS：重复执行不报错。trusted 扩展，非超级用户也能装。
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- --------------------------------------------------------------------------- 2. 清掉上一版遗留（幂等）
-- 上一版把「可搜索文本」做成函数 + 表达式索引；实测不如 per-field（见文件头）。
-- 顺序不能反：索引依赖函数、视图也依赖函数。
DROP INDEX IF EXISTS shots_search_text_trgm;
DROP VIEW IF EXISTS v_shots_searchable;
DROP FUNCTION IF EXISTS fn_shots_search_text(jsonb);

-- --------------------------------------------------------------------------- 3. 视图
-- 用 DROP + CREATE 而不是 CREATE OR REPLACE：assets 以后加列时 CREATE OR REPLACE
-- 会因列集变化报错（002_quality_dedupe.sql 里 assets_accepted 已是这个先例）。
CREATE VIEW v_shots_searchable AS
    SELECT s.shot_id,
           s.asset_id,
           s.idx,
           s.start_sec,
           s.end_sec,
           s.dur_sec,
           s.motion_band,
           s.motion_value,
           s.tagged_at,
           s.tags,
           a.title,
           a.bvid,
           a.subject_class                       AS asset_subject_class,
           a.subject_subclass                    AS asset_subject_subclass,
           a.media_type                          AS asset_media_type,
           a.quality_status,
           a.local_path,
           a.ingested_at
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate');

COMMENT ON VIEW v_shots_searchable IS
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate)。检索层（/api/search、scripts/search_cli.py、agent 引用）一律从这里取，不直接 JOIN 表——「哪些镜头可被搜到」从此只有一处定义。';

COMMIT;
