-- ============================================================================
-- 042_stats_snapshot.sql — stats 快照表 + 增量刷新函数（卡 t_5694992a）
--
-- 病根：db.stats() 每次 TTL 过期都全量重算 `_TOTALS_SQL`，
--       该 SQL 对 shots(174,671 行, 2.6 GB) 做整表 Seq Scan + join assets，
--       冷跑 ~0.9s。首页 /assets/author 与 /shots/* 每个页面渲染都要过它，
--       15s TTL 过期后第一个倒霉请求就是 1.4s TTFB 的主要成分。
--
-- 方案：把 10 个水位数字物化进 `insp_stats_snapshot`（单行 jsonb）。
--       写路径（导入/拆镜/打标落库处）调用 `insp_refresh_stats()` 增量重算；
--       读路径 `panel.db.stats()` 先读快照行（~10ms），快照缺失时回退原 SQL。
--
-- 语义约束（不许漂移的口径，全部与 `_TOTALS_SQL` 逐字段对齐，POC 09 已比对）：
--   * 生成产物（assets.source='generated'）不计入任何水位。
--   * usable_shots / quarantine 口径必须与 panel/usability.py 的
--     gate_clause()/quarantine_clause() 一致 ——
--     tests/test_perf_stats_snapshot_t_5694992a.py 会把本函数体与
--     usability 渲染出的谓词做子串比对，任一侧漂移立刻红。
--   * visible_shots 排除隔离位（rejected/duplicate/pending_review）。
--   * semantic_tagged 走生成列 f_semantic_tagged，不是 tags?'description'。
--
-- 一致性模型：快照可能短暂滞后（写路径事务提交与刷新之间），
--   但每次刷新都从基表全量重算这 10 个数字，误差只会收敛、不会累积。
-- ============================================================================

-- 快照行：单行表（id=1），payload 是 10 个水位数字。
CREATE TABLE IF NOT EXISTS insp_stats_snapshot (
    id           int PRIMARY KEY CHECK (id = 1),
    payload      jsonb NOT NULL,
    refreshed_at timestamptz NOT NULL DEFAULT now()
);

-- 刷新函数：SECURITY DEFINER 不需要（读写都在应用角色内）；
-- 把 SQL 正本放在函数体里，Python 侧只 `SELECT insp_refresh_stats()`，不再抄第二份。
CREATE OR REPLACE FUNCTION insp_refresh_stats() RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    result jsonb;
BEGIN
    SELECT jsonb_build_object(
        'total_assets',      (SELECT count(*) FROM assets
                               WHERE source IS DISTINCT FROM 'generated'),
        'accepted_assets',   (SELECT count(*) FROM assets
                               WHERE quality_status = 'accepted'
                                 AND source IS DISTINCT FROM 'generated'),
        'quarantine_assets', (SELECT count(*) FROM assets
                               WHERE coalesce(quality_status, 'pending')
                                     IN ('rejected', 'duplicate', 'pending_review')
                                 AND source IS DISTINCT FROM 'generated'),
        'total_shots',       (SELECT count(*) FROM shots s
                               WHERE NOT EXISTS (SELECT 1 FROM assets g
                                                  WHERE g.id = s.asset_id
                                                    AND g.source = 'generated')),
        'visible_shots',     (SELECT count(*) FROM shots s
                               JOIN assets a ON a.id = s.asset_id
                               WHERE a.source IS DISTINCT FROM 'generated'
                                 AND NOT coalesce(a.quality_status, 'pending')
                                     IN ('rejected', 'duplicate', 'pending_review')),
        'usable_shots',      (SELECT count(*) FROM shots s
                               JOIN assets a ON a.id = s.asset_id
                               WHERE a.source IS DISTINCT FROM 'generated'
                                 AND NOT coalesce(a.quality_status, 'pending')
                                     IN ('rejected', 'duplicate', 'pending_review')
                                 AND NOT coalesce(
                                       (coalesce(s.has_face, false)
                                        AND coalesce(s.f_category, '') IN ('subject', 'reaction'))
                                       OR coalesce(s.f_category, '') IN ('product', 'text-card'),
                                       false)),
        'camera_tagged',     (SELECT count(*) FROM shots s
                               WHERE s.tags ? 'camera'
                                 AND NOT EXISTS (SELECT 1 FROM assets g
                                                  WHERE g.id = s.asset_id
                                                    AND g.source = 'generated')),
        'scale_tagged',      (SELECT count(*) FROM shots s
                               WHERE s.tags ? 'shot_scale'
                                 AND NOT EXISTS (SELECT 1 FROM assets g
                                                  WHERE g.id = s.asset_id
                                                    AND g.source = 'generated')),
        'desc_tagged',       (SELECT count(*) FROM shots s
                               WHERE s.tags ? 'description'
                                 AND NOT EXISTS (SELECT 1 FROM assets g
                                                  WHERE g.id = s.asset_id
                                                    AND g.source = 'generated')),
        'semantic_tagged',   (SELECT count(*) FROM shots s
                               WHERE coalesce(s.f_semantic_tagged, false)
                                 AND NOT EXISTS (SELECT 1 FROM assets g
                                                  WHERE g.id = s.asset_id
                                                    AND g.source = 'generated'))
    ) INTO result;

    INSERT INTO insp_stats_snapshot (id, payload, refreshed_at)
    VALUES (1, result, now())
    ON CONFLICT (id) DO UPDATE
        SET payload = excluded.payload,
            refreshed_at = excluded.refreshed_at;
    RETURN result;
END;
$$;

-- 首次部署：立即填一次快照，让读路径第一秒就有数据。
SELECT insp_refresh_stats();
