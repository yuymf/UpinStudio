-- ============================================================================
-- 022_shot_palette.sql — 镜头主色调（卡 t_23ac7311）
--
-- 背景（实测）：
--   `shots` 只有标量 `brightness` / `saturation` / `edge_density` / `border_energy`，
--   没有"这一镜是什么颜色"。素材台要按色系找镜头（"给我一组冷蓝夜景"）就没有落点：
--   brightness 只知道亮不亮，saturation 只知道灰不灰，色相一个都没有。
--
-- 两套「主色」，别混用
-- --------------------
--   * 面积主色 `dominant_*`：画面里**占地最多**的那块颜色。诚实地回答"这一镜整体
--     是什么色调"（大多数实拍镜头的最大色块是灰/白/天光，所以它经常低饱和）。
--   * 色相代表色 `key_*`：色板里**面积 ≥ 8% 且饱和度最高**的那个颜色。
--     按色系筛镜头要的是它 —— 一镜 "60% 灰墙 + 20% 橙红遮阳棚" 在用户眼里是
--     「橙色镜头」，只按面积筛会把它埋进 neutral 里（首版实测 82% 的镜头落到
--     neutral，色相筛选等于不能用；这条是先按面积做过一遍、拿真实画面核过才改的）。
--
-- 字段
-- ----
--   dominant_colors jsonb  3–5 个 `{hex, weight}`，weight = 面积占比（降序、和为 1）
--   dominant_hex   text    面积主色 #rrggbb
--   dominant_hue   real    面积主色色相 0–360；饱和度 < 0.18 时 NULL（灰没有色相）
--   key_hex        text    色相代表色 #rrggbb
--   key_hue        real    色相代表色色相 0–360；整体低饱和时 NULL
--   hue_bucket     text    STORED 生成列，由 key_hue 派生：12 档（每 30°）+ neutral
--   palette_source text    `keyframe_v1` 等 —— 抽取水位，判"抽过没"只看它
--
-- 为什么 hue_bucket 是生成列（沿 021 的思路）
-- -------------------------------------------
-- 派生值在**写入时**算，查询期不解 jsonb、不现算三角函数；抽取器改算法、人工修值、
-- 换来源都自动跟着走，不存在"应用侧忘了同步"的第二种口径。
-- `neutral` 也由列表达式判：有颜色（key_hex 非空）但没有色相。
--
-- 代价：`ADD COLUMN ... GENERATED ... STORED` 必须重写整表（ACCESS EXCLUSIVE）。
--   实测本表 172,959 行，整条迁移约 10 s。
--   因为 `hue_bucket` 的表达式是本文件定义的唯一正本，本迁移**先 DROP 再 ADD**，
--   所以反复执行会把表达式与文件对齐（每次都要重写一遍表，10 s 量级，可接受）。
--
-- 索引只给 `hue_bucket`：按色系筛是它的用法。`dominant_colors` 是展示字段，
-- 不建 GIN（本卡没有数组包含查询需求，建了只是让每次 UPDATE 更贵）。
--
-- 幂等：普通列 IF NOT EXISTS；生成列 DROP+ADD；索引 IF NOT EXISTS。
-- 依赖：001_init.sql（shots）
-- 回滚：schema/rollback/999_rollback_022.sql
-- ============================================================================
BEGIN;

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS dominant_colors jsonb,
    ADD COLUMN IF NOT EXISTS dominant_hex    text,
    ADD COLUMN IF NOT EXISTS dominant_hue    real,
    ADD COLUMN IF NOT EXISTS key_hex         text,
    ADD COLUMN IF NOT EXISTS key_hue         real,
    ADD COLUMN IF NOT EXISTS palette_source  text;

-- 生成列按文件重定义（DROP 会连带删掉依赖它的索引，下面重建）。
ALTER TABLE shots DROP COLUMN IF EXISTS hue_bucket;

-- 12 档色相桶 + neutral。`floor(hue/30)` ∈ [0,11]，数组下标 +1。
-- 函数全是 IMMUTABLE（floor/greatest/least + ARRAY[...] 常量），生成列才收。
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

-- 按色系筛镜头：`where hue_bucket in ('blue','cyan')`。
CREATE INDEX IF NOT EXISTS idx_shots_hue_bucket ON shots (hue_bucket);

-- 生成列 + 新列写完立刻给 planner 统计（否则首次 hue_bucket 过滤按默认估算挑错计划）。
ANALYZE shots (hue_bucket, dominant_hex, key_hex, palette_source);

COMMIT;
