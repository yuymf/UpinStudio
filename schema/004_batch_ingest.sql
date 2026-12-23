-- ============================================================================
-- 004_batch_ingest.sql — 账号级批量收录：UP 主枚举表 + 批量作业表
-- 依赖：001_init.sql（assets/shots）、002_quality_dedupe.sql（quality_status=duplicate/accepted）
-- 幂等：可重复执行（CREATE TABLE IF NOT EXISTS / ADD COLUMN IF NOT EXISTS）
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- up_videos：UP 主投稿枚举清单（唯一键 bvid，来自 /x/space/wbi/arc/search）
-- 只做“枚举登记”，不做下载/拆镜状态；下载/拆镜状态在 batch_job_items 里
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS up_videos (
    id          bigserial PRIMARY KEY,
    up_mid      bigint      NOT NULL,
    up_name     text,
    bvid        text        NOT NULL,
    title       text        NOT NULL DEFAULT '',
    pubdate     timestamptz,
    duration_sec integer   NOT NULL DEFAULT 0,
    origin_url  text,                       -- https://www.bilibili.com/video/<bvid>
    rights      jsonb       NOT NULL DEFAULT '{}'::jsonb,  -- 版权/用途，个人研究用途
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT up_videos_mid_bvid_key UNIQUE (up_mid, bvid),
    CONSTRAINT up_videos_bvid_key     UNIQUE (bvid)
);
CREATE INDEX IF NOT EXISTS idx_up_videos_up_mid   ON up_videos (up_mid);
CREATE INDEX IF NOT EXISTS idx_up_videos_bvid     ON up_videos (bvid);
CREATE INDEX IF NOT EXISTS idx_up_videos_created  ON up_videos (created_at);

COMMENT ON TABLE up_videos IS
    '账号级批量收录：UP 主全部投稿枚举清单，唯一键 bvid，与 assets/shots 通过 bvid（origin_url）关联';
COMMENT ON COLUMN up_videos.rights IS '{"status":"personal_research","note":"仅个人研究用途，不外传"}';

-- ---------------------------------------------------------------------------
-- shots 表增补：打标缓存字段（由 tag_shots.py 写入，已打标的不重跑）
-- ---------------------------------------------------------------------------
ALTER TABLE shots ADD COLUMN IF NOT EXISTS model_version text;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS tagged_at    timestamptz;

-- ---------------------------------------------------------------------------
-- batch_jobs：一次批量收录作业（一个 UP 主或一次 --max 批次）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS batch_jobs (
    id          bigserial PRIMARY KEY,
    up_mid      bigint      NOT NULL,
    up_name     text,
    total_items integer   NOT NULL DEFAULT 0,
    status      text        NOT NULL DEFAULT 'running',  -- running / done / partially_done / failed
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    summary     jsonb       NOT NULL DEFAULT '{}'::jsonb,  -- 机器可读汇总（下载/入库/拆镜/打标计数）
    CONSTRAINT batch_jobs_status_chk CHECK (status IN ('running','done','partially_done','failed'))
);
CREATE INDEX IF NOT EXISTS idx_batch_jobs_up_mid   ON batch_jobs (up_mid);
CREATE INDEX IF NOT EXISTS idx_batch_jobs_status   ON batch_jobs (status);

-- ---------------------------------------------------------------------------
-- batch_job_items：每条投稿的执行状态与断点续跑记录
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS batch_job_items (
    id             bigserial PRIMARY KEY,
    job_id         bigint   NOT NULL REFERENCES batch_jobs (id) ON DELETE CASCADE,
    bvid           text     NOT NULL,
    title          text     NOT NULL DEFAULT '',
    pubdate        timestamptz,
    duration_sec   integer  NOT NULL DEFAULT 0,
    origin_url     text,
    status         text     NOT NULL DEFAULT 'pending',  -- pending/downloading/downloaded/ingested/scenes_done/tagged/failed/skipped
    retry_count    integer  NOT NULL DEFAULT 0,
    max_retries    integer  NOT NULL DEFAULT 2,
    error_reason   text,
    asset_id       bigint,   -- 指向 assets.id（入库成功后填充）
    downloaded_at  timestamptz,
    ingested_at    timestamptz,
    scenes_done_at timestamptz,
    tagged_at      timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT batch_job_items_status_chk CHECK (
        status IN ('pending','downloading','downloaded','ingested','scenes_done','tagged','failed','skipped')
    ),
    CONSTRAINT batch_job_items_job_bvid_key UNIQUE (job_id, bvid)
);
CREATE INDEX IF NOT EXISTS idx_batch_job_items_job_id   ON batch_job_items (job_id);
CREATE INDEX IF NOT EXISTS idx_batch_job_items_bvid     ON batch_job_items (bvid);
CREATE INDEX IF NOT EXISTS idx_batch_job_items_status   ON batch_job_items (status);

COMMENT ON TABLE batch_job_items IS
    '批量收录每条投稿的状态机与断点续跑记录；进程中断后可按 status=pending/失败续跑，已完成条目不重复下载';

COMMIT;
