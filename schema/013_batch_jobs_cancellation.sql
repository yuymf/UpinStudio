-- 013_batch_jobs_cancellation.sql — 允许 batch_jobs 的 status 包含 'cancelled' 终态

BEGIN;

ALTER TABLE batch_jobs DROP CONSTRAINT IF EXISTS batch_jobs_status_chk;
ALTER TABLE batch_jobs ADD CONSTRAINT batch_jobs_status_chk 
    CHECK (status = ANY (ARRAY['running'::text, 'done'::text, 'partially_done'::text, 'failed'::text, 'cancelled'::text]));

COMMIT;
