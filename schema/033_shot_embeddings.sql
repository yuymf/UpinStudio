-- ============================================================================
-- 033_shot_embeddings.sql — 向量存储表 + 迁移版本账本（卡 t_2857ed17 · 向量地基 P0）
--
-- 消费方（以文搜镜 / 以图搜镜的检索接线）是后续卡；本文件只落地基座。
-- 以下决定全部有本机 pgvector 0.8.7 实测背书（证据：var/evidence/t_2857ed17/PROBE.md）：
--
--  * PK = (shot_id, kind, model)：换 embedding 模型必须能并存重算（kind 分图像/文本
--    两个语义空间；model 分向量空间），旧向量留着做 A/B，不许原地覆盖。
--  * embedding 用定长 vector(768) + dims CHECK：
--    无限长 vector 列上 HNSW **根本建不出来**——partial 索引语法也报
--    `column does not have dimensions`；表达式索引 ((embedding::vector(768)) ...)
--    能建，但下游查询必须逐字写 cast 表达式才走索引，写成自然 SQL
--    （ORDER BY embedding <=> q）实测退回 Seq Scan——检索卡必然踩这个坑。
--    所以「维度不同的模型不能同表混放」是 pgvector 引擎的硬边界，不是本卡的口味：
--    来新维度模型 = 034+ 开分表迁移，本表不放宽。768 是当前路线图全部候选模型的维度。
--  * CHECK (dims = vector_dims(embedding))：dims 列不许说谎
--    （vector_dims 是 IMMUTABLE，实测可进约束；谎报维度直接被拒）。
--  * HNSW 索引拆在 033b/033c 两个「单语句文件」里：CREATE INDEX CONCURRENTLY
--    不能和多条语句的隐式事务同框（031b 先例），且面板在线读，必须 CONCURRENTLY。
--  * schema_migrations 账本由 migrate.py 读写：已记录的跳过、新的按序应用。
--    存量库（033 之前人肉 psql -f 上来的）先
--    `migrate.py --baseline --through 032_batch_jobs_worker` 再跑本文件
--    （口径见 docs/SELF-HOST.md §4）。
--
-- 幂等：全部 IF NOT EXISTS，重放 no-op。
-- 回滚：schema/rollback/999_rollback_033.sql
-- ============================================================================
BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE schema_migrations IS
    '迁移账本：version = schema/ 文件名去 .sql 的词干。migrate.py 用它决定跳过/按序应用。';

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS shot_embeddings (
    shot_id   bigint NOT NULL REFERENCES shots(shot_id) ON DELETE CASCADE,
    kind      text   NOT NULL CHECK (kind IN ('image', 'text')),
    model     text   NOT NULL,
    dims      int    NOT NULL CHECK (dims = 768),
    embedding vector(768) NOT NULL CHECK (dims = vector_dims(embedding)),
    built_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (shot_id, kind, model)
);

COMMENT ON TABLE shot_embeddings IS
    '镜头向量。kind=image 为关键帧向量、text 为 caption 向量；model 列使不同模型并存可 A/B。'
    '同 (shot_id, kind, model) 唯一；非 768 维模型必须分表（034+），由列定长物理强制。';

-- CONCURRENTLY 失败会留下 indisvalid=false 的索引，而 IF NOT EXISTS 会把它当
-- 「已存在」直接跳过 → 索引永久缺失且无人发现（本机 033b/033c 实测踩过：
--  tagger 的 AccessShare 把 CONCURRENTLY 第一次尝试打挂，重试后 IF NOT EXISTS
--  跳过，结果 planner 永远走 Seq Scan）。这里只能普通 DROP INDEX：
--  DROP INDEX CONCURRENTLY 不允许出现在函数/DO 里。无效索引没人用，拿锁代价可忽略。
DO $$
DECLARE
    bad text;
BEGIN
    FOR bad IN
        SELECT c.relname
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public'
           AND c.relname IN ('idx_shot_embeddings_image_hnsw',
                             'idx_shot_embeddings_text_hnsw')
           AND NOT i.indisvalid
    LOOP
        RAISE NOTICE 'DROP 无效残留索引 %', bad;
        EXECUTE format('DROP INDEX IF EXISTS public.%I', bad);
    END LOOP;
END
$$;

COMMIT;
