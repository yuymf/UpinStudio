-- ============================================================================
-- inspiration-hub P0 schema
-- 目标库：inspiration（独立库，不与其他服务共用实例）
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- assets：一个物理素材文件一行。content_hash 唯一 = 内容级去重（改名/重复下载都能拦住）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS assets (
    id             bigserial PRIMARY KEY,
    source         text        NOT NULL,                     -- 上游来源：mediago / manual / bilibili ...
    source_ref     text,                                     -- 上游系统内 ID（如 mediago 任务号）
    origin_url     text,                                     -- 原始页面/直链
    local_path     text        NOT NULL,                     -- 归档后绝对路径（被拒素材 = 原路径，未归档）
    content_hash   text        NOT NULL,                     -- sha256(整文件)
    duration_sec   numeric(10,3),
    width          integer,
    height         integer,
    fps            numeric(10,4),
    codec          text,
    audio_streams  integer     NOT NULL DEFAULT 0,
    rights         jsonb       NOT NULL DEFAULT '{}'::jsonb,
    quality_status text        NOT NULL DEFAULT 'pending',   -- pending / accepted / rejected
    reject_reason  text,
    ingested_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT assets_content_hash_key UNIQUE (content_hash),
    CONSTRAINT assets_quality_status_chk
        CHECK (quality_status IN ('pending', 'accepted', 'rejected')),
    -- 硬约束：rejected 必须给原因；非 rejected 不允许留原因（防"静默拒绝"）
    CONSTRAINT assets_reject_reason_chk CHECK (
        (quality_status =  'rejected' AND reject_reason IS NOT NULL AND length(reject_reason) > 0)
     OR (quality_status <> 'rejected' AND reject_reason IS NULL)
    )
);

-- content_hash 的 btree 索引由 assets_content_hash_key 唯一约束提供（等价于
-- CREATE INDEX ON assets(content_hash)），不再重复建第二个同列索引。

-- 运维常用：按质检状态筛素材
CREATE INDEX IF NOT EXISTS idx_assets_quality_status ON assets (quality_status);
CREATE INDEX IF NOT EXISTS idx_assets_source        ON assets (source);

-- ---------------------------------------------------------------------------
-- shots：镜头级索引。idx 从 0 递增，dur_sec 由库生成，杜绝应用层算错
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shots (
    shot_id       bigserial PRIMARY KEY,
    asset_id      bigint        NOT NULL REFERENCES assets (id) ON DELETE CASCADE,
    idx           integer       NOT NULL,                    -- 片内序号，0 起
    start_sec     numeric(10,3) NOT NULL,
    end_sec       numeric(10,3) NOT NULL,
    dur_sec       numeric(10,3) GENERATED ALWAYS AS (end_sec - start_sec) STORED,
    keyframe_path text,
    thumb_path    text,
    detector      text          NOT NULL DEFAULT 'adaptive',
    confidence    numeric(5,4),                              -- 0..1，来自 detector 的 content_val/100
    tags          jsonb         NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT shots_asset_idx_key UNIQUE (asset_id, idx),
    CONSTRAINT shots_idx_chk   CHECK (idx >= 0),
    CONSTRAINT shots_range_chk CHECK (end_sec > start_sec)
);

CREATE INDEX IF NOT EXISTS idx_shots_asset_idx ON shots (asset_id, idx);

COMMIT;
