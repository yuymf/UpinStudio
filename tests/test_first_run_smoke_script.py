"""scripts/first-run-smoke.sh 的正反测试（纯 stdlib，不连库、不调真 docker）。"""
from __future__ import annotations

import os
import shutil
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
printf '%s' '{"status":"ok"}'
"""

VALID_EDL = """TITLE: smoke-test
FCM: NON-DROP FRAME

001  AX       V     C        00:00:00:00 00:00:02:00 00:00:00:00 00:00:02:00
* FROM CLIP NAME: synthetic.mp4

002  AX       V     C        00:00:02:00 00:00:04:00 00:00:02:00 00:00:04:00
* FROM CLIP NAME: synthetic.mp4
"""


def _write_shim(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def _setup(tmp_path: Path, compose_fail: bool = False):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "docker").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts/first-run-smoke.sh", repo / "scripts/first-run-smoke.sh")
    shutil.copy(REPO_ROOT / "scripts/quickstart.sh", repo / "scripts/quickstart.sh")
    shutil.copy(REPO_ROOT / "docker-compose.lite.yml", repo / "docker-compose.lite.yml")
    shutil.copy(REPO_ROOT / "docker/selfhost.env.example", repo / "docker/selfhost.env.example")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_shim(bin_dir / "docker", FAKE_DOCKER)
    _write_shim(bin_dir / "curl", FAKE_CURL)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["FAKE_DOCKER_LOG"] = str(tmp_path / "docker.log")
    if compose_fail:
        env["FAKE_DOCKER_FAIL_COMPOSE_VERSION"] = "1"
    return repo, env


def _run(repo: Path, env: dict, *args: str):
    return subprocess.run(
        ["bash", str(repo / "scripts/first-run-smoke.sh"), *args],
        env=env,
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_help_lists_deps_and_commands(tmp_path):
    repo, env = _setup(tmp_path)

    proc = _run(repo, env, "--help")
    assert proc.returncode == 0
    output = proc.stdout + proc.stderr
    for token in ("docker", "docker compose", "curl", "--check-edl"):
        assert token in output


def test_check_edl_accepts_valid_cmx3600(tmp_path):
    repo, env = _setup(tmp_path)
    edl = tmp_path / "valid.edl"
    edl.write_text(VALID_EDL)

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode == 0, proc.stderr


def test_check_edl_rejects_header_only(tmp_path):
    repo, env = _setup(tmp_path)
    edl = tmp_path / "header-only.edl"
    edl.write_text("TITLE: only header\nFCM: NON-DROP FRAME\n\n")

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode != 0


def test_check_edl_rejects_bad_timecode(tmp_path):
    repo, env = _setup(tmp_path)
    edl = tmp_path / "bad-timecode.edl"
    edl.write_text(VALID_EDL.replace("00:00:02:00", "00:00:xx:00", 1))

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode != 0


def test_check_edl_rejects_single_event(tmp_path):
    repo, env = _setup(tmp_path)
    single = (
        "TITLE: one event\n"
        "FCM: NON-DROP FRAME\n\n"
        "001  AX       V     C        00:00:00:00 00:00:02:00 00:00:00:00 00:00:02:00\n"
        "* FROM CLIP NAME: synthetic.mp4\n"
    )
    edl = tmp_path / "single.edl"
    edl.write_text(single)

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode != 0


def test_check_edl_rejects_missing_fcm(tmp_path):
    repo, env = _setup(tmp_path)
    edl = tmp_path / "no-fcm.edl"
    edl.write_text(VALID_EDL.replace("FCM: NON-DROP FRAME\n", ""))

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode != 0


def test_check_edl_rejects_missing_title(tmp_path):
    repo, env = _setup(tmp_path)
    edl = tmp_path / "no-title.edl"
    edl.write_text(VALID_EDL.replace("TITLE: smoke-test\n", ""))

    proc = _run(repo, env, "--check-edl", str(edl))
    assert proc.returncode != 0


def test_check_edl_rejects_missing_file(tmp_path):
    repo, env = _setup(tmp_path)

    proc = _run(repo, env, "--check-edl", str(tmp_path / "does-not-exist.edl"))
    assert proc.returncode != 0


def test_smoke_requires_compose_v2(tmp_path):
    repo, env = _setup(tmp_path, compose_fail=True)
    root_env = repo / ".env"
    selfhost_env = repo / ".env.selfhost"
    root_env.write_text("INSP_PANEL_PORT=9999\n")
    selfhost_env.write_text("SENTINEL=keep\n")

    proc = _run(repo, env)
    assert proc.returncode != 0
    assert "compose" in (proc.stdout + proc.stderr).lower()
    assert root_env.read_text() == "INSP_PANEL_PORT=9999\n"
    assert selfhost_env.read_text() == "SENTINEL=keep\n"


def test_smoke_uses_isolated_stack_names():
    script = (REPO_ROOT / "scripts/first-run-smoke.sh").read_text()
    assert "upinstudio-smoke-" in script
    assert "upinstudio:lite-smoke-" in script
    assert "--check-edl" in script
    assert "> .env.selfhost" not in script
    assert ">> .env.selfhost" not in script
