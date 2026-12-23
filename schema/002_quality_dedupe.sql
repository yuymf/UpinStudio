-- ============================================================================
-- 002_quality_dedupe.sql — 内容级去重（同片多画质）+ duplicate 状态
--
-- 背景：content_hash(sha256) 只能挡住「同一份字节」，挡不住同一支片的
--       1080p / 480p 副本。本迁移加入：
--         * quality_status 增加 'duplicate'
--         * superseded_by：duplicate 指向被保留（最高分辨率）的 asset
--         * content_fp：内容感知指纹（首/中/尾 7 帧 dHash + 音频 RMS 包络）
--         * assets_accepted 视图：后续批处理/统计只认 accepted 的硬边界
--
-- 幂等：可重复执行（ADD COLUMN IF NOT EXISTS / DROP CONSTRAINT IF EXISTS）
-- 适用：已有库（ALTER 升级）与全新库（001 建表后紧跟本文件）都走同一条路径
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 列
ALTER TABLE assets ADD COLUMN IF NOT EXISTS superseded_by bigint;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS content_fp    jsonb;

COMMENT ON COLUMN assets.superseded_by IS
    'quality_status=duplicate 时指向被保留的 asset（最高分辨率）；其它状态必须为 NULL';
COMMENT ON COLUMN assets.content_fp IS
    '内容感知指纹 {v,duration_sec,dhash[],audio_env[]}，用于同源多画质判定；rejected 为 NULL';

-- --------------------------------------------------------------------------- 状态机
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_quality_status_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_quality_status_chk
    CHECK (quality_status IN ('pending', 'accepted', 'rejected', 'duplicate'));

-- reject_reason 规则不变（duplicate 不是 rejected，因此必须没有 reject_reason）
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_reject_reason_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_reject_reason_chk CHECK (
    (quality_status =  'rejected' AND reject_reason IS NOT NULL AND length(reject_reason) > 0)
 OR (quality_status <> 'rejected' AND reject_reason IS NULL)
);

-- superseded_by 与状态强绑定：库层禁止「duplicate 却没写保留者」和「非 duplicate 却写了保留者」
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_superseded_by_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_superseded_by_chk CHECK (
    (quality_status =  'duplicate' AND superseded_by IS NOT NULL AND superseded_by <> id)
 OR (quality_status <> 'duplicate' AND superseded_by IS NULL)
);

-- 不允许删除仍被 duplicate 指向的保留者（避免出现悬空/被 SET NULL 后违反上面 CHECK）
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_superseded_by_fkey;
ALTER TABLE assets ADD  CONSTRAINT assets_superseded_by_fkey
    FOREIGN KEY (superseded_by) REFERENCES assets (id);

-- --------------------------------------------------------------------------- 索引 / 视图
CREATE INDEX IF NOT EXISTS idx_assets_superseded_by ON assets (superseded_by);
-- 同源候选检索按 duration 开窗（±0.1s）
CREATE INDEX IF NOT EXISTS idx_assets_duration_sec  ON assets (duration_sec);

-- 硬边界：批处理/统计只能读这个视图，物理上拿不到 duplicate / rejected。
-- 用 DROP + CREATE 而不是 CREATE OR REPLACE：以后 assets 加列时，
-- CREATE OR REPLACE VIEW 会因列集变化报错，DROP/CREATE 则始终与表同步（迁移幂等）。
DROP VIEW IF EXISTS assets_accepted;
CREATE VIEW assets_accepted AS
    SELECT * FROM assets WHERE quality_status = 'accepted';

COMMENT ON VIEW assets_accepted IS
    '唯一可信的素材集合：scene_worker、对标检索、指纹统计一律从这里取，duplicate/rejected 不参与';

COMMIT;
