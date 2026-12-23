#!/usr/bin/env python3
"""migrate.py — 带版本账本的 schema 迁移器（卡 t_2857ed17 起为 v2）。

账本规则（schema_migrations，由 033 建立）：
  * version = schema/ 文件名去 .sql 的词干（如 `033_shot_embeddings`）；
  * 已记录的跳过，未记录的按文件名序（001 → 00N）应用；
  * 先应用文件、后记账，两个事务分开提交——中间崩溃则重跑该文件，
    所以**每个迁移文件必须幂等**（IF NOT EXISTS / WHERE NOT EXISTS 兜底，
    这是仓内纪律，032 等文件头都有注明）。

CONCURRENTLY 约束（031b 实测先例）：
  `CREATE INDEX CONCURRENTLY` 不能进事务块，而本脚本是「整文件一次 execute」。
  含 CONCURRENTLY 的文件必须是**单语句文件**（033b/033c 同款）。

存量库保护：
  老库（033 之前靠 setup_db.py / 人肉 psql -f 建立）没有账本。若此时盲目重放全部
  历史文件，等于把「每个文件都幂等」的承诺押在 001–032 全体身上——不押。
  检测到「shots 已存在且账本为空」时本脚本 FATAL，要求先跑一次显式基线：

      .venv/bin/python scripts/migrate.py --baseline --through 032_batch_jobs_worker

  （= 把 ≤032 的词干记为已应用、不执行任何 SQL；之后只应用真正的新文件。）

用法：
  .venv/bin/python scripts/migrate.py                # 应用未记录的迁移
  .venv/bin/python scripts/migrate.py --dry-run      # 只列 pending
  .venv/bin/python scripts/migrate.py --baseline --through <stem>   # 存量库建账
  .venv/bin/python scripts/migrate.py --force        # 无条件全量重放（setup_db 的语义）

在有活并发的库上跑时，DDL 需要的 ACCESS EXCLUSIVE 锁会被持有 AccessShare 的长事务
挡住。`--lock-timeout` 让每次尝试快速失败然后退避重试，而不是在锁队列里排几十分钟
（排队的 DDL 会把后面的面板查询一起堵死）。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = ROOT / "schema"
sys.path.insert(0, str(ROOT / "scripts"))

LEDGER_TABLE = "schema_migrations"
LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    " version text PRIMARY KEY,"
    " applied_at timestamptz NOT NULL DEFAULT now())"
)


def checksum_of(path: Path) -> str:
    """与 `docker/init_schema.py::checksum_of` **同一个算法**（sha256 前 16 位）。

    两个写入者算出同一个串，容器侧的「checksum 漂移 → 重跑」才有意义；
    各算各的会让对方永远以为文件被改过。
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def canonical_version(raw: str) -> str:
    """把账本里的 version 归一成文件词干。

    实测踩过的坑（本卡 var/evidence/t_f43a8575/probe_interop_b.log）：容器侧
    `docker/init_schema.py` 历史上把 `001_init.sql`（**带扩展名**）写进账本，
    本脚本写的是 `001_init`（词干）。不归一 → 两边互相把对方的行当「没应用过」→
    `migrate.py` 在 init_schema 建过的库上**重放全部 39 个历史迁移**（生产库上
    等于重建所有索引），然后撞 `NotNullViolation: checksum` 崩掉。
    生产现在的 39 行是词干，所以**词干是正本口径**，读的时候两种都认。
    """
    return raw[:-4] if raw.endswith(".sql") else raw

PGVECTOR_HINT = (
    "pgvector 不可用：数据库镜像必须带 vector 扩展 —— 自托管见本仓 "
    "docker-compose.lite.yml / docker-compose.full.yml 的 db 服务"
    "（pgvector/pgvector:pg16-trixie），自建部署见你自己的 compose。"
    "换镜像后重跑（同 major 版本 pgdata 卷可直接复用；必须是 -trixie，"
    "bookworm 版会触发 collation 2.41 vs 2.36 全库警告）。"
)


def discover_files() -> list[Path]:
    return sorted(SCHEMA_DIR.glob("*.sql"))


def version_of(path: Path) -> str:
    return path.stem


def ensure_ledger(cur) -> None:
    cur.execute(LEDGER_DDL)


def ledger_versions(cur) -> set[str]:
    """账本里已记录的版本，**归一成词干**（见 canonical_version）。"""
    cur.execute(f"SELECT version FROM {LEDGER_TABLE}")
    return {canonical_version(r[0]) for r in cur.fetchall()}


def ledger_columns(conn) -> set[str]:
    """账本表现在有哪些列。

    容器侧 `init_schema.py` 建的形状多 `checksum text NOT NULL` + `duration_ms`；
    本脚本建的只有 `version` + `applied_at`。写之前必须探一次，否则
    `INSERT INTO schema_migrations (version)` 在 NOT NULL 的 checksum 上直接崩。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=%s", (LEDGER_TABLE,))
        return {r[0] for r in cur.fetchall()}


def is_legacy_db(cur) -> bool:
    """有 shots 表 → 可能是存量库（人肉升级时代建的）。配合空账本触发保护。"""
    cur.execute("SELECT to_regclass('public.shots')")
    return cur.fetchone()[0] is not None


def _needs_vector(files) -> bool:
    return any("vector" in f.read_text(encoding="utf-8") for f in files)


def vector_available(cur) -> bool:
    cur.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    return cur.fetchone() is not None


#: 只有「环境抖动」才值得重试。确定性错误（SQL 写错、列不存在、CHECK 冲突、
#: 类型不匹配）重跑 40 次还是同一个错。
#: 实测踩过的形态（本卡 var/evidence/t_f43a8575/setupdb_a2.log）：共享工作树里别人
#: 半写完成的 `035_gen_closed_loop.sql` 报 `SyntaxError`，旧版把它当可重试错误
#: 烧了 13+ 次 ×20s 退避 ≈ 十几分钟才失败，把「失败即停 + 明确报哪一文件」
#: 变成无人看得见的黑盒。
RETRYABLE_SQLSTATES = frozenset({
    "55P03",   # lock_not_available（lock_timeout 到点）
    "40P01",   # deadlock_detected
    "40001",   # serialization_failure
    "53200",   # out_of_memory（并发建索引的瞬时态）
    "53300",   # too_many_connections
    "08000", "08001", "08003", "08004", "08006",   # connection 异常族
})
RETRYABLE_CLASSES = frozenset({
    "LockNotAvailable", "DeadlockDetected", "SerializationFailure",
    "OperationalError", "InterfaceError", "ConnectionError",
})


def _is_retryable(exc) -> bool:
    return (getattr(exc, "sqlstate", None) in RETRYABLE_SQLSTATES
            or type(exc).__name__ in RETRYABLE_CLASSES)


def apply_file(conn, path: Path, lock_timeout_ms: int, attempts: int) -> None:
    """应用单个迁移文件：锁超时 → 退避重试；确定性错误立即失败并点名文件。

    ⚠ `SET lock_timeout` 会在 psycopg 里开启隐式事务；若不先 commit，紧随其后的
    **单语句 CREATE INDEX CONCURRENTLY 文件**（031b/033b/033c）会落进这个事务 →
    ActiveSqlTransaction（实测踩过）。所以 SET 之后必须 commit 回到顶层。
    多语句文件由 PG 服务端自己包成一条隐式事务，语义不变。
    """
    sql = path.read_text(encoding="utf-8")
    last: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            with conn.cursor() as cur:
                cur.execute(f"SET lock_timeout = {lock_timeout_ms}")
            conn.commit()  # 让后面这条回到 isTopLevel（CONCURRENTLY 的硬要求）
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SET lock_timeout = 0")
            conn.commit()
            return
        except Exception as exc:  # noqa: BLE001 - 分类后决定重试或立即失败
            last = exc
            conn.rollback()
            try:
                with conn.cursor() as cur:
                    cur.execute("SET lock_timeout = 0")
                conn.commit()
            except Exception:  # noqa: BLE001
                pass
            if _is_missing_extension(exc):
                break
            if getattr(exc, "sqlstate", None) == "25001":
                raise RuntimeError(
                    f"{path.name}: 语句在事务块里执行（ActiveSqlTransaction）。"
                    "CREATE INDEX CONCURRENTLY 文件必须是单语句且调用方不在事务内"
                    f"（原始错误：{exc}）") from exc
            # CONCURRENTLY 失败会留下 indisvalid=false 的索引；IF NOT EXISTS 下次会把它当已存在跳过。
            # 重试前必须清掉（DROP INDEX CONCURRENTLY 自身也是单语句、isTopLevel）。
            if "CONCURRENTLY" in sql.upper():
                _drop_invalid_indexes_named_in(conn, sql)
            if not _is_retryable(exc):
                state = getattr(exc, "sqlstate", None)
                raise RuntimeError(
                    f"FATAL: {path.name} 应用失败（{type(exc).__name__}"
                    f"{f' sqlstate={state}' if state else ''}）：{exc}\n"
                    f"       这是确定性错误，重试没有意义 → **失败即停**。\n"
                    f"       该文件之前的迁移都已各自提交并记账，修好本文件后重跑就会从断点续跑。"
                ) from exc
            if i < attempts:
                wait = min(2 ** i, 20)
                what = "拿不到锁" if getattr(exc, "sqlstate", None) == "55P03" \
                    else f"{type(exc).__name__}"
                print(f"  … {path.name} 第 {i}/{attempts} 次{what}，{wait}s 后重试")
                time.sleep(wait)
    if _is_missing_extension(last):
        raise RuntimeError(f"{path.name}: {PGVECTOR_HINT}（原始错误：{last}）") from last
    raise RuntimeError(f"{path.name} 在 {attempts} 次尝试后仍失败：{last}") from last


def _is_missing_extension(exc) -> bool:
    return (getattr(exc, "sqlstate", None) == "58P01"
            and "extension" in str(exc))


_INDEX_NAME_RE = re.compile(
    r"CREATE\s+INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z_][\w]*)",
    re.IGNORECASE)


def _drop_invalid_indexes_named_in(conn, sql: str) -> None:
    """CONCURRENTLY 半途失败留下的 INVALID 索引，`DROP INDEX CONCURRENTLY` 清掉再重试。

    普通 DROP INDEX 会拿 ACCESS EXCLUSIVE（面板在线读会被堵）；CONCURRENTLY DROP
    只拿 SHARE UPDATE EXCLUSIVE。必须是顶层单语句（autocommit 已由 run_migrations 打开）。

    ⚠ **查与删不能共用一个 cursor**（全量 pytest 实测撞到的真缺陷）：同一个 cursor 上
    先 `SELECT ... FROM pg_index/pg_class` 再发 `DROP INDEX CONCURRENTLY`，前一条语句的
    快照/portal 还挂在正要被更新的目录元组上，PG 直接
    `InternalError_: tuple concurrently updated`，整轮迁移失败。
    所以：探测用一条**独立且已关闭**的 cursor，DDL 另起一条 cursor 发。
    """
    names = _INDEX_NAME_RE.findall(sql)
    if not names:
        return
    invalid: list[str] = []
    for name in names:
        with conn.cursor() as probe:          # ← 独立 cursor，出块即关闭
            probe.execute(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s AND c.relnamespace = 'public'::regnamespace",
                (name,))
            row = probe.fetchone()
        if row is not None and not row[0]:
            invalid.append(name)
    for name in invalid:
        print(f"  … DROP INDEX CONCURRENTLY 无效残留 {name}")
        _drop_invalid_index(conn, name)


def _drop_invalid_index(conn, name: str) -> None:
    """删一个 INVALID 残留索引。目录元组冲突/抢锁失败时退避重试，最后降级普通 DROP。

    降级成普通 `DROP INDEX`（拿 ACCESS EXCLUSIVE）是**有意的**：这个对象是
    CONCURRENTLY 失败留下的无效索引，planner 不会用它、也没人在读，拿锁代价可忽略。
    同一个理由已经写在 `schema/033_shot_embeddings.sql` 的 DO 块里（那里也只能用普通
    DROP，因为 `DROP INDEX CONCURRENTLY` 不允许出现在函数/DO 里）。
    """
    stmt_conc = f'DROP INDEX CONCURRENTLY IF EXISTS public."{name}"'
    stmt_plain = f'DROP INDEX IF EXISTS public."{name}"'
    last: Exception | None = None
    for attempt, stmt in enumerate([(stmt_conc, 3), (stmt_plain, 1)], start=1):
        text, tries = stmt
        for i in range(tries):
            try:
                with conn.cursor() as cur:     # ← 又是独立 cursor
                    cur.execute(text)
                if attempt == 2:
                    print(f"  … {name} 的 CONCURRENTLY 删不掉（{last}），"
                          f"降级普通 DROP INDEX（无效索引没人用）")
                return
            except Exception as exc:  # noqa: BLE001 - 只对目录冲突/锁类退避
                last = exc
                conn.rollback()
                retryable = type(exc).__name__ in {"InternalError_", "InternalError",
                                                   "LockNotAvailable", "DeadlockDetected"}
                if not retryable:
                    break
                if i + 1 < tries:
                    wait = min(2 ** (i + 1), 8)
                    print(f"  … {name} 删除撞 {type(exc).__name__}，{wait}s 后重试")
                    time.sleep(wait)
    raise RuntimeError(
        f"清不掉无效残留索引 {name}（CONCURRENTLY 与普通 DROP 都失败）：{last}"
    ) from last


def record_version(conn, version: str, checksum: str | None = None,
                   cols: set[str] | None = None) -> None:
    """写一行账本，形状随对方（见 `ledger_columns`）。

    - 表里有 `checksum` 列就必须给值（容器侧是 NOT NULL，给 NULL 直接 NotNullViolation，
      本卡实测撞过）。这里给的是**该迁移文件当前的指纹**，与 init_schema 算的是同一个串。
    - `ON CONFLICT DO NOTHING`，**绝不覆盖**：对方（init_schema）已经记过这行时，
      它那带指纹的行比我们的更可信，不能被冲掉。
    """
    if cols is None:
        cols = ledger_columns(conn)
    names = ["version"]
    vals: list[object] = [version]
    if "checksum" in cols:
        names.append("checksum")
        vals.append(checksum if checksum is not None else "")
    if "duration_ms" in cols:
        names.append("duration_ms")
        vals.append(None)
    stmt = (f"INSERT INTO {LEDGER_TABLE} ({', '.join(names)}) "
            f"VALUES ({', '.join(['%s'] * len(vals))}) ON CONFLICT (version) DO NOTHING")
    with conn.cursor() as cur:
        cur.execute(stmt, tuple(vals))
    conn.commit()


def run_migrations(conn, files=None, *, dry_run: bool = False,
                   lock_timeout_ms: int = 3000, attempts: int = 40) -> dict:
    """应用账本里没有的文件（按序）。返回 {"applied": [...], "skipped": N, "total": T}。

    调用方持有连接；本函数负责账本建表、逐文件应用+记账、pgvector 预检。
    setup_db.py 在全新库上直接调它——空库时账本为空且无 shots，等价于全量应用。

    ⚠ conn.autocommit=True 是硬要求（实测）：psycopg3 非自动提交连接会在每个
    execute 前自发 BEGIN —— 单语句 CREATE INDEX CONCURRENTLY 文件永远在事务块里
    （ActiveSqlTransaction，本机复现）。autocommit 下：单语句文件回到 isTopLevel；
    多语句文件仍被 PG 服务端包成一条隐式事务；文件内显式 BEGIN/COMMIT 照常生效。
    """
    if conn.autocommit is not True:
        conn.commit()  # 必须先出事务，psycopg3 不允许在 INTRANS 状态改 autocommit
        conn.autocommit = True
    files = files if files is not None else discover_files()
    if not files:
        raise RuntimeError(f"{SCHEMA_DIR} 下没有 .sql 迁移文件")
    with conn.cursor() as cur:
        ensure_ledger(cur)
    conn.commit()
    with conn.cursor() as cur:
        applied_set = ledger_versions(cur)
    pending = [f for f in files if version_of(f) not in applied_set]
    if dry_run:
        return {"applied": [version_of(f) for f in pending],
                "skipped": len(files) - len(pending), "total": len(files)}

    if pending and _needs_vector(pending):
        with conn.cursor() as cur:
            if not vector_available(cur):
                raise RuntimeError(f"FATAL: {PGVECTOR_HINT}")

    did: list[str] = []
    cols = ledger_columns(conn)
    for f in pending:
        apply_file(conn, f, lock_timeout_ms, attempts)
        record_version(conn, version_of(f), checksum_of(f), cols)
        did.append(version_of(f))
        print(f"  ✓ {f.name}")
    return {"applied": did, "skipped": len(files) - len(pending), "total": len(files)}


def _connect():
    """DATABASE_URL env 优先于仓内 .env（不依赖 ingest 的版本——t_113f2dfb 的教训：
    容器里 env 指临时库而 .env 指生产库，写错地方）。"""
    url = os.environ.get("DATABASE_URL")
    if url:
        import psycopg
        return psycopg.connect(url)
    from ingest import connect  # noqa: PLC0415
    return connect(None)


def baseline(conn, through: str, files=None) -> list[str]:
    """把 ≤through 的迁移词干记为已应用（不执行任何 SQL）。返回本次新记的词干。

    through 可以给文件词干，也可以给纯数字前缀（取该号段最后一个文件）。
    """
    if conn.autocommit is not True:
        conn.commit()
        conn.autocommit = True
    files = files if files is not None else discover_files()
    stems = [version_of(f) for f in files]
    if through not in stems:
        matches = [s for s in stems if s.split("_")[0] == through]
        if matches:
            through = max(matches, key=stems.index)
        else:
            raise RuntimeError(
                f"--through {through!r} 不是 schema/ 下的文件词干；现有：{stems}")
    cut = stems.index(through)
    with conn.cursor() as cur:
        ensure_ledger(cur)
    conn.commit()
    with conn.cursor() as cur:
        have = ledger_versions(cur)
    newly = [s for s in stems[: cut + 1] if s not in have]
    by_stem = {version_of(f): f for f in files}
    cols = ledger_columns(conn)
    for s in newly:
        # 基线行也带上当前文件的指纹：这样 init_schema 那边读到这行时按「有指纹、
        # 与文件一致」判定，不会把已基线的迁移当成漂移再重放一遍 DDL。
        record_version(conn, s,
                       checksum_of(by_stem[s]) if s in by_stem else None, cols)
    return newly


def main() -> int:
    ap = argparse.ArgumentParser(description="应用 schema/*.sql 迁移（账本驱动，幂等）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--baseline", action="store_true",
                    help="把 --through 及之前的迁移记为已应用（不执行）")
    ap.add_argument("--through", default=None, help="基线截止的文件词干（配 --baseline）")
    ap.add_argument("--force", action="store_true",
                    help="跳过存量库保护，把未记录的文件全部应用（setup_db 语义）")
    ap.add_argument("--lock-timeout", type=int, default=3000,
                    help="单次尝试等锁的毫秒数（默认 3000）")
    ap.add_argument("--attempts", type=int, default=40,
                    help="每个迁移文件最多重试多少次（默认 40）")
    args = ap.parse_args()

    files = discover_files()
    if not files:
        print(f"FATAL: {SCHEMA_DIR} 下没有 .sql 迁移文件", file=sys.stderr)
        return 2
    if args.baseline and not args.through:
        print("FATAL: --baseline 必须配 --through <库里最后一个迁移词干>",
              file=sys.stderr)
        return 2

    with _connect() as conn:
        if args.baseline:
            newly = baseline(conn, args.through, files)
            print(f"基线记账 {len(newly)} 条（≤{args.through}），未执行任何 SQL")
            return 0

        with conn.cursor() as cur:
            ensure_ledger(cur)
        conn.commit()
        with conn.cursor() as cur:
            applied_before = ledger_versions(cur)
        if (not applied_before and not args.force
                and is_legacy_db(conn.cursor())):
            print("FATAL: 检测到存量库（shots 已存在）且账本为空。"
                  "不盲目重放全部历史文件——先跑一次：\n"
                  f"  .venv/bin/python scripts/migrate.py --baseline "
                  "--through <库里最后一个迁移词干>\n"
                  "（词干见 schema/ 目录；新库请直接用 setup_db.py）",
                  file=sys.stderr)
            return 2

        if args.dry_run:
            r = run_migrations(conn, files, dry_run=True)
            print(f"账本 {len(applied_before)}/{r['total']}；"
                  f"pending={r['applied'] or '（无）'}")
            return 0

        r = run_migrations(conn, files,
                           lock_timeout_ms=args.lock_timeout, attempts=args.attempts)
        if not r["applied"]:
            print(f"已记录 {r['skipped']}/{r['total']}，0 变更（幂等通过）")
        else:
            print(f"应用 {len(r['applied'])} 个：{r['applied']}；"
                  f"跳过已记录 {r['skipped']} 个")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
