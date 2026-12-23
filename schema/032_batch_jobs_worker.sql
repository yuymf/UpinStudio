-- ============================================================================
-- 032_batch_jobs_worker.sql — batch_jobs 从「面板 spawn 出来的作业」变成「有人认领的队列」
-- 卡：t_113f2dfb（控制面 queue 化）
--
-- 认领协议（schema/030 已建好 pending 态与认领索引）本身不需要改表；本迁移只补
-- 「谁在跑」与「它还活着吗」这两件面板必须能读、worker 必须能写的事实：
--
--   1. worker_id    —— 认领令牌。**同一 job 的写入必须带 `worker_id = 我` 守卫**，
--                      否则「retry 之后老 worker 又把终态改回去」这类幽灵写入无法拦。
--   2. heartbeat_at —— worker 每 N 秒写一次（用 DB 的 now()，不用 worker 本地时钟）。
--                      面板据此区分「任务卡了」和「worker 死了」；回收也只看这一列。
--   3. attempts     —— 被认领次数。毒任务（一跑就把 worker 搞挂）会反复变成僵尸行，
--                      超过上限直接判 failed，不再无限回收。
--
-- 幂等：可重复执行（ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS）。
-- ============================================================================
BEGIN;

ALTER TABLE batch_jobs ADD COLUMN IF NOT EXISTS worker_id text;

COMMENT ON COLUMN batch_jobs.worker_id IS
    '认领令牌：认领时写入 worker 实例 id；终态写入必须带 worker_id 守卫，防止过期 worker 覆盖新状态。';

ALTER TABLE batch_jobs ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz;

COMMENT ON COLUMN batch_jobs.heartbeat_at IS
    'worker 心跳时刻（DB now()）。status=running 且此列超时（默认 600s）→ 判定 worker 已死，回收成 pending。';

ALTER TABLE batch_jobs ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;

COMMENT ON COLUMN batch_jobs.attempts IS
    '被认领次数（含僵尸回收）。达到上限（默认 3）后回收直接判 failed，避免毒任务无限循环。';

-- 回收扫描只关心 running 行：部分索引让它与「按 id 查」的主键路径互不干扰。
CREATE INDEX IF NOT EXISTS idx_batch_jobs_running_heartbeat
    ON batch_jobs (heartbeat_at)
    WHERE status = 'running';

COMMIT;
