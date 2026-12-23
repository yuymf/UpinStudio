-- ============================================================================
-- 040_refresh_assets_accepted_view.sql — 视图列集跟随基表（卡 t_b7fc239f）
--
-- 缺陷（t_554f6cf2 合流验收时在全新空库上实测到的）：
--   002_quality_dedupe.sql 用
--       DROP VIEW IF EXISTS assets_accepted;
--       CREATE VIEW assets_accepted AS SELECT * FROM assets WHERE ...;
--   建视图，注释里假定「以后 assets 加列时 DROP/CREATE 始终与表同步」。
--   这个假设只在**每次重放全部迁移**的旧世界里成立。033 起落地
--   schema_migrations 账本，每个迁移只跑一次；而 PostgreSQL 在 CREATE VIEW
--   那一刻就把 `*` 展开成固定列集，之后 assets 再 ADD COLUMN 视图不会自己长。
--
--   结果：全新库（scripts/setup_db.py / SELF-HOST 首次安装 / CI 空库）里
--       assets         = 36 列
--       assets_accepted = 18 列（冻结在 001 时代）
--   差异列（全量见 var/evidence/t_b7fc239f/views_fresh_vs_prod.txt）：
--       title, bvid, up_mid, subject_class, subject_subclass, media_type,
--       transcript_text, classification, bgm_info, pipeline_status,
--       transcript_srt, tag_priority, remote_path, storage_tier,
--       remote_verified_at, remote_size, remote_error, author
--   消费方（scripts/scene_worker.py、fix_duplicate_bvid.py、calibrate_motion.py、
--   collection_report.py 都 `FROM assets_accepted`）会静默拿到缺列结果或直接报错。
--   现网生产是旧流程演进的（视图已是 36 列），所以线上从未撞到；只有新库会踩。
--
-- 修法：在所有 ALTER 之后统一重建一次「SELECT * 语义」的视图。
--   为什么不改成显式列清单：显式清单只是把「冻结」制度化，以后每加一列都要改两处；
--   SELECT * 语义才是这个视图的本意（批处理只看 accepted 的硬边界，列集跟表走）。
--   代价是每次 assets 加列都要重建视图 —— 这条由
--   tests/test_schema_view_columns_t_b7fc239f.py 钉死：视图列集 != 基表列集就红。
--
-- 同类问题扫描（本卡，别只补被点名的这一个）：
--   仓内只有两个视图。另一个 v_shots_searchable 由 028 / 029 / 036 每次
--   显式 CREATE OR REPLACE VIEW 维护，空库重建后 36 列与生产完全一致
--   （probe 输出 OK），无需处理。判定方法：schema/*.sql 里 grep CREATE VIEW，
--   凡是 `SELECT *` 且只建一次的就是同类；专项对照见
--   var/evidence/t_b7fc239f/probe_views.py（fresh 库 vs 生产库逐视图比列集）。
--
-- 幂等：视图无数据，DROP VIEW IF EXISTS + CREATE VIEW 可反复执行，零成本。
-- 适用：全新库（001→037 之后立刻跑）与存量库（视图重建一次，列集不缩水）同一路径。
-- ============================================================================
BEGIN;

DROP VIEW IF EXISTS assets_accepted;
CREATE VIEW assets_accepted AS
    SELECT * FROM assets WHERE quality_status = 'accepted';

COMMENT ON VIEW assets_accepted IS
    '唯一可信的素材集合：scene_worker、对标检索、指纹统计一律从这里取，duplicate/rejected 不参与。'
    '列集 = assets 列集（040 起在迁移链末尾重建，账本化后视图不会随 ADD COLUMN 自动扩展）';

COMMIT;
