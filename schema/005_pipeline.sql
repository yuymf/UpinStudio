-- 005_pipeline.sql — 流水线状态机扩展
--
-- 背景：`batch_ingest.py` 是串行的（download→ingest→scene 内联）。改成 A/B 两阶段流水线后，
-- Stage B（拆镜）需要「已认领但未完成」的中间态，否则多个拆镜 worker 会抢同一条 item。
-- 只加一个状态值，不改任何既有语义：
--
--   pending → downloading → downloaded → ingested → scening → scenes_done
--
-- 幂等：可重复执行。

BEGIN;

ALTER TABLE batch_job_items DROP CONSTRAINT IF EXISTS batch_job_items_status_chk;
ALTER TABLE batch_job_items ADD CONSTRAINT batch_job_items_status_chk CHECK (
    status IN ('pending','downloading','downloaded','ingested','scening',
               'scenes_done','tagged','failed','skipped')
);

-- Stage A / B 的认领查询都按 (job_id, status) 过滤，已有 idx_batch_job_items_status，
-- 这里再补一个复合索引让 SKIP LOCKED 的子查询走索引扫描。
CREATE INDEX IF NOT EXISTS idx_batch_job_items_job_status
    ON batch_job_items (job_id, status, id);

COMMENT ON COLUMN batch_job_items.status IS
    'pending→downloading→downloaded→ingested→scening→scenes_done→tagged；failed 可重试（retry_count<max_retries）；skipped=已存在/重复/质检拒绝';

COMMIT;
