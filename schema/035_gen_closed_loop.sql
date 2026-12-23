-- ============================================================================
-- 035_gen_closed_loop.sql — 复刻闭环的两张表：产物登记 `gen_jobs` + 裁判账本
-- `prompt_fidelity`（卡 t_2096011b）
--
-- 这一卡是「数据集 + 评测」，不是「出片服务」：面板只导出 bundle，生成执行器在面板
-- 之外；产物回到 `DATA_ROOT/gen/<job_id>/`，用**同一套像素级实测器**与当初的意图对账。
-- 所以这两张表记录的是「意图 ↔ 实测」的账，不是素材本身。
--
-- ---------------------------------------------------------------------------
-- 为什么产物默认**不进 `assets` / `shots` 主表**
-- ---------------------------------------------------------------------------
-- 库里 17.4 万镜是「人类作品的参照系」。AI 产物一旦混进 `shots`，分面计数、技法
-- 命中率、统计条全部被稀释，而且稀释量随每次生成波动 —— 检索面就再也不能回答
-- 「这类镜头长什么样」。所以：裁判与 bundle 全程不写主表；只有**人审之后显式
-- promote** 才会经现有 local_import 通道入库，且带 `assets.source='generated'`
-- 标记，由 `panel/db.py` 的子句把它挡在默认检索面之外。
--
-- ---------------------------------------------------------------------------
-- 为什么 `target_model` 只出现在这里，而**不动 `cinematic_techniques`**
-- ---------------------------------------------------------------------------
-- 跟模型强绑定的是「措辞」，不是「镜头事实」。技法字典的主键 `(kind, code)` 是
-- 镜头事实的词表，改了它整条「按运镜找镜头 → 拼 prompt」的路都断。模型维度只
-- 在评测账上出现：「`camera/push-in` 在 `h3` 上 20 次生成命中 12 次 = 62%」。
--
-- ---------------------------------------------------------------------------
-- `target_model` 闭集：两张表各写一份 CHECK，代价由契约测试兜
-- ---------------------------------------------------------------------------
-- 本想用 `CREATE DOMAIN gen_target_model` 让闭集只有一处定义，**实测被库拒绝**
-- （本机 PG：`CREATE DOMAIN IF NOT EXISTS` → `syntax error at or near "NOT"`，
-- 而迁移文件必须幂等可重跑）。包一层 DO/EXCEPTION 能绕过语法关，但会把「到底允许
-- 哪几个模型」从可读 DDL 变成匿名块，更难审计。于是这里写两份字面 CHECK，
-- 由 `tests/test_gen_closed_loop_t_2096011b.py::test_target_model_checks_match_python`
-- 从 `pg_constraint` 把两张表的取值集合读出来，与 `panel/gen_service.TARGET_MODELS`
-- 逐字比对 —— 任一处漂移立刻红，等效于单一定义。
--
-- ---------------------------------------------------------------------------
-- `gen_jobs.reviewed_by` 用 CHECK 钉死「未审不得成片」
-- ---------------------------------------------------------------------------
-- nijika 席位的禁区：未经人审不得把产物当成品。软规则（注释里写「要先审」）拦不住
-- 任何人，所以写成约束：`status='imported'` 的行必须有非空 `reviewed_by`。
-- 试图绕过应用层直接 `UPDATE status='imported'` 会被库拒绝。
--
-- ---------------------------------------------------------------------------
-- `shot_id` 故意**不建外键**
-- ---------------------------------------------------------------------------
-- `shots` 是被拆镜/并镜/删资产重写的活表（`panel/cutter.py`、`/api/assets/{id}/delete`
-- 走 `ON DELETE CASCADE`）。裁判账本是评测数据，不能因为上游镜头被重新切一刀就静默
-- 消失。溯源靠 `prompt_snapshot` 里的整份意图快照（本来就自证），面板查询用 LEFT JOIN
-- （原镜已删就显示「原镜已删」），不靠级联删。
--
-- 幂等：`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`；两张表都是
--       派生/登记数据，重复执行不产生第二份。
-- 依赖：001（assets/shots 存在即可，无 FK）、023（`cinematic_techniques` 的 code 词表）
-- 回滚：schema/rollback/999_rollback_035.sql
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- gen_jobs：一次「导出 → 生成 → 回灌」的产物登记
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gen_jobs (
    job_id          bigserial PRIMARY KEY,
    shot_id         bigint      NOT NULL,
    target_model    text        NOT NULL
                    CHECK (target_model IN ('h3', 'kling', 'veo', 'generic')),
    -- 导出当时的 prompt.json 全文快照。存快照而不是引用 `shots` 的现值：字典措辞、
    -- 模板版本、标签后面都会变，裁判对账必须拿「生成时真的喂出去的那段话」比。
    prompt_snapshot jsonb       NOT NULL,
    tpl_version     text,
    seed            bigint,
    engine          text,
    -- `DATA_ROOT/gen/<job_id>/...` 的绝对路径。写入前由应用层断言落在 gen 根之内
    -- （见 panel/gen_service.py::guard_output_path 的路径闸门）。
    output_path     text,
    status          text        NOT NULL DEFAULT 'bundle'
                    CHECK (status IN ('bundle', 'rendered', 'judged', 'imported', 'failed')),
    -- 裁判逐维结论（camera / shot_scale / palette），每维 {code, measured, hit}。
    -- 这是 `prompt_fidelity` 的**唯一**数据源：聚合表只由本列重算，不在别处再数一遍。
    verdict         jsonb,
    judged_at       timestamptz,
    reviewed_by     text,
    -- 回灌后 `local_import` 建的队列 job id 与条目 bvid（可空：还没回灌）。
    -- `promoted_bvid` 是 `assets.source_ref` 的回联键：worker 把 `--source-ref=<bvid>`
    -- 原样写进资产行，于是「这条资产是哪一次生成进来的」在库里连得起来。
    promoted_job_id bigint,
    promoted_bvid   text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT gen_jobs_reviewed_gate CHECK (
        status <> 'imported'
        OR (reviewed_by IS NOT NULL AND length(trim(reviewed_by)) > 0)
    ),
    CONSTRAINT gen_jobs_output_status_chk CHECK (
        status = 'bundle' OR output_path IS NOT NULL
    )
);

COMMENT ON TABLE  gen_jobs IS
    '生成产物登记（卡 t_2096011b）：意图快照 + 产物路径 + 裁判结论。bundle/裁判阶段不写 assets/shots。';
COMMENT ON COLUMN gen_jobs.prompt_snapshot IS
    '导出时的 prompt.json 全文（shot_id/tpl_version/prompt_*_tpl/codes/missing/dur_sec/dominant_hex/key_hex/target_model）。裁判只与它对账，不读 shots 现值。';
COMMENT ON COLUMN gen_jobs.verdict IS
    '逐维实测结论 {kind:{code,measured,hit}}；hit=null 表示测不出（不计入 prompt_fidelity.n）。是命中率账本的唯一数据源。';
COMMENT ON COLUMN gen_jobs.reviewed_by IS
    '人审者。为空 = 未审；gen_jobs_reviewed_gate 拦住「未审就 imported」。';
COMMENT ON COLUMN gen_jobs.target_model IS
    'bundle 的必填目标模型（h3/kling/veo/generic）。「模型绑定」落在数据上的唯一位置。';

CREATE INDEX IF NOT EXISTS idx_gen_jobs_shot          ON gen_jobs (shot_id);
CREATE INDEX IF NOT EXISTS idx_gen_jobs_model_status  ON gen_jobs (target_model, status);
CREATE INDEX IF NOT EXISTS idx_gen_jobs_unjudged      ON gen_jobs (created_at)
    WHERE status = 'rendered';

-- ---------------------------------------------------------------------------
-- prompt_fidelity：意图 ↔ 实测的命中率账本（全量重算的派生表）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS prompt_fidelity (
    kind          text NOT NULL CHECK (kind IN ('camera', 'shot_scale', 'palette')),
    -- 意图 code：camera / shot_scale 用 `cinematic_techniques.code` 的词表（逐字对齐
    -- `shots.tags`，见 023 的命名红线）；palette 用意图 `dominant_hex`（#rrggbb）。
    code          text NOT NULL CHECK (code ~ '^([a-z0-9][a-z0-9-]*|#[0-9a-f]{6})$'),
    target_model  text NOT NULL
                  CHECK (target_model IN ('h3', 'kling', 'veo', 'generic')),
    n             integer NOT NULL CHECK (n > 0),
    hit           integer NOT NULL CHECK (hit >= 0 AND hit <= n),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, code, target_model)
);

COMMENT ON TABLE  prompt_fidelity IS
    '措辞→实测命中率（卡 t_2096011b）：如 camera/push-in 在 h3 上 n=20 hit=12。由 gen_jobs.verdict 全量重算（panel/gen_service.refresh_fidelity），不做增量累加。';
COMMENT ON COLUMN prompt_fidelity.n IS
    '该 (kind,code,model) 下**可测**的判决数：hit=null（测不出）不计入。所以 n ≠ 生成总次数。CHECK n>0：一条都不可以不存在的理由存在。';

CREATE INDEX IF NOT EXISTS idx_prompt_fidelity_model ON prompt_fidelity (target_model, kind);

COMMIT;
