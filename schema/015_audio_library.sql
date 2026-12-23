-- ============================================================================
-- 015_audio_library.sql — BGM 管道真实化：audio_library 两表补建
--
-- 背景：重建空库时 schema 001–014 漏了 audio_tracks / sfx_library 两张表
-- （旧库存在、是 /audio 页面与 audio_service 的数据底座）。本文件按现库
-- 消费端实际用到的列重建，全部幂等，可重复执行。
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS audio_tracks (
    id                 bigserial     PRIMARY KEY,
    asset_id           bigint        REFERENCES assets (id) ON DELETE CASCADE,
    title              text          NOT NULL DEFAULT '',
    artist             text          NOT NULL DEFAULT '',
    genre              text,
    cover_url          text,
    preview_url        text,
    shazam_url         text,
    apple_music_url    text,
    youtube_url        text,
    isrc               text,
    match_offset       numeric(10,3),
    local_cached_path  text,
    recognized_at      timestamptz   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audio_tracks_asset_id ON audio_tracks (asset_id);
CREATE INDEX IF NOT EXISTS idx_audio_tracks_recognized_at ON audio_tracks (recognized_at DESC);

COMMENT ON TABLE audio_tracks IS
    'BGM 识别结果库（shazamio 声学指纹匹配产物，由 inspiration-bgm worker 写入）。一行 = 一条歌曲识别结果，asset_id 关联来源素材。';

CREATE TABLE IF NOT EXISTS sfx_library (
    id           bigserial   PRIMARY KEY,
    title        text        NOT NULL,
    category     text        NOT NULL DEFAULT 'whoosh',
    tags         jsonb       NOT NULL DEFAULT '[]'::jsonb,
    duration_sec numeric(8,2) NOT NULL DEFAULT 0,
    local_path   text        NOT NULL
);

COMMENT ON TABLE sfx_library IS
    '本地影视级 SFX 音效库（whoosh / impact / 快门等本地 wav|mp3 文件登记）。';

COMMIT;
