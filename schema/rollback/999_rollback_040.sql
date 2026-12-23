-- ============================================================================
-- 999_rollback_040.sql — 回滚 040_refresh_assets_accepted_view.sql（卡 t_b7fc239f）
--
-- 040 只重建了一个**派生对象**（视图），不碰表、不碰数据、不加列。所以「回滚」
-- 唯一能还原的状态是「037 之后全新库里的形状」= 18 列的 assets_accepted。
--
-- ⚠ 这个形状正是本卡要修的缺陷：回滚回去以后 scripts/scene_worker.py、
--   fix_duplicate_bvid.py、calibrate_motion.py、collection_report.py 读
--   assets_accepted 时会缺 18 列（title/bvid/media_type/pipeline_status/
--   remote_*/storage_tier/author…）。因此本文件只用于**缺陷复现 / 迁移链考古**，
--   不是「线上出问题时该跑的东西」。
--
-- 安全闸：assets 里只要有数据就拒绝执行。回滚的唯一正当场景是空库（复现新库缺陷），
-- 生产库（786 行）会被当场拦下，不会把宽视图缩成瘸腿的 18 列。
--
-- 用法：psql "<空库>" -f schema/rollback/999_rollback_040.sql
-- 回滚后 migrate.py 仍视 040 为已应用（账本行未删）；要重放 040 就手动
--   DELETE FROM schema_migrations WHERE version = '040_refresh_assets_accepted_view';
-- 再跑 scripts/migrate.py —— 040 本身幂等，重放只会把视图重建回 36 列。
-- ============================================================================
BEGIN;

DO $$
DECLARE
    n bigint;
BEGIN
    SELECT count(*) INTO n FROM assets;
    IF n > 0 THEN
        RAISE EXCEPTION
            '回滚被拒：assets 里有 % 行数据。回滚 040 会把 assets_accepted 缩回 18 列，'
            'scene_worker / calibrate_motion / collection_report 等消费方当场缺列。'
            '本回滚只服务空库的缺陷复现（规则：不把「已知缺陷形状」放回有数据的库）。', n
            USING HINT = '真要复现缺陷：.venv/bin/python scripts/setup_db.py --db inspiration_test_<ts>_<pid> '
                         '然后在这个空库上跑本文件。';
    END IF;
END $$;

-- 退回 037 之后（019–037 新增列全都不在视图里）的 18 列形状。
DROP VIEW IF EXISTS assets_accepted;
CREATE VIEW assets_accepted AS
    SELECT id, source, source_ref, origin_url, local_path, content_hash,
           duration_sec, width, height, fps, codec, audio_streams, rights,
           quality_status, reject_reason, ingested_at, superseded_by, content_fp
      FROM assets
     WHERE quality_status = 'accepted';

COMMENT ON VIEW assets_accepted IS
    '唯一可信的素材集合（040 回滚后的 18 列形状 —— 已知缺陷，仅用于复现空库列集漂移）';

COMMIT;
