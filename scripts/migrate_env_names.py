#!/usr/bin/env python3
"""把本机配置里的旧 env 名迁到唯一前缀 `INSP_`（卡 t_84163a33 硬切的配套工具）。

改名只动代码，动不了**已经躺在磁盘上的配置**。这个脚本负责后者：

    python scripts/migrate_env_names.py              # 默认 dry-run，只打印
    python scripts/migrate_env_names.py --apply      # 真的写（写前自动备份 .bak-<ts>）
    python scripts/migrate_env_names.py --apply --units-dir /path/to/other/units

扫描对象（工单说的「12 个 unit 的 EnvironmentFile」实测只有 1 个 unit 带 EnvironmentFile，
而且它指向的文件当前不存在 —— 结论以运行时扫描为准，不写死数字）：

  1. 仓库根 `.env`、`.env.selfhost`（存在才扫）；
  2. `~/.config/systemd/user/` 下的 unit 本体（`*.service` / `*.timer` / `*.socket`）
     **以及 `<unit>.d/*.conf` 覆盖层**（drop-in 同样能写 `Environment=`，只扫本体会漏）；
  3. 这些 unit 里 `EnvironmentFile=` 指向的每个文件
     （`-` 前缀=可选、`%h`/`~` 展开都按 systemd 的语义处理）；
  4. unit 文件自己的 `Environment=K=V` 行 —— **这一条是主动加的**：本机实测
     `inspiration-scene-rebuild.service` 用 `Environment=` 写死了一个旧前缀的并发数，
     只迁 EnvironmentFile 会把它漏成「静默失效」（并发数悄悄退回默认值），
     正是这次硬切最要避免的那种失败。
  5. systemd user manager 自己的环境（`systemctl --user show-environment`）——
     这一层不在任何文件里，被所有 user unit 继承，只有显式 set-env/unset-env 才动得了。

纪律：
  * **默认 dry-run**，`--apply` 才写盘；
  * 输出的 diff **一律打码值**（口令类键名整体 `<redacted>`，其余键显示值）——
    这个脚本会被贴进工单/日志，不能让秘密顺着证据漏出去；
  * 写前备份 `<file>.bak-<unix秒>` 并保留原权限；
  * **重复键检测**：若同一文件里旧名和新名都在（改名后会得到两行同名），
    systemd/dotenv 取哪一行取决于实现 —— 这种文件一律拒绝自动改，
    报出来交人判断；
  * 幂等：跑第二遍报告「无待迁移项」，退出码 0。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from panel import env_names  # noqa: E402

#: 这些片段出现在键名里就当凭据处理：diff 里只显示 `<redacted>`
_SECRET_HINTS = ("PASSWORD", "PASS", "SECRET", "TOKEN", "API_KEY")
REDACTED = "<redacted>"

#: systemd unit 里的赋值行：`Environment=K=V` / `Environment="K=V"`
_UNIT_ASSIGN_RE = re.compile(
    r'^(?P<lead>\s*Environment=)(?P<q>")?(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?P<sep>=)'
)
#: `EnvironmentFile=[-]路径`
_UNIT_FILE_RE = re.compile(r"^\s*EnvironmentFile=(?P<optional>-)?\s*(?P<path>.+?)\s*$")

#: 可能携带 `Environment=` / `EnvironmentFile=` 的单元类型。
_UNIT_SUFFIXES = (".service", ".timer", ".socket")


def unit_like_files(units_dir: Path) -> list[tuple[str, Path]]:
    """unit 文件本体 **加上 `<unit>.d/*.conf` 覆盖层** —— 两处都是 `Environment=` 的落点。

    为什么必须扫覆盖层（本机实测漏点）：`inspiration-panel.service.d/20-tag-timer.conf`
    用 drop-in 写死了**旧前缀**的 `TAG_TIMER_UNIT`。只 glob `*.service`
    扫不到它，硬切后那一行成为死配置，`panel/tagging.py` 静默回落到默认 timer 单元名 ——
    行为变了而没有任何报错，正是本卡要消灭的那类「悄悄失效」。
    """
    found: list[tuple[str, Path]] = []
    for entry in sorted(units_dir.iterdir()):
        if entry.is_file() and entry.suffix in _UNIT_SUFFIXES:
            found.append((f"unit:{entry.name}", entry))
        elif entry.is_dir() and entry.name.endswith(tuple(f"{suf}.d" for suf in _UNIT_SUFFIXES)):
            owner = entry.name[:-2]  # `foo.service.d` → `foo.service`
            for conf in sorted(entry.glob("*.conf")):
                found.append((f"dropin:{owner}/{conf.name}", conf))
    return found


def _is_unit_path(path: Path) -> bool:
    """systemd 语法（`Environment=`）而不是 dotenv 语法。不依赖 label，调用方传什么都准。"""
    if path.suffix in _UNIT_SUFFIXES:
        return True
    return path.suffix == ".conf" and path.parent.name.endswith(".d")


def redact(key: str, value: str) -> str:
    """键名像凭据 → 整值打码；否则原样显示（路径/开关显示出来才有诊断价值）。"""
    upper = key.upper()
    if any(h in upper for h in _SECRET_HINTS):
        return REDACTED
    return value


def _expand_spec(raw: str, home: Path) -> Path | None:
    """按 systemd 语义展开单元路径说明符；无法定位的相对路径返回 None（跳过并报）。"""
    path = raw.strip().strip('"').strip("'")
    if not path:
        return None
    path = path.replace("%h", str(home)).replace("~", str(home))
    candidate = Path(path)
    if not candidate.is_absolute():
        return None
    return candidate


def discover_targets(repo: Path, units_dir: Path) -> list[tuple[str, Path]]:
    """返回 `[(标签, 路径)]`：仓库 env 文件 + unit 与覆盖层 + 它们指向的 EnvironmentFile。"""
    targets: list[tuple[str, Path]] = []

    for name in (".env", ".env.selfhost"):
        path = repo / name
        if path.is_file():
            targets.append((f"repo:{name}", path))

    home = Path(os.path.expanduser("~"))
    if units_dir.is_dir():
        for label, unit in unit_like_files(units_dir):
            targets.append((label, unit))
            text = unit.read_text(encoding="utf-8", errors="ignore")
            for line in text.splitlines():
                match = _UNIT_FILE_RE.match(line)
                if match is None:
                    continue
                resolved = _expand_spec(match.group("path"), home)
                if resolved is None:
                    continue
                if resolved.is_file():
                    env_label = f"envfile:{unit.name}->{resolved.name}"
                    if (env_label, resolved) not in targets:
                        targets.append((env_label, resolved))
    return targets


def rewrite_unit_text(text: str) -> tuple[str, list[tuple[str, str]]]:
    """只改 unit 里 `Environment=` / `Environment="..."` 的键名。`EnvironmentFile=` 不碰。"""
    out: list[str] = []
    changed: list[tuple[str, str]] = []
    for line in text.splitlines(keepends=True):
        match = _UNIT_ASSIGN_RE.match(line)
        if match is not None and env_names.is_legacy_name(match.group("key")):
            old = match.group("key")
            new = env_names.new_name(old)
            head = match.group("lead") + (match.group("q") or "") + new + "="
            line = head + line[match.end():]
            changed.append((old, new))
        out.append(line)
    return "".join(out), changed


def plan_file(label: str, path: Path) -> dict | None:
    """算出一个文件的迁移计划。无旧名 → None。重复键 → `blocked=True` 且不给新文本。"""
    is_unit = _is_unit_path(path)
    # 覆盖层改完要重启的是**归属 unit**，不是那个 .conf 文件（它没有同名服务）
    if label.startswith("dropin:"):
        restart_unit = label[len("dropin:"):].split("/", 1)[0]
    else:
        restart_unit = path.name
    text = path.read_text(encoding="utf-8", errors="ignore")
    if is_unit:
        new_text, changed = rewrite_unit_text(text)
    else:
        new_text, changed = env_names.rewrite_env_text(text)
    if not changed:
        return None

    # 重复键检测：改名后的名字如果在这一份文件里本来就有另一行在用 → 拒绝自动改
    keys_after: list[str] = []
    for line in new_text.splitlines():
        match = (_UNIT_ASSIGN_RE if is_unit else env_names.ASSIGN_RE).match(line)
        if match:
            keys_after.append(match.group("key"))
    duplicates = sorted({k for k in keys_after if keys_after.count(k) > 1})
    # 只把「本次改名造成的」重复算作阻塞：原本就存在的重复行不是我们引入的
    introduced = [d for d in duplicates if any(new == d for _, new in changed)]

    return {
        "label": label,
        "path": path,
        "is_unit": is_unit,
        "restart_unit": restart_unit,
        "old_text": text,
        "new_text": new_text,
        "changed": changed,
        "blocked": bool(introduced),
        "duplicates": introduced,
    }


def render_diff(plan: dict) -> str:
    """打码后的逐行 diff（只显示键名变化；值按 `_SECRET_HINTS` 规则打码）。"""
    lines = [f"--- {plan['label']}  ({plan['path']})"]
    old_lines = plan["old_text"].splitlines()
    new_lines = plan["new_text"].splitlines()
    for idx, (before, after) in enumerate(zip(old_lines, new_lines), start=1):
        if before == after:
            continue
        key_before = _key_of(before, plan["is_unit"])
        key_after = _key_of(after, plan["is_unit"])
        val_before = _value_of(before, plan["is_unit"])
        val_after = _value_of(after, plan["is_unit"])
        lines.append(
            f"  L{idx}: - {key_before}={redact(key_before, val_before)}"
        )
        lines.append(
            f"  L{idx}: + {key_after}={redact(key_after, val_after)}"
        )
    return "\n".join(lines)


def _key_of(line: str, is_unit: bool) -> str:
    match = (_UNIT_ASSIGN_RE if is_unit else env_names.ASSIGN_RE).match(line)
    return match.group("key") if match else ""


def _value_of(line: str, is_unit: bool) -> str:
    match = (_UNIT_ASSIGN_RE if is_unit else env_names.ASSIGN_RE).match(line)
    if match is None:
        return ""
    return line[match.end():].strip().strip('"')


def apply_plan(plan: dict, stamp: int) -> Path:
    """写盘前先备份，并保留原文件权限（`.env` 是 0600，不能被改成 0644）。"""
    path = plan["path"]
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    mode = path.stat().st_mode & 0o777
    shutil.copy2(path, backup)
    path.write_text(plan["new_text"], encoding="utf-8")
    os.chmod(path, mode)
    os.chmod(backup, mode)
    return backup


def scan_manager_env(text: str) -> list[tuple[str, str]]:
    """从 `systemctl --user show-environment` 的输出里挑出旧名，返回 `[(旧名, 新名)]`。

    **为什么必须单独处理这一层**：user manager 的环境不在任何文件里 —— 它被所有 user unit
    继承，改 `.env`、改 unit 文件都碰不到它。本机实测：`inspiration-panel` 的**运行态进程
    环境**里带着一个旧名（`systemctl --user show-environment` 已经查不到，因为它后来被
    unset 了，值只留在进程快照里），这类残留只有重启 unit 才会消失。
    所以迁移脚本必须把这一层显式报出来并给出处置命令，而不是假装「文件都扫干净了」。

    输出行形如 `KEY=value`（值可能带空格），只按第一个 `=` 切。
    """
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip().strip('"')
        if env_names.is_legacy_name(key):
            found.append((key, env_names.new_name(key)))
    return sorted(found)


def apply_manager_env(pairs: list[tuple[str, str]], reader, writer) -> list[str]:
    """把 user manager 环境里的旧名换成新名（值原样搬，绝不打印）。

    `reader` / `writer` 注入是为了能被测试替身驱动，不在测试里真动宿主环境。
    """
    actions: list[str] = []
    raw = reader()
    values = {}
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v
    for old, new in pairs:
        value = values.get(old)
        if value is None:
            actions.append(f"unset {old}")
            writer(["systemctl", "--user", "unset-env", old])
            continue
        actions.append(f"set {new} + unset {old}")
        writer(["systemctl", "--user", "set-env", f"{new}={value}"])
        writer(["systemctl", "--user", "unset-env", old])
    return actions


def _show_manager_env() -> str:
    """读 `systemctl --user show-environment` 的原始输出。没有 systemctl 就返回空。"""
    try:
        done = subprocess.run(["systemctl", "--user", "show-environment"],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _manager_legacy_pairs() -> list[tuple[str, str]]:
    return scan_manager_env(_show_manager_env())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="真的写盘（默认只 dry-run）")
    ap.add_argument("--repo", default=None, help="仓库根（默认取脚本所在仓库）")
    ap.add_argument("--units-dir", default=None,
                    help="systemd user 单元目录（默认 ~/.config/systemd/user）")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parent.parent
    units_dir = Path(args.units_dir).expanduser() if args.units_dir else (
        Path(os.path.expanduser("~")) / ".config" / "systemd" / "user")

    targets = discover_targets(repo, units_dir)
    print(f"扫描 {len(targets)} 个目标（仓库 env 文件 + unit 与覆盖层 + 它们指向的 EnvironmentFile）：")
    for label, path in targets:
        print(f"  · {label}  →  {path}")

    plans: list[dict] = []
    for label, path in targets:
        try:
            plan = plan_file(label, path)
        except OSError as exc:
            print(f"  ! 读取失败 {path}：{type(exc).__name__}: {exc}")
            continue
        if plan is not None:
            plans.append(plan)

    manager_pairs = _manager_legacy_pairs()

    if not plans and not manager_pairs:
        print("\n无待迁移项：所有目标（含 systemd user manager 环境）都已经在用 `INSP_` 前缀。")
        return 0

    if not plans:
        print("\n磁盘上的配置都已经是新前缀，但下面这一层还留着旧名：")

    if manager_pairs:
        print("\n=== systemd user manager 环境（不在任何文件里，被所有 user unit 继承）===")
        for old, new in manager_pairs:
            print(f"  - {old}  →  + {new}   （值不打印）")
        if args.apply:
            actions = apply_manager_env(
                manager_pairs,
                reader=_show_manager_env,
                writer=lambda cmd: subprocess.run(cmd, check=False, capture_output=True, text=True),
            )
            for act in actions:
                print(f"  ✔ {act}")
            print("  ⚠ 改的是 manager 环境，**已在跑的 unit 不会自动更新**，必须重启 unit 才生效。")
        else:
            print("  [dry-run] --apply 会执行 set-env 新名 + unset-env 旧名（值原样搬，绝不打印）。")

    blocked: list[dict] = []
    if plans:
        print(f"\n=== 待迁移 {len(plans)} 个文件 ===")
        blocked = [p for p in plans if p["blocked"]]
        for plan in plans:
            print(render_diff(plan))
        print(f"（共 {sum(len(p['changed']) for p in plans)} 个变量名）")

    if blocked:
        print("\n⚠ 以下文件里，改名会产生**同名重复行**，已拒绝自动处理，请人工合并：")
        for plan in blocked:
            print(f"  · {plan['label']}: {', '.join(plan['duplicates'])}")

    actionable = [p for p in plans if not p["blocked"]]
    if not args.apply:
        print(f"\n[dry-run] 未写盘。加 --apply 执行其中 {len(actionable)} 个文件（写前自动备份 .bak-<ts>）。")
        return 0

    stamp = int(time.time())
    print(f"\n[apply] 开始写盘（备份后缀 .bak-{stamp}）")
    touched_units: list[str] = []
    for plan in actionable:
        backup = apply_plan(plan, stamp)
        print(f"  ✔ {plan['label']}  →  {plan['path']}  （备份：{backup.name}）")
        if plan["is_unit"]:
            touched_units.append(plan["restart_unit"])

    if touched_units:
        print("\n改过 unit 文件，必须 daemon-reload 才会生效：")
        print("  systemctl --user daemon-reload")
    restarted = sorted({p["restart_unit"] for p in actionable if p["is_unit"]})
    print("\n重启受影响的服务让新名生效（面板与 worker 都读 env）：")
    for unit in restarted:
        print(f"  systemctl --user restart {unit}")
    print("  systemctl --user restart inspiration-panel.service")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
