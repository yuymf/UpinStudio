-- ============================================================================
-- 030_search_synonyms.sql — 同义词 / 概念层（表驱动，卡 t_18406740）
--
-- 要解决的问题（实测，2026-10-29 00:38 基线）：
--   用户最自然的一句「下雨」只拿到 45 条，而库里「雨」有 1721 条（2.6%）。
--   因为检索是**字面子串**匹配：`strpos(f_search_text, '下雨')`。
--
-- 做法：一张表 + 查询期展开。**表驱动**是硬约束：
--   * 词表内容随时可增删改，改完立刻生效 —— 不需要改代码、不需要重启面板、
--     不需要清任何进程内缓存（检索层每次查询都重新读这张表，见 panel/search.py）；
--   * 代码里不硬编码任何词对，SQL 里也没有任何写死的 OR 列表；
--   * **索引期不展开**（只在查询期展开）：词表天天改，索引期展开等于每加一个词
--     重建 172,959 行的索引。PG 官方对 thesaurus 的说法也是「更新词表需要重建索引」。
--
-- 列语义（每列都真的有消费者，不是摆设）：
--   term             用户敲的词（唯一键：一个词只属于一个概念 ⇒ 展开结果确定、可审计）
--   concept          概念 id（同 concept 的行 = 同一个簇）。用 text 便于人读人改。
--   expand_as_query  **这个词被查询时是否展开到整个概念**。
--                    单向本质是「词」的属性而不是「词对」的属性（Algolia 的
--                    oneWaySynonym、Typesense 的 root 都是这个形状）：
--                      运镜  expand_as_query=true   → 敲运镜，连摇镜/推镜/镜头运动一起搜
--                      摇镜  expand_as_query=false  → 敲摇镜，就只搜摇镜（不反向带上运镜）
--                    两行同一个 concept 就够，不需要第二个维度、也不需要 concept 表。
--   weight           该词作为**被展开进来的同义词**时的打分倍率（原词恒 1.0）。
--                    固定 0.85，不做成可调参数：连续权重最后会变成没人调得动的玄学。
--                    作用只是「精确命中排在纯同义词命中之前」（2.0 vs 1.7），不影响召回。
--   kind             synonym / hypernym / abbreviation / typo。
--                    **hypernym（上位词）不进组内 OR** —— 这是防「组爆炸」的结构手段：
--                    「雨」一旦把上位词「天气」拉进来，total 能从 1726 滚到十几万，
--                    「强运镜 117,456 ±0」这条防误伤当场失守。
--                    v1 种子全是 synonym；hypernym/typo 的处理口径由单测钉住。
--   enabled          false = 保留词条但不参与展开（比 DELETE 安全，可审计）
--   source           manual / cilin / wikidata / imported …：词条来源，方便增量更新与回滚
--
-- 为什么不是 concept/term 两表 + 多对多：低维护优先。一个词只属于一个概念时，
-- 单表 + unique(term) 就能表达全部语义，且「这个词为什么被展开」只需看一行。
-- **unique(term) 同时从结构上禁止了传递闭包**：一个词只能属于一个概念，
-- 所以「雨夜 → 夜晚 → 午夜」这种两跳链条在库里根本无法表达 —— 只走一跳是硬保证，
-- 不是靠代码自觉（Lucene/ES 的文档都警告过串联同义词图会不可预测）。
--
-- 以后接外部词林（可能需要 scope / lang / group_id），**加列即可**：
-- 本表没有复合主键或触发器依赖列顺序，ALTER TABLE ... ADD COLUMN 是纯增量操作。
--
-- 零 DDL 面：本迁移只建一张新表 + 一条索引 + 种子，`shots` / `assets` 一个字节不动。
--
-- 幂等：CREATE TABLE IF NOT EXISTS + 升级分支 + ON CONFLICT DO NOTHING，可反复执行。
--
-- **老库升级（卡 t_aacf0c3f）**：早期形状是
--   (id, term, canonical, weight, direction, source, enabled, note, created_at)
-- —— 没有 concept / expand_as_query / kind。`CREATE TABLE IF NOT EXISTS` 看到表在就整段跳过，
-- 于是紧跟着的 `CREATE INDEX ... (concept)` 当场 `UndefinedColumn: column "concept" does not exist`，
-- 迁移在 030 中断、031/031b/032 全不执行 ⇒ 升级得到「半套 schema」（本卡实测见
-- var/evidence/t_aacf0c3f/01_before_setup_oldshape.log）。所以建表之后必须先走升级分支：
--   补可空列 → 回填（canonical→concept，direction/weight 原值留痕进 note）→ 补约束 → SET NOT NULL。
-- 老列 canonical / direction **保留不删**：纯增量、可回滚，也方便运维对账；新代码不读它们。
--
-- 依赖：无（独立表）
-- 回滚：schema/rollback/030_search_synonyms.sql
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS search_synonyms (
    id               bigserial   PRIMARY KEY,
    term             text        NOT NULL,
    concept          text        NOT NULL,
    expand_as_query  boolean     NOT NULL DEFAULT true,
    weight           real        NOT NULL DEFAULT 0.85,
    kind             text        NOT NULL DEFAULT 'synonym',
    enabled          boolean     NOT NULL DEFAULT true,
    source           text        NOT NULL DEFAULT 'manual',
    note             text,
    created_at       timestamptz NOT NULL DEFAULT now(),

    -- 一个词只属于一个概念：展开结果因此确定，且传递闭包在结构上不可能出现。
    CONSTRAINT search_synonyms_term_key UNIQUE (term),
    CONSTRAINT search_synonyms_kind_chk
        CHECK (kind IN ('synonym', 'hypernym', 'abbreviation', 'typo')),
    -- 权重是「同义词命中」的打分倍率：>1 会把同义词顶到原词之上（精确命中就不值钱了）。
    CONSTRAINT search_synonyms_weight_chk CHECK (weight > 0 AND weight <= 1),
    CONSTRAINT search_synonyms_term_not_blank CHECK (btrim(term) <> ''),
    CONSTRAINT search_synonyms_concept_not_blank CHECK (btrim(concept) <> '')
);

-- ---------------------------------------------------------------------------
-- 升级分支（老形状 → 新形状，卡 t_aacf0c3f）
--
-- 全部 IF NOT EXISTS / WHERE 幂等：全新库上这一整段是零变更的 no-op，
-- 老库上跑一次补齐、跑第二次 0 变更（本卡实测见 var/evidence/t_aacf0c3f/）。
--
-- 映射口径（老表只记「簇级」direction，不记谁是泛词，所以不能反推单向簇的收紧侧）：
--   concept          ← canonical（空/空白则用 term 自成概念，保证 NOT NULL 可加）
--   expand_as_query  ← 一律 true：老表里 both/forward 的行**都参与展开**，
--                      收紧反向（敲摇镜只搜摇镜）在老表里没有逐词信息可还原。
--                      宁可保持召回不缩（不会「原来搜得到的现在搜不到」），
--                      原 direction 已写进 note，运营可逐词改成 false。
--   kind             ← 'synonym'（老表没有 kind 维度，v1 只有同义词）
--   weight           ← 保留原值；超出新 CHECK (0,1] 的归一到 0.85，原值记在 note
--   老列 canonical / direction 保留不删（纯增量，可回滚、可对账）。
-- ---------------------------------------------------------------------------
ALTER TABLE search_synonyms ADD COLUMN IF NOT EXISTS concept          text;
ALTER TABLE search_synonyms ADD COLUMN IF NOT EXISTS expand_as_query boolean;
ALTER TABLE search_synonyms ADD COLUMN IF NOT EXISTS kind             text;

DO $upg$
DECLARE
    has_canonical boolean;
    has_direction boolean;
    legacy_rows   integer := 0;
    fixed_weight  integer := 0;
    bad_terms     text;
    dup_terms     text;
BEGIN
    SELECT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'search_synonyms'
                      AND column_name = 'canonical') INTO has_canonical;
    SELECT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'search_synonyms'
                      AND column_name = 'direction') INTO has_direction;

    -- 1) 老值留痕（只做一次：note 里带标记的行不再动）。必须排在归一化之前。
    --
    --    ⚠ **所有** 030 之前已存在的行都必须拿到留痕，一条不许漏：
    --    `schema/rollback/030_search_synonyms.sql` 的「只回退升级分支」段靠
    --    `note NOT LIKE '%【legacy 030】%'` 反选 030 播下的种子行来删（否则删完列会留下
    --    21 行 canonical 全 NULL 的废词）。留痕是那条 DELETE 唯一的「这是用户的行」凭据 ——
    --    漏一行就是删用户数据（本卡实测：老表没有 canonical 列时，原实现整段跳过留痕，
    --    回退段会把那种库的用户行连种子一起删）。
    IF has_canonical THEN
        IF has_direction THEN
            EXECUTE $q$
                UPDATE search_synonyms
                   SET note = btrim(coalesce(note, '')
                              || CASE WHEN coalesce(note, '') = '' THEN '' ELSE ' | ' END
                              || '【legacy 030】canonical=' || coalesce(canonical, '∅')
                              || ' direction=' || coalesce(direction, '∅')
                              || ' weight=' || coalesce(weight::text, '∅'))
                 WHERE concept IS NULL OR btrim(concept) = ''
            $q$;
        ELSE
            EXECUTE $q$
                UPDATE search_synonyms
                   SET note = btrim(coalesce(note, '')
                              || CASE WHEN coalesce(note, '') = '' THEN '' ELSE ' | ' END
                              || '【legacy 030】canonical=' || coalesce(canonical, '∅')
                              || ' weight=' || coalesce(weight::text, '∅'))
                 WHERE concept IS NULL OR btrim(concept) = ''
            $q$;
        END IF;
        GET DIAGNOSTICS legacy_rows = ROW_COUNT;
    ELSE
        -- 老表连 canonical 都没有：没有可留的值，但留痕照样要打（回退段的凭据）
        UPDATE search_synonyms
           SET note = btrim(coalesce(note, '')
                      || CASE WHEN coalesce(note, '') = '' THEN '' ELSE ' | ' END
                      || '【legacy 030】老表无 canonical 列：concept 用 term 自成概念')
         WHERE concept IS NULL OR btrim(concept) = '';
        GET DIAGNOSTICS legacy_rows = ROW_COUNT;
    END IF;

    -- 2) concept 回填：canonical 优先，空则用 term 自成概念
    IF has_canonical THEN
        EXECUTE $q$
            UPDATE search_synonyms
               SET concept = coalesce(nullif(btrim(canonical), ''), btrim(term))
             WHERE concept IS NULL OR btrim(concept) = ''
        $q$;
    ELSE
        UPDATE search_synonyms SET concept = btrim(term)
         WHERE concept IS NULL OR btrim(concept) = '';
    END IF;

    -- 3) 其余列补默认值 + 越界 weight 归一
    --    （老库的 created_at / source / enabled 也常常是裸列：既没有值也没有 DEFAULT，
    --      这里一并回填，否则下面的 SET NOT NULL 与种子 INSERT 都会炸）
    UPDATE search_synonyms SET expand_as_query = true      WHERE expand_as_query IS NULL;
    UPDATE search_synonyms SET kind             = 'synonym' WHERE kind IS NULL;
    UPDATE search_synonyms SET source           = 'manual'   WHERE source IS NULL;
    UPDATE search_synonyms SET enabled          = true       WHERE enabled IS NULL;
    UPDATE search_synonyms SET created_at       = now()      WHERE created_at IS NULL;
    UPDATE search_synonyms SET weight           = 0.85
     WHERE weight IS NULL OR weight <= 0 OR weight > 1;
    GET DIAGNOSTICS fixed_weight = ROW_COUNT;

    -- 4) 老数据硬冲突：不猜、不删，直接点名让人决定（新形状的结构前提）
    --    `term` 为空/空白都拦：否则下一步的 concept 回填会留 NULL，报出来的只是
    --    「SET NOT NULL 时发现 NULL」，看不出根因（本卡实测：老库有 term IS NULL 的行时
    --    原守卫漏判，Not NULL violation 指不到根因）。
    SELECT string_agg(DISTINCT coalesce(nullif(btrim(term), ''), '(NULL)'), '、') INTO bad_terms
      FROM search_synonyms WHERE term IS NULL OR btrim(term) = '';
    IF bad_terms IS NOT NULL THEN
        RAISE EXCEPTION '[030] search_synonyms 存在空 term（%）—— 新形状要求 term 非空且 unique，请人工决定这些行是删是补后重跑', bad_terms;
    END IF;
    SELECT string_agg(term || '×' || cnt, '、') INTO dup_terms
      FROM (SELECT term, count(*) AS cnt FROM search_synonyms GROUP BY term HAVING count(*) > 1) d;
    IF dup_terms IS NOT NULL THEN
        RAISE EXCEPTION '[030] search_synonyms 存在重复 term：% —— 新形状 unique(term)（一词一概念）要求合并后重跑', dup_terms;
    END IF;

    -- 5) 约束补齐（老表可能只有 unique(term)，也可能一条都没有）
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
          JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
         WHERE i.indrelid = 'public.search_synonyms'::regclass
           AND i.indisunique AND i.indnkeyatts = 1 AND a.attname = 'term'
    ) THEN
        ALTER TABLE search_synonyms ADD CONSTRAINT search_synonyms_term_key UNIQUE (term);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.search_synonyms'::regclass
                     AND conname = 'search_synonyms_kind_chk') THEN
        ALTER TABLE search_synonyms ADD CONSTRAINT search_synonyms_kind_chk
            CHECK (kind IN ('synonym', 'hypernym', 'abbreviation', 'typo'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.search_synonyms'::regclass
                     AND conname = 'search_synonyms_weight_chk') THEN
        ALTER TABLE search_synonyms ADD CONSTRAINT search_synonyms_weight_chk
            CHECK (weight > 0 AND weight <= 1);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.search_synonyms'::regclass
                     AND conname = 'search_synonyms_term_not_blank') THEN
        ALTER TABLE search_synonyms ADD CONSTRAINT search_synonyms_term_not_blank
            CHECK (btrim(term) <> '');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.search_synonyms'::regclass
                     AND conname = 'search_synonyms_concept_not_blank') THEN
        ALTER TABLE search_synonyms ADD CONSTRAINT search_synonyms_concept_not_blank
            CHECK (btrim(concept) <> '');
    END IF;

    -- 6) 回填之后才能加 NOT NULL / 默认值（顺序不能反：先可空 → 回填 → SET NOT NULL）
    --
    --    ⚠ 默认值必须一起补：历史老表是人肉 `psql -f` 建的，`enabled` / `created_at`
    --    这些列**没有 DEFAULT**（本卡实测：只补 NOT NULL 不补默认值，紧接着的 030 种子
    --    `INSERT ... (term, concept, expand_as_query, weight, kind, source, note)` 没带
    --    enabled → 插进去就是 NULL → `NotNullViolation: null value in column "enabled"`，
    --    升级照样失败，而且报错看起来像「种子写错了」。补完之后升级结果与全新库等价。
    ALTER TABLE search_synonyms ALTER COLUMN expand_as_query SET DEFAULT true;
    ALTER TABLE search_synonyms ALTER COLUMN kind            SET DEFAULT 'synonym';
    ALTER TABLE search_synonyms ALTER COLUMN weight          SET DEFAULT 0.85;
    ALTER TABLE search_synonyms ALTER COLUMN source          SET DEFAULT 'manual';
    ALTER TABLE search_synonyms ALTER COLUMN enabled         SET DEFAULT true;
    ALTER TABLE search_synonyms ALTER COLUMN created_at      SET DEFAULT now();
    ALTER TABLE search_synonyms ALTER COLUMN concept SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN expand_as_query SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN kind SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN term SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN created_at SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN weight SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN source SET NOT NULL;
    ALTER TABLE search_synonyms ALTER COLUMN enabled SET NOT NULL;

    IF legacy_rows > 0 THEN
        RAISE NOTICE '[030] 老形状升级：% 行补 concept/expand_as_query/kind（canonical→concept；direction 原值留在 note）', legacy_rows;
    END IF;
    IF fixed_weight > 0 THEN
        RAISE NOTICE '[030] % 行 weight 超出 (0,1] 已归一到 0.85（原值记在 note）', fixed_weight;
    END IF;
END
$upg$;

-- 展开时要按 concept 取整簇。部分索引：只索引参与展开的行（表很小，代价可忽略，
-- 但语义上「禁用行不该出现在展开路径上」这件事由索引条件表达出来，比注释可靠）。
CREATE INDEX IF NOT EXISTS idx_search_synonyms_concept
    ON search_synonyms (concept) WHERE enabled;

COMMENT ON TABLE search_synonyms IS
    '检索同义词/概念簇（卡 t_18406740）。查询期在 panel/search.py 里展开：命中概念的 token → 组内 OR、组间仍 AND。表内容可随时增删，改完立刻生效（检索层不做进程内缓存）。unique(term) 从结构上禁止传递闭包。';

COMMENT ON COLUMN search_synonyms.concept IS
    '概念 id：同 concept 的行属于同一个簇。用 text 便于人读人改，也是以后接外部词林时的天然分组键。';
COMMENT ON COLUMN search_synonyms.expand_as_query IS
    '本词被查询时是否展开到整个概念。单向 = 只有「泛词」这行是 true（运镜 true / 摇镜 false）。';
COMMENT ON COLUMN search_synonyms.weight IS
    '该词作为被展开的同义词时的打分倍率（原词恒 1.0）。只影响排序，不影响召回。';
COMMENT ON COLUMN search_synonyms.kind IS
    'synonym / hypernym / abbreviation / typo。hypernym 不进组内 OR（防组爆炸）。';
COMMENT ON COLUMN search_synonyms.source IS
    '词条来源：manual（人工）/ cilin（同义词词林）/ wikidata / imported …，用于增量更新与回滚。';

-- ---------------------------------------------------------------------------
-- 种子词：**每个 term 都先在 f_search_text 上验过命中 > 0** 才准入库
-- （证据：var/evidence/t_syn_ngram/probe_env.out，2026-10-29 实测）。
-- 命中 0 的词不进种子 —— 它们只会让「同簇 total 互等」这条不变量变成噪声。
--
--   雨簇   雨 1210 / 下雨 45 / 雨天 238 / 暴雨 33 / 雨夜 175 / 雨中 166 / 雨点 17
--   夜簇   夜景 1226 / 夜晚 1949 / 深夜 183 / 夜间 917 / 夜幕 288
--   城簇   城市 5682 / 都市 226 / 街头 1260        （「街景」是受控值 place=street，不入簇）
--   人簇   人物 8263 / 人像 218 / 主角 897 / 路人 517
--   运镜   运镜 39（expand_as_query=true）/ 摇镜 2 / 推镜 1 / 镜头运动 4（false）
--          —— 单向簇的活例子：敲「运镜」要能找到摇/推/镜头运动；敲「摇镜」就只搜摇镜
--             （「跟拍」是受控值 camera=tracking，同理不入簇）。
--
-- 簇成员**不能是受控值**：受控词走「词表别名」那条路、不参与同义展开，
-- 混进来会让「簇内 total 互等」对那个成员失效。单测
-- `TestNgramIndexStructure::test_cluster_members_are_not_controlled_values` 钉住。
-- ---------------------------------------------------------------------------
INSERT INTO search_synonyms (term, concept, expand_as_query, weight, kind, source, note) VALUES
    ('雨',   'rain', true, 0.85, 'synonym', 'manual', '雨簇（用户最自然的一句「下雨」只召回 45 条，就是本卡要修的）'),
    ('下雨', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),
    ('雨天', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),
    ('暴雨', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),
    ('雨夜', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),
    ('雨中', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),
    ('雨点', 'rain', true, 0.85, 'synonym', 'manual', '雨簇'),

    ('夜景', 'night', true, 0.85, 'synonym', 'manual', '夜簇'),
    ('夜晚', 'night', true, 0.85, 'synonym', 'manual', '夜簇'),
    ('深夜', 'night', true, 0.85, 'synonym', 'manual', '夜簇'),
    ('夜间', 'night', true, 0.85, 'synonym', 'manual', '夜簇'),
    ('夜幕', 'night', true, 0.85, 'synonym', 'manual', '夜簇'),

    ('城市', 'city', true, 0.85, 'synonym', 'manual', '城簇'),
    ('都市', 'city', true, 0.85, 'synonym', 'manual', '城簇'),
    ('街头', 'city', true, 0.85, 'synonym', 'manual', '城簇'),

    ('人物', 'people', true, 0.85, 'synonym', 'manual', '人簇'),
    ('人像', 'people', true, 0.85, 'synonym', 'manual', '人簇'),
    ('主角', 'people', true, 0.85, 'synonym', 'manual', '人簇'),
    ('路人', 'people', true, 0.85, 'synonym', 'manual', '人簇'),

    ('运镜',     'camera_move', true,  0.85, 'synonym', 'manual', '单向簇的泛词：敲运镜 → 连摇镜/推镜/镜头运动一起搜'),
    ('摇镜',     'camera_move', false, 0.85, 'synonym', 'manual', '单向簇的具体词：敲摇镜就只搜摇镜（不反向带上运镜）'),
    ('推镜',     'camera_move', false, 0.85, 'synonym', 'manual', '单向簇的具体词'),
    ('镜头运动', 'camera_move', false, 0.85, 'synonym', 'manual', '单向簇的具体词')
ON CONFLICT (term) DO NOTHING;

COMMIT;
