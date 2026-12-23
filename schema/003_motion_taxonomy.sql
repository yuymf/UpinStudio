-- ============================================================================
-- 003_motion_taxonomy.sql — 实测运动量 + 受控词表 + 运镜门的数据底座
--
-- 背景：镜头语义标注最大的漏洞是「模型说画面在动，其实没动」。解法不是换模型，
--       是把能算的算掉：运动量由 ffmpeg 实测（scripts/scene_worker.py），
--       模型只判运镜类型，然后由门对账（vendor/reelbench/gates.py）。
--       词表则必须枚举化，否则统计不出任何东西。
--
-- 本迁移做四件事：
--   1. shots 增加 motion_value（实测中位数）与 motion_band（still/subtle/strong/unverified）
--   2. 建 taxonomies 表（景别/类别/运镜/节奏/转场的唯一真源）
--   3. trigger：写入 shots.tags 的受控字段不在词表里 → 拒绝入库（库层硬约束）
--   4. constraint trigger：rhythm 必须「整片标全或一镜不标」（延迟到事务提交时查）
--
-- 幂等：可重复执行（ADD COLUMN IF NOT EXISTS / DROP ... IF EXISTS）
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 1. 实测运动量
ALTER TABLE shots ADD COLUMN IF NOT EXISTS motion_value numeric(6,2);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS motion_band  text;

COMMENT ON COLUMN shots.motion_value IS
    'ffmpeg 实测运动量：逐帧差分曲线在该镜区间内的中位数（两端各剔 0.1–0.4s）。模型不许估。';
COMMENT ON COLUMN shots.motion_band IS
    'still/subtle/strong = 按 config/motion_thresholds.json 分档；unverified = 镜头太短或没测，不参与运镜门，也不许当 static 用';

-- 分档取值与 vendor/reelbench/motion.py 的 BANDS 必须一致
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_motion_band_chk;
ALTER TABLE shots ADD  CONSTRAINT shots_motion_band_chk
    CHECK (motion_band IS NULL
           OR motion_band IN ('still', 'subtle', 'strong', 'unverified'));

-- 有档位就必须有实测值（unverified 例外：它可能因为太短而只有值没有档，也可能没测）
ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_motion_value_chk;
ALTER TABLE shots ADD  CONSTRAINT shots_motion_value_chk CHECK (
    (motion_band IS NULL)                              -- 还没跑运动量
 OR (motion_band = 'unverified')                        -- 短镜/未测
 OR (motion_value IS NOT NULL AND motion_value >= 0)    -- 有档必有值
);

CREATE INDEX IF NOT EXISTS idx_shots_motion_band ON shots (motion_band);

-- --------------------------------------------------------------------------- 2. 受控词表
CREATE TABLE IF NOT EXISTS taxonomies (
    kind     text NOT NULL,                       -- shot_scale / category / camera / rhythm / transition
    value    text NOT NULL,                       -- 词表里的取值
    label_zh text NOT NULL,
    label_en text,
    meta     jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 判据 note / 证据字段 / 像素痕迹档
    PRIMARY KEY (kind, value)
);

COMMENT ON TABLE taxonomies IS
    '受控词表唯一真源（由 scripts/taxonomy_tool.py --sync-db 从 vendor/reelbench/taxonomy.py 灌入）。'
    'shots.tags 的受控字段由 trigger 校验，不在表里的值一律拒绝入库。';

CREATE INDEX IF NOT EXISTS idx_taxonomies_kind ON taxonomies (kind);

-- --------------------------------------------------------------------------- 3. tags 枚举校验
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

-- --------------------------------------------------------------------------- 4. rhythm 整片标全
-- 「半张表汇总不出东西」——这条是整片级不变式，单行 CHECK 表达不了，
-- 用延迟约束 trigger 在事务提交时查一次。
CREATE OR REPLACE FUNCTION shots_validate_rhythm_coverage() RETURNS trigger AS $$
DECLARE
    total  integer;
    tagged integer;
BEGIN
    SELECT count(*), count(*) FILTER (WHERE tags ? 'rhythm')
      INTO total, tagged
      FROM shots WHERE asset_id = NEW.asset_id;

    IF tagged > 0 AND tagged <> total THEN
        RAISE EXCEPTION 'asset % 的 rhythm 只标了 %/% 镜——要么整片都标，要么一镜都不标',
            NEW.asset_id, tagged, total
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS shots_rhythm_coverage_trg ON shots;
CREATE CONSTRAINT TRIGGER shots_rhythm_coverage_trg
    AFTER INSERT OR UPDATE ON shots
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION shots_validate_rhythm_coverage();

COMMIT;
