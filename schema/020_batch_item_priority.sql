-- 020_batch_item_priority.sql — 导入队列「插队」：条目级下载优先级
--
-- 语义：下载/处理顺序 = `priority DESC, id ASC`。
--   priority = 0    → 默认顺序，与历史行为（纯 id ASC）完全一致，零行为变更；
--   priority = 100  → 面板点「插队」置顶，下一个被 worker 捞到的就是它（真实生效，
--                     worker 每取一条都重读本表，见 scripts/batch_ingest.py）。
--
-- 为什么在 batch_job_items 而不是 batch_jobs：每个导入任务都是独立的 systemd unit，
-- 任务之间没有等待队列（点提交就开跑），所以「插队」真正有意义的粒度是任务内的单条视频。
ALTER TABLE batch_job_items
    ADD COLUMN IF NOT EXISTS priority integer NOT NULL DEFAULT 0;

-- worker 取下一条的查询是 (job_id, status='pending') + ORDER BY priority DESC, id，
-- 这个索引让它变成 index scan 而不是每次全扫任务条目。
CREATE INDEX IF NOT EXISTS idx_batch_job_items_prio
    ON batch_job_items (job_id, status, priority DESC, id);

COMMENT ON COLUMN batch_job_items.priority IS
    '下载/处理优先级：数值越大越先处理；0 = 默认按 id 顺序。面板「插队」写 100，取消写 0。';
