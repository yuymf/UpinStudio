-- ============================================================================
-- 044_keyframe_missing_marker.sql — 关键帧缺失标记位（卡 t_203d84b1 第 1 条）
--
-- 病根（实测，不是推演）
-- ----------------------
-- image 向量的候选集只看 `keyframe_path IS NOT NULL AND <> ''`，而**列里有值不等于
-- 文件在盘上**。生产实测：asset 10 的 6 条 shot 指向
-- `/mnt/data/upinstudio/keyframes/10/{1..6}.jpg`，文件不存在（冷存资产
-- `storage_tier='remote'`，`local_path=''`）⇒ `embed_images()` 抛 FileNotFoundError
-- ⇒ worker 走 `except Exception` → `finish_job(..., 'failed')` + exit 1 ⇒ **整轮
-- 173,776 条一条没算完就死**；timer 每 2 分钟又建一条 job 再撞同一个文件。
--
-- 为什么不能只加 `os.path.exists()` 过滤
-- --------------------------------------
-- 过滤能救「整轮崩」，但那些行**永远留在候选集里**：每轮被捞出来、被过滤、被计数，
-- `--status` 的 pending 永远降不到 0、进度条永远到不了 100%，而用户看不出原因。
-- 反过来说，把 `keyframe_path` 置 NULL（运维当时的救火手法）会丢掉「这里本该有一张
-- 关键帧」这个事实 —— 文件回盘后没人知道要重算。
--
-- 本迁移：一个可空时间戳当「关键帧缺失」的物理事实
-- ------------------------------------------------
--   `keyframe_missing_at IS NULL`     —— 没探测过 / 探测过且在盘上（默认，绝大多数行）
--   `keyframe_missing_at IS NOT NULL` —— worker 亲测文件不存在，打点时刻
--
-- 三处消费：
--   1. `panel/embedding.py::_pending_where(image)` 追加 `s.keyframe_missing_at IS NULL`
--      ⇒ anti-join 不再把坏行当待算（进度与 `--status` 恢复诚实）；
--   2. worker 每轮开头 `recheck_missing_keyframes()` 只对**已打标**的行重新 stat
--      （集合极小、有界），文件回盘就清标记 ⇒ 自动重算，不需要人肉置 NULL；
--   3. `--status` / job summary 里的 `missing_keyframes` 让「为什么没算完」可见。
--
-- 不加索引：标记行是个位数量级，谓词又是「顺扫 shots 时顺带判断」；加索引只会在每次
-- 写入时多一份写放大，收益为零（与 038 不加索引同一个判断）。
--
-- 幂等：ADD COLUMN IF NOT EXISTS，重放安全。
-- ============================================================================

ALTER TABLE shots ADD COLUMN IF NOT EXISTS keyframe_missing_at timestamptz;

COMMENT ON COLUMN shots.keyframe_missing_at IS
    '关键帧文件在盘上不存在的打点时刻（embedding worker 探测写入）；非空 ⇒ 不参与 image 向量候选集，文件回盘后由 recheck 自动清除';
