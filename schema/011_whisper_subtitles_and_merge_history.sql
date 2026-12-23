-- ============================================================================
-- 011_whisper_subtitles_and_merge_history.sql
-- 达芬奇快剪级拉片工作台重构：Whisper真实字幕、合并历史、多曲BGM
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

-- 1. assets 新增 transcript_srt（存储真实的 Whisper 时码对白 SRT）
ALTER TABLE assets ADD COLUMN IF NOT EXISTS transcript_srt text;
COMMENT ON COLUMN assets.transcript_srt IS '真实 Whisper ASR 语音转写的带时间码 SRT 文本。未转写完成为 NULL。';

-- 2. shots 新增 merge_history（记录相邻镜头物理合并历史，实现剪辑可逆）
ALTER TABLE shots ADD COLUMN IF NOT EXISTS merge_history jsonb;
COMMENT ON COLUMN shots.merge_history IS '镜头物理合并历史，记录被合并掉的相邻镜头元数据，支持审计与回滚: [{merged_shot_id, orig_start_sec, orig_end_sec, tags, merged_at}]';

COMMIT;
