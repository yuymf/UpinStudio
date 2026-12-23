-- 014_storage_tier.sql — 存储分层：原片冷存夸克（经 AList），本地只留热数据
--
-- 为什么必须有这四列：`assets.local_path` 是「本地绝对路径」这一条假设被全站硬编码
-- （bgm / whisper / 工作台 / EDL 导出 / 拆镜都读它）。原片一旦上传冷存并删除本地副本，
-- 这些读法全部失效（404 / ffmpeg "No such file"）。所以路径必须从「一个本地绝对路径」
-- 升级成「层 + 远端逻辑路径 + 校验凭据」三元组，由 panel/media.py::resolve_media 统一解析。
--
-- storage_tier 语义（DB 级 CHECK 钉死，禁止自由发挥）：
--   local   —— 原片在本地，远端还没有（或未通过校验）
--   remote  —— 远端已通过 size + 前 1MB sha256 双校验（remote_verified_at 必非空）；
--              本地可能还留着热副本，也可能已被 prune
--   purged  —— 本地已清且远端不可用（人工干预/云端丢文件），读取时显式报 MediaUnavailable
--
-- 幂等：全部 IF NOT EXISTS，可反复跑。

BEGIN;

ALTER TABLE assets ADD COLUMN IF NOT EXISTS remote_path TEXT;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS storage_tier TEXT NOT NULL DEFAULT 'local';
ALTER TABLE assets ADD COLUMN IF NOT EXISTS remote_verified_at TIMESTAMPTZ;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS remote_size BIGINT;

-- 校验失败/上传失败的原因（保留本地原片待重试，不静默吞错）
ALTER TABLE assets ADD COLUMN IF NOT EXISTS remote_error TEXT;

ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_storage_tier_chk;
ALTER TABLE assets ADD CONSTRAINT assets_storage_tier_chk
    CHECK (storage_tier = ANY (ARRAY['local'::text, 'remote'::text, 'purged'::text]));

-- 「remote 必须带校验时间与远端路径」——这条是物理约束，不是口头约定：
-- 没有它，一个写错的 UPDATE 就能把未校验的资产标成 remote，随后被 prune 掉。
ALTER TABLE assets DROP CONSTRAINT IF EXISTS assets_remote_requires_verification_chk;
ALTER TABLE assets ADD CONSTRAINT assets_remote_requires_verification_chk
    CHECK (
        storage_tier <> 'remote'
        OR (remote_path IS NOT NULL
            AND remote_verified_at IS NOT NULL
            AND remote_size IS NOT NULL)
    );

-- 冷存扫描（找还没上云的本地原片）与解析（按层取数）都要走这个索引
CREATE INDEX IF NOT EXISTS idx_assets_storage_tier ON assets (storage_tier);
CREATE INDEX IF NOT EXISTS idx_assets_remote_path ON assets (remote_path)
    WHERE remote_path IS NOT NULL;

COMMIT;
