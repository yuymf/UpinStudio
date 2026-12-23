-- ============================================================================
-- 999_rollback_036.sql — 回滚 036_usability_gate_shelf.sql（卡 t_3bdcc58c）
--
-- 回滚前必须先确认：没有任何资产停在 pending_review（隔离位）。
-- 有就直接 FATAL 退出 —— 把状态机收窄而库里还留着该状态的行，等于让
-- `assets_quality_status_chk` 当场作废、下一次写入随机崩。
-- 恢复隔离位的办法是把它们改回 accepted（人判「留下」）或 rejected（人判「不要」），
-- 两者都不是删除，符合「不许破坏性删除」的铁律。
--
-- 用法：psql "<库>" -f schema/rollback/999_rollback_036.sql
-- ============================================================================
BEGIN;

DO $$
DECLARE
    n integer;
BEGIN
    SELECT count(*) INTO n FROM assets WHERE quality_status = 'pending_review';
    IF n > 0 THEN
        RAISE EXCEPTION
            '回滚被拒：仍有 % 条资产处于 pending_review（隔离位）。先人工裁决回 '
            'accepted / rejected，再回滚 036。', n
            USING HINT = '不删行、不删文件，只改状态：UPDATE assets SET quality_status=$段状态$ WHERE id=$段id$';
    END IF;
END $$;

-- 1. 视图退回 035 的形状（35 列、去掉 has_face、隔离集合去掉 pending_review）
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
           s.f_direction,
           s.f_category,
           s.f_rhythm,
           s.f_place,
           s.f_action
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate');

COMMENT ON VIEW v_shots_searchable IS
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate)。'
    '检索层一律从这里取，不直接 JOIN 表。（036 回滚后的原形状。）';

-- 2. 状态机与 reject_reason 退回 002/001 的口径
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_quality_status_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_quality_status_chk
    CHECK (quality_status IN ('pending', 'accepted', 'rejected', 'duplicate'));

ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_reject_reason_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_reject_reason_chk CHECK (
    (quality_status =  'rejected' AND reject_reason IS NOT NULL AND length(reject_reason) > 0)
 OR (quality_status <> 'rejected' AND reject_reason IS NULL)
);

COMMENT ON COLUMN assets.quality_status IS
    'quality_status：pending / accepted / rejected / duplicate';

COMMENT ON COLUMN assets.reject_reason IS
    'rejected 时必填、其它状态必须为 NULL（回滚 036 后不再校验受控 code）';

COMMIT;
