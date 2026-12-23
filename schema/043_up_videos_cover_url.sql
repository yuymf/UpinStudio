-- ============================================================================
-- 043_up_videos_cover_url.sql — up_videos 增加封面列（卡 t_cde83f88）
--
-- 病根：`/api/import/preview` 的 `cover_url` 只能给「已入库」条目（取本地
--       `/thumbs/<asset_id>/0.jpg`），待导入条目一律空串 → 前端灰块。
--       而导入弹窗里**已入库默认不勾选**，用户要逐条判断的恰恰是待导入的行，
--       于是封面出现在用不到的行上，需要判断的行全是占位图标。
--
-- 关键事实（主管实测）：B 站列表接口 `/x/space/wbi/arc/search`（enumerate_up.py
--   本来就在调的那一个）的 `vlist[].pic` 字段自带封面 —— 封面和标题在同一次
--   响应里。存下来 = **0 额外 API 调用**，不新增风控暴露，只是别再把它丢掉。
--
-- 方案：加一列存 CDN 封面（统一 https://，图床 https 实测可用），预览接口对所有
--       条目返回；字段为空时才回退本地缩略图 / 空串。
--
-- 幂等：ADD COLUMN IF NOT EXISTS，重放安全。
-- ============================================================================

ALTER TABLE up_videos ADD COLUMN IF NOT EXISTS cover_url text;

COMMENT ON COLUMN up_videos.cover_url IS
    'B站图床封面（https://i0|i1|i2.hdslb.com/bfs/archive/...），来自列表接口 vlist[].pic；空表示该次枚举未提供';
