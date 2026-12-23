-- ============================================================================
-- 008_shot_attrs.sql — v2 语义字段的数据底座（卡 t_88ea86de）
--
-- 背景
-- ----
-- 情报《261021-镜头语义体系与检索方案.md》§3.1 把字段分三档：
--   第一档（纯算术/CV，零 GPU）  第二档（LLM 同一次视觉调用，边际成本只有输出 token）
--   第三档（向量/ASR，二期）
-- 本迁移落**第一档的列**与**增量水位**，第二档的自由文本/数组进 `shots.tags`（不建列）。
--
-- 三个设计决定（都写进注释，因为「为什么不那样做」比「怎么做」更容易被改错）
-- ---------------------------------------------------------------------------
-- 1) `schema_version` 做成**列**而不是 `tags->>'schema_version'`：
--    它是增量打标的**驱动条件**（`WHERE schema_version < N`），要能走索引、要能 NOT NULL、
--    要能 CHECK。塞在 jsonb 里就得 `(tags->>'schema_version')::int`，既吃类型风险又只能靠
--    表达式索引。报告 §3.2 原文写「写在 shots.tags 里」，这里刻意偏离并说明理由。
--    `tags.prompt_version` / `tags.taxonomy_version` 仍然写，当**溯源**记录用；
--    列当**水位**用。CHECK 强制二者不脱钩（打过标必须有 prompt 版本）。
-- 2) `usability` 做成**列**：它是「代码 + 模型」共同裁决的字段（代码算 sharpness /
--    边缘密度 / 边框能量，模型只补代码答不了的 text-heavy，冲突时以代码为准），
--    必须有一个地方放「最终值」。列 + trigger 校验受控词表 = 单一真源。
--    模型原始提议留在 `tags.usability_llm` 里供审计。
-- 3) 所有新 CHECK 一律 `NOT VALID` → `VALIDATE CONSTRAINT` 两步：
--    一条 CHECK 当场全表扫，会在 10 万行的 `shots` 上握锁。分两步让锁窗口降到毫秒级
--    （这正是今天 `ALTER TABLE assets` 被 `idle in transaction` 挡死 90 分钟的教训：
--    DDL 的锁窗口必须短，且必须有人管住长事务）。
--
-- 依赖：001_init.sql … 006_data_layer.sql（taxonomies 表、shots_validate_tags()）
-- 幂等：可重复执行
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 1. v2 字段
ALTER TABLE shots ADD COLUMN IF NOT EXISTS schema_version smallint NOT NULL DEFAULT 0;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS has_face      boolean;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS face_count    smallint;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS usability     text;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS sharpness_raw numeric(10,3);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS brightness    numeric(5,4);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS saturation    numeric(5,4);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS edge_density  numeric(6,5);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS border_energy numeric(6,4);

-- --------------------------------------------------------------------------- 2. 注释（列语义写进库，不靠 README 转述）
COMMENT ON COLUMN shots.schema_version IS
    '增量打标水位：0=从未打标（含 t7tag 老口径），1=v1 视觉/节奏 pass，2 及以上由 backfill_v2 递增。'
    '驱动条件是 WHERE schema_version < N，**不是**「tags 里有没有某个键」——否则 schema 一升级就永远追不平。';
COMMENT ON COLUMN shots.has_face IS
    'YuNet 人脸检测（vendor/opencv-zoo，Apache-2.0）算出的布尔。与 face_count 由 CHECK 强绑定，不能一个说有一个说无。';
COMMENT ON COLUMN shots.face_count IS
    '检测到的人脸数（上界 50）。0 = 确定没人脸；NULL = 还没算。';
COMMENT ON COLUMN shots.usability IS
    '最终可用性裁决，5 值受控词表（kind=usability，DB trigger 校验）。代码优先：'
    'blurry > cropped > cluttered > clean，text-heavy 只有 LLM 答得了。模型原始提议在 tags.usability_llm。';
COMMENT ON COLUMN shots.sharpness_raw IS
    '拉普拉斯方差（长边 480 灰度），越低越糊。阈值见 scripts/shot_attrs.py 的 SHARP_BLURRY_BELOW。';
COMMENT ON COLUMN shots.brightness IS 'HSV 的 V 均值 / 255 → 0..1';
COMMENT ON COLUMN shots.saturation IS 'HSV 的 S 均值 / 255 → 0..1';
COMMENT ON COLUMN shots.edge_density IS 'Canny 非零占比 → 0..1，高=画面碎/信息多（cluttered 的证据）';
COMMENT ON COLUMN shots.border_energy IS '外框 6% 窄带内的边缘占比，高=主体被画框切断（cropped 的证据）';

-- --------------------------------------------------------------------------- 3. 硬约束（两步上，锁窗口短）
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_face_count_nonneg_chk;
ALTER TABLE shots ADD CONSTRAINT shots_face_count_nonneg_chk
    CHECK (face_count IS NULL OR face_count >= 0) NOT VALID;

-- 「有人说有人脸、代码说没有」这种自相矛盾不能入库
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_face_flag_chk;
ALTER TABLE shots ADD CONSTRAINT shots_face_flag_chk
    CHECK ((has_face IS NULL AND face_count IS NULL)
          OR (has_face = (face_count > 0))) NOT VALID;

ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_brightness_range_chk;
ALTER TABLE shots ADD CONSTRAINT shots_brightness_range_chk
    CHECK (brightness IS NULL OR brightness BETWEEN 0 AND 1) NOT VALID;

ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_saturation_range_chk;
ALTER TABLE shots ADD CONSTRAINT shots_saturation_range_chk
    CHECK (saturation IS NULL OR saturation BETWEEN 0 AND 1) NOT VALID;

ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_edge_density_range_chk;
ALTER TABLE shots ADD CONSTRAINT shots_edge_density_range_chk
    CHECK (edge_density IS NULL OR edge_density BETWEEN 0 AND 1) NOT VALID;

-- 溯源不变式：schema_version 一旦前进，就必须带着 prompt 版本与模型版本。
-- 「schema 升了但不知道是谁用什么 prompt 打的」= 下次无法判断要不要重跑。
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_schema_provenance_chk;
ALTER TABLE shots ADD CONSTRAINT shots_schema_provenance_chk
    CHECK (schema_version = 0
           OR (tags ? 'prompt_version' AND tags ? 'annotator' AND model_version IS NOT NULL))
    NOT VALID;

-- --------------------------------------------------------------------------- 4. usability 走 taxonomies 单一真源
-- 不在 CHECK 里硬编码 5 个字面量：那会和 taxonomies 表分叉（003 已经教过一次）。
CREATE OR REPLACE FUNCTION fn_shots_validate_cols() RETURNS trigger AS $$
DECLARE
    n integer;
BEGIN
    IF NEW.usability IS NULL OR NEW.usability = '' THEN
        RETURN NEW;
    END IF;
    SELECT count(*) INTO n FROM taxonomies
     WHERE kind = 'usability' AND value = NEW.usability;
    IF n = 0 THEN
        RAISE EXCEPTION 'shots.usability=% 不在受控词表 usability 里', NEW.usability
            USING ERRCODE = 'check_violation',
                  HINT = '先改 vendor/reelbench/taxonomy.py 再跑 taxonomy_tool.py --sync-db';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS shots_validate_cols_trg ON shots;
CREATE TRIGGER shots_validate_cols_trg
    BEFORE INSERT OR UPDATE OF usability ON shots
    FOR EACH ROW EXECUTE FUNCTION fn_shots_validate_cols();

-- --------------------------------------------------------------------------- 5. tags 新键纳入 trigger 校验
-- 003/006 的 shots_validate_tags() 只认 12 个键；v2 的四个受控枚举（mood_primary /
-- place / action / usability）不加进来就等于没有库层兜底——词表会扩了但没人执行。
CREATE OR REPLACE FUNCTION shots_validate_tags() RETURNS trigger AS $$
DECLARE
    pair    text[];
    v       text;
    label   text;
BEGIN
    IF NEW.tags IS NULL OR NEW.tags = '{}'::jsonb THEN
        RETURN NEW;
    END IF;

    FOREACH pair SLICE 1 IN ARRAY ARRAY[
        ARRAY['shot_scale', 'shot_scale'],
        ARRAY['category',   'category'],
        ARRAY['camera',     'camera'],
        ARRAY['rhythm',     'rhythm'],
        ARRAY['transition_in', 'transition'],
        ARRAY['subject_class', 'subject_class'],
        ARRAY['subject_subclass', 'subject_subclass'],
        ARRAY['media_type', 'media_type'],
        ARRAY['mood_primary', 'mood_primary'],
        ARRAY['place',   'place'],
        ARRAY['action',  'action'],
        ARRAY['usability', 'usability']
    ] LOOP
        v := NEW.tags ->> pair[1];
        IF v IS NULL OR v = '' THEN
            CONTINUE;
        END IF;
        SELECT t.label_zh INTO label
          FROM taxonomies t WHERE t.kind = pair[2] AND t.value = v;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'shots.tags.% = % 不在受控词表 % 里', pair[1], v, pair[2]
                USING ERRCODE = 'check_violation',
                      HINT = format('先跑 scripts/taxonomy_tool.py --list --kind %s 看合法值', pair[2]);
        END IF;
    END LOOP;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS shots_validate_tags_trg ON shots;
CREATE TRIGGER shots_validate_tags_trg
    BEFORE INSERT OR UPDATE OF tags ON shots
    FOR EACH ROW EXECUTE FUNCTION shots_validate_tags();

-- --------------------------------------------------------------------------- 6. 水位索引
-- backfill_v2 的取数形状是 `WHERE schema_version < N ORDER BY shot_id LIMIT n`。
-- 10 万行顺序扫本来也不慢，但索引让「只补新增那一批」和「全量重跑」走同一条计划。
CREATE INDEX IF NOT EXISTS idx_shots_schema_version ON shots (schema_version, shot_id);

COMMIT;

-- --------------------------------------------------------------------------- 7. 单独校验（每步都是快操作，锁窗口毫秒级）
ALTER TABLE shots VALIDATE CONSTRAINT shots_face_count_nonneg_chk;
ALTER TABLE shots VALIDATE CONSTRAINT shots_face_flag_chk;
ALTER TABLE shots VALIDATE CONSTRAINT shots_brightness_range_chk;
ALTER TABLE shots VALIDATE CONSTRAINT shots_saturation_range_chk;
ALTER TABLE shots VALIDATE CONSTRAINT shots_edge_density_range_chk;
ALTER TABLE shots VALIDATE CONSTRAINT shots_schema_provenance_chk;
