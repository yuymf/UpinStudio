-- ============================================================================
-- 012_tag_priority_queue.sql
-- 优先级打标队列：支持 assets.tag_priority 前台一键插队提权
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

ALTER TABLE assets ADD COLUMN IF NOT EXISTS tag_priority integer NOT NULL DEFAULT 0;
COMMENT ON COLUMN assets.tag_priority IS '视觉打标与流水线处理优先级权重，>0 表示用户加急（P0 插队）。默认 0。';

CREATE INDEX IF NOT EXISTS idx_assets_tag_priority ON assets (tag_priority DESC) WHERE tag_priority > 0;

COMMIT;
