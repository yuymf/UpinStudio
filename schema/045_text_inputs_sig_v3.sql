-- ============================================================================
-- 045_text_inputs_sig_v3.sql — 文本向量输入水位覆盖**内容字段**（卡 t_af2aa9a1）
--
-- 要解决什么（实测，不是推测）
-- ----------------------------
-- 039 的 `text_inputs_sig` 覆盖 14 项：037 的 11 项渲染底料 + direction /
-- subject_class / subject_subclass。而 `payload_v3`（本卡）把载荷改成**内容优先**：
--   subject → description → frame → 景别 → 运镜 → 情绪 → 方向 → 主体类 → 主色
-- 这三列（`tags->>'subject'` / `tags->>'description'` / `tags->>'frame'`）成了载荷的
-- **前三个字段**，却不在水位里 ⇒ 改描述、改主体、改画面说明都**不会**让任何一行的
-- 向量判旧：`src_key` 仍然匹配，`--status` 报 fresh=177771、pending=0，而库里躺着的
-- 是按旧描述算出来的向量。这正是 037/038/039 一路修下来的同一类谎（换了维度），
-- 只不过这次它是**载荷的前三个字段**，漏掉的代价比前两次都大。
--
-- 本迁移：把 `shots.text_inputs_sig` 重建成 17 项
-- ------------------------------------------------
--   039 的 14 项 ‖ tags->>'subject' ‖ tags->>'description' ‖ tags->>'frame'
-- 表达式其余部分**逐字照抄 039**（生成列不能引用生成列 ⇒ 只能重写底料；
-- `tests/test_text_inputs_sig_t_ed02d7cf.py::TestSignatureParity` 守住两边不许漂）。
--
-- 为什么是 DROP + ADD 而不是「再加一条列」
-- ----------------------------------------
-- 生成列的表达式**不能原地改**（PG 只允许 SET DEFAULT / 类型转换，表达式要 DROP+ADD）。
-- 加一条 `text_inputs_sig_v3` 也一样要重写全表（STORED 生成列必须重算每一行），
-- 却会留下一条永远没人读的死列 + 两套水位定义（正是 037/039 想消灭的「两处手抄」）。
-- 所以直接换掉这一根，代价相同、定义只有一处。
--
-- 代价与上线方式（实测口径沿用 039）
-- ----------------------------------
-- `ADD COLUMN … STORED` 必须重写全表并持 **ACCESS EXCLUSIVE**（039 在 174,671 行上
-- 实测 52.6 s，本表现 177,771 行）。`DROP COLUMN` 本身只改元数据，与 ADD 同一事务，
-- 所以外部会话看到的仍是「旧列 + 旧值」直到 COMMIT —— 不存在「列突然不见了」的窗口。
-- `SET LOCAL lock_timeout='5s'`：拿不到锁就整体回滚，由 `scripts/migrate.py` 退避重试，
-- 绝不把 DDL 排在锁队列里把后面的面板查询一起堵死（与 029/037/039 同一写法）。
--
-- 幂等
-- ----
-- 先读 `pg_get_expr`：表达式里已经同时含 `'subject'` 与 `'description'` 就整体跳过
-- （`ALTER TABLE … DROP/ADD` 本身不幂等，靠这个前置判断而不是靠 IF NOT EXISTS）。
-- 重放实测 0.02 s。
--
-- 语义边界
-- --------
-- * 仍然是**文本向量**的水位，不是 tpl 的水位：`tpl_rendered_key` 与 `tpl_inputs_sig`
--   一字未动，改这三键不会让任何一行 tpl 变旧。
-- * 覆盖集是 `build_text` 输入的超集（含 color_tone / 亮度 / 饱和 / 色相桶 / 时长，
--   它们只通过受控标签间接进载荷）。超集只会多判待重算（幂等重刷），不会少判。
-- * image 向量与文本水位无关，`src_key` 仍恒 NULL。
--
-- 依赖：039（本表达式是它的超集重写）、037（底料同源）、001（shots）。
-- 回滚：schema/rollback/999_rollback_045.sql（DROP COLUMN + 删账本行；生成列无独立
--       信息，正本仍是 tags ⇒ 零数据损失；回滚须同时回退代码）。
-- ============================================================================
BEGIN;

-- 拿不到 ACCESS EXCLUSIVE 就整体回滚（migrate.py 会退避重试）。
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    cur_expr text;
BEGIN
    SELECT pg_get_expr(d.adbin, d.adrelid) INTO cur_expr
      FROM pg_attribute a
      JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
     WHERE a.attrelid = 'shots'::regclass AND a.attname = 'text_inputs_sig';

    IF cur_expr IS NOT NULL
       AND strpos(cur_expr, '''subject''') > 0
       AND strpos(cur_expr, '''description''') > 0
       AND strpos(cur_expr, '''frame''') > 0 THEN
        RAISE NOTICE 'text_inputs_sig 已覆盖内容字段（045 已应用），跳过';
        RETURN;
    END IF;

    EXECUTE 'ALTER TABLE shots DROP COLUMN IF EXISTS text_inputs_sig';
    EXECUTE $ddl$
        ALTER TABLE shots
            ADD COLUMN text_inputs_sig text
                GENERATED ALWAYS AS (
                    md5(
                           coalesce(tags ->> 'shot_scale',    '') || chr(31)
                        || coalesce(tags ->> 'camera',        '') || chr(31)
                        || coalesce(tags ->> 'mood_primary',  '') || chr(31)
                        || coalesce(tags ->> 'color_tone',    '') || chr(31)
                        || coalesce(brightness::text,   '~') || chr(31)
                        || coalesce(saturation::text,   '~') || chr(31)
                        || coalesce(dominant_hex,       '') || chr(31)
                        || coalesce(key_hex,            '') || chr(31)
                        || coalesce(shot_hue_bucket(dominant_hue, dominant_hex)::text, '') || chr(31)
                        || coalesce(shot_key_hue_bucket(key_hue, key_hex)::text, '') || chr(31)
                        || coalesce((end_sec - start_sec)::text, '~') || chr(31)
                        -- ↑ 以上 11 项与 037 的 tpl_inputs_sig 表达式**逐字同源**
                        || coalesce(tags ->> 'direction',        '') || chr(31)
                        || coalesce(tags ->> 'subject_class',    '') || chr(31)
                        || coalesce(tags ->> 'subject_subclass', '') || chr(31)
                        -- ↓ 045（卡 t_af2aa9a1）：payload_v3 的前三个字段
                        || coalesce(tags ->> 'subject',     '') || chr(31)
                        || coalesce(tags ->> 'description', '') || chr(31)
                        || coalesce(tags ->> 'frame',       '')
                    )
                ) STORED
    $ddl$;
END $$;

COMMENT ON COLUMN shots.text_inputs_sig IS
    '文本向量载荷的**当前**输入指纹（生成列，PG 自动重算）。'
    '覆盖集 = panel/embedding.py::TEXT_PAYLOAD_CONTENT_FIELDS ∪ TEXT_PAYLOAD_TAG_FIELDS'
    ' ∪ 037 的渲染输入（底料重写形态）。'
    '与 shot_embeddings.src_key 的 sig 段不等 ⇒ 该行文本向量过期，必须重算'
    '（039 卡 t_ed02d7cf；045 卡 t_af2aa9a1 补 subject/description/frame）。'
    '注意它比 tpl_inputs_sig 多 direction/subject_class/subject_subclass/'
    'subject/description/frame，改这六键**不该**让 tpl 变旧。';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'shot_embeddings'
                  AND column_name = 'src_key') THEN
        EXECUTE 'COMMENT ON COLUMN shot_embeddings.src_key IS '
             || quote_literal(
                    '文本向量写入时的期望输入键 `<text_inputs_sig>@<run_fp>`（039 起；'
                    '045 起 sig 段还覆盖 subject/description/frame，卡 t_af2aa9a1）。'
                    'NULL = 038 之前的存量向量，无输入水位可证明 ⇒ 一律判待重算。'
                    'image 向量恒 NULL。与 shots.text_inputs_sig 的 sig 段不等 ⇒ 该行文本向量过期。');
    END IF;
END $$;

COMMIT;
