-- ============================================================================
-- 026_sfx_external.sql — sfx_external 外部索引表（卡 t_5127618f）
--
-- 背景（实测，非推测）：
--   用户决定 FSD50K 只入元数据（metadata.zip 6.4 MB / 51,197 条），**不下载 22.98 GB 音频**。
--   表里只存检索字段 + freesound 深链（`https://freesound.org/s/<id>/`，实测 302 →
--   作者规范 URL，页面 title/uploader 与元数据一致）。
--   许可分布实测：cc0 19,873 / cc-by-3.0 23,506 / cc-by-nc-3.0 6,041 /
--   cc-sampling-plus-1.0 1,777 = 51,197。
--
-- 设计原则（对齐 021_shot_search_facets.sql）：
--   1. 检索文本下沉成 **STORED 生成列** `search_blob`，由 PostgreSQL 在写入时自动重算 ——
--      不是触发器、不是应用侧同步。查询侧不再解析 jsonb / 拼数组，也不会有过期快照。
--   2. `labels` 用 GIN(text[]) 直接支持 `@> ARRAY['Water']` 的本体标签检索。
--   3. `search_blob` 用 GIN(gin_trgm_ops) 支持 `ILIKE '%splash%'`（pg_trgm 已在 007 装好）。
--
-- 为什么需要一个 `sfx_array_text()` 函数：
--   `array_to_string()` 在 pg_proc 里是 **STABLE**（多态函数，依赖元素类型的输出函数），
--   PostgreSQL 拒绝把它直接写进生成列（`generation expression is not immutable`，实测）。
--   对 text[] 而言它是确定性的（text_out 是 IMMUTABLE），故用一个声明 IMMUTABLE 的
--   SQL 薄包装固化下来。这是「让做错在编译期红掉」的反面用法：把确定性显式声明，
--   而不是退化成查询时现算。
--
-- 物理边界（写进 CHECK，不靠下游自觉）：
--   - `external_url` 必须严格是 `https://freesound.org/s/<digits>/`；
--   - `license` 只能取 4 个归一化枚举；
--   - `split` 只能是 dev / eval；
--   - `redistributable` 恒 false —— 我们不持有文件，只做索引与外链。
--
-- 幂等：函数 CREATE OR REPLACE、表/索引 IF NOT EXISTS、约束用 DO 块查 pg_constraint、
--       约束末尾统一 VALIDATE（已 validated 再 VALIDATE 是无操作）。
-- 依赖：007_search.sql（pg_trgm）
-- 回滚：schema/rollback/026_sfx_external.sql（人工执行，migrate.py 不跑）
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 生成列用的 IMMUTABLE 包装（见文件头说明）
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION sfx_array_text(arr text[])
RETURNS text
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
    SELECT coalesce(array_to_string(arr, ' '), '')
$$;

COMMENT ON FUNCTION sfx_array_text(text[]) IS
    'text[] → 空格分隔文本（供生成列使用）。array_to_string 声明为 STABLE，此处按 text[] 的确定性显式声明 IMMUTABLE。';

-- ---------------------------------------------------------------------------
-- 2. 表定义
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sfx_external (
    -- freesound sound id 本身就是纯数字，直接做 PK：天然唯一、可读、免额外序列。
    id                bigint GENERATED ALWAYS AS (source_ref::bigint) STORED,
    source            text NOT NULL DEFAULT 'fsd50k',
    source_ref        text NOT NULL,                     -- freesound sound id
    title             text,
    description       text,
    uploader          text,
    labels            text[],                            -- AudioSet 本体标签（collection_*.csv）
    mids              text[],                            -- AudioSet mids
    -- 标签来源。99.79% 来自官方 collection_*.csv；110 条 dev 切片在上游 CSV 里
    -- labels/mids 两列就是空的（实测），改由官方 pp_pnp_ratings_FSD50K.json
    -- （presence >= 0.5）派生，mid→label 映射取自官方 vocabulary_collection_*.csv。
    -- 派生是「有据可查的推算」，不是官方标注，因此必须与官方标签可区分。
    labels_source     text NOT NULL DEFAULT 'collection_csv',
    tags              jsonb,                             -- 元数据里的 tags（FSD50K 是字符串数组）
    license           text NOT NULL,                     -- 归一化枚举，见 CHECK
    license_url       text NOT NULL,                     -- 原始 CC URL
    split             text,                              -- 'dev' / 'eval'
    external_url      text NOT NULL,                     -- https://freesound.org/s/<id>/
    redistributable   boolean NOT NULL DEFAULT false,    -- 外部索引恒 false（不持有文件）
    -- 检索正本：写入时自动重算，查询侧只做一次 ILIKE。
    search_blob       text GENERATED ALWAYS AS (
        coalesce(title, '')                  || ' ' ||
        coalesce(description, '')            || ' ' ||
        sfx_array_text(labels)               || ' ' ||
        sfx_array_text(mids)                 || ' ' ||
        coalesce(tags::text, '')
    ) STORED,
    PRIMARY KEY (id),
    UNIQUE (source, source_ref)
);

-- ---------------------------------------------------------------------------
-- 3. 约束（NOT VALID 起步 → 末尾统一 VALIDATE；表初建时为空，验证是瞬时的）
-- ---------------------------------------------------------------------------

-- 幂等升级：表已由本迁移的早期版本建过时（无 labels_source 列），补上。
ALTER TABLE sfx_external
    ADD COLUMN IF NOT EXISTS labels_source text NOT NULL DEFAULT 'collection_csv';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_license_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_license_chk CHECK (license IN (
                'cc0', 'cc-by-3.0', 'cc-by-nc-3.0', 'cc-sampling-plus-1.0'
            )) NOT VALID;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_external_url_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_external_url_chk
                CHECK (external_url ~ '^https://freesound\.org/s/[0-9]+/$') NOT VALID;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_split_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_split_chk
                CHECK (split IN ('dev', 'eval')) NOT VALID;
    END IF;

    -- 我们不持有任何音频文件，因此这张表里不存在「可再分发」的行。
    -- 写成 CHECK 而不是注释：任何把 redistributable 写成 true 的代码路径当场红掉。
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_redistributable_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_redistributable_chk
                CHECK (redistributable = false) NOT VALID;
    END IF;

    -- labels 是检索主力，不允许空数组（导入脚本已有断言，这里再兜一层库层）。
    -- 注意必须 coalesce：空数组的 `array_length(labels, 1)` 返回 NULL，
    -- 而 `NULL >= 1` 在 CHECK 里是 NULL（视为通过）—— 直接写 `>= 1` 挡不住 `'{}'`。
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_labels_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_labels_chk
                CHECK (labels IS NOT NULL AND coalesce(array_length(labels, 1), 0) >= 1) NOT VALID;
    END IF;

    -- 标签来源枚举：官方标注 / 官方评分派生，两者必须可区分（见列注释）。
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_external_labels_source_chk'
                      AND conrelid = 'sfx_external'::regclass) THEN
        ALTER TABLE sfx_external
            ADD CONSTRAINT sfx_external_labels_source_chk
                CHECK (labels_source IN ('collection_csv', 'pp_ratings')) NOT VALID;
    END IF;
END $$;

ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_license_chk;
ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_external_url_chk;
ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_split_chk;
ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_redistributable_chk;
ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_labels_chk;
ALTER TABLE sfx_external VALIDATE CONSTRAINT sfx_external_labels_source_chk;

-- ---------------------------------------------------------------------------
-- 4. 索引
-- ---------------------------------------------------------------------------
-- 来源/许可筛选
CREATE INDEX IF NOT EXISTS idx_sfx_external_source    ON sfx_external (source);
CREATE INDEX IF NOT EXISTS idx_sfx_external_license   ON sfx_external (license);
CREATE INDEX IF NOT EXISTS idx_sfx_external_split     ON sfx_external (split);
-- AudioSet 本体标签：labels @> ARRAY['Water']
CREATE INDEX IF NOT EXISTS idx_sfx_external_labels    ON sfx_external USING GIN (labels);
-- 全文检索：search_blob ILIKE '%splash%'
CREATE INDEX IF NOT EXISTS idx_sfx_external_search_blob
    ON sfx_external USING GIN (search_blob gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- 5. 注释
-- ---------------------------------------------------------------------------
COMMENT ON TABLE sfx_external IS
    'FSD50K 外部索引表（51,197 条）。仅存元数据与外跳深链，不持有任何音频文件。';
COMMENT ON COLUMN sfx_external.id IS
    '主键，由 freesound sound id（source_ref）生成的 bigint。';
COMMENT ON COLUMN sfx_external.source IS
    '来源站，当前恒为 fsd50k。';
COMMENT ON COLUMN sfx_external.source_ref IS
    'freesound 音效 ID，用于幂等去重与深链拼接。';
COMMENT ON COLUMN sfx_external.labels IS
    'AudioSet 本体标签数组（来自 collection_dev/eval.csv，逗号分隔多值已拆开）。';
COMMENT ON COLUMN sfx_external.labels_source IS
    '标签来源：collection_csv = 官方 CSV 标注（51,087 条）；pp_ratings = 官方 pp_pnp_ratings 按 presence>=0.5 派生（110 条 dev 切片，上游 CSV 无标签）。派生标签不是官方标注，检索/展示时须可区分。';
COMMENT ON COLUMN sfx_external.license IS
    '归一化许可枚举：cc0 / cc-by-3.0 / cc-by-nc-3.0 / cc-sampling-plus-1.0。';
COMMENT ON COLUMN sfx_external.license_url IS
    '原始 Creative Commons 许可 URL（举证用）。';
COMMENT ON COLUMN sfx_external.external_url IS
    'freesound 深链：https://freesound.org/s/<id>/（实测 302 → 作者规范 URL）。';
COMMENT ON COLUMN sfx_external.redistributable IS
    '能否随素材台分发。外部索引恒 false：我们不持有文件，只做外链。';
COMMENT ON COLUMN sfx_external.search_blob IS
    '检索生成列：title + description + labels + mids + tags，写入时自动重算。';

COMMIT;