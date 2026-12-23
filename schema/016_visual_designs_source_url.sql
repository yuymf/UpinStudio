-- ============================================================================
-- 016_visual_designs_source_url.sql — 设计卡片去重键与真实排版/布局列
--
-- 背景：visual_designs 早期是 ad-hoc 建的（001–015 里根本没有这张表，重建空库会直接
-- 丢掉设计卡片库），只有 preview_url，没有站点 URL 列，导致同一站点反复提取时无限
-- INSERT（验收测试累积出 32 条 vercel + 14 条 stripe）。本迁移一次补三件事：
--
--   1. 按现网结构 CREATE TABLE IF NOT EXISTS（修「重建库没有这张表」的缺口）；
--   2. 加 source_url（去重键）与 layout_style（真实采集的布局特征，采不到为 NULL）；
--   3. 历史行的 source_url 从 preview_url 的 slug 反推：slug 是
--      `re.sub(r"[^a-zA-Z0-9]+", "_", url)[:40]`，故 `https_stripe_com` → `https://stripe.com`。
--      只对能匹配旧命名格式的行回填，其余保持 NULL（NULL 不参与唯一约束）。
--
-- 唯一索引是硬约束：同一站点只允许一行。若库里仍有历史重复，跳过建索引并
-- 打印 NOTICE（迁移本身不删数据），清理完重跑本文件即可补建。全部幂等。
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS visual_designs (
    id              serial        PRIMARY KEY,
    title           varchar(255)  NOT NULL,
    style_category  varchar(100)  DEFAULT 'web_inspect',
    preview_url     text,
    palette_colors  jsonb         DEFAULT '[]'::jsonb,
    typography_note text,
    tags            jsonb         DEFAULT '[]'::jsonb,
    created_at      timestamptz   DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_visual_designs_category ON visual_designs (style_category);

ALTER TABLE visual_designs ADD COLUMN IF NOT EXISTS source_url text;
ALTER TABLE visual_designs ADD COLUMN IF NOT EXISTS layout_style text;

UPDATE visual_designs
   SET source_url = regexp_replace(
           replace(
               regexp_replace(
                   preview_url,
                   '^/design-shots/(placeholder_)?design_(.*)_[0-9]{10}\.jpg$',
                   '\2'
               ),
               '_', '.'
           ),
           '^(https?)\.', '\1://'
       )
 WHERE source_url IS NULL
   AND preview_url ~ '^/design-shots/(placeholder_)?design_.*_[0-9]{10}\.jpg$';

COMMENT ON COLUMN visual_designs.source_url IS
    '站点 URL（去重键）。同一 URL 再次提取走 UPSERT，不新增行。';
COMMENT ON COLUMN visual_designs.layout_style IS
    '真实采集的布局特征（列数 / 导航形态 / 首屏大图）。采不到为 NULL，禁止写死常量。';

DO $$
DECLARE
    dup_groups int;
BEGIN
    SELECT count(*) INTO dup_groups
      FROM (SELECT source_url
              FROM visual_designs
             WHERE source_url IS NOT NULL
             GROUP BY source_url
            HAVING count(*) > 1) d;

    IF dup_groups > 0 THEN
        RAISE NOTICE 'visual_designs 仍有 % 组同 source_url 重复行，本次跳过唯一索引创建；清理后重跑 016 即可补建。', dup_groups;
    ELSE
        CREATE UNIQUE INDEX IF NOT EXISTS uq_visual_designs_source_url
            ON visual_designs (source_url)
            WHERE source_url IS NOT NULL;
    END IF;
END $$;

COMMIT;
