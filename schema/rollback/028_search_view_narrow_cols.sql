-- ============================================================================
-- 028 回滚：把 v_shots_searchable 还原成 schema/007 的 18 列形状。
-- 人工执行（migrate.py 不会自动跑 rollback/ 下的文件）。
--   docker exec -i <pg> psql -U <user> -d inspiration < schema/rollback/028_search_view_narrow_cols.sql
-- 注意：视图回滚后，panel/search.py 的新版 WHERE（引用 v.f_search_text）会报
-- `column v.f_search_text does not exist`，必须同时回滚代码。
-- ============================================================================
BEGIN;

CREATE OR REPLACE VIEW v_shots_searchable AS
    SELECT s.shot_id,
           s.asset_id,
           s.idx,
           s.start_sec,
           s.end_sec,
           s.dur_sec,
           s.motion_band,
           s.motion_value,
           s.tagged_at,
           s.tags,
           a.title,
           a.bvid,
           a.subject_class                       AS asset_subject_class,
           a.subject_subclass                    AS asset_subject_subclass,
           a.media_type                          AS asset_media_type,
           a.quality_status,
           a.local_path,
           a.ingested_at
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate');

COMMIT;
