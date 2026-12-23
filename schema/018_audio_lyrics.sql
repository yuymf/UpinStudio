-- ============================================================================
-- 018_audio_lyrics.sql — BGM 多引擎识别 + 歌词（LRC）回填的真实列
--
-- 背景：旧管道只有 shazamio 单引擎，436 条素材里 295 条 no_match（32% 命中）；
-- 且 audio_tracks 只存歌名/歌手，没有「歌词」与「哪条引擎认出来的」这两个事实。
-- 本迁移只加列，不写数据、不改历史行语义：
--   engine          识别引擎（shazam / kugou / shazam+kugou），默认 shazam 以兼容存量
--   lyric_status    ok / instrumental / no_match / error（NULL = 尚未检索）
--   lyric_lrc       带时间轴的原始 LRC 文本（逐字节保存，绝不改写时间码）
--   lyric_tlyric    官方翻译 LRC（网易云 tlyric，没有就是 NULL，绝不机翻冒充）
--   lyric_source    歌词来源 provider（netease / kugou / qq）+ 其曲目 id
--   lyric_score     歌名/歌手匹配得分（0~1），用于人工复核错配
-- 幂等：全部 IF NOT EXISTS，可反复执行。
-- ============================================================================
BEGIN;

ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS engine          text NOT NULL DEFAULT 'shazam';
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_status    text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_source    text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_source_id text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_lrc       text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_tlyric    text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_title     text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_artist    text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_score     numeric(4,3);
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_attempts  integer NOT NULL DEFAULT 0;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_error     text;
ALTER TABLE audio_tracks ADD COLUMN IF NOT EXISTS lyric_fetched_at timestamptz;

COMMENT ON COLUMN audio_tracks.engine IS
    '识出这首曲目的引擎：shazam（国际曲库）/ kugou（中文曲库）/ shazam+kugou（两引擎都认到）';
COMMENT ON COLUMN audio_tracks.lyric_status IS
    '歌词检索结论：ok=有带时间轴歌词；instrumental=纯音乐无词；no_match=曲库未找到该曲；error=网络/接口失败';

CREATE INDEX IF NOT EXISTS idx_audio_tracks_lyric_pending
    ON audio_tracks (id) WHERE lyric_status IS NULL;

COMMIT;
