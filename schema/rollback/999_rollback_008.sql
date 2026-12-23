-- ============================================================================
-- rollback/999_rollback_008.sql — 008_shot_attrs.sql 的回滚
--
-- 顺序不能反：先撤 trigger/函数（否则删列时 trigger 还在引用 usability），
-- 再删列。词表行（kind in mood_primary/place/action/usability）最后删 ——
-- 如果先删词表行，而 shots.tags 里还留着这些值，shots_validate_tags_trg 会让
-- 后续所有 UPDATE 全失败（和 README §14.6 记的 subject_class 回滚坑是同一个）。
--
-- 只回滚结构，**不删已打出来的标签**：tags 里的 description / semantic_tags /
-- mood_primary / place / action 是自由/受控文本，留着不碍事，重跑会覆盖。
-- ============================================================================
BEGIN;

-- 1) trigger 与函数
DROP TRIGGER IF EXISTS shots_validate_cols_trg ON shots;
DROP FUNCTION IF EXISTS fn_shots_validate_cols();

-- 2) 把 shots_validate_tags() 还原成 006 的 12 键版本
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
        ARRAY['media_type', 'media_type']
    ] LOOP
        v := NEW.tags ->> pair[1];
        IF v IS NULL OR v = '' THEN
            CONTINUE;
        END IF;
        SELECT t.label_zh INTO label
          FROM taxonomies t WHERE t.kind = pair[2] AND t.value = v;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'shots.tags.% = % 不在受控词表 % 里', pair[1], v, pair[2]
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS shots_validate_tags_trg ON shots;
CREATE TRIGGER shots_validate_tags_trg
    BEFORE INSERT OR UPDATE OF tags ON shots
    FOR EACH ROW EXECUTE FUNCTION shots_validate_tags();

-- 3) 约束与索引
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_face_count_nonneg_chk;
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_face_flag_chk;
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_brightness_range_chk;
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_saturation_range_chk;
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_edge_density_range_chk;
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_schema_provenance_chk;
DROP INDEX IF EXISTS idx_shots_schema_version;

-- 4) 列
ALTER TABLE shots DROP COLUMN IF EXISTS schema_version;
ALTER TABLE shots DROP COLUMN IF EXISTS has_face;
ALTER TABLE shots DROP COLUMN IF EXISTS face_count;
ALTER TABLE shots DROP COLUMN IF EXISTS usability;
ALTER TABLE shots DROP COLUMN IF EXISTS sharpness_raw;
ALTER TABLE shots DROP COLUMN IF EXISTS brightness;
ALTER TABLE shots DROP COLUMN IF EXISTS saturation;
ALTER TABLE shots DROP COLUMN IF EXISTS edge_density;
ALTER TABLE shots DROP COLUMN IF EXISTS border_energy;

COMMIT;

-- 5) 词表行（最后一步，且必须在 tags 里不再引用之后手动执行）
-- DELETE FROM taxonomies WHERE kind IN ('mood_primary','place','action','usability');
