-- ============================================================================
-- 029_shot_tags_generated_cols_4kinds.sql — 补齐最后 4 个词表 kind 的生成列
--                                              （卡 t_135cd9d1）
--
-- 背景（实测，非推测；父卡 t_e2ab3c1b 留下的唯一慢档）：
--   `panel/search.py::CONTROLLED_COLUMNS` 里 category / rhythm / place / action
--   四个 kind 在 schema/021 那批生成列里**没有对应列**，只能回退读 `tags->>'x'`。
--   它们一旦进 WHERE，就是逐行 detoast 5.5 KB 的 shots 行：
--     室内(place) 363 ms / 街景 355 / 无人物动作 356 / 走 472
--     转场镜头(category) 480 / 引用素材 490 / 钩子(rhythm) 354 / 铺垫 342
--   对照（有窄列）：特写 77 ms、强运镜 76 ms —— 差 4.6 倍，全花在 jsonb 解析上。
--
-- 本迁移做的事（两件，必须同批）：
--   1. `ALTER TABLE shots` 加 4 个 STORED 生成列，定义与 schema/021 的
--      `f_shot_scale` / `f_subject_class` 那批**同源同写法**：`tags->>'<key>'`。
--      不引入任何新语义、不做值映射 —— 它就是 tags 同一份键的物理投影，
--      所以「新旧 WHERE 的 total 必须逐词相同」是可验证的不变量（不是巧合）。
--   2. `CREATE OR REPLACE VIEW v_shots_searchable` 在**末尾追加** 4 列
--      （视图只能往后加列，前 31 列顺序原样保留，既有消费者不受影响）。
--
-- 代价（POC 实测，见 var/evidence/t_135cd9d1/poc_rewrite_cost.txt）：
--   `ADD COLUMN ... GENERATED ... STORED` **不能 instant**，必须重写整表并持
--   ACCESS EXCLUSIVE 锁。同构克隆表（172,959 行 / 含全部索引）实测重写
--   ~2.6 s（UNLOGGED，是生产的下界；生产还要写 WAL）。
--   四条 ADD COLUMN 写进**同一条 ALTER TABLE** ⇒ 只重写一遍（分开写会各重写一遍）。
--
-- 幂等：ADD COLUMN IF NOT EXISTS + CREATE OR REPLACE VIEW，可反复执行。
-- 依赖：021（生成列底座）、028（视图的窄列形状）
-- 回滚：schema/rollback/029_shot_tags_generated_cols_4kinds.sql（DROP COLUMN，
--       生成列无独立信息，tags 仍是正本 ⇒ 零数据损失）
-- ============================================================================
BEGIN;

-- 锁等待快速失败：拿不到 ACCESS EXCLUSIVE 就整体回滚（migrate.py 会退避重试），
-- 绝不把 DDL 排在锁队列里堵住后面的面板查询。
SET LOCAL lock_timeout = '3s';

ALTER TABLE shots
    ADD COLUMN IF NOT EXISTS f_category text GENERATED ALWAYS AS (tags->>'category') STORED,
    ADD COLUMN IF NOT EXISTS f_rhythm   text GENERATED ALWAYS AS (tags->>'rhythm')   STORED,
    ADD COLUMN IF NOT EXISTS f_place    text GENERATED ALWAYS AS (tags->>'place')    STORED,
    ADD COLUMN IF NOT EXISTS f_action   text GENERATED ALWAYS AS (tags->>'action')   STORED;

-- 这四个维度是等值匹配（`= any(array)`），选中率高（place 最高 32%），
-- 走 Seq Scan 而不是索引；给足统计信息目标让 planner 估准。
ALTER TABLE shots ALTER COLUMN f_category SET STATISTICS 500;
ALTER TABLE shots ALTER COLUMN f_rhythm   SET STATISTICS 500;
ALTER TABLE shots ALTER COLUMN f_place    SET STATISTICS 500;
ALTER TABLE shots ALTER COLUMN f_action   SET STATISTICS 500;

-- 重写后立刻让 planner 拿到统计（否则首次查询按默认估算挑错计划）。
ANALYZE shots (f_category, f_rhythm, f_place, f_action);

-- 视图：只在末尾追加 4 列（前 31 列必须一字不差，否则 CREATE OR REPLACE 会拒绝）。
CREATE OR REPLACE VIEW v_shots_searchable AS
    SELECT s.shot_id,
           s.asset_id,
           s.idx,
           s.start_sec,
           s.end_sec,
           s.dur_sec,
           s.motion_band,
           s.motion_value,
           s.tagged_at,
           s.tags,
           a.title,
           a.bvid,
           a.subject_class                       AS asset_subject_class,
           a.subject_subclass                    AS asset_subject_subclass,
           a.media_type                          AS asset_media_type,
           a.quality_status,
           a.local_path,
           a.ingested_at,
           -- ↓↓↓ 028 追加 ↓↓↓
           s.f_search_text,
           s.f_shot_scale,
           s.f_camera,
           s.f_subject_class,
           s.f_subject_subclass,
           s.f_media_type,
           s.f_semantic_tagged,
           s.f_usability,
           s.f_mood_primary,
           s.f_mood,
           s.f_subject,
           s.f_frame,
           s.f_direction,
           -- ↓↓↓ 029 追加（顺序不可变，只能往后加）↓↓↓
           s.f_category,
           s.f_rhythm,
           s.f_place,
           s.f_action
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE a.quality_status NOT IN ('rejected', 'duplicate');

COMMENT ON VIEW v_shots_searchable IS
    '可检索镜头集合：shots ⋈ assets，物理排除 quality_status IN (rejected, duplicate)。检索层（/api/search、scripts/search_cli.py、agent 引用）一律从这里取，不直接 JOIN 表——「哪些镜头可被搜到」从此只有一处定义。schema/028 起额外暴露 f_search_text / f_shot_scale / f_camera / f_subject_class / f_subject_subclass / f_media_type 等窄列；schema/029 再补 f_category / f_rhythm / f_place / f_action。至此词表全部 11 个 kind 的 WHERE 都只读窄列，检索 WHERE 里不存在任何 tags->> 逐行取值。';

COMMIT;
