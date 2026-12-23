#!/usr/bin/env python3
"""
taxonomy_tool.py — 受控词表工具：列词表 / 灌库 / 校验 / 存量映射

词表的唯一真源是 vendor/reelbench/taxonomy.py；DB 里的 taxonomies 表是它的投影，
用来给 shots.tags 的 trigger 做库层校验（schema/003_motion_taxonomy.sql）。

用法：
  .venv/bin/python scripts/taxonomy_tool.py --list
  .venv/bin/python scripts/taxonomy_tool.py --list --kind camera
  .venv/bin/python scripts/taxonomy_tool.py --sync-db
  .venv/bin/python scripts/taxonomy_tool.py --validate '{"shot_scale":"close","camera":"push-in"}'
  .venv/bin/python scripts/taxonomy_tool.py --map-legacy            # 只报告
  .venv/bin/python scripts/taxonomy_tool.py --map-legacy --apply    # 真的改库
  .venv/bin/python scripts/taxonomy_tool.py --stats
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vendor.reelbench import gates as G  # noqa: E402
from vendor.reelbench import taxonomy as T  # noqa: E402

# 存量自由文本 → 受控词表。左列是历史上可能出现过的写法（大小写不敏感），
# 右列是新词表的值。映射规则同时写在 README「shot_scale 映射规则」一节。
LEGACY_SCALE_MAP: dict[str, str] = {
    # 中文
    "大远景": "extreme-wide", "远景": "wide", "全景": "wide", "wide shot": "wide",
    "中远景": "medium-wide", "中景": "medium", "中近景": "medium-close",
    "近景": "medium-close", "特写": "close", "大特写": "extreme-close",
    "空镜": "none", "黑场": "none", "字卡": "none", "无景别": "none", "无法判断": "",
    # 英文 / 缩写
    "extreme wide": "extreme-wide", "ews": "extreme-wide",
    "wide": "wide", "ws": "wide", "long shot": "wide",
    "medium wide": "medium-wide", "mws": "medium-wide",
    "medium": "medium", "ms": "medium", "medium shot": "medium",
    "medium close": "medium-close", "mcu": "medium-close",
    "close": "close", "cu": "close", "close-up": "close", "closeup": "close",
    "extreme close": "extreme-close", "ecu": "extreme-close",
    "n/a": "none", "na": "none", "none": "none", "": "",
}


def connect(dsn: str | None):
    import psycopg
    if dsn:
        return psycopg.connect(dsn)
    sys.path.insert(0, str(ROOT / "scripts"))
    from scene_worker import connect as sw_connect  # noqa: PLC0415
    return sw_connect(None)


# ---------------------------------------------------------------- 子命令
def cmd_list(args) -> int:
    kinds = [args.kind] if args.kind else list(T.KINDS)
    for kind in kinds:
        table = T.VOCAB[kind]
        print(f"\n[{kind}] {len(table)} 值")
        for value, entry in table.items():
            extra = ""
            if kind == T.KIND_CAMERA:
                extra = f"  ({entry['motion']})"
            elif entry.get("evidence"):
                extra = f"  [证据字段: {entry['evidence']}]"
            print(f"  {value:<16} {entry['zh']}{extra}")
            if args.verbose and entry.get("note"):
                print(f"      {entry['note']}")
    return 0


def _referenced(conn, cur, kind: str, value: str) -> bool:
    """这个 (kind, value) 词还被资产/镜头引用吗？被引用的值不能删。"""
    if kind == "subject_class":
        cur.execute("SELECT count(*) FROM assets WHERE subject_class = %s", (value,))
        n = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM shots WHERE tags->>'subject_class' = %s", (value,))
        n += cur.fetchone()[0]
        return n > 0
    if kind == "subject_subclass":
        cur.execute("SELECT count(*) FROM assets WHERE subject_subclass = %s", (value,))
        n = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM shots WHERE tags->>'subject_subclass' = %s", (value,))
        n += cur.fetchone()[0]
        return n > 0
    if kind == T.KIND_USABILITY:
        # usability 有独立列（schema/007）+ tags 里留模型原始提议，两处都要查。
        # 漏查列会让已下线的旧值（如 v2 的 text-heavy）在 sync 时被当成「无人引用」
        # 静默删掉，而库里还挂着 500+ 条该值 —— 前端筛选直接空掉。
        cur.execute("SELECT count(*) FROM shots WHERE usability = %s", (value,))
        n = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM shots WHERE tags->>'usability' = %s", (value,))
        n += cur.fetchone()[0]
        return n > 0
    if kind == T.KIND_MOOD_PRIMARY:
        cur.execute("SELECT count(*) FROM shots WHERE tags->>'mood_primary' = %s", (value,))
        return cur.fetchone()[0] > 0
    # 其他 kind 目前不被业务列引用；保守起见一律当成「有人在用」不删。
    return True


def sync_db(conn) -> dict:
    """把 taxonomy.py 灌进 taxonomies 表（幂等 upsert，删掉无人引用的已下线值）。"""
    rows = []
    for kind, table in T.VOCAB.items():
        for value, entry in table.items():
            meta = {k: v for k, v in entry.items() if k not in ("zh", "en")}
            rows.append((kind, value, entry["zh"], entry.get("en"), json.dumps(meta, ensure_ascii=False)))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO taxonomies (kind, value, label_zh, label_en, meta) "
            "VALUES (%s,%s,%s,%s,%s::jsonb) "
            "ON CONFLICT (kind, value) DO UPDATE SET label_zh = EXCLUDED.label_zh, "
            "label_en = EXCLUDED.label_en, meta = EXCLUDED.meta", rows)
        # 删掉词表里已经不存在的值：无人引用的自动清；被引用的报错，不许静默删。
        cur.execute("SELECT kind, value FROM taxonomies")
        stale = [(k, v) for k, v in cur.fetchall() if v not in T.VOCAB.get(k, {})]
        if stale:
            referenced = [(k, v) for k, v in stale if _referenced(conn, cur, k, v)]
            orphaned = [(k, v) for k, v in stale if (k, v) not in referenced]
            for k, v in orphaned:
                cur.execute("DELETE FROM taxonomies WHERE kind = %s AND value = %s", (k, v))
            if referenced:
                raise SystemExit(
                    f"taxonomies 里有已下线的值且仍被资产/镜头引用，先清成 NULL：{referenced}")
    conn.commit()
    counts = {}
    with conn.cursor() as cur:
        cur.execute("SELECT kind, count(*) FROM taxonomies GROUP BY 1 ORDER BY 1")
        counts = dict(cur.fetchall())
    return counts


def cmd_sync_db(args) -> int:
    with connect(args.dsn) as conn:
        counts = sync_db(conn)
    print(f"taxonomies 已同步: {counts}  合计 {sum(counts.values())} 值")
    return 0


def cmd_validate(args) -> int:
    raw = Path(args.validate).read_text(encoding="utf-8") if Path(args.validate).exists() else args.validate
    tags = json.loads(raw)
    errors = G.validate_tags(tags) + G.check_category_evidence(tags)
    if errors:
        for e in errors:
            print(f"REJECT {e}")
        return 1
    print("OK 全部字段都在受控词表里")
    return 0


def cmd_map_legacy(args) -> int:
    """把 shots.tags.shot_scale 的存量自由文本映射到新词表。"""
    with connect(args.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT asset_id, idx, tags ->> 'shot_scale' FROM shots "
                        "WHERE tags ? 'shot_scale' ORDER BY asset_id, idx")
            rows = cur.fetchall()
        if not rows:
            print("没有存量 shot_scale 值（不需要映射）")
            return 0

        plan: list[tuple[int, int, str, str]] = []
        unknown: set[str] = set()
        for asset_id, idx, raw in rows:
            key = (raw or "").strip()
            mapped = LEGACY_SCALE_MAP.get(key) or LEGACY_SCALE_MAP.get(key.lower())
            if mapped is None:
                unknown.add(key)
                continue
            if mapped != raw:
                plan.append((asset_id, idx, raw or "", mapped))

        print(f"扫描 {len(rows)} 行带 shot_scale 的镜头；需改写 {len(plan)} 行；无法映射 {len(unknown)} 个值")
        for u in sorted(unknown):
            print(f"  UNMAPPED {u!r}")
        for asset_id, idx, old, new in plan[:20]:
            print(f"  asset={asset_id} idx={idx}: {old!r} -> {new!r}")
        if len(plan) > 20:
            print(f"  ... 其余 {len(plan) - 20} 行省略")

        if not args.apply:
            print("（未加 --apply，未改库）")
            return 0
        with conn.cursor() as cur:
            for asset_id, idx, _old, new in plan:
                cur.execute("UPDATE shots SET tags = "
                            "CASE WHEN %s = '' THEN tags - 'shot_scale' "
                            "ELSE jsonb_set(tags, '{shot_scale}', to_jsonb(%s::text)) END "
                            "WHERE asset_id = %s AND idx = %s", (new, new, asset_id, idx))
        conn.commit()
    print(f"已映射 {len(plan)} 行")
    return 0


def cmd_stats(args) -> int:
    """每个受控字段的标注覆盖率 + 取值分布（只读）。"""
    with connect(args.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM shots")
            total = cur.fetchone()[0]
            print(f"shots 总数: {total}")
            for kind, key in G.TAG_KINDS:
                cur.execute("SELECT tags ->> %s AS v, count(*) FROM shots "
                            "WHERE tags ? %s GROUP BY 1 ORDER BY 2 DESC", (key, key))
                rows = cur.fetchall()
                covered = sum(r[1] for r in rows)
                print(f"\n{key}（{kind}）覆盖 {covered}/{total}"
                      f" = {covered / total * 100:.1f}%" if total else f"\n{key}: 无镜头")
                for v, n in rows:
                    flag = "" if T.is_valid(kind, v) else "  ← 非法值"
                    print(f"  {v:<16} {n}{flag}")
            cur.execute("SELECT motion_band, count(*) FROM shots GROUP BY 1 ORDER BY 1")
            print("\nmotion_band 分布:")
            for band, n in cur.fetchall():
                print(f"  {str(band):<12} {n}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="受控词表工具（列词表 / 灌库 / 校验 / 存量映射 / 覆盖率统计）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="词表真源：vendor/reelbench/taxonomy.py；库层校验：schema/003 的 shots_validate_tags trigger")
    ap.add_argument("--list", action="store_true", help="列出词表")
    ap.add_argument("--kind", default=None, help="--list 时只看一张表（shot_scale/category/camera/rhythm/transition）")
    ap.add_argument("--verbose", "-v", action="store_true", help="--list 时打印判据")
    ap.add_argument("--sync-db", action="store_true", help="把词表灌进 taxonomies 表（幂等）")
    ap.add_argument("--validate", default=None, help="校验一段 tags JSON（字符串或文件路径）")
    ap.add_argument("--map-legacy", action="store_true", help="把存量自由文本 shot_scale 映射到新词表")
    ap.add_argument("--apply", action="store_true", help="--map-legacy 时真的改库")
    ap.add_argument("--stats", action="store_true", help="标注覆盖率与取值分布")
    ap.add_argument("--dsn", default=None, help="覆盖 DATABASE_URL")
    args = ap.parse_args()

    actions = [args.list, args.sync_db, args.validate, args.map_legacy, args.stats]
    if sum(bool(x) for x in actions) != 1:
        ap.error("需要且只能指定一个动作：--list / --sync-db / --validate / --map-legacy / --stats")

    if args.list:
        return cmd_list(args)
    if args.sync_db:
        return cmd_sync_db(args)
    if args.validate:
        return cmd_validate(args)
    if args.map_legacy:
        return cmd_map_legacy(args)
    return cmd_stats(args)


if __name__ == "__main__":
    raise SystemExit(main())
