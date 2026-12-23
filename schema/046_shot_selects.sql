-- ============================================================================
-- 046_shot_selects.sql — owned 镜头 Selects 的时间序列 in/out（卡 t_92d24a8e）
--
-- 两态（四列要么全按状态写，要么从未跑，禁止半写）：
--   * 可用窗口：in/out/score/reason 全有值，窗口落在 [start_sec, end_sec] 内，
--     时长 3–12s；reason='b-roll' 时允许 0 < 时长 <= 3s。
--   * skip：in/out 为 NULL，score <= 0.15，reason 以 skip- 开头。
-- 四列都不是生成列；重拆后必须重算（不许继承旧时间轴切点）。
--
-- 依赖：001（shots）；幂等：ADD COLUMN IF NOT EXISTS / DROP CONSTRAINT IF EXISTS。
-- ============================================================================
BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE shots ADD COLUMN IF NOT EXISTS select_in_sec    numeric(10,3);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS select_out_sec   numeric(10,3);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS select_score     numeric(6,4);
ALTER TABLE shots ADD COLUMN IF NOT EXISTS select_reason    text;

ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_select_window_chk;
ALTER TABLE shots ADD CONSTRAINT shots_select_window_chk
-- 四列要么「可用窗口」要么「skip」，禁止半写；COALESCE 不作为判据，NULL 语义逐项写明。
CHECK (
  (select_in_sec IS NULL AND select_out_sec IS NULL
     AND select_score IS NULL AND select_reason IS NULL)          -- 从未跑
  OR (select_in_sec IS NULL AND select_out_sec IS NULL
     AND select_score IS NOT NULL AND select_score <= 0.15
     AND select_reason LIKE 'skip-%')                              -- skip
  OR (select_in_sec IS NOT NULL AND select_out_sec IS NOT NULL
     AND select_score IS NOT NULL AND select_reason IS NOT NULL
     AND select_in_sec < select_out_sec
     AND select_in_sec >= start_sec AND select_out_sec <= end_sec
     AND (
          (select_out_sec - select_in_sec) BETWEEN 3 AND 12
       OR (select_reason = 'b-roll'
           AND (select_out_sec - select_in_sec) > 0
           AND (select_out_sec - select_in_sec) <= 3)
     ))
) NOT VALID;

ALTER TABLE shots VALIDATE CONSTRAINT shots_select_window_chk;

COMMENT ON COLUMN shots.select_in_sec IS
    '可用窗口入点（资产时间轴秒）；skip 时必须为 NULL。由 select_shots 的三条时间序列算出。';
COMMENT ON COLUMN shots.select_out_sec IS
    '可用窗口出点（资产时间轴秒）；skip 时必须为 NULL，且必须 <= shots.end_sec。';
COMMENT ON COLUMN shots.select_score IS
    '窗口质量分 0..1；skip 态有值且 <= 0.15（缺省 0.05）。';
COMMENT ON COLUMN shots.select_reason IS
    'plateau / b-roll / skip-blurry / skip-silent / skip-unstable / skip-talking 之一。';

COMMIT;
