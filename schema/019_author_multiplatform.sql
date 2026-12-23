-- ============================================================================
-- 019_author_multiplatform.sql — 跨平台博主/创作者（author）原生支持与多平台归一
--
-- 背景：
--   旧架构假设所有素材均为 B 站视频，博主全靠 left join up_videos u on u.bvid = a.bvid。
--   导致 YouTube 等外部平台的视频（如 Eve MV）bvid 为 NULL，被硬编码 coalesce(..., '火兰朋克')
--   粗暴归入火兰朋克名下；素材栏按博主专柜看不到 YouTube 频道，分镜与工作台作者丢失。
--
-- 本迁移：
--   1. assets 新增原生 author 列（跨平台唯一创作者标识），建索引；
--   2. 回填 B 站已知博主、YouTube 频道（Eve）及单条素材作者；
--   3. 幂等执行，支持反复重跑。
-- ============================================================================
BEGIN;

ALTER TABLE assets ADD COLUMN IF NOT EXISTS author text;
COMMENT ON COLUMN assets.author IS
    '视频创作者/博主名（跨平台统一标识：B站UP主、YouTube频道主等，支持专柜索引）';

CREATE INDEX IF NOT EXISTS idx_assets_author ON assets (author);

-- 1. 从 up_videos 回填 B 站已有资产
UPDATE assets a
   SET author = u.up_name
  FROM up_videos u
 WHERE a.bvid = u.bvid
   AND (a.author IS NULL OR a.author = '');

-- 2. 从 rights->>'up_name' 或 rights->>'author' 回填
UPDATE assets
   SET author = rights->>'up_name'
 WHERE (author IS NULL OR author = '')
   AND rights->>'up_name' IS NOT NULL
   AND rights->>'up_name' <> '';

UPDATE assets
   SET author = rights->>'author'
 WHERE (author IS NULL OR author = '')
   AND rights->>'author' IS NOT NULL
   AND rights->>'author' <> '';

-- 3. 回填已知单条导入资产 (例如 asset 586 为小宇Boi)
UPDATE assets
   SET author = '小宇Boi'
 WHERE id = 586
   AND (author IS NULL OR author = '');

-- 4. 回填 YouTube 存量资产（15支均为 Eve 官方频道素材），同步注入 rights
UPDATE assets
   SET author = 'Eve',
       rights = jsonb_set(
           jsonb_set(
               coalesce(rights, '{}'::jsonb),
               '{uploader}',
               '"Eve"'
           ),
           '{author}',
           '"Eve"'
       )
 WHERE (source = 'youtube' OR origin_url ILIKE '%youtube%')
   AND (author IS NULL OR author = '');

-- 5. 剩余 B 站早期未归属历史资产回填火兰朋克
UPDATE assets
   SET author = '火兰朋克'
 WHERE (author IS NULL OR author = '')
   AND (origin_url ILIKE '%bilibili%' OR bvid IS NOT NULL);

COMMIT;
