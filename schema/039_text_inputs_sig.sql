-- ============================================================================
-- 039_text_inputs_sig.sql — 文本向量的输入水位要覆盖 `build_text` 的全部输入（卡 t_ed02d7cf）
--
-- 要解决什么（父卡 t_51643917 结案时主动声明的缺口，不是新事故）
-- --------------------------------------------------------------------
-- `panel/embedding.py::build_text` 消费 8 类输入：
--   prompt_image_tpl + f_shot_scale / f_camera / f_mood_primary / f_direction /
--   f_subject_class / f_subject_subclass + dominant_hex / key_hex。
-- 038 的文本向量水位 `shot_embeddings.src_key = <tpl_inputs_sig>@<run_fp>`，而 037 的
-- `tpl_inputs_sig` 只覆盖 `prompt_template.build_prompts()` 的**渲染**输入
-- （shot_scale / camera / mood_primary / color_tone / 亮度 / 饱和 / 四色列 / 时长）。
-- `f_direction` / `f_subject_class` / `f_subject_subclass` 不在其中。
-- ⇒ 只回填这三列（不动其它 tags 键、不动字典）时：`tpl_inputs_sig` 不变、`prompt_*_tpl`
--    也不变（它们本来就不进模板渲染）⇒ 文本向量**静默过期**，037 与 038 都看不见。
--    与 037/038 连着修的是同一类事故，只是维度不同。
--
-- 本迁移：给 `shots` 加一条**文本载荷专用**的输入指纹
-- ----------------------------------------------------
--   `text_inputs_sig` GENERATED ALWAYS AS (
--        md5( 037 的 11 项底料 ‖ chr(31) ‖ tags->>'direction'
--                                   ‖ chr(31) ‖ tags->>'subject_class'
--                                   ‖ chr(31) ‖ tags->>'subject_subclass') ) STORED
--   `shot_embeddings.src_key` 的期望值随之改成 `text_inputs_sig || '@' || run_fp`
--   （代码侧 `panel/embedding.py`，与 038 的 `src_key` 列本身一字不动）。
--
-- 为什么是「另建一条列」而不是把这三键并进 037 的 `tpl_inputs_sig`（路线 1，已实测否掉）
-- ------------------------------------------------------------------------------------
-- 并进 037 会改变 **tpl 的失效语义**：tpl 根本不消费这三列，`tpl_inputs_sig` 一变，
-- 全库 `tpl_rendered_key` 立刻失配 ⇒ 触发一次毫无意义的 tpl 全量重刷。
-- 克隆库（生产形状 174,671 行 / 1,187 MB）实测：
--   * 路线 1：DROP 0.05 s + 按新口径 re-ADD **54.2 s**（持 ACCESS EXCLUSIVE），
--     且**174,671 行 tpl 全部判待重刷**；
--   * 路线 2（本文件）：ADD COLUMN **52.6 s**（同样一次重写），tpl 行一行不动。
-- 两条路线的重写代价相同，但路线 1 多付一次无意义全量重刷 + 语义错位 ⇒ 选 2。
--
-- 为什么不做成「谓词里内联算 md5」（路线 3，也实测否掉）
-- ----------------------------------------------------
-- 内联版零 DDL，但每次水位查询都要顺扫 174k 行现算 md5：克隆库实测
-- **1194 ms vs 113 ms（10.5×，`--status` 每次多 1 s 级开销）**，而且水位定义会从「PG 算的
-- 物理事实」退回「代码里的一个 SQL 片段」—— ad-hoc SQL 审计（「这一行文本输入和向量当初
-- 算的那份是不是一份」）就没法只靠库完成。037 选生成列的那套理由在这里一条都没变。
--
-- 为什么要重写 037 那 11 项底料（不能直接 `tpl_inputs_sig || …`）
-- --------------------------------------------------------------
-- 克隆库当场验过（不是转述文档）：
--     ERROR: cannot use generated column "b" in column generation expression
-- 生成列**不能引用另一根生成列**。所以本表达式只有两条路：重写底料，或让 039 依赖 037 的
-- 值而无法用生成列。选重写底料，并把「重写」这件事钉进测试：
-- `tests/test_text_inputs_sig_t_ed02d7cf.py::TestSignatureParity` 从 `pg_get_expr` 读出本
-- 表达式，与 037 的表达式做**集合比对**（tags 键集 == 037 键集 ∪ 三键；引用列集 == 037 的
-- 引用列集）。以后谁给 `build_prompts` 加了输入却只改 037、或给 `build_text` 加了字段却
-- 只改 Python，当场红 —— 不必等下一次静默过期在数据里发现。
--
-- 代价与上线方式（实测，不是估计）
-- ------------------------------
-- `ADD COLUMN … STORED` 必须重写全表并持 **ACCESS EXCLUSIVE ≈ 52.6 s**（174,671 行，
-- 含 shots 上全部索引重建；顺带回收了 135 MB 膨胀）。这**不是** 037 注释里那个「~2.6 s」
-- （那是 029 时代、表还没挂 ngram GIN 等索引时的数）。⇒ 生产应用必须落在人值守的维护窗口：
-- 停面板 → `scripts/migrate.py`（038 + 039 同批）→ 起面板 → `--status` 复验。
-- `SET LOCAL lock_timeout='5s'`：拿不到 ACCESS EXCLUSIVE 就整体回滚由 migrate.py 退避重试，
-- 绝不把 DDL 排在锁队列里把后面的面板查询一起堵死（与 029/037 同一写法）。
-- 幂等重放实测 0.05 s（`IF NOT EXISTS` ⇒ 不重写）。
--
-- 语义边界
-- --------
-- * 本列是**文本向量**的水位，不是 tpl 的水位：`tpl_rendered_key` 仍按 `tpl_inputs_sig` 比，
--   `pending_rows` 的「tpl 已刷新」闸一字不动（改这三键不会让任何一行 tpl 变旧）。
-- * 覆盖集是 `build_text` 输入的超集（含 color_tone / 亮度 / 饱和 / 色相桶 / 时长，它们只通过
--   `prompt_image_tpl` 间接进入载荷）。超集只会多判待重算（幂等重刷），不会少判。
-- * image 向量与文本水位无关，`src_key` 仍恒 NULL。
--
-- 幂等：ADD COLUMN IF NOT EXISTS。依赖：037（tpl_inputs_sig，表达式底料同源）、001（shots）。
-- 回滚：schema/rollback/999_rollback_039.sql（DROP COLUMN + 删账本行；生成列无独立信息，
--       正本仍是 tags ⇒ 零数据损失；回滚须同时回退代码，否则期望键引用不存在的列会直接报错）。
-- ============================================================================
BEGIN;

-- 拿不到 ACCESS EXCLUSIVE 就整体回滚（migrate.py 会退避重试），
-- 绝不把 DDL 排在锁队列里把后面的面板查询一起堵死。（与 029 / 037 同一写法）
SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS text_inputs_sig text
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
                -- ↑ 以上 11 项与 037 的 tpl_inputs_sig 表达式**逐字同源**（生成列不能引用
                --   生成列 ⇒ 只能重写底料；TestSignatureParity 守住两边不许漂）
                || coalesce(tags ->> 'direction',        '') || chr(31)
                || coalesce(tags ->> 'subject_class',    '') || chr(31)
                || coalesce(tags ->> 'subject_subclass', '')
            )
        ) STORED;

COMMENT ON COLUMN shots.text_inputs_sig IS
    '文本向量载荷的**当前**输入指纹（生成列，PG 自动重算）。'
    '覆盖集 = panel/embedding.py::TEXT_PAYLOAD_TAG_FIELDS ∪ 037 的渲染输入（底料重写形态）。'
    '与 shot_embeddings.src_key 的 sig 段不等 ⇒ 该行文本向量过期，必须重算（卡 t_ed02d7cf）。'
    '注意它比 tpl_inputs_sig 多 direction/subject_class/subject_subclass，改这三键**不该**让 tpl 变旧。';

-- 038 给 src_key 写的列注释当时说 sig 段是 `tpl_inputs_sig`，从 039 起不再是 ——
-- 列注释是「库自己说的话」，不跟着改就又是一处会说谎的水位文档。
-- 用 DO 块保护：039 单独应用到还没跑 038 的库上时不该炸（排序上 038 在前，但幂等重放要稳）。
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'shot_embeddings'
                  AND column_name = 'src_key') THEN
        EXECUTE 'COMMENT ON COLUMN shot_embeddings.src_key IS '
             || quote_literal(
                    '文本向量写入时的期望输入键 `<text_inputs_sig>@<run_fp>`（039 起；'
                    '038 时代是 tpl_inputs_sig，卡 t_ed02d7cf 换的）。'
                    'NULL = 038 之前的存量向量，无输入水位可证明 ⇒ 一律判待重算。'
                    'image 向量恒 NULL。与 shots.text_inputs_sig 的 sig 段不等 ⇒ 该行文本向量过期。');
    END IF;
END $$;

COMMIT;
