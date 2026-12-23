-- ============================================================================
-- 015b_sfx_seed.sql — sfx_library 真实文件种子
--
-- sfx_library 表是空表（旧库丢失后重建），/audio 页 SFX 专柜与
-- /api/sfx/{id}/stream 消费本地真实 wav。这里登记 fastcut-engine 自带的
-- 三个真实音效文件（10~12s，都实际存在），杜绝 404。whoosh 排第一（id=1，
-- tests/test_audio_design_services.py 契约钉了 /api/sfx/1 → sfx_whoosh.wav）。
-- 幂等：仅当表为空时插入，避免反复跑把序列顶走。
--
-- local_path 是**你机器上的绝对路径**：这三个 wav 来自 personal 的 fastcut-engine
-- 素材库，不在本仓里。装好之后把下面三行的目录改成你自己的，或直接在
-- sfx_library 里 UPDATE local_path；不改则 /api/sfx/1/stream 会 404。
-- ============================================================================
BEGIN;

INSERT INTO sfx_library (title, category, tags, duration_sec, local_path)
SELECT v.title, v.category, v.tags::jsonb, v.duration_sec, v.local_path
FROM (VALUES
    ('Whoosh 转场呼啸', 'whoosh', '["transition","whoosh","fastcut"]', 10.0,
     '/srv/UpinStudio/sfx/sfx_whoosh.wav'),
    ('Impact 重音冲击', 'impact', '["impact","hit","fastcut"]', 12.0,
     '/srv/UpinStudio/sfx/sfx_impact.wav'),
    ('Shutter 快门声', 'shutter', '["shutter","camera","fastcut"]', 10.0,
     '/srv/UpinStudio/sfx/sfx_shutter.wav')
) AS v(title, category, tags, duration_sec, local_path)
WHERE NOT EXISTS (SELECT 1 FROM sfx_library);

COMMIT;
