-- ============================================================================
-- 999_rollback_006.sql — 回滚 schema/006_data_layer.sql（**不自动执行**）
--
-- 为什么要单独一个文件、且不放在 schema/ 会被 migrate.py 自动跑的地方：
--   migrate.py 是按文件名顺序全会应用的，把回滚脚本放进去等于每次迁移都自毁。
--   所以它放在 schema/ 下但用 999 前缀 + 人工显式执行：
--       docker exec -i davinci-postgres psql -U <user> -d inspiration \
--           < schema/999_rollback_006.sql
--   或者：.venv/bin/python -c "..."（见 README §14.6）
--
-- 回滚会**丢数据**（分类、标题、bvid、口播文稿），不可逆的部分：
--   * assets.title / subject_class / subject_subclass / classification 全部清空；
--   * assets.bvid 清空后，同 bvid 重复入库的库层兜底也就没了（回到 003 时代的行为）。
--   所以只有在「schema/006 本身有问题、必须退回」时才跑它。
--
-- 幂等：可重复执行（DROP ... IF EXISTS）
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 触发器 & 函数
DROP TRIGGER IF EXISTS assets_validate_class_trg ON assets;
DROP FUNCTION IF EXISTS fn_assets_validate_class() CASCADE;

DROP TRIGGER IF EXISTS assets_bvid_trg ON assets;
DROP FUNCTION IF EXISTS fn_assets_bvid() CASCADE;

-- shots_validate_tags 退回 003 的 5 键版本（新词表删掉后，8 键版本会因查不到词表而拒写入）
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
        ARRAY['transition_in', 'transition']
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

-- --------------------------------------------------------------------------- 索引
DROP INDEX IF EXISTS assets_accepted_bvid_key;
DROP INDEX IF EXISTS idx_assets_bvid;
DROP INDEX IF EXISTS idx_assets_subject_class;
DROP INDEX IF EXISTS idx_assets_media_type;
DROP INDEX IF EXISTS idx_assets_class_pair;
DROP INDEX IF EXISTS idx_shots_tags_subject_class;
DROP INDEX IF EXISTS idx_shots_tags_media_type;

-- --------------------------------------------------------------------------- 列
ALTER TABLE assets DROP COLUMN IF EXISTS classification;
ALTER TABLE assets DROP COLUMN IF EXISTS transcript_text;
ALTER TABLE assets DROP COLUMN IF EXISTS media_type;
ALTER TABLE assets DROP COLUMN IF EXISTS subject_subclass;
ALTER TABLE assets DROP COLUMN IF EXISTS subject_class;
ALTER TABLE assets DROP COLUMN IF EXISTS up_mid;
ALTER TABLE assets DROP COLUMN IF EXISTS bvid;
ALTER TABLE assets DROP COLUMN IF EXISTS title;

-- --------------------------------------------------------------------------- 词表
-- 只删本卡新增的三张（reelbench 上游五张要留着：003 的 trigger 还依赖它们）
DELETE FROM taxonomies WHERE kind IN ('subject_class', 'subject_subclass', 'media_type');

COMMIT;
