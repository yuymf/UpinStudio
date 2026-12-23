-- ============================================================================
-- 025_sfx_library_rights.sql — sfx_library 权利字段（卡 t_476c728e，草案正本 t_c34c96f5）
--
-- 背景（实测，非推测）：
--   015_audio_library.sql 重建出来的 sfx_library 只有 6 列
--   （id / title / category / tags / duration_sec / local_path），3 行全是
--   fastcut-engine 自带的 wav。**库里没有一个字段能回答「这条音效我们有没有
--   权利分发」**——而这正是要对外交付素材时唯一的硬性前提。
--
-- 设计原则：把「许可证明责任」写成库层物理约束，而不是下游代码里的自觉。
--   1) `redistributable = true` 只有在 `license <> 'unknown'` **且** 有许可原文
--      链接时才允许写入 —— 说不清出处的东西，物理上标不成「可分发」；
--      这比「记得填 license_url」的注释强一个数量级（注释不会红，CHECK 会红）。
--   2) 需要署名且许可已确证（license <> 'unknown'）的行，必须带可直接粘贴的
--      署名串，否则片尾字幕会漏署名 → 违约。unknown 存量行豁免（回填口径如实）。
--   3) 与 assets 表既有 source / source_ref / origin_url / rights 惯例对齐。
--
-- 存量回填口径（**禁止臆断为 self**）：
--   3 行来自 fastcut-engine 自带的 wav 素材。自研引擎自带素材 ≠ 我们拥有再分发权，
--   因此如实记为 source='fastcut-engine' / license='unknown' / redistributable=false
--   / attribution_required=true。宁可在 /audio 上标「未核」，也不许把权利放亮。
--
-- 加锁与顺序（本文件刻意这么写）：
--   约束一律 NOT VALID 起步 → 回填 → 逐个 VALIDATE。
--   先加 validated 约束会被存量行直接锁死（3 行里 2 行 license 还未知）；
--   VALIDATE 只取 SHARE UPDATE EXCLUSIVE，不阻塞读写，可在线跑。
--   加列全部带 DEFAULT，PG11+ 免重写整表（本表 3 行，无论如何都很轻）。
--
-- 幂等：列/索引 IF NOT EXISTS、约束用 DO 块查 pg_constraint、回填带 WHERE 守卫，
--       可反复执行（tests/test_sfx_rights_t_c34c96f5.py 里有连跑两次的用例）。
-- 依赖：015_audio_library.sql、015b_sfx_seed.sql
-- 回滚：schema/rollback/025_sfx_library_rights.sql（人工执行，migrate.py 不跑）
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 补列（全部带 DEFAULT，存量行自动获得安全初值）
-- ---------------------------------------------------------------------------
ALTER TABLE sfx_library
    ADD COLUMN IF NOT EXISTS source                text        NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS source_ref            text,
    ADD COLUMN IF NOT EXISTS source_url            text,
    ADD COLUMN IF NOT EXISTS creator               text        NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS license               text        NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS license_url           text,
    ADD COLUMN IF NOT EXISTS license_snapshot_path text,
    ADD COLUMN IF NOT EXISTS redistributable       boolean     NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS attribution_required  boolean     NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS attribution_text      text,
    ADD COLUMN IF NOT EXISTS content_hash          text,
    ADD COLUMN IF NOT EXISTS rights_verified_at    timestamptz;

COMMENT ON COLUMN sfx_library.source IS
    '来源站枚举：opengameart / wikimedia / fsd50k / kenney / freesound / pixabay / self_recorded / fastcut-engine / unknown';
COMMENT ON COLUMN sfx_library.source_ref IS
    '上游系统内 ID：OGA node id / Commons File: 名 / freesound clip id / FSD50K fname。用于幂等去重与增量同步。';
COMMENT ON COLUMN sfx_library.source_url IS
    '原始详情页 URL，供人工复查许可。';
COMMENT ON COLUMN sfx_library.license IS
    '许可枚举：cc0 / cc-by-3.0 / cc-by-4.0 / cc-by-sa-3.0 / cc-by-sa-4.0 / pixabay-content-license / proprietary / self / unknown。unknown 表示未核，不等于可自由使用。';
COMMENT ON COLUMN sfx_library.license_url IS
    '许可原文链接。redistributable=true 的前置条件之一。';
COMMENT ON COLUMN sfx_library.license_snapshot_path IS
    '条款/许可页快照的本地绝对路径。条款会变，快照才是可举证物。';
COMMENT ON COLUMN sfx_library.redistributable IS
    '能否随素材台向多用户分发。true 仅在 license<>unknown 且 license_url 非空时允许。';
COMMENT ON COLUMN sfx_library.attribution_required IS
    '是否必须署名：CC-BY 系=true，CC0=false。驱动下游片尾字幕生成。';
COMMENT ON COLUMN sfx_library.attribution_text IS
    '可直接粘贴的署名串，如 ''"Whoosh 01" by Kenney licensed CC0: https://...''。';
COMMENT ON COLUMN sfx_library.content_hash IS
    'sha256(文件)。跨源去重：同一素材可能同时出现在 OGA 与 kenney.nl。';
COMMENT ON COLUMN sfx_library.rights_verified_at IS
    '许可核验时间。用于半年后复审存量。';

-- ---------------------------------------------------------------------------
-- 2. 回填存量 3 行（fastcut-engine 自带 wav，权利来源未证实）
--    WHERE 守卫保证幂等：第二次跑时 0 行受影响。
--    **禁止**改成 license='self' —— 自研引擎自带素材 ≠ 拥有再分发权。
-- ---------------------------------------------------------------------------
UPDATE sfx_library
   SET source               = 'fastcut-engine',
       license              = 'unknown',
       redistributable      = false,
       attribution_required = true
 WHERE source = 'unknown';

-- ---------------------------------------------------------------------------
-- 3. 约束（NOT VALID 起步；DO 块保证幂等，已存在则跳过创建）
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    -- 来源站只能是枚举内（拼错的 'freesounds' 之类当场拒，别等半年后查账才发现）
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_library_source_chk'
                      AND conrelid = 'sfx_library'::regclass) THEN
        ALTER TABLE sfx_library
            ADD CONSTRAINT sfx_library_source_chk CHECK (source IN (
                'opengameart', 'wikimedia', 'fsd50k', 'kenney',
                'freesound', 'pixabay', 'self_recorded',
                'fastcut-engine', 'unknown'
            )) NOT VALID;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_library_license_chk'
                      AND conrelid = 'sfx_library'::regclass) THEN
        ALTER TABLE sfx_library
            ADD CONSTRAINT sfx_library_license_chk CHECK (license IN (
                'cc0', 'cc-by-3.0', 'cc-by-4.0', 'cc-by-sa-3.0', 'cc-by-sa-4.0',
                'pixabay-content-license', 'proprietary', 'self', 'unknown'
            )) NOT VALID;
    END IF;

    -- 证明责任：说不清来源与许可的，不许标可再分发。
    -- 比草案多加的两处硬化（只收紧、不放宽，不影响草案实测过的用例）：
    --   空串等同于「没填」—— `IS NOT NULL` 挡不住 license_url = '' 的糊弄写入。
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_library_redistributable_chk'
                      AND conrelid = 'sfx_library'::regclass) THEN
        ALTER TABLE sfx_library
            ADD CONSTRAINT sfx_library_redistributable_chk CHECK (
                NOT redistributable
                OR (license <> 'unknown'
                    AND license_url IS NOT NULL
                    AND btrim(license_url) <> '')
            ) NOT VALID;
    END IF;

    -- 需要署名的，必须带可直接粘贴的署名串（unknown 存量行豁免：许可都未核，
    -- 无从生成署名串；这些行本来就 redistributable=false，出不了门）。
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'sfx_library_attribution_chk'
                      AND conrelid = 'sfx_library'::regclass) THEN
        ALTER TABLE sfx_library
            ADD CONSTRAINT sfx_library_attribution_chk CHECK (
                NOT attribution_required
                OR license = 'unknown'
                OR (attribution_text IS NOT NULL AND btrim(attribution_text) <> '')
            ) NOT VALID;
    END IF;
END $$;

-- 回填完成后逐个验证（VALIDATE 只取 SHARE UPDATE EXCLUSIVE，不阻塞读写；
-- 已 validated 的再 VALIDATE 是无操作，所以幂等）。
ALTER TABLE sfx_library VALIDATE CONSTRAINT sfx_library_source_chk;
ALTER TABLE sfx_library VALIDATE CONSTRAINT sfx_library_license_chk;
ALTER TABLE sfx_library VALIDATE CONSTRAINT sfx_library_redistributable_chk;
ALTER TABLE sfx_library VALIDATE CONSTRAINT sfx_library_attribution_chk;

-- ---------------------------------------------------------------------------
-- 4. 索引
-- ---------------------------------------------------------------------------
-- 跨源去重：同一素材可能同时挂在 OGA 与 kenney.nl，按内容 sha256 收敛。
-- 部分索引，未算 hash（NULL）的行不参与唯一性，回填期不会互相打架。
CREATE UNIQUE INDEX IF NOT EXISTS sfx_library_content_hash_key
    ON sfx_library (content_hash)
    WHERE content_hash IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_sfx_library_source  ON sfx_library (source);
CREATE INDEX IF NOT EXISTS idx_sfx_library_license ON sfx_library (license);

-- ---------------------------------------------------------------------------
-- 5. 自检（人工核对口径，不写入）
--    SELECT id, title, source, license, redistributable, attribution_required
--      FROM sfx_library ORDER BY id;                       -- 3 行 fastcut-engine/unknown/false/true
--    SELECT conname, convalidated FROM pg_constraint
--     WHERE conrelid = 'sfx_library'::regclass AND contype = 'c';   -- 4 个全 true
-- ---------------------------------------------------------------------------

COMMIT;
