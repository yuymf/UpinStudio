-- 回滚 015_audio_library：删除本迁移创建的两张表
BEGIN;

DROP TABLE IF EXISTS audio_tracks CASCADE;
DROP TABLE IF EXISTS sfx_library CASCADE;

COMMIT;
