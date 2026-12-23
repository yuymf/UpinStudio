-- ============================================================================
-- 037_adjudication_decisions.sql — 广告人工裁决记录表（卡 t_44be9bc4）
--
-- 用户的痛点是：素材太杂，很多都是广告；而 104 条商业信号候选里误伤率约 96%，
-- 判定是否广告必须由人来裁决。
--
-- 本迁移只建一张单表，记录人工对商业信号候选做出的裁决：
--   * asset_id: 对应的资产 ID（外键引用 assets.id ON DELETE CASCADE）
--   * decision: 'commercial'（是广告/确认隔离）| 'not_commercial'（放行）| 'hold'（暂缓）
--   * note: 可选备注（如赞助商名称/误报原因）
--   * decided_at: 裁决时间
--
-- 幂等：CREATE TABLE IF NOT EXISTS。零新列、不重写 assets/shots 表，零回填。
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS asset_adjudications (
    asset_id    bigint PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
    decision    text NOT NULL,
    note        text,
    decided_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT asset_adjudications_decision_chk
        CHECK (decision IN ('commercial', 'not_commercial', 'hold'))
);

COMMENT ON TABLE asset_adjudications IS
    '人工对商业/广告信号候选资产的裁决账本（卡 t_44be9bc4）。'
    ' 放行写 not_commercial；若是广告写 commercial 并联动 assets.quality_status=rejected。';

COMMENT ON COLUMN asset_adjudications.decision IS
    '裁决结果受控取值：commercial（确认广告）/ not_commercial（人工放行）/ hold（暂缓）';

CREATE INDEX IF NOT EXISTS idx_asset_adjudications_decided_at
    ON asset_adjudications (decided_at DESC);

COMMIT;
