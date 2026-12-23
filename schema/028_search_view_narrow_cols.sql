-- ============================================================================
-- 028_search_view_narrow_cols.sql — 检索视图补窄列（卡 t_e2ab3c1b）
--
-- 为什么：`/api/search` 的 WHERE 曾经逐行读 `tags->>'x'` 共 7 个 jsonb 键
-- （shots 行宽 5.5 KB，单次 count 逻辑读 4.27M buffers ≈ 32.6 GB，2121 ms）。
-- schema/021 早就把 7 个键拼成了 STORED 生成列 `shots.f_search_text`（191 B/行），
-- 但 `v_shots_searchable` 没有把它暴露出来，检索层只能继续读 `tags`。
--
-- 本迁移**只动视图，不动表**：
--   * `shots` / `assets` 零 DDL（生成列 schema/021 已建好，不重建、不改定义）；
--   * `CREATE OR REPLACE VIEW` 只允许在**末尾追加**列，所以前 18 列顺序原样保留，
--     `_SELECT` / `shot_json()` / 既有消费者都不受影响。
--
-- 追加的 13 列：检索与筛选真正用到的窄列（生成列是 `tags` 的 STORED 投影，视图本身零成本）。
--   f_search_text      —— 7 个 tags 键拼好的检索文本（唯一文本召回源）
--   f_shot_scale       —— 景别（受控值，词表别名「特写」→ close）
--   f_camera           —— 机位/运镜
--   f_subject_class / f_subject_subclass / f_media_type —— 内容维度
--   f_semantic_tagged  —— 「是否已语义打标」（has_tag=yes/no 的唯一口径）
--   f_usability / f_mood_primary / f_mood / f_subject / f_frame / f_direction
--                      —— 词表别名落地的受控字段（usability/place/action 那批）
-- 目的是让「检索 WHERE 里不再出现任何 tags->> 逐行取值」，
-- 由 tests/test_search_layer.py 的 SQL 形状守护用例钉住。
--
-- 幂等：CREATE OR REPLACE，可反复执行。
-- 依赖：schema/007（视图本体）、schema/021（生成列）
-- 回滚：schema/rollback/028_search_view_narrow_cols.sql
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
           a.ingested_at,
           -- ↓↓↓ 028 追加（顺序不可变，只能往后加）↓↓↓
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
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate)。检索层（/api/search、scripts/search_cli.py、agent 引用）一律从这里取，不直接 JOIN 表——「哪些镜头可被搜到」从此只有一处定义。schema/028 起额外暴露 f_search_text / f_shot_scale / f_camera / f_subject_class / f_subject_subclass / f_media_type 六个窄列，检索 WHERE 不再读 tags jsonb。';

COMMIT;
