-- ============================================================================
-- 036_usability_gate_shelf.sql — 可用素材闸门的窄列前置 + reject 隔离位受控取值
--                                 （卡 t_3bdcc58c）
--
-- 用户的原话是「素材太杂了，很多都是广告。我其实需要的是素材博主的素材」。
-- 本迁移**不做任何分类器、不算任何新特征**，只做两件结构性的小事：
--
--   1. `v_shots_searchable` 末尾追加 `s.has_face`；隔离集合补 `pending_review`。
--      闸门谓词 `not (has_face and f_category in (…)) and f_category not in (…)`
--      要同时作用于面板（别名 `s`）与检索层（别名 `v`），而视图原本没暴露 `has_face`
--      —— 检索层读不到它就只能回退 `tags->>'has_person'`（逐行 detoast 5.5 KB 行宽，
--      schema/029 已经把这种回退写成 import 期硬错误）。加列是元数据操作，
--      **不重写 shots（17.4 万行 / ~1 GB）**，零回填、零新算力。
--
--   2. `quality_status` 增受控值 `pending_review`（收录期前置拦截的挂起态），
--      并把 `reject_reason` 从自由文本收成「code[: 详情]」的受控词表。
--
-- ---------------------------------------------------------------------------
-- 为什么 reject_reason 不能按「全串枚举」校验
-- ---------------------------------------------------------------------------
-- `scripts/ingest.py` 现在就在写带详情的串：
--     `ffprobe_failed: <ffprobe stderr 摘要>` / `duration_too_short: 0.412s < 0.5s`
--     / `all_black: 96.1% black (>= 95%, 3 segment(s))` / `no_audio_stream`
-- 若 CHECK 写 `reject_reason IN ('commercial', …)`，质检门禁一命中就把整条入库链路
-- 撞死在自己的新约束上。所以这里校验的是**冒号前的 code**：
--     `split_part(reject_reason, ':', 1) IN (<受控词表>)`
-- 自由文本（「感觉像广告」「这条不行」）照样被库拒 —— 「避免漂移」的目的没打折，
-- 而已有的诊断详情不被破坏。词表正本在 `panel/usability.REJECT_REASON_CODES`，
-- 与本文件的一致性由 `tests/test_usability_gate_t_3bdcc58c.py` 从 pg_constraint
-- 读回来逐字比对（任一处漂移立刻红，等效于单一定义，同 035 的 target_model 做法）。
--
-- ---------------------------------------------------------------------------
-- 为什么「隔离」只是状态，不是删除
-- ---------------------------------------------------------------------------
-- 用户铁律：禁破坏性删除。本迁移不 DROP 任何行、不碰任何文件；
-- `rejected` / `pending_review` 的资产继续留在 `assets`，只是默认不进检索面
-- （视图那一侧是物理排除，面板那一侧由 `panel/db.py::_where()` 的同一条子句保证），
-- 并且 `?show_rejected=1` 原样可见、可撤销。
--
-- 幂等：DROP CONSTRAINT IF EXISTS + ADD（002 的先例写法）；视图 CREATE OR REPLACE
-- 只能在**末尾**追加列，前 35 列顺序一字不动（`tests/test_search_layer.py` 钉着列尾形态）。
-- ============================================================================

BEGIN;

-- --------------------------------------------------------------------------- 1. 视图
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
           s.f_action,
           -- ↓↓↓ 036 追加（只能往后加，前面 35 列的顺序是既有契约）↓↓↓
           s.has_face
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate', 'pending_review');

COMMENT ON VIEW v_shots_searchable IS
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate, pending_review)'
    ' —— 这三个值是「隔离位」，人没判完/判完不要的东西不许混进默认检索面（卡 t_3bdcc58c）。'
    ' 检索层（/api/search、scripts/search_cli.py、agent 引用）一律从这里取，不直接 JOIN 表：'
    ' 「哪些镜头可被搜到」从此只有一处定义。schema/036 起额外暴露 has_face —— '
    ' 「可用素材」闸门的谓词要同时作用于面板（别名 s）与本视图（别名 v），'
    ' 没有这一列检索层就只能回退 tags->> 逐行取值（schema/029 已把那种回退写成 import 期硬错误）。'
    ' 前 31 列顺序为历史契约，029 追加 4 列，036 追加 has_face，只许末尾追加。';

-- --------------------------------------------------------------------------- 2. 状态机
-- pending_review = 收录期算出商业信号候选后的「挂起待裁决」态：不删行、不删文件，
-- 默认不进检索面，人工点一下就回 accepted。它和 pending（等待流水线处理）语义不同，
-- 所以必须是一个独立取值，而不是复用 pending。
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_quality_status_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_quality_status_chk
    CHECK (quality_status IN ('pending', 'accepted', 'pending_review', 'rejected', 'duplicate'));

ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_reject_reason_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_reject_reason_chk CHECK (
    (quality_status =  'rejected'
        AND reject_reason IS NOT NULL AND length(reject_reason) > 0
        AND split_part(reject_reason, ':', 1) IN (
              'commercial', 'sponsor_segment', 'low_quality', 'off_topic', 'rights',
              'duplicate_content', 'ffprobe_failed', 'duration_too_short',
              'all_black', 'no_audio_stream'))
 OR (quality_status =  'pending_review'
        AND (reject_reason IS NULL
             OR split_part(reject_reason, ':', 1) IN (
                  'commercial', 'sponsor_segment', 'low_quality', 'off_topic', 'rights',
                  'duplicate_content', 'ffprobe_failed', 'duration_too_short',
                  'all_black', 'no_audio_stream')))
 OR (quality_status NOT IN ('rejected', 'pending_review') AND reject_reason IS NULL)
);

COMMENT ON COLUMN assets.quality_status IS
    '受控状态机：pending（等流水线）/ accepted（主库）/ pending_review（隔离待裁决）'
    '/ rejected（人判掉的隔离位）/ duplicate（画质副本，带 superseded_by）。'
    ' 后三个都不进默认检索面；rejected 与 pending_review 可带 reject_reason，其余必须为 NULL'
    '（assets_reject_reason_chk）。卡 t_3bdcc58c 加 pending_review。';

COMMENT ON COLUMN assets.reject_reason IS
    '「code[: 详情]」形态，code 必须是受控词表之一（库层 CHECK + panel/usability.'
    'REJECT_REASON_CODES 双向比对）。commercial = 整条广告/恰饭。'
    ' 加新 code 要先改 Python 词表再提迁移，否则库直接拒 —— 这就是「避免自由文本漂移」的落点。';

-- 统计信息：视图新列 + 状态列（隔离态的选中率极低，planner 需要知道）
ANALYZE assets (quality_status, reject_reason);
ANALYZE shots (has_face, f_category);

COMMIT;
