-- ============================================================================
-- 010_prompts_pipeline_bgm.sql — 素材台服务化重构：双Prompt、流水线状态、BGM
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

-- 1. assets 新增 bgm_info 与 pipeline_status
ALTER TABLE assets ADD COLUMN IF NOT EXISTS bgm_info jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS pipeline_status jsonb NOT NULL DEFAULT '{}'::jsonb;

COMMENT ON COLUMN assets.bgm_info IS '听歌识曲识别信息 (shazamio): {title, artist, cover_url, apple_music_url, shazam_url, youtube_url, preview_url, status}';
COMMENT ON COLUMN assets.pipeline_status IS '流水线多阶段状态快照缓存: {scene_cut, subtitles, bgm, tagging_progress, updated_at}';

-- 2. shots 新增 prompt_image 与 prompt_video 列
ALTER TABLE shots ADD COLUMN IF NOT EXISTS prompt_image text;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS prompt_video text;

COMMENT ON COLUMN shots.prompt_image IS '单分镜画面反推提示词（遵循 JoyCaption 摄影稠密范式，面向 FLUX.1 / Midjourney）';
COMMENT ON COLUMN shots.prompt_video IS '剪辑点之间时序动力学提示词（遵循 ShareGPT4Video 四段式动力学结构，面向 Kling / Runway / Sora）';

CREATE INDEX IF NOT EXISTS idx_shots_has_prompt_image ON shots ((prompt_image IS NOT NULL));
CREATE INDEX IF NOT EXISTS idx_shots_has_prompt_video ON shots ((prompt_video IS NOT NULL));

COMMIT;
