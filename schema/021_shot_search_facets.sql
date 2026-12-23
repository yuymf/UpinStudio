-- ============================================================================
-- 021_shot_search_facets.sql — 检索/分面的窄列底座（卡 t_783b8b87）
--
-- 背景（实测，非推测）：
--   分镜页只要带搜索词，`db.facets(q=...)` 要 45s，`count_search_shots` 4.3s，
--   `search_shots` 1.8s。11 条各自独立的分面聚合各自把 `WHERE (... 11 列 ILIKE ...)`
--   扫一遍全表 → 11 × ~4s。
--
--   继续往下量，真正的成本不在 ILIKE，而在 `tags->>'x'`：
--     单个表达式列 `count(*) from shots where tags->>'frame' ILIKE '%雨%'`  = 853 ms
--     `group by` 6 个 tags 键（不加任何筛选）                              = 5.55 s
--     `select sum(pg_column_size(tags)) from shots`（只读页、不解析 jsonb）= 0.07 s
--   ⇒ 118,023 行 / 195 MB jsonb，每行 detoast + 解析 jsonb 才是 4~5s 的量级。
--   ILIKE '%雨%'（1 个中文字）与 '%a%'（1 个字符）在 pg_trgm 里根本抽不出
--   可用的 trigram（`show_trgm('雨')` 只给出带空格填充的 2 个 trigram，`%...%`
--   用不上），所以「建 GIN trgm 索引」这条方案对验收点名的两个词无效 ——
--   实测 `frame ILIKE '%雨天%'` 依旧 Seq Scan 793 ms。
--
-- 本迁移做的事：把这些被反复取用的 jsonb 键**下沉成 STORED 生成列**。
--   1. 生成列由 PostgreSQL 在每次写入/更新 `tags` 时自动重算 —— 不是触发器、
--      不是应用侧同步，搬不动也漏不掉（应用代码里再没有「顺手更新一下」的地方）。
--   2. 检索文本合并成 1 个 text 列：11 个 ILIKE 变 1 个 ILIKE，且不再解析 jsonb。
--   3. 分面维度各自成窄列：一次扫描就能算出全部分面（见 panel/db.py 的
--      `_facets_query()`：1 次 shots 扫描 + 9 个内存分支）。
--
-- 代价：`ADD COLUMN ... GENERATED ... STORED` 必须重写整表（ACCESS EXCLUSIVE）。
--   实测本表 482 MB / 118k 行，重写耗时见 docs/t_783b8b87-shots-facets-perf.md。
--   一次 ALTER 加完全部列 = 只重写一遍；分开加会各重写一遍。
--
-- 幂等：每列都 IF NOT EXISTS，可反复执行。
-- 依赖：001_init.sql（shots.tags）、020_batch_item_priority.sql
-- 回滚：schema/rollback/999_rollback_021.sql
-- ============================================================================
BEGIN;

ALTER TABLE shots
    -- 检索文本：_SEARCH_TEXT_COLUMNS 里属于 shots.tags 的 7 个键拼成一列。
    -- 拼的不是「可搜文本的正本」而是**同一份 keys 的投影**：写入时自动重算，
    -- 所以 tags 变了它立即跟着变，不存在过期快照。
    ADD COLUMN IF NOT EXISTS f_search_text text GENERATED ALWAYS AS (
        -- 用 `||` 而不是 `concat_ws`：`concat_ws` 是 STABLE（不是 IMMUTABLE），
        -- PostgreSQL 拒绝把它用在生成列里。每段 coalesce 成 '' 保证 NULL 字段不吃掉整行。
        coalesce(tags->>'mood', '')          || ' ' ||
        coalesce(tags->>'color_tone', '')    || ' ' ||
        coalesce(tags->>'frame', '')         || ' ' ||
        coalesce(tags->>'subject', '')       || ' ' ||
        coalesce(tags->>'audio', '')         || ' ' ||
        coalesce(tags->>'description', '')   || ' ' ||
        coalesce(tags->>'onscreen_text', '')
    ) STORED,
    -- 分面维度（panel/db.py 的 _FACET_DIMS）。
    ADD COLUMN IF NOT EXISTS f_shot_scale   text GENERATED ALWAYS AS (tags->>'shot_scale')   STORED,
    ADD COLUMN IF NOT EXISTS f_camera       text GENERATED ALWAYS AS (tags->>'camera')       STORED,
    ADD COLUMN IF NOT EXISTS f_direction    text GENERATED ALWAYS AS (tags->>'direction')    STORED,
    ADD COLUMN IF NOT EXISTS f_usability    text GENERATED ALWAYS AS (tags->>'usability')    STORED,
    ADD COLUMN IF NOT EXISTS f_mood_primary text GENERATED ALWAYS AS (tags->>'mood_primary') STORED,
    -- 只做筛选/检索、不做分面的维度。
    ADD COLUMN IF NOT EXISTS f_mood             text GENERATED ALWAYS AS (tags->>'mood')             STORED,
    -- 相关度排序要用的两列（list_shots 的 order by case 会逐行比 4 个字段；
    -- 带 q 时命中集可以到 5 万行，逐行 detoast jsonb 就是几百 ms）。
    ADD COLUMN IF NOT EXISTS f_subject          text GENERATED ALWAYS AS (tags->>'subject')          STORED,
    ADD COLUMN IF NOT EXISTS f_frame            text GENERATED ALWAYS AS (tags->>'frame')            STORED,
    ADD COLUMN IF NOT EXISTS f_subject_class    text GENERATED ALWAYS AS (tags->>'subject_class')    STORED,
    ADD COLUMN IF NOT EXISTS f_subject_subclass text GENERATED ALWAYS AS (tags->>'subject_subclass') STORED,
    ADD COLUMN IF NOT EXISTS f_media_type       text GENERATED ALWAYS AS (tags->>'media_type')       STORED,
    -- 「已打标」唯一口径（= panel/db.py 的 SEMANTIC_TAG_KEYS，drift 由
    -- tests/test_panel_facets_perf_t_783b8b87.py 的断言守住）。
    ADD COLUMN IF NOT EXISTS f_semantic_tagged boolean GENERATED ALWAYS AS (
        coalesce(tags ?| array['shot_scale', 'subject', 'mood', 'color_tone', 'frame', 'category', 'camera'], false)
    ) STORED;

-- 给 `_AUTHOR_EXPR` / 平台判定以外最常用的「已打标」布尔列留统计信息目标，
-- 保证 planner 对 30% 左右的选中率仍有准确估算（不做索引：分面要走整表窄扫）。
ALTER TABLE shots ALTER COLUMN f_semantic_tagged SET STATISTICS 500;
ALTER TABLE shots ALTER COLUMN f_shot_scale SET STATISTICS 500;
ALTER TABLE shots ALTER COLUMN f_camera SET STATISTICS 500;

-- 生成列写完立刻让 planner 拿到统计（否则首次查询按默认估算挑错计划）。
ANALYZE shots (f_semantic_tagged, f_shot_scale, f_camera, f_direction, f_usability,
               f_mood_primary, f_mood, f_subject, f_frame, f_subject_class,
               f_subject_subclass, f_media_type, f_search_text);

COMMIT;
