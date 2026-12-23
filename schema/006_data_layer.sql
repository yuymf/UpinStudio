-- ============================================================================
-- 006_data_layer.sql — 素材库数据层：标题/bvid 归位 + 二级分类 + 素材类型
--
-- 背景（用户四连问）：
--   1. 失败素材要能从资产里移除           → assets.bvid + 部分唯一索引 + 清理脚本依据
--   2. 语义信息要有地方看                 → assets.title / up_mid（标题不再靠 basename 猜）
--   3. 博主二级分类，资产级 + 镜头级都要   → subject_class（一级）+ subject_subclass（二级）
--   4. 素材来源扩展到电影/经典镜头/口播文稿 → media_type + transcript_text
--
-- 设计原则（不靠 Prompt 软说教，写不进表里的值当场被 PostgreSQL 拒）：
--   * 词表唯一真源 = vendor/reelbench/taxonomy.py，DB 的 taxonomies 表是它的投影；
--   * shots.tags 与 assets 列的受控值都由 trigger 校验（schema/003 的机制扩展到这里）；
--   * 二级分类必须挂对父级（meta.parent == assets.subject_class），挂错拒；
--   * 口播文稿必须带 transcript_text，否则「口播文稿」这个类型没有意义；
--   * 同一个 bvid 只允许一条 accepted —— 重复入库在库层就不可能（历史 12/13 就是这么来的）。
--
-- 幂等：可重复执行（ADD COLUMN IF NOT EXISTS / DROP ... IF EXISTS / CREATE OR REPLACE）
-- 依赖：001_init.sql、002_quality_dedupe.sql、003_motion_taxonomy.sql、
--       004_batch_ingest.sql、005_pipeline.sql
-- ============================================================================
BEGIN;

-- --------------------------------------------------------------------------- 1. assets 新列
ALTER TABLE assets ADD COLUMN IF NOT EXISTS title             text;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS bvid              text;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS up_mid            bigint;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS subject_class     text;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS subject_subclass  text;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS media_type        text NOT NULL DEFAULT 'video_clip';
ALTER TABLE assets ADD COLUMN IF NOT EXISTS transcript_text   text;
-- classification：这条分类是谁打的、凭什么打的。可审计、可回滚、可重跑。
-- {method: rules|llm|manual, confidence: 0..1, note: "...", at: "iso8601"}
ALTER TABLE assets ADD COLUMN IF NOT EXISTS classification    jsonb;

COMMENT ON COLUMN assets.title IS
    '视频标题（来自 up_videos / batch_job_items）。面板展示与 agent 索引都读它，不再猜 basename。';
COMMENT ON COLUMN assets.bvid IS
    'B 站 bvid（或等价来源单号）。由 fn_assets_bvid() 从 rights->>bvid / origin_url 推导，禁止手填漂移。';
COMMENT ON COLUMN assets.up_mid IS
    'UP 主 mid（来源是 up_videos / batch_job_items 时填充）。';
COMMENT ON COLUMN assets.subject_class IS
    '一级内容方向（受控词表 kind=subject_class 的 value）。NULL = 还没分类，不是"未知类"。';
COMMENT ON COLUMN assets.subject_subclass IS
    '二级内容方向（kind=subject_subclass）。父级必须等于本行 subject_class，DB trigger 强校验。';
COMMENT ON COLUMN assets.media_type IS
    '素材类型（kind=media_type）。存量默认 video_clip；oral_script 必须同时给 transcript_text。';
COMMENT ON COLUMN assets.transcript_text IS
    '口播/念稿类素材的转写文本。media_type=oral_script 时必填（库层门禁）。';
COMMENT ON COLUMN assets.classification IS
    '分类溯源 {method, confidence, note, at}。rules=关键词规则、llm=本地模型、manual=人工面板改。';

-- --------------------------------------------------------------------------- 2. bvid 推导
-- 为什么用 trigger 而不是 generated column：`rights->>'bvid'` 的 jsonb 操作符
-- 在不同 PG 版本上 IMMUTABLE 标注不一致，generated column 会直接拒绝建列；
-- trigger 语义完全一样（应用层永远改不了它），且能顺手把 up_mid 一起补上。
CREATE OR REPLACE FUNCTION fn_assets_bvid() RETURNS trigger AS $$
DECLARE
    derived text;
    mid     bigint;
    auth    text;
BEGIN
    IF NEW.bvid IS NULL OR NEW.bvid = '' THEN
        derived := nullif(btrim(coalesce(NEW.rights ->> 'bvid', '')), '');
        IF derived IS NULL AND NEW.origin_url IS NOT NULL THEN
            derived := substring(NEW.origin_url from '(BV[0-9A-Za-z]{10})');
        END IF;
        NEW.bvid := derived;
    END IF;

    IF NEW.up_mid IS NULL THEN
        BEGIN
            mid := nullif(btrim(coalesce(NEW.rights ->> 'up_mid', '')), '')::bigint;
        EXCEPTION WHEN others THEN
            mid := NULL;
        END;
        NEW.up_mid := mid;
    END IF;

    IF NEW.author IS NULL OR NEW.author = '' THEN
        auth := nullif(btrim(coalesce(NEW.rights ->> 'author', NEW.rights ->> 'up_name', NEW.rights ->> 'uploader', '')), '');
        IF auth IS NULL AND NEW.bvid IS NOT NULL AND NEW.bvid <> '' THEN
            SELECT nullif(btrim(u.up_name), '') INTO auth
              FROM up_videos u
             WHERE u.bvid = NEW.bvid
             LIMIT 1;
        END IF;
        NEW.author := auth;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS assets_bvid_trg ON assets;
CREATE TRIGGER assets_bvid_trg
    BEFORE INSERT OR UPDATE OF origin_url, rights ON assets
    FOR EACH ROW EXECUTE FUNCTION fn_assets_bvid();

-- 硬边界：一个 bvid 在素材库里只允许一条 accepted。
-- 这是 ingest.py 里 find_accepted_by_bvid() 的库层兜底 —— 应用层漏判时 PG 直接 23505，
-- 而不是像历史 asset 12/13 那样静默变成两行（下游拆镜/打标会把同一支片算两遍）。
-- 用部分索引：rejected / duplicate / pending 行不参与约束（它们本来就不该被引用）。
CREATE UNIQUE INDEX IF NOT EXISTS assets_accepted_bvid_key
    ON assets (bvid)
    WHERE quality_status = 'accepted' AND bvid IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_assets_bvid ON assets (bvid);

-- --------------------------------------------------------------------------- 3. 分类 / 素材类型校验
CREATE OR REPLACE FUNCTION fn_assets_validate_class() RETURNS trigger AS $$
DECLARE
    parent text;
    n      integer;
BEGIN
    -- 一级 / 二级 / 素材类型必须在受控词表里（新值先进 taxonomy.py → taxonomies 表）
    IF NEW.subject_class IS NOT NULL AND NEW.subject_class <> '' THEN
        SELECT count(*) INTO n FROM taxonomies
         WHERE kind = 'subject_class' AND value = NEW.subject_class;
        IF n = 0 THEN
            RAISE EXCEPTION 'assets.subject_class=% 不在受控词表 subject_class 里', NEW.subject_class
                USING ERRCODE = 'check_violation',
                      HINT = '先改 vendor/reelbench/taxonomy.py 再跑 taxonomy_tool.py --sync-db';
        END IF;
    END IF;

    IF NEW.subject_subclass IS NOT NULL AND NEW.subject_subclass <> '' THEN
        SELECT count(*) INTO n FROM taxonomies
         WHERE kind = 'subject_subclass' AND value = NEW.subject_subclass;
        IF n = 0 THEN
            RAISE EXCEPTION 'assets.subject_subclass=% 不在受控词表 subject_subclass 里', NEW.subject_subclass
                USING ERRCODE = 'check_violation',
                      HINT = '先改 vendor/reelbench/taxonomy.py 再跑 taxonomy_tool.py --sync-db';
        END IF;
        -- 二级必须挂在一级之下：查不到父级 / 父级不一致都拒
        SELECT meta ->> 'parent' INTO parent FROM taxonomies
         WHERE kind = 'subject_subclass' AND value = NEW.subject_subclass;
        IF NEW.subject_class IS NULL OR NEW.subject_class = '' THEN
            RAISE EXCEPTION '填了 subject_subclass=% 却没填 subject_class', NEW.subject_subclass
                USING ERRCODE = 'check_violation';
        END IF;
        IF parent IS NULL OR parent <> NEW.subject_class THEN
            RAISE EXCEPTION 'subject_subclass=% 属于 %，不能挂在 % 下',
                NEW.subject_subclass, coalesce(parent, '<无父级>'), NEW.subject_class
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;

    IF NEW.media_type IS NOT NULL AND NEW.media_type <> '' THEN
        SELECT count(*) INTO n FROM taxonomies
         WHERE kind = 'media_type' AND value = NEW.media_type;
        IF n = 0 THEN
            RAISE EXCEPTION 'assets.media_type=% 不在受控词表 media_type 里', NEW.media_type
                USING ERRCODE = 'check_violation',
                      HINT = '先改 vendor/reelbench/taxonomy.py 再跑 taxonomy_tool.py --sync-db';
        END IF;
        -- 「口播文稿」没有转写文本就没有意义 —— 这是类型定义的一部分，不是可选项
        IF NEW.media_type = 'oral_script'
           AND (NEW.transcript_text IS NULL OR btrim(NEW.transcript_text) = '') THEN
            RAISE EXCEPTION 'media_type=oral_script 必须同时给 transcript_text'
                USING ERRCODE = 'check_violation',
                      HINT = '口播文稿要有可引用的文本；没有文本请改用 video_clip 或 classic_shot';
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS assets_validate_class_trg ON assets;
CREATE TRIGGER assets_validate_class_trg
    BEFORE INSERT OR UPDATE OF subject_class, subject_subclass, media_type, transcript_text ON assets
    FOR EACH ROW EXECUTE FUNCTION fn_assets_validate_class();

CREATE INDEX IF NOT EXISTS idx_assets_subject_class ON assets (subject_class);
CREATE INDEX IF NOT EXISTS idx_assets_media_type     ON assets (media_type);
-- 一级 + 二级联合：面板按「一级 → 二级」下钻
CREATE INDEX IF NOT EXISTS idx_assets_class_pair ON assets (subject_class, subject_subclass);

-- --------------------------------------------------------------------------- 4. shots.tags 新键纳入校验
-- 003 建表时 shots_validate_tags() 只认 5 个键；这里把 subject_class /
-- subject_subclass / media_type 加进去，否则往 tags 里写新键会被 23505 拒。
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
                USING ERRCODE = 'check_violation',
                      HINT = format('先跑 scripts/taxonomy_tool.py --list --kind %s 看合法值', pair[2]);
        END IF;
    END LOOP;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- 触发器本身已存在（003），函数体重定义即生效；这里 DROP/CREATE 一次保证
-- 「迁移失败重跑」与「全新库」走的是同一条路径。
DROP TRIGGER IF EXISTS shots_validate_tags_trg ON shots;
CREATE TRIGGER shots_validate_tags_trg
    BEFORE INSERT OR UPDATE OF tags ON shots
    FOR EACH ROW EXECUTE FUNCTION shots_validate_tags();

-- 镜头级分类下钻 / 检索（表达式索引：jsonb ->> 无法用普通 btree）
CREATE INDEX IF NOT EXISTS idx_shots_tags_subject_class
    ON shots ((tags ->> 'subject_class'));
CREATE INDEX IF NOT EXISTS idx_shots_tags_media_type
    ON shots ((tags ->> 'media_type'));

COMMIT;
