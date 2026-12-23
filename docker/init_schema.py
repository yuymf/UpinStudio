#!/usr/bin/env python3
"""容器首启初始化：等库就绪 → 按**迁移账本**把 schema/*.sql 补齐 → 退出。

一句话纪律：**半套 schema 不起服务**，而且「齐不齐」必须由账本/指纹证明，不许靠猜。

事故现场（卡 t_38089aa0）：旧版只要 `public.assets` 存在就判定「已初始化」。于是
031b 一炸 → 容器退出 → compose 的 `restart: unless-stopped` 把它拉起来 → 001~030
已建表 → 「跳过初始化」→ 面板照常起、healthcheck 照常绿，而库里根本没有
`batch_jobs.heartbeat_at`：`/api/import/queue` 恒 500、worker 崩溃循环、上传永远
pending。响亮失败被 restart 变成了静默半套。

设计决定
--------
1. **连接必须 autocommit**：`CREATE INDEX CONCURRENTLY`（schema/031b）不能坐在事务块里。
   psycopg3 的 `autocommit=False` 会在语句前显式 BEGIN → 当场 `ActiveSqlTransaction`
   （本卡实测：默认事务下单语句 CONCURRENTLY 必炸、autocommit 下放行）。autocommit 下
   「整文件一条 execute」与生产 `scripts/migrate.py` 同一手法：多语句串仍被服务端包成
   **一个隐式事务**（原子性没丢 —— 实测第二条失败时第一条不残留），单语句 CONCURRENTLY
   按顶层语句放行，这正是 031b 文件头要求「本文件只有一条语句」的原因。
   ⇒ 推论：CONCURRENTLY 必须独占一个文件。混进别的语句照旧 `ActiveSqlTransaction`，
     FATAL 会直说怎么拆。**不许**为了绕过报错把 CONCURRENTLY 从 SQL 里删掉 ——
     那会在生产建 n-gram 索引时锁全表，是两个口径。
2. **迁移账本 `schema_migrations(version, checksum, applied_at, duration_ms)` 按文件记账**：
   每成功一个文件立刻写一行；记账与执行是两次 execute（账本行绝不能坐进 CONCURRENTLY
   那条语句的事务里）。文件幂等是仓内既有约定（IF NOT EXISTS / OR REPLACE），所以
   「文件已生效、记账前崩」最坏是多跑一次那一个文件，不会漏记。
3. **三种库三种命**（`already_initialized()` 那种「看见 assets 就当齐套」作废）：
   * **空库**（public 里没有业务表）→ 全量按序应用，一次跑完（验收：一次启动 RestartCount=0）；
   * **本工具管过的库**（有账本）→ 缺的补、checksum 漂移的重跑；补不齐就 FATAL，
     绝不带着缺口起服务。断点续跑与镜像升级都走这一条；
   * **别人家的库**（有业务表、没账本）→ 先拿**指纹**（`FINGERPRINTS`，见下）判它齐不齐：
     齐 → 只记账、不重放任何 DDL（`INSP_SCHEMA_ADOPT=0` 可关掉这个默认行为）；
     不齐 → **拒绝启动**并点名「缺哪个对象 → 归属哪个迁移文件」，remedy 是
     `INSP_SCHEMA_RESUME=1`（显式批准在这个库上按序重放幂等迁移）或生产口径的
     `scripts/migrate.py`。默认永远是停下来，不是端出去骗 healthcheck。
4. **指纹 = 可查证的对象存在性**，不是「跑没跑过」。它同时是初始化收尾断言：初始化完成
   的定义不是「日志跑到底」，而是代码真正要用的对象在库里（t_197b0e8a 的现场就是缺
   `batch_jobs.heartbeat_at` 让 worker 无限重启，而面板一路绿灯）。
   覆盖近期/高风险的 14 个文件；剩下没有指纹的旧文件在 adopt 时会被明说了「没被证明」。
5. **CONCURRENTLY 的残骸要清、要验**：构建失败会留下 `indisvalid=false` 的同名索引，而
   `IF NOT EXISTS` 把它当「已存在」直接跳过 → 索引永久缺失且没人发现。所以这类文件应用
   **前**按名字清 INVALID 残留，**后**断言索引存在且 valid；断言不过 = FATAL。
6. **DDL 撞锁快速失败再退避重试**（沿 `scripts/migrate.py` 的口径）：`SET lock_timeout` +
   有限次重试。排在 ACCESS EXCLUSIVE 队列里陪长事务等几十分钟会把面板查询一起堵死。
7. **重放容错只认「对象已存在」这一类冲突**：撞 Duplicate*/UniqueViolation → 认定效果已在
   库里，记账后继续；其它异常一律 FATAL（不猜、不吞、不把半套端出去）。
8. **跳过 `schema/rollback/`**：glob 只扫本层（回滚脚本名字带 999_，排在最后最毒）。

用法（由 docker/entrypoint-panel.sh 调用，不给人手跑）：
    python /app/docker/init_schema.py

可用 env（compose 用 INSP_* 透传，见 docker-compose.{lite,full}.yml 与 docker/selfhost.env.example）：
    INSP_SCHEMA_DIR              默认 /app/schema
    INSP_DB_WAIT_SEC             等库上限，默认 180
    INSP_SCHEMA_RESUME=1         批准在「没有账本的既有库」上补跑缺失迁移
    INSP_SCHEMA_ADOPT=0          关掉「既有库指纹齐 → 只记账」这个默认行为
    INSP_SCHEMA_LOCK_TIMEOUT_MS  单次 DDL 等锁上限，默认 5000
    INSP_SCHEMA_ATTEMPTS         撞锁重试次数，默认 5
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from pathlib import Path

import psycopg
from psycopg import errors as pgerrors
from psycopg import sql as pgsql

SCHEMA_DIR = Path(os.environ.get("INSP_SCHEMA_DIR", "/app/schema"))
WAIT_SECONDS = int(os.environ.get("INSP_DB_WAIT_SEC", "180"))
LOCK_TIMEOUT_MS = int(os.environ.get("INSP_SCHEMA_LOCK_TIMEOUT_MS", "5000"))
ATTEMPTS = max(1, int(os.environ.get("INSP_SCHEMA_ATTEMPTS", "5")))
#: 既有库指纹齐套时是否只记账（默认开；关掉它就变成「一律停下来问人」）
ADOPT = os.environ.get("INSP_SCHEMA_ADOPT", "1").strip().lower() not in {"0", "false", "no", "off"}
#: 人工批准：在「没有账本」的既有库上重放缺失迁移（默认关 = 拒绝启动）
RESUME = os.environ.get("INSP_SCHEMA_RESUME", "").strip().lower() in {"1", "true", "yes", "on"}

#: 迁移账本（本文件是唯一写入者）。version = schema 文件名
LEDGER_TABLE = "schema_migrations"
#: 旧版（卡 t_197b0e8a 的临时修法）的单行台账；只读，用来在它面前不再重复声明「我不知道」
LEGACY_MARKER_TABLE = "schema_init_marker"

#: 「这是个有业务的库」的证据。只用于判**空库/非空库**；
#: 「迁移齐不齐」由账本 + 指纹负责，与这几个名字无关。
BUSINESS_TABLES = ("assets", "shots", "batch_jobs")

#: 「效果已经在库里」这一类冲突：续跑时可以安全记账跳过（见模块头第 7 条）
ALREADY_PRESENT = (
    pgerrors.DuplicateTable,
    pgerrors.DuplicateColumn,
    pgerrors.DuplicateObject,
    pgerrors.DuplicateFunction,
    pgerrors.UniqueViolation,
)

#: 不能坐在事务块里的语句（autocommit 也救不了「把它们和别的语句塞进同一条串」）
NON_TX_RE = re.compile(
    r"\b(?:CREATE|DROP|REINDEX)\s+(?:UNIQUE\s+|FULL\s+)?INDEX\s+CONCURRENTLY\b",
    re.IGNORECASE,
)
#: CREATE INDEX CONCURRENTLY [IF NOT EXISTS] <name>
NEW_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)",
    re.IGNORECASE,
)

#: 指纹：某个迁移「真的生效了」的可查证对象。只列代码真正依赖、且这轮事故涉及的近期迁移，
#: 每一项都会在全新栈首启的实测里过一遍 —— 对象名写错 = 首启当场 FATAL，藏不住。
#: 两个用途：① 判既有库能否 adopt；② 初始化收尾断言。
FINGERPRINTS: dict[str, tuple[str, ...]] = {
    "001_init.sql": ("table:assets", "table:shots"),
    "004_batch_ingest.sql": (
        "table:batch_jobs", "table:batch_job_items",
        "column:batch_job_items.error_reason", "index:idx_batch_jobs_status",
    ),
    "014_storage_tier.sql": ("column:assets.storage_tier",),
    "015_audio_library.sql": ("table:audio_tracks", "table:sfx_library"),
    "023_cinematic_techniques.sql": ("table:cinematic_techniques",),
    "026_sfx_external.sql": ("table:sfx_external",),
    "027_shot_palette_v2.sql": ("column:shots.color_presence",),
    "028_search_view_narrow_cols.sql": ("view:v_shots_searchable",),
    "029_shot_tags_generated_cols_4kinds.sql": ("column:shots.f_category",),
    "030_local_import_queue.sql": ("constraint:batch_jobs.batch_jobs_status_chk",),
    "030_search_synonyms.sql": ("table:search_synonyms", "column:search_synonyms.concept"),
    "031_search_ngram_index.sql": ("function:insp_ngram_tsv",),
    "031b_search_ngram_index_build.sql": ("index-valid:idx_shots_ngram_search_v1",),
    "032_batch_jobs_worker.sql": (
        "column:batch_jobs.worker_id", "column:batch_jobs.heartbeat_at",
        "column:batch_jobs.attempts",
    ),
}


def log(msg: str) -> None:
    print(f"[init_schema] {msg}", flush=True)


def _dsn() -> str:
    """复用生产同一套解析顺序：DATABASE_URL → 仓库 .env（容器内无）→ PG* 分项。"""
    sys.path.insert(0, "/app")
    from panel import config  # noqa: PLC0415

    return config.database_url()


def wait_for_db(dsn: str) -> None:
    deadline = time.time() + WAIT_SECONDS
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with psycopg.connect(dsn, connect_timeout=3):
                return
        except Exception as exc:  # noqa: BLE001 - 连接期任何异常都当「还没好」
            last = exc
            time.sleep(1)
    sys.exit(
        f"FATAL: 数据库 {WAIT_SECONDS}s 内未就绪（{type(last).__name__}: {last}）。"
        f"检查 db 容器 healthcheck 与 DATABASE_URL。"
    )


def schema_files() -> list[Path]:
    if not SCHEMA_DIR.is_dir():
        sys.exit(f"FATAL: 找不到 schema 目录 {SCHEMA_DIR}")
    # glob 只扫本层，天然跳过 rollback/ 子目录；再按文件名排序（001 → 032）
    return sorted(p for p in SCHEMA_DIR.glob("*.sql") if p.is_file())


def checksum_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


# --------------------------------------------------------------------- 迁移账本
def ledger_exists(conn: psycopg.Connection) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT to_regclass('public.{LEDGER_TABLE}') IS NOT NULL")
        return bool(cur.fetchone()[0])


def ensure_ledger(conn: psycopg.Connection) -> None:
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
                version     text PRIMARY KEY,
                checksum    text NOT NULL,
                applied_at  timestamptz NOT NULL DEFAULT now(),
                duration_ms integer)"""
    )
    # 账本表可能已经被**另一个写入者**建成别的形状：`scripts/migrate.py`（v2，卡 t_2857ed17）
    # 建的是 `schema_migrations(version text primary key, applied_at timestamptz)` —— 没有
    # checksum / duration_ms，且 version 是**词干**（`030_search_synonyms`）而不是文件名。
    # 生产库现在就是这种形状（38 行）。不在读取前补齐列的话，本容器首启会在
    # `SELECT version, checksum` 处 `UndefinedColumn: column "checksum" does not exist`
    # 直接崩掉（本卡实测：var/evidence/t_aacf0c3f/08_init_schema_on_migrate_ledger.log）。
    # 补列是纯增量、幂等；旧行的 checksum 为 NULL = 「应用过但没留指纹」，由 read_ledger
    # 按当前文件补记，不重放 DDL。
    conn.execute(f"ALTER TABLE {LEDGER_TABLE} ADD COLUMN IF NOT EXISTS checksum text")
    conn.execute(f"ALTER TABLE {LEDGER_TABLE} ADD COLUMN IF NOT EXISTS duration_ms integer")
    conn.execute(
        f"COMMENT ON TABLE {LEDGER_TABLE} IS "
        "'容器首启迁移账本（docker/init_schema.py 与 scripts/migrate.py 共用）：一行 = 一个 "
        "schema 文件已生效。缺行 = 半套 schema，本工具据此拒绝启动。'"
    )


def version_key(version: str) -> str:
    """账本 version 归一成**文件词干**。

    两个写入者历史上有两种写法：容器写 `030_search_synonyms.sql`（文件名），
    `scripts/migrate.py` 写 `030_search_synonyms`（词干）。同一个文件被记成两行会让
    「缺行 / 漂移」判定互相打架，所以读的时候统一按词干对齐。
    """
    return version[:-4] if version.endswith(".sql") else version


def read_ledger(conn: psycopg.Connection) -> dict[str, str | None] | None:
    """返回 {文件词干: checksum}；账本表不存在返回 **None**（= 不是本工具初始化的库）。

    checksum 为 None = 这一行是旧写入者（migrate.py v2）记的，没有指纹。
    这类行**不当作漂移**（否则升级首启会把全部历史迁移重放一遍），由调用方按当前文件补记。
    """
    if not ledger_exists(conn):
        return None
    with conn.cursor() as cur:
        # **先探列再读**：migrate.py v2 建的账本没有 checksum 列，直接
        # `SELECT version, checksum` 会在读取阶段 UndefinedColumn 崩掉容器首启
        # （ensure_ledger 在这之后才跑，救不了第一次读）。
        cur.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema='public' "
            "AND table_name=%s AND column_name='checksum' LIMIT 1", (LEDGER_TABLE,))
        if cur.fetchone():
            cur.execute(f"SELECT version, checksum FROM {LEDGER_TABLE}")
        else:
            cur.execute(f"SELECT version, NULL::text FROM {LEDGER_TABLE}")
        rows = cur.fetchall()
    out: dict[str, str | None] = {}
    for version, checksum in rows:
        key = version_key(version)
        if checksum:
            out[key] = checksum            # 有指纹的行优先（同一文件的两行里它是可信的那行）
        else:
            out.setdefault(key, None)
    return out


def record(conn: psycopg.Connection, version: str, checksum: str,
           duration_ms: int | None) -> None:
    """记账。version 统一写**词干**（与 scripts/migrate.py 同一口径，避免一个文件两行）。

    旧写法（带 .sql 的行）如果还在表里，由 read_ledger 归一，不影响判定。
    """
    conn.execute(
        f"""INSERT INTO {LEDGER_TABLE} (version, checksum, applied_at, duration_ms)
            VALUES (%s, %s, now(), %s)
            ON CONFLICT (version) DO UPDATE SET checksum = EXCLUDED.checksum,
                applied_at = now(), duration_ms = EXCLUDED.duration_ms""",
        (version_key(version), checksum, duration_ms),
    )


def legacy_marker_note(conn: psycopg.Connection) -> str:
    """旧版单行台账（如果存在）只作为线索打印，不参与判定 —— 判定只看账本 + 指纹。"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT to_regclass('public.{LEGACY_MARKER_TABLE}') IS NOT NULL")
        if not cur.fetchone()[0]:
            return ""
        try:
            cur.execute(f"SELECT complete, applied FROM {LEGACY_MARKER_TABLE} WHERE id = 1")
            row = cur.fetchone()
        except Exception:  # noqa: BLE001 - 旧表结构不认识也不能影响判定
            return ""
    if not row:
        return ""
    return (f"（顺带看到旧版台账 {LEGACY_MARKER_TABLE}：complete={row[0]} "
            f"applied={len(row[1] or [])} 项，已作废，仅作线索）")


# --------------------------------------------------------------------- 库的状态
def has_business_tables(conn: psycopg.Connection) -> bool:
    """public 里除账本外还有任何表/物化视图/视图 → 这不是空库。

    不只看 BUSINESS_TABLES 那几个名字：别人手工建过一张表也算「别人家的库」，
    在这种库上重放整套迁移必须先有人签字。
    """
    with conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) FROM pg_class c
               JOIN pg_namespace n ON n.oid = c.relnamespace
              WHERE n.nspname = 'public'
                AND c.relkind IN ('r', 'p', 'm', 'v', 'f')
                AND c.relname <> %s""",
            (LEDGER_TABLE,),
        )
        return int(cur.fetchone()[0]) > 0


def missing_fingerprints(conn: psycopg.Connection, specs: list[str]) -> list[str]:
    """逐个查指纹对象，返回库里**没有**的 spec。查询自身出错按「缺」处理（绝不放行）。"""
    missing: list[str] = []
    for spec in specs:
        kind, _, ref = spec.partition(":")
        ok = False
        try:
            with conn.cursor() as cur:
                if kind == "index-valid":
                    cur.execute(
                        """SELECT COALESCE(bool_and(i.indisvalid), false)
                           FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public' AND c.relname = %s""",
                        (ref,),
                    )
                    row = cur.fetchone()
                    ok = bool(row and row[0])
                elif kind in ("table", "view", "index"):
                    cur.execute("SELECT to_regclass('public.' || %s) IS NOT NULL", (ref,))
                    ok = bool(cur.fetchone()[0])
                elif kind == "column":
                    tbl, _, col = ref.partition(".")
                    cur.execute(
                        "SELECT 1 FROM information_schema.columns WHERE table_schema='public' "
                        "AND table_name=%s AND column_name=%s LIMIT 1",
                        (tbl, col),
                    )
                    ok = cur.fetchone() is not None
                elif kind == "constraint":
                    tbl, _, name = ref.partition(".")
                    cur.execute(
                        "SELECT 1 FROM pg_constraint WHERE conname=%s "
                        "AND connamespace='public'::regnamespace "
                        "AND conrelid = ('public.' || %s)::regclass LIMIT 1",
                        (name, tbl),
                    )
                    ok = cur.fetchone() is not None
                elif kind == "function":
                    cur.execute(
                        "SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                        "WHERE n.nspname='public' AND p.proname=%s LIMIT 1",
                        (ref,),
                    )
                    ok = cur.fetchone() is not None
                else:
                    raise ValueError(f"未知指纹类型：{spec}")
        except Exception as exc:  # noqa: BLE001 - 指纹查询失败按「缺」处理
            log(f"WARN 指纹查询异常 {spec}：{type(exc).__name__}: {exc} → 按缺失处理")
            ok = False
        if not ok:
            missing.append(spec)
    return missing


def fingerprint_gaps(conn: psycopg.Connection) -> dict[str, list[str]]:
    """{有指纹的迁移文件: [缺失对象]}。空 dict = 指纹覆盖的部分全在。"""
    gaps: dict[str, list[str]] = {}
    for version, specs in FINGERPRINTS.items():
        miss = missing_fingerprints(conn, list(specs))
        if miss:
            gaps[version] = miss
    return gaps


# --------------------------------------------------------------------- 应用文件
def _reset(conn: psycopg.Connection) -> None:
    """出错后把连接清干净（文件自带 BEGIN 时服务端事务会停在 aborted 态）。
    autocommit 下没有事务时 rollback() 是无害空操作。"""
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - 别让清理异常盖掉真正的根因
        pass


def drop_invalid_leftovers(conn: psycopg.Connection, names: list[str]) -> None:
    """清掉 CONCURRENTLY 失败留下的 `indisvalid=false` 同名索引 —— 它会让
    `CREATE INDEX CONCURRENTLY IF NOT EXISTS` 以为自己已经建好了（永久缺失且没人发现）。
    只能普通 DROP：DROP INDEX CONCURRENTLY 不许出现在事务/DO 里，这里是独立单语句，合法。"""
    for name in names:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                  WHERE n.nspname='public' AND c.relname=%s AND NOT i.indisvalid LIMIT 1""",
                (name,),
            )
            bad = cur.fetchone() is not None
        if bad:
            log(f"  清理 INVALID 残留索引 {name}（上次 CONCURRENTLY 构建的残骸）")
            conn.execute(pgsql.SQL("DROP INDEX IF EXISTS {}").format(
                pgsql.Identifier("public", name)))


def assert_indexes_built(conn: psycopg.Connection, names: list[str], version: str) -> None:
    """CONCURRENTLY 的断言：索引必须在、必须 valid。缺一律 FATAL —— 不交给「以后变慢了再说」。"""
    for name in names:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COALESCE(bool_and(i.indisvalid), false), count(*)
                   FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   LEFT JOIN pg_index i ON i.indexrelid = c.oid
                  WHERE n.nspname='public' AND c.relname=%s""",
                (name,),
            )
            row = cur.fetchone()
        if not row or row[1] == 0:
            sys.exit(f"FATAL: {version} 跑完了但索引 {name} 不存在 —— CONCURRENTLY 没落库，"
                     f"这不算已初始化")
        if not row[0]:
            sys.exit(f"FATAL: 索引 {name} 存在但 indisvalid=false（{version} 的 CONCURRENTLY "
                     f"构建没成功）。这种残骸会被 IF NOT EXISTS 永久跳过，库里就是半套 schema，"
                     f"拒绝起服务。")


def apply_file(conn: psycopg.Connection, path: Path) -> int:
    """应用一个迁移文件，返回耗时 ms。撞锁 = lock_timeout 快速失败 + 退避重试。

    失败不在这里吞：调用方负责记账与 FATAL。CONCURRENTLY 文件先清残骸、跑完断言 valid。
    """
    sql_text = path.read_text(encoding="utf-8")
    conc_names = NEW_INDEX_RE.findall(sql_text) if NON_TX_RE.search(sql_text) else []
    if conc_names:
        drop_invalid_leftovers(conn, conc_names)
    started = time.time()
    last: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            conn.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")
            conn.execute(sql_text)
            conn.execute("SET lock_timeout = 0")
            if conc_names:
                assert_indexes_built(conn, conc_names, path.name)
            return round((time.time() - started) * 1000)
        except ALREADY_PRESENT as exc:
            _reset(conn)
            conn.execute("SET lock_timeout = 0")
            log(f"  ≈ {path.name}（效果已存在：{type(exc).__name__}，记账续跑）")
            return round((time.time() - started) * 1000)
        except Exception as exc:  # noqa: BLE001 - 分类后才决定重试还是认命
            _reset(conn)
            last = exc
            cls = type(exc).__name__
            if cls == "ActiveSqlTransaction" and NON_TX_RE.search(sql_text):
                sys.exit(
                    f"FATAL: {path.name} 把 CONCURRENTLY 和其它语句混在同一个文件 —— "
                    f"autocommit 下多语句串仍是一个隐式事务，CONCURRENTLY 必炸。\n"
                    f"       正确做法照 schema/031b：CONCURRENTLY 单独占一个只含一条语句的文件。"
                    f"**不许**把 CONCURRENTLY 删掉绕过（那会在生产建索引时锁全表）。"
                )
            if attempt < ATTEMPTS and cls == "LockNotAvailable":
                wait = min(2 ** attempt, 20)
                log(f"  … {path.name} 第 {attempt}/{ATTEMPTS} 次拿不到锁（{cls}），{wait}s 后重试")
                conn.execute("SET lock_timeout = 0")
                time.sleep(wait)
                continue
            break
    conn.execute("SET lock_timeout = 0")
    sys.exit(
        f"FATAL: {path.name} 应用失败：{type(last).__name__}: {last}\n"
        f"       已成功的文件都记在 {LEDGER_TABLE} 里；修好后重启容器会从断点续跑。\n"
        f"       但**账本不齐本容器就拒绝起服务** —— 不再拿半套 schema 骗 healthcheck。"
    )


def apply_files(conn: psycopg.Connection, files: list[Path], ledger: dict[str, str | None],
                todo: list[Path], header: str) -> None:
    """按文件名顺序应用 `todo`，每成功一个立即记账（断点续跑的最小单位）。"""
    log(f"{header}：待应用 {len(todo)}/{len(files)} 个文件")
    started = time.time()
    for path in todo:
        again = path.stem in ledger
        if again:
            log(f"  ↻ {path.name}（checksum 漂移，重新应用：迁移文件必须幂等）")
        ms = apply_file(conn, path)
        ck = checksum_of(path)
        ledger[path.stem] = ck
        record(conn, path.stem, ck, ms)
        log(f"  {'↻' if again else '✓'} {path.name}")
    log(f"{header} 完成：本轮 {len(todo)} 个，用时 {time.time() - started:.2f}s")


# --------------------------------------------------------------------- 拒绝启动
def refuse(title: str, lines: list[str]) -> None:
    body = "\n".join(f"       {ln}" for ln in lines)
    sys.exit(
        f"FATAL: {title}\n{body}\n"
        f"       本容器**拒绝起服务**。半套 schema 起来只会让 API 恒 500、worker 崩溃循环，\n"
        f"       而 /health 与登录、画册一路绿灯 —— 那正是卡 t_38089aa0 的现场。"
    )


# --------------------------------------------------------------------- 词表 seed
def ensure_taxonomies(conn) -> None:
    """taxonomies 为空 → 从 vendor/reelbench/taxonomy.py 灌受控词表 seed。

    生产 seed 历史上靠 `scripts/taxonomy_tool.py --sync-db` 手工跑一次，**不在
    schema/*.sql 里**。于是全新容器首启（lite-verify 栈实测踩中，卡 t_bf04dc18）：
    006 的 fn_assets_validate_class 拿空词表校验 assets.media_type，
    第一支本地导入直接 CheckViolation —— 自托管用户装完即用必踩。
    镜像没 COPY scripts/vendor 时只警告不崩（那是打包侧的既定 TODO，报错指得到根因）。
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.taxonomies') IS NOT NULL")
        if not cur.fetchone()[0]:
            return
        cur.execute("SELECT count(*) FROM taxonomies")
        n = int(cur.fetchone()[0])
    if n:
        log(f"taxonomies 已有 {n} 行 → 跳过 seed")
        return
    try:
        for p in ("/app", "/app/scripts"):
            if p not in sys.path:
                sys.path.insert(0, p)
        import taxonomy_tool  # noqa: PLC0415  （scripts 侧唯一实现，不在这里重抄词表）

        counts = taxonomy_tool.sync_db(conn)
        log(f"受控词表已灌入 {sum(counts.values())} 行")
    except Exception as exc:  # noqa: BLE001 - 观测面：起不来词表不等于起不来面板
        log(f"WARN 受控词表 seed 失败（镜像需 COPY scripts/ 与 vendor/）："
            f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------- 主流程
def main() -> None:
    dsn = _dsn()
    wait_for_db(dsn)

    # autocommit 是硬要求（CONCURRENTLY），不是风格偏好 —— 见模块头第 1 条
    with psycopg.connect(dsn, autocommit=True) as conn:
        files = schema_files()
        ledger = read_ledger(conn)
        total = len(files)

        if not has_business_tables(conn):
            # ---------------- A. 空库：全量首启 ----------------
            ensure_ledger(conn)
            ledger = read_ledger(conn) or {}
            apply_files(conn, files, ledger, files, "空库 → 全量初始化")

        elif ledger is not None:
            # ---------------- B. 本工具管过的库：按账本补缺 ----------------
            ensure_ledger(conn)            # 幂等补列：让旧写入者的账本也能带 checksum
            missing = [p for p in files if p.stem not in ledger]
            stale = [p for p in files
                     if ledger.get(p.stem) and checksum_of(p) != ledger[p.stem]]
            ghost = sorted(set(ledger) - {p.stem for p in files})
            if ghost:
                log(f"WARN 账本里有 {len(ghost)} 行在镜像里找不到文件（镜像比库旧？）："
                    f"{', '.join(ghost)}")
            # 旧写入者（scripts/migrate.py v2）记的行没有 checksum：按当前文件补记，
            # **不重放任何 DDL**（这些文件确实已生效 —— 收尾的指纹断言会兜底）。
            unhashed = [p for p in files if p.stem in ledger and not ledger[p.stem]]
            if unhashed:
                for p in unhashed:
                    ledger[p.stem] = checksum_of(p)
                    record(conn, p.stem, ledger[p.stem], None)
                log(f"账本里 {len(unhashed)} 行没有 checksum（旧写入者记的），已按当前文件补记，"
                    f"未执行任何 DDL")
            todo = missing + stale
            if todo:
                apply_files(conn, files, ledger, todo,
                            f"账本缺口补跑（缺 {len(missing)}、漂移 {len(stale)}）")
            else:
                log(f"账本齐全 {total}/{total} → 跳过初始化（幂等）")

        else:
            # ---------------- C. 别人家的库：有业务表、没账本 ----------------
            note = legacy_marker_note(conn)
            gaps = fingerprint_gaps(conn)
            if not gaps:
                # 指纹全过 = 近期迁移确实都生效过（旧文件按顺序依赖推定）。只记账，不动数据。
                if not ADOPT:
                    refuse(
                        f"库里已有业务表但没有 {LEDGER_TABLE} 账本（不是本容器初始化的库）"
                        f"{note}。{len(FINGERPRINTS)} 个指纹文件的对象全在，"
                        f"剩下 {total - len(FINGERPRINTS)} 个没有指纹、无法证明。",
                        [
                            "你设了 INSP_SCHEMA_ADOPT=0（既有库一律停下来），所以本容器"
                            "连账本都没写。要继续跑二选一：",
                            "    a) 签字 adopt（只写账本、不执行任何迁移）：去掉该 env 或设 =1",
                            "    b) 自己核对后放行：scripts/migrate.py --dry-run + psql 逐表确认，"
                            "再设 INSP_SCHEMA_RESUME=1 让它按序补跑并记账",
                        ],
                    )
                ensure_ledger(conn)
                for path in files:
                    record(conn, path.stem, checksum_of(path), None)
                log(f"ADOPT：判为既有已迁移库（指纹 {len(FINGERPRINTS)} 项全过）→ 写入 "
                    f"{total} 行账本，**未执行任何 DDL**；另有 "
                    f"{total - len(FINGERPRINTS)} 个文件靠顺序依赖推定，未被证明" + note)
            elif not RESUME:
                detail = [f"{v} → 缺 {', '.join(objs)}" for v, objs in sorted(gaps.items())]
                refuse(
                    f"库里已有业务表、没有 {LEDGER_TABLE} 账本，且**指纹确认缺迁移**"
                    f"（半套 schema）{note}：",
                    detail
                    + [
                        f"另有 {total - len(FINGERPRINTS)} 个无指纹文件同样无法确认，一律按未应用处理。",
                        "补齐 = 在本库上按序重放幂等迁移，需要你显式批准：",
                        "    INSP_SCHEMA_RESUME=1 docker compose --env-file .env.selfhost "
                        "-f docker-compose.lite.yml up -d",
                        "或按生产口径手动跑 scripts/migrate.py（带锁超时与重试），跑完再 up。",
                    ],
                )
            else:
                detail = [f"{v} → 缺 {', '.join(objs)}" for v, objs in sorted(gaps.items())]
                log("RESUME=1：既有库（无账本）缺迁移，按序补跑。已确证缺口：\n         "
                    + "\n         ".join(detail))
                ensure_ledger(conn)
                ledger = {}
                apply_files(conn, files, ledger, files, "既有库补跑（RESUME）")

        # ---------------- 收尾：词表 seed + 指纹断言 ----------------
        ensure_taxonomies(conn)
        gaps = fingerprint_gaps(conn)
        if gaps:
            refuse(
                "初始化跑完了但指纹断言不过 —— 库里仍缺代码要用的对象：",
                [f"{v} → 缺 {', '.join(objs)}" for v, objs in sorted(gaps.items())],
            )
        final = read_ledger(conn) or {}
        log(f"收尾自检 OK：账本 {len(final)}/{total} 行，指纹 "
            f"{sum(len(v) for v in FINGERPRINTS.values())} 个对象全部在库")


if __name__ == "__main__":
    main()
