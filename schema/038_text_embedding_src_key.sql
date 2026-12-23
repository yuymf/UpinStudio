-- ============================================================================
-- 038_text_embedding_src_key.sql — 文本向量的**输入水位**（卡 t_51643917）
--
-- 要解决什么（实测，不是推测）
-- ----------------------------
-- 037 把「tpl 输入变过 → prompt_*_tpl 必须重算」做成了库层物理事实，
-- 但文本向量的候选集谓词（panel/embedding.py::_pending_where）当时只查
-- **「行在不在」**（anti-join 只看 `(shot_id, kind, model)`）。它表示不了「输入变过」：
-- tpl 文本换了、`shot_embeddings(kind='text')` 仍是按旧文本算的，
-- 而且库里没有任何一列能回答「这条向量是哪一份输入算出来的」。
-- ⇒ 下次再回填别的维度（subject_class 之类）或字典改措辞，文本向量会再次静默过期，
--    与 037 修掉的那次事故同构，只是层级更靠后。
--
-- 本迁移：给文本向量加一列 provenance
-- ------------------------------------
--   `src_key text` —— 写向量时**当时**的期望键：`<tpl_inputs_sig>@<run_fp>`
--     · tpl_inputs_sig = shots 的生成列（037），标签一改 PG 自己就变；
--     · run_fp = prompt_template.render_fingerprint()（模板版本 + 源码 sha + 字典 sha）。
--   失效判据因此是一条纯 SQL 谓词（不需要把行拉到 Python 里比）：
--
--     NOT EXISTS (SELECT 1 FROM shot_embeddings e
--                  WHERE e.shot_id = s.shot_id AND e.kind = 'text' AND e.model = :model
--                    AND e.src_key IS NOT DISTINCT FROM (s.tpl_inputs_sig || '@' || :run_fp))
--
--   三段各自负责一类失效：① 从没算过（无行）② 本行输入变了（sig 段不等）
--   ③ 字典/拼装代码变了（run_fp 段不等）。
--
-- 为什么可空、且**存量不补值**
-- ----------------------------
-- 038 之前写入的文本向量没有可证明的输入水位。给它填一个「当前」键等于撒谎：
-- 那些行是按旧 tpl 算的，盖上今天的水位章就再没人重算 —— 这正是本卡要修的「以旧充新」。
-- 可空 + `IS NOT DISTINCT FROM` 让 NULL 天然落进「待重算」，由水位（而不是 `--force`）
-- 证明哪些行必须重算。存量 400 条文本向量在 4 个 model 上各 100 条（2026-10-30 生产只读探针）。
--
-- 为什么 image 向量恒 NULL：image 的载荷是关键帧像素，判据是 `keyframe_path`，
-- 与文本输入水位无关。`_pending_where` 里 image 分支一字未动，src_key 也不写。
--
-- 不加索引：待重算谓词是「两表表达式比较」，任何 B-tree 都吃不到；
-- 而且当前数据量（文本向量数百条）顺扫 `shot_embeddings` 的代价可忽略。
-- 加索引只会在每次写入时多一份写放大，收益为零。
--
-- 幂等：ADD COLUMN IF NOT EXISTS。依赖：033（shot_embeddings）、037（tpl_inputs_sig）。
-- 回滚：schema/rollback/999_rollback_038.sql（DROP COLUMN 一根；纯 provenance，零数据损失，
--       代价是回滚后文本向量退回「行在不在」口径 = 再次静默过期，故回滚须同时回退代码）。
-- ============================================================================
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shot_embeddings
    ADD COLUMN IF NOT EXISTS src_key text;

COMMENT ON COLUMN shot_embeddings.src_key IS
    '文本向量写入时的期望输入键 `<tpl_inputs_sig>@<run_fp>`（卡 t_51643917）。'
    'NULL = 038 之前的存量向量，无输入水位可证明 ⇒ 一律判待重算。image 向量恒 NULL。'
    '与 shots.tpl_inputs_sig || ''@'' || <当前 run_fp> 不等 ⇒ 该行文本向量过期。';

COMMIT;
