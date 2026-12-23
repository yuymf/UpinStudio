-- ============================================================================
-- 041_author_unresolved_reject_code.sql — 把 `author_unresolved` 收进受控 reject code 词表
-- 卡：t_a06fd5b0（CI 簇 E：约束/枚举漂移）
--
-- 背景：`panel/author.py:32` 早就定义了 `AUTHOR_UNRESOLVED = "author_unresolved"`
-- 并把「拿不到作者」的素材写成 `reject_reason = 'author_unresolved'`，
-- 但 036 建库层 `assets_reject_reason_chk` 时没把这个 code 收进枚举 ——
-- 于是那条写入路径在库层当场被 CHECK 拒（`tests/test_p0.py::TestBvidDedupe`
-- 的两条用例就是这么红的）。
--
-- 方向：**补库层**，不是删 Python 里的 code。词表是「库层 CHECK ↔
-- panel/usability.REJECT_REASON_CODES」双向钉住的（`tests/test_usability_gate_t_3bdcc58c.py::
-- test_python_vocabulary_matches_db_checks`），所以本文件与 panel/usability.py
-- 的改动必须同批落地，只改一边那条断言立刻转红。
--
-- 幂等：DROP CONSTRAINT IF EXISTS + ADD CONSTRAINT，重放安全。
-- 回滚：schema/rollback/999_rollback_041.sql
-- ============================================================================
BEGIN;

-- `author_unresolved` 必须**同时**进 rejected 与 pending_review 两个分支：
-- 收录期拿不到作者时先把素材挂成 pending_review（前置拦截），人工裁决后才落
-- rejected；只在 rejected 分支加，挂起那条路径依旧被库层打死。
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_reject_reason_chk;
ALTER TABLE assets ADD  CONSTRAINT assets_reject_reason_chk CHECK (
    (quality_status =  'rejected'
        AND reject_reason IS NOT NULL AND length(reject_reason) > 0
        AND split_part(reject_reason, ':', 1) IN (
              'commercial', 'sponsor_segment', 'low_quality', 'off_topic', 'rights',
              'duplicate_content', 'ffprobe_failed', 'duration_too_short',
              'all_black', 'no_audio_stream', 'author_unresolved'))
 OR (quality_status =  'pending_review'
        AND (reject_reason IS NULL
             OR split_part(reject_reason, ':', 1) IN (
                  'commercial', 'sponsor_segment', 'low_quality', 'off_topic', 'rights',
                  'duplicate_content', 'ffprobe_failed', 'duration_too_short',
                  'all_black', 'no_audio_stream', 'author_unresolved')))
 OR (quality_status NOT IN ('rejected', 'pending_review') AND reject_reason IS NULL)
);

COMMENT ON COLUMN assets.reject_reason IS
    '「code[: 详情]」形态，code 必须是受控词表之一（库层 CHECK + panel/usability.'
    'REJECT_REASON_CODES 双向钉住）。041 追加 author_unresolved（收录期拿不到作者，'
    '见 panel/author.py::AUTHOR_UNRESOLVED）。';

COMMIT;
