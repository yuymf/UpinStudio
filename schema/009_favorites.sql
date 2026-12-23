-- ============================================================================
-- 009_favorites.sql — 镜头收藏（Favorite）系统字段
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

ALTER TABLE shots ADD COLUMN IF NOT EXISTS is_favorite boolean NOT NULL DEFAULT false;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS favorited_at timestamptz;

CREATE INDEX IF NOT EXISTS idx_shots_is_favorite ON shots (is_favorite) WHERE is_favorite = true;

COMMENT ON COLUMN shots.is_favorite IS '用户是否收藏该镜头';
COMMENT ON COLUMN shots.favorited_at IS '收藏时间戳';

COMMIT;
