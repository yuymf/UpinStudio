-- ============================================================================
-- 034_embedding_watermarks.sql — 向量化的**双水位**与**单行设置**（卡 t_10a51f8f）
--
-- 依赖：schema/033（`shot_embeddings` + `schema_migrations` 账本，卡 t_2857ed17）。
-- 幂等：全部 `IF NOT EXISTS` / `ON CONFLICT DO NOTHING`，可反复执行。
--
-- 为什么水位要**两张行**而不是一列：
--   image 向量在「拆镜完成」后就能算（关键帧已落盘，不依赖 VLM），text 向量要等
--   「打标完成」（`tagged_at` 非空）。两条水位必须各自推进、各自观测——合成一条
--   会让 17.4 万镜的进度显示成「一半」（真实是 100% 图像 / 99.4% 文本）。
--
-- 为什么水位带 model 维：
--   换 embedding 模型必须能并存重算（`shot_embeddings` 主键也含 model）。水位若只按
--   kind 记，切模型后旧水位会污染新模型的「算到哪了」。
--
-- 注意：水位**不是捞取条件**。待算集合由 anti-join 派生（见 panel/embedding.py
-- `_pending_where`），水位只做观测与断点续跑锚点。
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS embedding_watermarks (
    kind         text        NOT NULL,
    model        text        NOT NULL,
    provider     text,
    last_shot_id bigint      NOT NULL DEFAULT 0,
    built_at     timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, model),
    CONSTRAINT embedding_watermarks_kind_check CHECK (kind IN ('image', 'text'))
);

COMMENT ON TABLE  embedding_watermarks IS
    '向量化双水位：每个 (kind, model) 一行，记已推进到哪一镜。只做观测/续跑锚点，不是捞取条件。';
COMMENT ON COLUMN embedding_watermarks.last_shot_id IS
    '已成功写入向量的最大 shot_id（GREATEST 单调前进；打标晚到的镜可能更小，靠 anti-join 捞，不靠这一列）。';

-- 单行设置：语义检索总开关 + provider + 模型。
-- 为什么是单行表而不是 JSON 文件：面板/worker 两个进程都要读，且要能被 /settings 写；
-- 文件写在容器里会随镜像重建丢失，DB 行不会。
CREATE TABLE IF NOT EXISTS embedding_settings (
    id         smallint    NOT NULL DEFAULT 1,
    enabled    boolean     NOT NULL DEFAULT true,
    provider   text,
    model      text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (id),
    CONSTRAINT embedding_settings_single_row CHECK (id = 1)
);

COMMENT ON TABLE embedding_settings IS
    '语义检索设置（单行）。覆盖链：本表 > env INSP_ENABLE_EMBEDDING > edition 默认（Full 开 / Lite 关）。';

INSERT INTO embedding_settings (id, enabled) VALUES (1, true) ON CONFLICT (id) DO NOTHING;

-- 记账：**交给 docker/init_schema.py 统一记账**（它会写入 version + checksum + duration）。
-- 曾经这里自己 `INSERT INTO schema_migrations (version) VALUES (...)`，但账本表的
-- checksum 是 NOT NULL（见 docker/init_schema.py 建表语句）→ 全新库首启必然
--   NotNullViolation: null value in column "checksum"
-- 于是「首次 `docker compose up`」在 034 这一条 FATAL，服务起不来（卡 t_63a80d03 实测）。
-- 迁移文件里不做记账：账本只有 init_schema 一个写入者，避免两套口径。

COMMIT;
