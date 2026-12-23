-- ============================================================================
-- 037_tpl_inputs_watermark.sql — 「输入变过 → tpl 必须重算」的**库层**水位（卡 t_ac759aac）
--
-- 要解决什么（实测，不是推测）
-- ----------------------------
-- `camera` 运动学标签在 2026-10-30 00:23 全量回填完之后，存量 `prompt_video_tpl` 里
-- 仍然有 **68,353 行**（有 camera 标签 173,566 － 已含 `[Camera]` 行 105,213）是回填之前
-- 渲染的旧文本。原因不是脚本漏跑，而是**水位选错了口径**：
-- `prompt_tpl_version` 记的是「模板版本」，回填标签一个字都不改模板 ⇒ 它推不动，
-- 也就永远表示不了「这一行的输入变过」。
-- `scripts/fill_prompt_templates.py` 的唯一判据 `prompt_tpl_version IS DISTINCT FROM <ver>`
-- 因此只捞到 1,712 行（从没渲染过的那些），剩下 6.6 万行看起来「已刷过」而实际是旧的。
--
-- 本迁移把口径换成**行级输入指纹**
-- --------------------------------
--   `tpl_inputs_sig`  GENERATED ALWAYS ... STORED —— **当前**渲染输入指纹。
--       表达式只覆盖 `panel/prompt_template.py::build_prompts()` 真正消费的列/键
--       （景别/运镜/情绪/色调 + 亮度/饱和 + 四个色列 + 时长），由 PostgreSQL 在每次
--       INSERT/UPDATE 自动重算 —— 不是靠人记得跑脚本，也不是靠 trigger 可能被漏建。
--       ⇒ 「标签变了就必须重算」是**物理事实**：tags 一改，这一列就跟着变。
--   `tpl_rendered_key` text —— 渲染**当时**写进去的 `sig@run_fp`。NULL = 从没按新水位
--       渲染过。旧不旧是一条纯 SQL 谓词（不需要把每行拉到 Python 里比）：
--
--         WHERE tpl_inputs_sig IS NULL
--            OR tpl_rendered_key IS DISTINCT FROM (tpl_inputs_sig || '@' || :run_fp)
--
--       三段各自负责一类失效：① 从没算过 ② 本行输入变了 ③ 字典措辞/拼装代码变了
--       （`run_fp` 由 `prompt_template.render_fingerprint()` 现算：模板版本 +
--        `prompt_template.py` 源码 sha256 + 字典全行全列 sha256）。
--   `tpl_rendered_at` timestamptz —— 渲染时刻。用来回答「这行的 tpl 是哪一刻的」，
--       验收里「回填之后重算过」就靠它证明（不必再靠 LIKE 猜）。
--
-- 为什么用生成列而不是 trigger（POC 过，不是偏好）
-- ------------------------------------------------
-- trigger 版能省掉表重写，但「失效」这件事就变成**依赖 trigger 存在且写对**：漏建、
-- 被别的迁移 DROP 掉、或者以后有人在批量脚本里绕过它，水位都会静默说谎 —— 而这次要修
-- 的正是「水位说谎」。生成列是声明式的：值就是表达式的结果，PG 不可能忘记重算。
-- 代价是 `ADD COLUMN ... STORED` 必须重写全表并持 ACCESS EXCLUSIVE（同 029 的实测口径：
-- 172,959 行的同构克隆表 4 条生成列 ~2.6 s，本文件只有 1 条）。缓解：
--   * `SET LOCAL lock_timeout`（拿不到锁就整体回滚，由 migrate.py 退避重试，绝不排锁队）；
--   * 生产实测耗时记进 var/evidence/t_ac759aac/（本卡的结案证据里有时钟数）。
--
-- 为什么 `md5` 而不是 `sha256`：这是**失效判据**不是安全原语，md5 是 core 内置、
-- 32 字符定长、不需要 pgcrypto（`digest()` 在没装扩展的库里直接报错，Lite 版就没有）。
-- 分隔符用 `chr(31)`（US）而不是 `'|'`：值里出现竖线时 `a|b` 与 `ab` 会撞指纹。
-- NULL 用两个哨兵：文本键 `coalesce(...,'')`（缺失与空串在 `build_prompts` 里走同一分支，
-- 不该造成失效），数值列 `coalesce(...,'~')`（NULL 与 0 的渲染**不同**：`_sat_word(None)`
-- 直接少一行，必须能区分）。
--
-- 不加索引：待刷集合的谓词是「两列表达式比较」，任何 B-tree 都吃不到，只能顺扫
-- `shots`（刷新脚本本来就要把每行读出来渲染）。凭空建一个只服务 `IS NULL` 计数的
-- 部分索引，等于给 174,671 行的热表再加一份写放大。
--
-- 为什么表达式里写 `(end_sec - start_sec)` 而不是 `dur_sec`、写 `shot_hue_bucket(...)`
-- 而不是 `hue_bucket`：**PostgreSQL 禁止生成列引用另一根生成列**，而 `dur_sec` /
-- `hue_bucket` / `key_hue_bucket` 自己都是 STORED 生成列（001 与 027 建的）。所以指纹
-- 取它们的**正本底料**：同一行里派生列就是这些底料的函数，语义等价，只是多算了两个函数。
-- 这层「Python 声明的渲染输入 → SQL 里的底料」映射不靠自觉：
-- `tests/test_tpl_watermark_t_ac759aac.py::test_signature_covers_exactly_the_render_inputs`
-- 从库里读出表达式、抽出它引用的列与 tags 键，与 `prompt_template.INPUT_TAG_KEYS` /
-- `INPUT_COLUMNS` / `INPUT_COLUMN_PROJECTIONS` 做**集合全等**并逐个核对投影子句在位，
-- 任一边先动（加了输入列却没进指纹，或指纹多算了没被渲染消费的列）当场红。
--
-- 幂等：ADD COLUMN IF NOT EXISTS ×3。依赖：024（tpl 三列）、001（shots）。
-- 回滚：schema/rollback/999_rollback_037.sql（DROP COLUMN 三根；生成列无独立信息，
--        tags 仍是正本 ⇒ 零数据损失）。
-- ============================================================================
BEGIN;

-- 拿不到 ACCESS EXCLUSIVE 就整体回滚（migrate.py 会退避重试），
-- 绝不把 DDL 排在锁队列里把后面的面板查询一起堵死。（与 029 同一写法）
SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS tpl_inputs_sig text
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
                || coalesce((end_sec - start_sec)::text, '~')
            )
        ) STORED,
    ADD COLUMN IF NOT EXISTS tpl_rendered_key text,
    ADD COLUMN IF NOT EXISTS tpl_rendered_at  timestamptz;

COMMENT ON COLUMN shots.tpl_inputs_sig IS
    '渲染输入的**当前**指纹（生成列，PG 自动重算）。覆盖集 = panel/prompt_template.py::INPUT_FIELDS。'
    '与 tpl_rendered_key 不等 ⇒ 存量 prompt_*_tpl 是旧的，必须重算（卡 t_ac759aac）。';
COMMENT ON COLUMN shots.tpl_rendered_key IS
    '渲染当时写入的 `tpl_inputs_sig@run_fp`（run_fp = 模板版本+源码sha+字典sha）。'
    'NULL = 从没按 037 水位渲染过。它是失效判据，不是内容。';
COMMENT ON COLUMN shots.tpl_rendered_at IS
    '上一次渲染 prompt_*_tpl 的时刻（scripts/fill_prompt_templates.py 写）。';

COMMIT;
