-- ============================================================================
-- 030_local_import_queue.sql — 本地导入写进既有 batch_jobs 队列（卡 t_51818b68）
--
-- 背景：面板此前只有「B 站/YouTube 收录」入口，本地素材（拖拽上传 / 服务端目录扫描）
-- 完全没有落点。本迁移把 batch_jobs 补成**可被 worker 认领的队列**，不新建 job 表：
--
--   1. status 增加 'pending' —— 入队即 pending，worker 认领才 running。
--      历史 5 个状态（running/done/partially_done/failed/cancelled）全部保留，
--      历史行一个都不动（老 job 永远不会变成 pending，因此不会被新 worker 重跑）。
--   2. priority —— 队列级插队（条目级 priority 已在 schema/020）。
--      缺省 0，与历史行为一致：priority DESC, created_at ASC 退化成 created_at ASC。
--   3. created_at —— 排队顺序的真实依据。历史表只有 started_at（开跑时间），
--      拿它排「谁先入队」在并发下会错（同一秒入队的两条顺序不定）。
--      历史行回填为 started_at（老数据的「入队时刻」只能是它，别无更早信息）。
--   4. started_at 放宽为可空 —— pending 行还没开跑，写 now() 会污染耗时/ETA 口径。
--      worker 认领时自己写 now()。
--   5. 认领索引 —— 认领 SQL 是
--        SELECT id FROM batch_jobs WHERE status='pending'
--         ORDER BY priority DESC, created_at ASC, id ASC
--         FOR UPDATE SKIP LOCKED LIMIT 1
--      没有这个索引，每次认领都是一次全表扫 + 排序（表小的时候看不出来，
--      并发 worker 一起扫就是锁热点）。
--
-- 幂等：可重复执行（ADD COLUMN IF NOT EXISTS / DROP CONSTRAINT IF EXISTS）。
-- ============================================================================
BEGIN;

-- 1. status 白名单加 'pending'（先 DROP 再 ADD，重复执行安全）
ALTER TABLE batch_jobs DROP CONSTRAINT IF EXISTS batch_jobs_status_chk;
ALTER TABLE batch_jobs ADD CONSTRAINT batch_jobs_status_chk
    CHECK (status = ANY (ARRAY[
        'pending'::text,          -- 已入队、等 worker 认领（本地导入的初始态）
        'running'::text,
        'done'::text,
        'partially_done'::text,
        'failed'::text,
        'cancelled'::text
    ]));

-- 2. 队列级优先级
ALTER TABLE batch_jobs
    ADD COLUMN IF NOT EXISTS priority integer NOT NULL DEFAULT 0;

COMMENT ON COLUMN batch_jobs.priority IS
    '队列优先级：数值越大越先被 worker 认领；0 = 默认（按入队时间）。条目级插队见 batch_job_items.priority。';

-- 3. 入队时间（认领排序的第二键）
ALTER TABLE batch_jobs
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();

-- 历史行回填：老 job 的「入队时刻」只能是 started_at
UPDATE batch_jobs SET created_at = started_at
 WHERE created_at IS DISTINCT FROM started_at
   AND started_at IS NOT NULL;

COMMENT ON COLUMN batch_jobs.created_at IS
    '入队时刻。认领顺序 = priority DESC, created_at ASC；历史行回填自 started_at。';

-- 4. pending 行没有开始时间
ALTER TABLE batch_jobs ALTER COLUMN started_at DROP NOT NULL;

-- 5. 认领索引（部分索引：只索引 pending 行，入队/认领都是 O(log n)）
CREATE INDEX IF NOT EXISTS idx_batch_jobs_claim
    ON batch_jobs (priority DESC, created_at ASC, id ASC)
    WHERE status = 'pending';

COMMIT;
