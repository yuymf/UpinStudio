-- ============================================================================
-- 017_audio_preview.sql — BGM 官方试听音源（iTunes preview）与全曲通道
--
-- 背景：/audio 的试听此前只有「从原视频抽 30~90s」（含对白/音效），
-- 且 shazam 跳转被 Cloudflare 全线 403。需要干净、可直下、可直接进达芬奇的音源。
--
-- 本迁移只加「事实列」与「一致性约束」，不写任何数据：
--   preview_status      ok / no_match / error / stale（NULL = 尚未检索）
--   preview_url         iTunes Search 返回的 30s m4a 官方直链（仅 status=ok 时非空）
--   apple_music_url     正版全曲页（trackViewUrl）
--   full_audio_path     仅当 yt-dlp 真拿到全曲文件时才有值（绝不伪造）
--
-- 一致性用 CHECK 钉死（Layer 1）：写「ok 但没 URL」或「no_match 却留着 URL」
-- 会被 PostgreSQL 当场拒绝，而不是等到前端点了空按钮才发现。
-- 幂等：全部 IF NOT EXISTS / DROP…IF EXISTS，可反复执行。
-- ============================================================================
BEGIN;

ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_status        text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_source        text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_checked_at    timestamptz;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_error         text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_duration_sec  numeric(8,3);
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS preview_attempts      integer NOT NULL DEFAULT 0;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS itunes_track_id       text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS album                 text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS full_audio_path       text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS full_audio_status     text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS full_audio_error      text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS full_audio_bytes      bigint;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS full_audio_duration_sec numeric(10,3);

-- 枚举值用 CHECK 而不是 text：拼错状态名在写入时直接报错
ALTER TABLE audio_tracks DROP CONSTRAINT IF EXISTS audio_tracks_preview_status_chk;
ALTER TABLE audio_tracks ADD CONSTRAINT audio_tracks_preview_status_chk
    CHECK (preview_status IS NULL
           OR preview_status IN ('ok', 'no_match', 'error', 'stale'));

ALTER TABLE audio_tracks DROP CONSTRAINT IF EXISTS audio_tracks_full_audio_status_chk;
ALTER TABLE audio_tracks ADD CONSTRAINT audio_tracks_full_audio_status_chk
    CHECK (full_audio_status IS NULL
           OR full_audio_status IN ('ok', 'unavailable', 'blocked'));

-- ok ⇒ 必有 URL；no_match ⇒ 必无 URL；stale ⇒ URL 曾存在但已失效（保留供排查）
ALTER TABLE audio_tracks DROP CONSTRAINT IF EXISTS audio_tracks_preview_consistency_chk;
ALTER TABLE audio_tracks ADD CONSTRAINT audio_tracks_preview_consistency_chk
    CHECK (
        preview_status IS NULL
        OR (preview_status = 'ok'      AND nullif(preview_url, '') IS NOT NULL)
        OR (preview_status = 'no_match' AND coalesce(preview_url, '') = '')
        OR (preview_status = 'error'    AND coalesce(preview_url, '') = '')
        OR (preview_status = 'stale'    AND nullif(preview_url, '') IS NOT NULL)
    );

-- 全曲「ok」必须指向一个真实文件路径，杜绝只标状态不给文件
ALTER TABLE audio_tracks DROP CONSTRAINT IF EXISTS audio_tracks_full_audio_consistency_chk;
ALTER TABLE audio_tracks ADD CONSTRAINT audio_tracks_full_audio_consistency_chk
    CHECK (
        full_audio_status IS DISTINCT FROM 'ok'
        OR nullif(full_audio_path, '') IS NOT NULL
    );

-- 回填队列的扫描索引：只索引还没结论的行，索引很小
CREATE INDEX IF NOT EXISTS idx_audio_tracks_preview_pending
    ON audio_tracks (id)
    WHERE preview_status IS NULL OR preview_status = 'error';

COMMENT ON COLUMN audio_tracks.preview_status IS
    '官方试听回填状态：ok=有可播 30s 直链；no_match=iTunes 无此曲；error=检索/校验失败；stale=URL 已失效；NULL=未检索';
COMMENT ON COLUMN audio_tracks.preview_url IS
    'iTunes Search 的 previewUrl（30s AAC/m4a 官方试听），仅 preview_status=ok 时非空；不是全曲';
COMMENT ON COLUMN audio_tracks.preview_duration_sec IS
    '实测试听时长（ffprobe），用于 UI 如实标注，不假设一定是 30s';
COMMENT ON COLUMN audio_tracks.preview_source IS
    '试听来源，如 itunes_search:US';
COMMENT ON COLUMN audio_tracks.full_audio_path IS
    '全曲本地文件绝对路径，仅当真实下载并 ffprobe 校验通过后写入；空 = 未获取全曲';
COMMENT ON COLUMN audio_tracks.full_audio_status IS
    'ok=已取得全曲文件；unavailable=无可用来源；blocked=来源端拒绝（如 YouTube bot 检查）';

COMMIT;
