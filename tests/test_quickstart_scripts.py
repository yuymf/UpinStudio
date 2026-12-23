"""scripts/quickstart.sh 的正反测试（纯 stdlib，不连库、不调真 docker）。"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FAKE_DOCKER = """#!/bin/sh
set -u
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
  printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
fi
if [ "${1:-}" = "compose" ] && [ "${2:-}" = "version" ]; then
  if [ "${FAKE_DOCKER_FAIL_COMPOSE_VERSION:-}" = "1" ]; then
    echo "compose v1 is not supported" >&2
    exit 1
  fi
  echo "Docker Compose version v2.0.0"
  exit 0
fi
exit 0
"""

FAKE_CURL = """#!/bin/sh
set -u
if [ "${FAKE_CURL_FAIL:-}" = "1" ]; then
  exit 7
fi
out=""
write_out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -w) write_out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
body='{"status":"ok"}'
if [ -n "$out" ]; then
  printf '%s' "$body" > "$out"
fi
if [ -n "$write_out" ]; then
  printf '%s' "$write_out" | sed 's/%{http_code}/200/g'
else
  printf '%s' "$body"
fi
"""


def _write_shim(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def _setup(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "docker").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts/quickstart.sh", repo / "scripts/quickstart.sh")
    shutil.copy(REPO_ROOT / "docker-compose.lite.yml", repo / "docker-compose.lite.yml")
    shutil.copy(REPO_ROOT / "docker/selfhost.env.example", repo / "docker/selfhost.env.example")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_shim(bin_dir / "docker", FAKE_DOCKER)
    _write_shim(bin_dir / "curl", FAKE_CURL)

    log = tmp_path / "docker.log"
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("INSP_QUICKSTART_"):
            env.pop(key)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["FAKE_DOCKER_LOG"] = str(log)
    return repo, env, log


def _run(repo: Path, env: dict, *args: str, cwd: Path | None = None):
    return subprocess.run(
        ["bash", str(repo / "scripts/quickstart.sh"), *args],
        env=env,
        cwd=str(cwd or repo),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _docker_calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [line for line in log.read_text().splitlines() if line.strip()]


def test_fresh_run_creates_secure_env_and_prints_url(tmp_path):
    repo, env, log = _setup(tmp_path)
    proc = _run(repo, env, "up")
    assert proc.returncode == 0, proc.stderr

    env_file = repo / ".env.selfhost"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    values = _read_env(env_file)
    pg = values["INSP_PG_PASSWORD"]
    login = values["INSP_LOGIN_PASSWORD"]
    assert len(pg) >= 24
    assert len(login) >= 24
    assert pg.isascii() and pg.isalnum()
    assert login.isascii() and login.isalnum()
    assert pg != login
    assert values["INSP_UID"] == str(os.getuid())
    assert values["INSP_GID"] == str(os.getgid())
    assert values["INSP_BIND_IP"] == "127.0.0.1"

    for name in ("data", "var", "incoming", "pgdata"):
        assert (repo / name).is_dir()

    output = proc.stdout + proc.stderr
    assert pg not in output
    assert login not in output
    assert "http://127.0.0.1:3920" in output

    log_text = log.read_text()
    for token in ("compose", "up", "-d", "--build", "--env-file", "docker-compose.lite.yml"):
        assert token in log_text


def test_rerun_keeps_password_and_config_byte_identical(tmp_path):
    repo, env, log = _setup(tmp_path)
    first = _run(repo, env, "up")
    assert first.returncode == 0, first.stderr
    env_file = repo / ".env.selfhost"
    before = env_file.read_bytes()

    second = _run(repo, env, "up")
    assert second.returncode == 0, second.stderr
    assert env_file.read_bytes() == before


def test_existing_empty_template_gets_filled_and_keeps_custom_values(tmp_path):
    repo, env, log = _setup(tmp_path)
    example = (repo / "docker/selfhost.env.example").read_text()
    custom = example.replace("INSP_PANEL_PORT=3920", "INSP_PANEL_PORT=3945")
    custom = custom.replace("INSP_TZ=Asia/Shanghai", "INSP_TZ=UTC")
    env_file = repo / ".env.selfhost"
    env_file.write_text(custom)

    proc = _run(repo, env, "up")
    assert proc.returncode == 0, proc.stderr
    values = _read_env(env_file)
    assert values["INSP_PG_PASSWORD"]
    assert values["INSP_LOGIN_PASSWORD"]
    assert values["INSP_PANEL_PORT"] == "3945"
    assert values["INSP_TZ"] == "UTC"
    for name in ("data", "var", "incoming", "pgdata"):
        assert (repo / name).is_dir()
    assert "http://127.0.0.1:3945" in (proc.stdout + proc.stderr)


def test_existing_configured_env_not_modified(tmp_path):
    repo, env, log = _setup(tmp_path)
    content = (
        "# custom config\n"
        "INSP_PG_PASSWORD=CustomPgPassword1234567890\n"
        "INSP_LOGIN_PASSWORD=CustomLoginPassword1234\n"
        "INSP_PANEL_PORT=3920\n"
        "INSP_BIND_IP=127.0.0.1\n"
        f"INSP_UID={os.getuid()}\n"
        f"INSP_GID={os.getgid()}\n"
    )
    env_file = repo / ".env.selfhost"
    env_file.write_text(content)
    before = env_file.read_bytes()

    proc = _run(repo, env, "up")
    assert proc.returncode == 0, proc.stderr
    assert env_file.read_bytes() == before
    output = proc.stdout + proc.stderr
    assert "CustomPgPassword1234567890" not in output
    assert "CustomLoginPassword1234" not in output


def test_empty_password_with_existing_pgdata_is_explicit_error(tmp_path):
    repo, env, log = _setup(tmp_path)
    example = (repo / "docker/selfhost.env.example").read_text()
    env_file = repo / ".env.selfhost"
    env_file.write_text(example)
    (repo / "pgdata").mkdir()
    (repo / "pgdata" / "PG_VERSION").write_text("16\n")

    proc = _run(repo, env, "up")
    assert proc.returncode != 0
    output = proc.stdout + proc.stderr
    assert "pgdata" in output or "既有数据库" in output
    assert "密码" in output
    assert _read_env(env_file).get("INSP_PG_PASSWORD", "") == ""
    assert not any(" up " in f" {call} " for call in _docker_calls(log))


def test_stop_is_non_destructive(tmp_path):
    repo, env, log = _setup(tmp_path)
    up = _run(repo, env, "up")
    assert up.returncode == 0, up.stderr
    env_file = repo / ".env.selfhost"
    before = env_file.read_bytes()
    log.write_text("")

    proc = _run(repo, env, "stop")
    assert proc.returncode == 0, proc.stderr
    calls = _docker_calls(log)
    assert any(" stop" in f" {call} " for call in calls)
    assert not any(" down" in f" {call} " or " rm " in f" {call} " for call in calls)
    assert env_file.read_bytes() == before


def test_readiness_timeout_fails_with_url(tmp_path):
    repo, env, log = _setup(tmp_path)
    env["FAKE_CURL_FAIL"] = "1"

    proc = _run(repo, env, "up", "--timeout", "1")
    assert proc.returncode != 0
    output = proc.stdout + proc.stderr
    assert "超时" in output or "timeout" in output.lower()
    assert "http://127.0.0.1:3920" in output


def test_config_values_are_never_sourced_or_evaled(tmp_path):
    repo, env, log = _setup(tmp_path)
    pwned = tmp_path / "pwned"
    pwned2 = tmp_path / "pwned2"
    content = (
        "INSP_PG_PASSWORD=GoodPgPassword1234567890\n"
        "INSP_LOGIN_PASSWORD=GoodLoginPassword123456\n"
        f"INSP_UID={os.getuid()}\n"
        f"INSP_GID={os.getgid()}\n"
        f"INSP_EVIL=$(touch {pwned})\n"
        f"INSP_EVIL2=`touch {pwned2}`\n"
    )
    (repo / ".env.selfhost").write_text(content)

    proc = _run(repo, env, "up")
    assert proc.returncode == 0, proc.stderr
    assert not pwned.exists()
    assert not pwned2.exists()


def test_root_dot_env_untouched(tmp_path):
    repo, env, log = _setup(tmp_path)
    root_env = repo / ".env"
    root_env.write_text("INSP_PANEL_PORT=9999\n")

    proc = _run(repo, env, "up")
    assert proc.returncode == 0, proc.stderr
    assert root_env.read_text() == "INSP_PANEL_PORT=9999\n"

    up_lines = [call for call in _docker_calls(log) if " up " in f" {call} "]
    assert up_lines
    for line in up_lines:
        tokens = line.split()
        assert "--env-file" in tokens
        value = tokens[tokens.index("--env-file") + 1]
        assert value.endswith(".env.selfhost")
        assert value != str(root_env)


def test_missing_compose_subcommand_fails_clearly(tmp_path):
    repo, env, log = _setup(tmp_path)
    env["FAKE_DOCKER_FAIL_COMPOSE_VERSION"] = "1"

    proc = _run(repo, env, "up")
    assert proc.returncode != 0
    assert "docker compose" in (proc.stdout + proc.stderr)


def test_stop_without_env_file_fails(tmp_path):
    repo, env, log = _setup(tmp_path)

    proc = _run(repo, env, "stop")
    assert proc.returncode != 0
    assert not log.exists() or log.read_text() == ""


def test_help_lists_commands_and_deps(tmp_path):
    repo, env, log = _setup(tmp_path)

    proc = _run(repo, env, "--help")
    assert proc.returncode == 0
    output = proc.stdout + proc.stderr
    for token in ("up", "stop", "docker compose", "curl"):
        assert token in output
