-- ============================================================================
-- 027_shot_palette_v2.sql — 色相分桶修正（卡 t_a9df15b4）
--
-- 背景（全部为实测，不是推测）
-- ----------------------------
-- schema/022 的色板抽取覆盖完整（172,959 镜全非空），但**颜色筛选不可用**：
--   `hue_bucket='red'` 的 49,281 镜里，35,299 镜（71.6%）的**面积主色**是低饱和
--   灰（max-min ≤ 25）。用户按"红"筛，七成是灰片。
--
-- 根因不是"分桶公式算错"，而是**"有没有颜色"的判据用错了量**：
--   v1 用 HSV `S = (max-min)/max` 判灰，S 是**比例量**。`#1a1410` 的绝对色度只有
--   10/255（肉眼就是黑），S 却算到 0.38，轻松过 0.18 的闸。再叠加 v1 在候选里
--   取"饱和度最高"，argmax 就系统性地选中了**暗部阴影**色相噪声。全库实测
--   78,705 镜（45.5%）的 `key_hex` 绝对色度 ≤ 20 —— 这些色相全是噪声。
--
-- 本迁移做四件事
-- --------------
--   1. `hue_bucket` 改由**面积主色** `dominant_hue` 派生（原来由显著色 `key_hue`）。
--      卡主要求"灰画面必须落 neutral"，而 `dominant_hex='#969698'` 这类标准灰在
--      v1 里因为 key 色是暗部噪声而进了 orange —— 只有按主色命名才对得上用户的直觉。
--   2. 命名前加**绝对色度 + 明度闸**：`chroma <= 25`（≈色域跨度 10%）或
--      `V < 31` 或 `V > 247` → `neutral`，不参与色相命名。
--   3. 新增 `key_hue_bucket`：由显著色 `key_hex` 派生，色度闸收得更严（`> 40`）。
--      **022 的设计意图一点没丢** —— "60% 灰墙 + 20% 橙红遮阳棚"在用户眼里是橙镜，
--      这种"灰底上有一点色"的检索走 `key_hue_bucket`；`hue_bucket` 负责"整镜色调"。
--      两个口径分开存，前端可以分别给筛选开关，而不是让一个字段同时承担两件事。
--   4. 新增 `color_presence real`：色板里绝对色度 ≥ 40 的面积占比（0–1），
--      让前端能区分"整体就是彩色"和"灰底上一点色"。由抽色器写入（不是生成列：
--      要遍历 jsonb 数组，生成列放不下）。
--
-- 桶名居中（顺手修正的偏移）
-- --------------------------
-- v1 用 `floor(hue/30)`，桶 i 覆盖 `[30i, 30i+30)` —— 整整偏移半档：色相 24°
-- （肤色/暖棕，实际是橙）落进 'red'，色相 210°（青蓝）落进 'azure'。
-- 本迁移改为桶 i 覆盖 `[30i-15, 30i+15)`，即**桶名居中在它的代表色相上**：
-- 0°→red、20°→orange、60°→yellow、180°→cyan、240°→blue、300°→magenta。
-- 桶名集合与数量不变（12 档 + neutral），前端标签无需改动，只是边界移了 15°。
--
-- 为什么闸门写成 SQL 函数而不是只写在抽色器里
-- ------------------------------------------
-- 生成列是唯一正本（022 的结论）。若闸门只在 Python 里，任何绕过抽色器的写入
-- （人工修值、别的脚本、将来的新抽取器）都会把灰片写进有色桶。写成 IMMUTABLE
-- 函数后，闸门是**表结构的一部分**，写错了数据库自己拒绝。
-- Python 侧同一组阈值在 `panel/color_gate.py`，`tests/test_hue_bucket_t_a9df15b4.py`
-- 做跨实现网格比对 —— 两边漂移会立刻红。
--
-- 幂等：函数 CREATE OR REPLACE；列 DROP IF EXISTS 再 ADD；索引 IF NOT EXISTS。
-- 代价：两个生成列 + 一次 ADD，整表重写一遍（172,959 行，实测 ~13 s，ACCESS EXCLUSIVE）。
-- 依赖：022_shot_palette.sql（dominant_hue / key_hex / key_hue）
-- 回滚：schema/rollback/027_shot_palette_v2.sql
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- --
-- 1) `#rrggbb` → 整数数组 {r,g,b}；格式不合法返回 NULL（不抛错，交给闸判 neutral）。
--    生成列里的表达式只能是 IMMUTABLE，所以解析必须收进函数，不能直接用
--    不稳定的字符串函数组合。加格式守卫是防止脏 hex 让整条 UPDATE 失败。
-- --------------------------------------------------------------------------- --
CREATE OR REPLACE FUNCTION shot_hex_rgb(hexv text)
RETURNS integer[]
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
    SELECT CASE
               WHEN hexv ~ '^#[0-9a-f]{6}$' THEN ARRAY[
                   ('x' || substr(hexv, 2, 2))::bit(8)::int,
                   ('x' || substr(hexv, 4, 2))::bit(8)::int,
                   ('x' || substr(hexv, 6, 2))::bit(8)::int]
               ELSE NULL
           END
$$;

COMMENT ON FUNCTION shot_hex_rgb(text) IS
    '色板 hex → {r,g,b}；非法格式返回 NULL。色相闸门（tuple 027）的解析基元。';

-- --------------------------------------------------------------------------- --
-- 2) 色相 → 桶名。桶 i 覆盖 [30i-15, 30i+15)，桶名居中在代表色相上。
--    `mod(hue+15, 360)` 负责 345°–15° 的环绕段（直接 +15 会越出 0–360）。
-- --------------------------------------------------------------------------- --
CREATE OR REPLACE FUNCTION shot_bucket_centred(hue real)
RETURNS text
LANGUAGE sql
IMMUTABLE
STRICT
PARALLEL SAFE
AS $$
    SELECT (ARRAY['red', 'orange', 'yellow', 'yellow-green', 'green', 'spring-green',
                  'cyan', 'azure', 'blue', 'violet', 'magenta', 'rose'])[
               least(11, greatest(0, floor(mod(hue::numeric + 15, 360) / 30)::int)) + 1]
$$;

COMMENT ON FUNCTION shot_bucket_centred(real) IS
    '色相 → 12 档桶名（桶名居中，每档 30°）；与 panel.color_gate.bucket_of_hue 同口径。';

-- --------------------------------------------------------------------------- --
-- 3) 两个命名闸。参数与 panel/color_gate.py 完全一致：
--      主色：CHROMA_NEUTRAL=25, V_LO=31,  V_HI=247
--      显著色：KEY_CHROMA_MIN=40, V_LO=40, V_HI=245
--    色度闸：主色 25/255（≈10% 色域跨度，实测该口径下随机抽 24 镜命名正确 23 格
--      = 95.8%，覆盖率 23.8%），显著色 40/255（≈16%，只留明显有饱和度的色块）。
--    两个数字怎么定下来的（含一次被推翻的中间结论）见 panel/color_gate.py 的注释。
--    明度闸：主色 V∈[31,247]，显著色 V∈[40,245]（key 要承担"招牌颜色"语义，
--    暗到 V<40 的颜色不足以代表画面）。
--    `dominant_hex` 为 NULL（没抽到/关键帧缺失）→ 返回 NULL，与"灰"（neutral）区分。
-- --------------------------------------------------------------------------- --
CREATE OR REPLACE FUNCTION shot_hue_bucket(hue real, hexv text)
RETURNS text
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
    SELECT CASE
               WHEN hexv IS NULL THEN NULL
               WHEN hue IS NULL OR rgb IS NULL THEN 'neutral'
               WHEN greatest(rgb[1], rgb[2], rgb[3]) - least(rgb[1], rgb[2], rgb[3]) <= 25
                   THEN 'neutral'
               WHEN greatest(rgb[1], rgb[2], rgb[3]) < 31
                    OR least(rgb[1], rgb[2], rgb[3]) > 247 THEN 'neutral'
               ELSE shot_bucket_centred(hue)
           END
      FROM (SELECT shot_hex_rgb(hexv) AS rgb) s
$$;

COMMENT ON FUNCTION shot_hue_bucket(real, text) IS
    '面积主色 → 桶名（chroma<=25 或 V<31 或 V>247 一律 neutral）。hue_bucket 的派生源。';

CREATE OR REPLACE FUNCTION shot_key_hue_bucket(hue real, hexv text)
RETURNS text
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
    SELECT CASE
               WHEN hexv IS NULL THEN NULL
               WHEN hue IS NULL OR rgb IS NULL THEN 'neutral'
               WHEN greatest(rgb[1], rgb[2], rgb[3]) - least(rgb[1], rgb[2], rgb[3]) <= 40
                   THEN 'neutral'
               WHEN greatest(rgb[1], rgb[2], rgb[3]) < 40
                    OR least(rgb[1], rgb[2], rgb[3]) > 245 THEN 'neutral'
               ELSE shot_bucket_centred(hue)
           END
      FROM (SELECT shot_hex_rgb(hexv) AS rgb) s
$$;

COMMENT ON FUNCTION shot_key_hue_bucket(real, text) IS
    '显著色 → 桶名（chroma<=40 或 V<40 或 V>245 一律 neutral）。key_hue_bucket 的派生源。';

-- --------------------------------------------------------------------------- --
-- 4) 列。两个生成列一次 ADD，整表只重写一遍。
--    DROP 会连带删掉依赖索引，下面重建。
-- --------------------------------------------------------------------------- --
ALTER TABLE shots DROP COLUMN IF EXISTS hue_bucket;
ALTER TABLE shots DROP COLUMN IF EXISTS key_hue_bucket;

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS color_presence real,
    ADD COLUMN hue_bucket text
        GENERATED ALWAYS AS (shot_hue_bucket(dominant_hue, dominant_hex)) STORED,
    ADD COLUMN key_hue_bucket text
        GENERATED ALWAYS AS (shot_key_hue_bucket(key_hue, key_hex)) STORED;

COMMENT ON COLUMN shots.color_presence IS
    '色板中绝对色度>=40 的面积占比 0–1（抽取器写入）。区分"整体彩色"与"灰底一点色"。';
COMMENT ON COLUMN shots.hue_bucket IS
    '整镜色调桶：由面积主色 dominant_hue 派生，绝对色度/明度不合格一律 neutral（tuple 027）。';
COMMENT ON COLUMN shots.key_hue_bucket IS
    '显著色桶：由 key_hex/key_hue 派生，灰底高饱和点缀靠它检索（tuple 027）。';

-- 按色系筛镜头：`where hue_bucket in ('blue','cyan')`。
CREATE INDEX IF NOT EXISTS idx_shots_hue_bucket ON shots (hue_bucket);
CREATE INDEX IF NOT EXISTS idx_shots_key_hue_bucket ON shots (key_hue_bucket);

-- 生成列 + 新列写完立刻给 planner 统计（否则首次过滤按默认估算挑错计划）。
ANALYZE shots (hue_bucket, key_hue_bucket, dominant_hex, dominant_hue,
               key_hex, key_hue, color_presence, palette_source);

COMMIT;
