-- 999_rollback_045.sql — 回滚 045_text_inputs_sig_v3（卡 t_af2aa9a1）
--
-- 撤掉「内容字段进文本水位」这层。生成列里没有独立信息（正本仍是 `tags`）⇒
-- DROP COLUMN 零数据损失；`shot_embeddings.src_key` 的存量值原样留着（它们只是再也
-- 比不出「描述改没改」，退回 039 的 14 项口径）。
--
-- **必须同时回退代码**（`panel/embedding.py` 的 `TEXT_PAYLOAD_CONTENT_FIELDS` 与
-- `build_text`）：否则载荷吃 subject/description/frame 而水位不覆盖 ⇒ 静默过期复发。
--
-- 账本行必须一并删掉：`scripts/migrate.py` 对**已记录**的迁移直接跳过，只删列不删账本 ⇒
-- 回滚后永远不会把 045 重新补上。
--
-- 注意：回滚后 `text_inputs_sig` 列**不存在**（045 是 DROP+ADD，没有「旧版本」可还原）。
-- 若要从 045 退回 039 的表达式，跑完本文件后再执行一遍 `schema/039_text_inputs_sig.sql`
-- 的 ALTER 段（它是 `ADD COLUMN IF NOT EXISTS`，列不在就会按 039 的表达式重建）。
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shots
    DROP COLUMN IF EXISTS text_inputs_sig;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '045_text_inputs_sig_v3';
    END IF;
END $$;

COMMIT;
