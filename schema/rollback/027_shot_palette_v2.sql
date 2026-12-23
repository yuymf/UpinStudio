-- ============================================================================
-- 027_shot_palette_v2.rollback —— 回滚 027_shot_palette_v2.sql（人工执行，migrate.py 不跑）
--
-- 把 hue_bucket 退回 schema/022 的口径（由 key_hue 派生、floor(hue/30) 不居中、
-- 只有 S<0.18 一个闸），并删掉本迁移新增的 key_hue_bucket / color_presence / 三个函数。
--
-- ⚠ 这是**降级**，不是"撤销一个 bug 修复"：回滚后灰片会重新被命名成 red/orange
--   （本卡修掉的正是这个），颜色筛选会再次不可用。只有在 v2 造成别的问题时用。
-- ⚠ 代码侧要同时 git 回退（scripts/extract_palette.py 会继续写 color_presence，
--   回滚后那张表没这列 → UPDATE 直接报错）。本文件只负责库侧。
-- ⚠ key_hue_bucket 与 color_presence 的数据会随 DROP COLUMN 一起消失，事前导出：
--     \copy (SELECT shot_id, dominant_hex, dominant_hue, key_hex, key_hue,
--                   hue_bucket, key_hue_bucket, color_presence
--              FROM shots) TO 'shots_palette_v2_before_rollback.csv' CSV HEADER
-- ============================================================================
BEGIN;

-- 索引（DROP COLUMN 会连带删，写出来是为了可读性）
DROP INDEX IF EXISTS idx_shots_hue_bucket;
DROP INDEX IF EXISTS idx_shots_key_hue_bucket;

-- 本迁移新增的列
ALTER TABLE shots DROP COLUMN IF EXISTS hue_bucket;
ALTER TABLE shots DROP COLUMN IF EXISTS key_hue_bucket;
ALTER TABLE shots DROP COLUMN IF EXISTS color_presence;

-- 还原 022 的 hue_bucket（由 key_hue 派生，12 档每 30°，不居中）
ALTER TABLE shots
    ADD COLUMN hue_bucket text GENERATED ALWAYS AS (
        CASE
            WHEN key_hex IS NULL THEN NULL
            WHEN key_hue IS NULL THEN 'neutral'
            ELSE (ARRAY['red', 'orange', 'yellow', 'yellow-green', 'green',
                        'spring-green', 'cyan', 'azure', 'blue', 'violet',
                        'magenta', 'rose'])[
                   least(11, greatest(0, floor(key_hue / 30)::int)) + 1]
        END
    ) STORED;

CREATE INDEX IF NOT EXISTS idx_shots_hue_bucket ON shots (hue_bucket);

-- 闸门函数（DROP 掉：留着会让下一个跑 027 的人误以为表结构已经切到 v2）
DROP FUNCTION IF EXISTS shot_hue_bucket(real, text);
DROP FUNCTION IF EXISTS shot_key_hue_bucket(real, text);
DROP FUNCTION IF EXISTS shot_bucket_centred(real);
DROP FUNCTION IF EXISTS shot_hex_rgb(text);

ANALYZE shots (hue_bucket, dominant_hex, key_hex, palette_source);

COMMIT;
