-- ============================================================================
-- 999_rollback_041.sql — 回滚 041_author_unresolved_reject_code.sql（卡 t_a06fd5b0）
--
-- 回滚把 `assets_reject_reason_chk` 退回 036 的枚举（去掉 author_unresolved）。
-- 词表收窄是**破坏性**的：库里只要还有一行用着这个 code，ADD CONSTRAINT 就会
-- 当场失败（或者更糟 —— 把约束加成了但历史行非法）。所以先探测再拦，让回滚
-- 明确拒绝而不是留一个半成品约束。
--
-- 恢复办法（不删行、不删文件）：把这些行的状态/原因改成词表内的取值 ——
--   * 人判「留下」→ UPDATE assets SET quality_status='accepted', reject_reason=NULL WHERE ...
--   * 人判「不要」→ UPDATE assets SET quality_status='rejected',
--                     reject_reason='rights: 作者未知（041 回滚后归并）' WHERE ...
-- 两步都不是删除，符合「不许破坏性删除」的铁律。
--
-- 用法：psql "<库>" -f schema/rollback/999_rollback_041.sql
-- 回滚后 migrate.py 仍视 041 为已应用（账本行未删）；要重放 041 就手动
--   DELETE FROM schema_migrations WHERE version = '041_author_unresolved_reject_code';
-- 再跑 scripts/migrate.py —— 041 本身幂等。
-- ============================================================================
BEGIN;

DO $$
DECLARE
    n bigint;
BEGIN
    SELECT count(*) INTO n FROM assets
     WHERE split_part(coalesce(reject_reason, ''), ':', 1) = 'author_unresolved';
    IF n > 0 THEN
        RAISE EXCEPTION
            '回滚被拒：仍有 % 条资产的 reject_reason 是 author_unresolved。'
            '先人工把它们改成 accepted 或其它词表内 code，再回滚 041。', n
            USING HINT = '不删行、不删文件，只改状态：'
                         'UPDATE assets SET quality_status=$段状态$, reject_reason=$段原因$ WHERE ...';
    END IF;
END $$;

-- 退回 036 的枚举（rejected 与 pending_review 两个分支都去掉 author_unresolved）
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

COMMENT ON COLUMN assets.reject_reason IS
    '「code[: 详情]」形态，code 必须是受控词表之一（回滚 041 后不含 author_unresolved）。';

COMMIT;
