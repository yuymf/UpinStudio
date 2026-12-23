-- ============================================================================
-- 024_shot_prompt_templates.sql — 技法版 prompt 的落库列（卡 t_23ac7311）
--
-- 为什么不覆盖 `prompt_image` / `prompt_video`
-- --------------------------------------------
-- 那两列现在是 VLM 现写的通用句（142k 镜已填，占 82%）。它的价值是**画面内容描述**
-- ——"黑色背景下的红色天体"这种信息技法模板给不出来；技法模板给的是
-- 「景别 + 运镜 + 主色/光线 + 情绪」的确定性措辞。两者互补，不是替换关系：
-- 原句留作 fallback（也是对比"模型写的 vs 模板拼的"的基线），技法版另立列。
--
-- 三列
-- ----
--   prompt_image_tpl   text  技法版图片 prompt（[Framing]/[Light]/[Color]/[Mood]）
--   prompt_video_tpl   text  技法版视频 prompt（多出 [Camera]/[Duration]）
--   prompt_tpl_version text  生成它的模板版本（`tpl_v1`），刷新水位就看它
--
-- 为什么不加生成列：模板版是 `panel/prompt_template.py` 的纯函数产物，字典
-- (`cinematic_techniques`) 改一个字就会让所有行的值过期 —— 生成列只能在写入
-- `shots` 时算，做不到"字典变了跟着重算"。所以它是**可刷新的物化产物**，
-- 用 `scripts/fill_prompt_templates.py --refresh` 按版本重刷。
--
-- 代价：普通列 ADD COLUMN 在 PG11+ 是仅改元数据，不重写表。
--
-- 幂等：IF NOT EXISTS。依赖：001（shots）/ 023（cinematic_techniques）
-- 回滚：schema/rollback/999_rollback_024.sql
-- ============================================================================
BEGIN;

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS prompt_image_tpl   text,
    ADD COLUMN IF NOT EXISTS prompt_video_tpl   text,
    ADD COLUMN IF NOT EXISTS prompt_tpl_version text;

-- 按版本找"还没刷成当前模板"的行（刷新脚本的唯一水位判据）。
CREATE INDEX IF NOT EXISTS idx_shots_prompt_tpl_version
    ON shots (prompt_tpl_version);

COMMENT ON COLUMN shots.prompt_image_tpl IS
    '技法版图片 prompt（panel/prompt_template.py 产出；原 VLM 句仍在 prompt_image 里当 fallback）';
COMMENT ON COLUMN shots.prompt_video_tpl IS
    '技法版视频 prompt（含 [Camera]/[Duration] 行）';

COMMIT;
