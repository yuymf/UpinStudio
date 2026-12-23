-- ============================================================================
-- 029 回滚：删掉 f_category / f_rhythm / f_place / f_action，视图还原成 028 形状。
-- 人工执行（migrate.py 不会自动跑 rollback/ 下的文件）：
--   .venv/bin/python - <<'PY'   # 或用 psql
--   docker exec -i <pg> psql -U <user> -d inspiration \
--     < schema/rollback/029_shot_tags_generated_cols_4kinds.sql
--
-- 零数据损失：生成列是 `tags->>'x'` 的物理投影，**不含任何独立信息**，
-- tags 仍是唯一正本；DROP COLUMN 后重新执行 029 即可原样恢复。
-- 注意：视图回滚后 panel/search.py 里 `v.f_place` 等 4 个引用会报
-- `column v.f_place does not exist`，必须同时回滚代码（CONTROLLED_COLUMNS 改回 tags->>）。
-- ============================================================================
BEGIN;

SET LOCAL lock_timeout = '3s';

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
           a.ingested_at,
           -- ↓↓↓ 028 追加 ↓↓↓
           s.f_search_text,
           s.f_shot_scale,
           s.f_camera,
           s.f_subject_class,
           s.f_subject_subclass,
           s.f_media_type,
           s.f_semantic_tagged,
           s.f_usability,
           s.f_mood_primary,
           s.f_mood,
           s.f_subject,
           s.f_frame,
           s.f_direction
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate');

COMMENT ON VIEW v_shots_searchable IS
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate)。schema/028 起额外暴露 f_search_text / f_shot_scale / f_camera / f_subject_class / f_subject_subclass / f_media_type 等窄列。';

ALTER TABLE shots
    DROP COLUMN IF EXISTS f_action,
    DROP COLUMN IF EXISTS f_place,
    DROP COLUMN IF EXISTS f_rhythm,
    DROP COLUMN IF EXISTS f_category;

COMMIT;
