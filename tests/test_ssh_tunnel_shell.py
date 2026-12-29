"""Engine-level tests for db-llm-shared/ssh-tunnel.sh's `ensure` subcommand (ssh-tunnel-auto
Task 1, tasks.md Task 1, design.md 「引擎 `ensure` 与 `start` 的复用方式」 /
「失败清理只信本次 spawn 的 pid」, specs/ssh-tunnel/spec.md REQ-ST-5 / REQ-ST-3).

No real SSH/network needed: a controllable mock `ssh` binary sits first on PATH.
It never connects to a real jump host. Selected via MOCK_SSH_MODE:
  - listen  : binds+listens on 127.0.0.1:$SSH_LOCAL_PORT and blocks forever,
              simulating a tunnel that came up successfully.
  - exit255 : exits immediately with status 255, simulating an auth/connect
              failure the real `ssh -N -L ... -o ExitOnForwardFailure=yes`
              would surface the same way.
  - hang    : sleeps without ever listening, simulating a stuck handshake
              (unreachable jump host / firewall black-hole).
  - gated   : waits for the file MOCK_SSH_GATE to appear, then listens. Lets a
              test hold a handshake open and release it at a chosen moment.
  - slow_exit : listens; on SIGTERM creates MOCK_SSH_TERM_MARKER and keeps
              listening for 2 more seconds before exiting.
MOCK_SSH_IGNORE_TERM=1 makes the long-running modes ignore SIGTERM, simulating
an ssh that outlives the engine's wait after `kill`.
Every invocation dumps its argv to MOCK_SSH_ARGV_DUMP for assertions and, if
MOCK_SSH_SPAWN_LOG is set, appends its pid there (one line per spawn). The
long-running modes keep the ssh argv on their own command line, because the
engine identifies a still-handshaking tunnel by `-L <port>:` there.

This isolates "did db-llm-shared/ssh-tunnel.sh's `ensure` compose the right spawn,
poll port_listening() correctly, and clean up only the pid it spawned" from
"does a real ssh -L actually tunnel traffic" — the latter has no automated
anchor in this repo (no real jump host in CI); a human verifies it once via
`bash db-llm-shared/ssh-tunnel.sh start/status` against a real target.

Every SSH_LOCAL_PORT used here is dynamically allocated (tests run in parallel /
repeat), the engine's /tmp/ssh-tunnel-<port>.* files are removed after each test
for the ports that test allocated, and every backgrounded process this test file itself starts (the
python "already listening" helper) is a pytest fixture: yields, then kills.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import stat
import subprocess
import shutil
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SSH_TUNNEL_SH = REPO_ROOT / "db-llm-shared" / "ssh-tunnel.sh"

MOCK_SSH = r"""#!/bin/bash
# Mock ssh for tests/test_ssh_tunnel_shell.py. Never connects to a real jump
# host. Records its argv, then behaves per MOCK_SSH_MODE (default: listen).
if [[ -n "${MOCK_SSH_ARGV_DUMP:-}" ]]; then
    printf '%s\n' "$@" > "${MOCK_SSH_ARGV_DUMP}"
fi

mode="${MOCK_SSH_MODE:-listen}"
if [[ -n "${MOCK_SSH_SPAWN_LOG:-}" ]]; then
    echo "$$" >> "${MOCK_SSH_SPAWN_LOG}"
fi
# 记录启动 ssh 那一刻目标记录的权限与内容。
if [[ -n "${MOCK_SSH_TARGET_DUMP:-}" ]]; then
    { ls -l "/tmp/ssh-tunnel-${SSH_LOCAL_PORT}.target" | cut -c1-10
      cat "/tmp/ssh-tunnel-${SSH_LOCAL_PORT}.target"
    } > "${MOCK_SSH_TARGET_DUMP}" 2>&1
fi

case "${mode}" in
    exit255)
        exit 255
        ;;
    hang|listen|gated|slow_exit)
        exec python3 -c '
import os, signal, socket, sys, time
mode = os.environ.get("MOCK_SSH_MODE", "listen")
if os.environ.get("MOCK_SSH_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "hang":
    time.sleep(300)
    sys.exit(0)
if mode == "gated":
    while not os.path.exists(os.environ["MOCK_SSH_GATE"]):
        time.sleep(0.05)
def slow_exit(signum, frame):
    open(os.environ["MOCK_SSH_TERM_MARKER"], "w").close()
    time.sleep(2)
    sys.exit(0)
if mode == "slow_exit":
    signal.signal(signal.SIGTERM, slow_exit)
port = int(os.environ["SSH_LOCAL_PORT"])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port))
s.listen(64)
while True:
    time.sleep(3600)
' "$@"
        ;;
    *)
        echo "unknown MOCK_SSH_MODE=${mode}" >&2
        exit 1
        ;;
esac
"""

LISTENER_SNIPPET = """
import os, socket, time
port = int(os.environ["LISTEN_PORT"])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port))
# 本进程从不 accept，队列要够大：macOS 上 listen(1) 时，第二次连接有时被重置。
s.listen(64)
while True:
    time.sleep(3600)
"""


# 当前用例分到的端口。用例结束时只删这些端口的引擎文件。
_OWN_PORTS: list[int] = []


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    _OWN_PORTS.append(port)
    return port


def _remove_tunnel_files(port: int) -> None:
    """删掉引擎为这个端口留在 /tmp 的文件和锁目录。
    留着的话，以后撞到同一端口且进程号被复用时会误判。"""
    for path in Path("/tmp").glob(f"ssh-tunnel-{port}.*"):
        if path.is_dir() and not path.is_symlink():
            (path / "pid").unlink(missing_ok=True)
            path.rmdir()
        else:
            path.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _remove_own_tunnel_files():
    # autouse 夹具最先建立、最后收尾，此时本用例启动的进程已经被其它夹具杀掉。
    _OWN_PORTS.clear()
    yield
    for port in _OWN_PORTS:
        _remove_tunnel_files(port)


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("timed out waiting for condition")


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture()
def bin_dir(tmp_path: Path) -> Path:
    d = tmp_path / "bin"
    d.mkdir()
    mock_ssh = d / "ssh"
    mock_ssh.write_text(MOCK_SSH)
    mock_ssh.chmod(mock_ssh.stat().st_mode | stat.S_IEXEC)
    return d


@pytest.fixture()
def base_env(bin_dir: Path, tmp_path: Path):
    key_file = tmp_path / "dummy_key"
    key_file.write_text("not-a-real-key")
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["SSH_HOST"] = "jump.example.invalid"
    env["SSH_REMOTE_HOST"] = "internal-db.example.invalid"
    env["SSH_KEY_FILE"] = str(key_file)
    env["MOCK_SSH_ARGV_DUMP"] = str(tmp_path / "ssh-argv.txt")
    return env


@pytest.fixture()
def real_listener(tmp_path: Path):
    """Starts a real (non-mock-ssh) process that binds+listens on a
    dynamically allocated port, simulating "the tunnel is already up" /
    "something else is squatting the port" — independent of the engine
    under test. Managed by this fixture: yields the port, kills on teardown.
    """
    procs: list[subprocess.Popen] = []

    def _start() -> int:
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-c", LISTENER_SNIPPET],
            env={**os.environ, "LISTEN_PORT": str(port)},
        )
        procs.append(proc)
        _wait_until(lambda: _port_open(port))
        return port

    yield _start

    for p in procs:
        p.kill()
        p.wait(timeout=5)


def _run(cmd: str, env: dict, port: int, timeout: float = 15.0, extra_env: dict | None = None):
    """Runs db-llm-shared/ssh-tunnel.sh, redirecting stdout/stderr to real files rather
    than OS pipes. A successful `ensure` intentionally leaves a background
    tunnel process running past the wrapper's own exit (that's the point —
    the tunnel stays up); that process still inherits the wrapper's stdout/
    stderr fds. Reading through a pipe (subprocess's capture_output) would
    block waiting for EOF, i.e. for every fd holder to close it, which the
    backgrounded process never does. Redirecting to a file sidesteps that —
    exactly the capture shape design.md's db_llm_ensure_tunnel itself uses
    ("MUST 把引擎的 stdout+stderr 一并捕获到临时文件"), so this is also the
    more production-faithful way to invoke it, not merely a test workaround.
    """
    import tempfile

    full_env = dict(env)
    full_env["SSH_LOCAL_PORT"] = str(port)
    if extra_env:
        full_env.update(extra_env)
    with tempfile.TemporaryDirectory() as d:
        out_path = Path(d) / "stdout.txt"
        err_path = Path(d) / "stderr.txt"
        with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
            proc = subprocess.run(
                ["bash", str(SSH_TUNNEL_SH), cmd],
                env=full_env,
                stdout=out_f,
                stderr=err_f,
                timeout=timeout,
            )
        stdout = out_path.read_text()
        stderr = err_path.read_text()
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _kill_pid_from_stdout(stdout: str) -> None:
    m = re.search(r"PID (\d+)", stdout)
    if not m:
        return
    pid = int(m.group(1))
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class TestEnsureReuse:
    def test_ensure_reuses_listening_port_without_spawning(self, base_env, real_listener, tmp_path):
        port = real_listener()

        result = _run("ensure", base_env, port)

        assert result.returncode == 0
        assert result.stdout == "已就绪（复用）\n"
        assert not (tmp_path / "ssh-argv.txt").exists()

    def test_start_on_already_listening_port_is_unchanged(self, base_env, real_listener):
        port = real_listener()

        result = _run("start", base_env, port)

        assert result.returncode == 1
        script = f"SSH_LOCAL_PORT={port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh"
        expected = (
            f"警告：本地端口 {port} 已被占用，可能隧道已在运行\n"
            f"  先停止旧隧道：{script} stop\n"
            f"  查看详情：{script} status\n"
        )
        assert result.stdout == expected


class TestEnsureStart:
    def test_ensure_starts_tunnel_and_waits_for_port(self, base_env):
        port = _free_port()
        pid = None
        try:
            result = _run(
                "ensure",
                base_env,
                port,
                extra_env={"MOCK_SSH_MODE": "listen", "SSH_TUNNEL_ENSURE_TIMEOUT": "5"},
            )

            assert result.returncode == 0
            m = re.fullmatch(r"已启动 \(PID (\d+)\)\n", result.stdout)
            assert m, f"unexpected stdout: {result.stdout!r}"
            pid = int(m.group(1))
            assert _port_open(port)

            argv_dump = Path(base_env["MOCK_SSH_ARGV_DUMP"]).read_text()
            assert f"{port}:internal-db.example.invalid:{port}" in argv_dump
            assert "jump.example.invalid" in argv_dump

            pid_file = Path(f"/tmp/ssh-tunnel-{port}.pid")
            assert pid_file.read_text().strip() == str(pid)
        finally:
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            Path(f"/tmp/ssh-tunnel-{port}.pid").unlink(missing_ok=True)


class TestEnsureFailureCleanup:
    def test_ensure_ssh_exits_immediately_reports_failure_no_pid_file(self, base_env):
        port = _free_port()

        result = _run(
            "ensure",
            base_env,
            port,
            extra_env={"MOCK_SSH_MODE": "exit255", "SSH_TUNNEL_ENSURE_TIMEOUT": "3"},
        )

        assert result.returncode == 1
        assert "[FAIL]" in result.stderr
        assert "problem:" in result.stderr
        assert "cause:" in result.stderr
        assert f"SSH_LOCAL_PORT={port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh status" in result.stderr
        assert not _port_open(port)
        assert not Path(f"/tmp/ssh-tunnel-{port}.pid").exists()

    def test_default_wait_is_30s_and_hint_names_the_override(self, base_env):
        env = dict(base_env)
        env.pop("SSH_TUNNEL_ENSURE_TIMEOUT", None)

        # ssh 立即退出，所以不会真的等满 30 秒。
        result = _run("ensure", env, _free_port(), extra_env={"MOCK_SSH_MODE": "exit255"})

        assert result.returncode == 1
        assert "30s 内未就绪" in result.stderr
        fix = next(line for line in result.stderr.splitlines() if "fix:" in line)
        assert "SSH_TUNNEL_ENSURE_TIMEOUT" in fix

    def test_ensure_hang_times_out_and_kills_orphan(self, base_env):
        port = _free_port()

        started = time.monotonic()
        result = _run(
            "ensure",
            base_env,
            port,
            timeout=10,
            extra_env={"MOCK_SSH_MODE": "hang", "SSH_TUNNEL_ENSURE_TIMEOUT": "1"},
        )
        elapsed = time.monotonic() - started

        assert result.returncode == 1
        assert elapsed <= 5, f"ensure took {elapsed}s, expected to bail out around the 1s timeout"
        assert "[FAIL]" in result.stderr
        assert not _port_open(port)
        assert not Path(f"/tmp/ssh-tunnel-{port}.pid").exists()

        # the mock ssh's argv was recorded, proving it really was spawned
        # (and therefore had to be killed, not merely never-started)
        assert Path(base_env["MOCK_SSH_ARGV_DUMP"]).exists()


# ═══════════════════════════════════════════════════════════════════════════
# Config-segment tests (Task 2) — SSH_* parsing, validation, redaction
# ═══════════════════════════════════════════════════════════════════════════

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_CONFIG_SH = REPO_ROOT / "db-llm-shared" / "config.sh"

# A scripted stand-in for db-llm-shared/ssh-tunnel.sh's `ensure` subcommand (Task 1,
# not yet landed in this worktree). Records the env vars db_llm_ensure_
# tunnel is required to pass it (SSH_HOST/SSH_PORT/SSH_USER/SSH_LOCAL_PORT/
# SSH_REMOTE_HOST/SSH_REMOTE_PORT/SSH_KEY_FILE/SSH_PASSWORD) when
# DBLLM_TEST_ENGINE_ENV_DUMP is set, and writes a marker file
# (DBLLM_TEST_ENGINE_CALLED) so tests can assert the engine was (or was
# NOT) invoked at all. Behavior controlled by DBLLM_TEST_ENGINE_MODE:
#   success        -> stdout "已就绪（复用）", exit 0
#   fail_with_host -> stderr containing the literal SSH_HOST value, exit 1
#   fail_with_pw   -> stderr containing the literal SSH_PASSWORD value, exit 1
MOCK_ENGINE = r"""#!/bin/bash
if [[ -n "${DBLLM_TEST_ENGINE_CALLED:-}" ]]; then
    echo called >> "${DBLLM_TEST_ENGINE_CALLED}"
fi
if [[ -n "${DBLLM_TEST_ENGINE_ENV_DUMP:-}" ]]; then
    {
        printf 'SSH_HOST=%s\n' "${SSH_HOST-<unset>}"
        printf 'SSH_PORT=%s\n' "${SSH_PORT-<unset>}"
        printf 'SSH_USER=%s\n' "${SSH_USER-<unset>}"
        printf 'SSH_LOCAL_PORT=%s\n' "${SSH_LOCAL_PORT-<unset>}"
        printf 'SSH_REMOTE_HOST=%s\n' "${SSH_REMOTE_HOST-<unset>}"
        printf 'SSH_REMOTE_PORT=%s\n' "${SSH_REMOTE_PORT-<unset>}"
        printf 'SSH_KEY_FILE=%s\n' "${SSH_KEY_FILE-<unset>}"
        printf 'SSH_PASSWORD=%s\n' "${SSH_PASSWORD-<unset>}"
    } > "${DBLLM_TEST_ENGINE_ENV_DUMP}"
fi

if [[ "${1:-}" != "ensure" ]]; then
    echo "mock engine: unsupported subcommand ${1:-}" >&2
    exit 9
fi

mode="${DBLLM_TEST_ENGINE_MODE:-success}"
case "${mode}" in
    success)
        echo "已就绪（复用）"
        exit 0
        ;;
    fail_with_host)
        echo "SSH 隧道 10s 内未就绪：${SSH_HOST}" >&2
        exit 1
        ;;
    fail_with_pw)
        echo "认证失败，密码=${SSH_PASSWORD}" >&2
        exit 1
        ;;
    *)
        echo "mock engine: unknown DBLLM_TEST_ENGINE_MODE=${mode}" >&2
        exit 9
        ;;
esac
"""

# Dumps its full inherited environment — used to prove SSH_PASSWORD/SSHPASS
# do not survive into a psql-shaped child of config.sh's own process.
MOCK_PSQL_ENV_DUMP = r"""#!/bin/bash
env > "${DBLLM_TEST_PSQL_ENVIRON_DUMP}"
exit 0
"""


@dataclass
class TunnelProject:
    env: dict[str, str]
    write_config: Callable[..., None]
    run: Callable[..., subprocess.CompletedProcess]
    config_file: Path
    shared_dir: Path
    key_file: Path
    home_dir: Path


@pytest.fixture()
def tunnel_project(tmp_path: Path, pg_isready_dir: Path) -> TunnelProject:
    shared_dir = tmp_path / "db-llm-shared"
    shared_dir.mkdir()
    shutil.copy(REAL_CONFIG_SH, shared_dir / "config.sh")

    engine_path = shared_dir / "ssh-tunnel.sh"
    engine_path.write_text(MOCK_ENGINE)
    engine_path.chmod(engine_path.stat().st_mode | stat.S_IEXEC)

    home_dir = tmp_path / "home"
    key_file = home_dir / ".ssh" / "id_test"
    key_file.parent.mkdir(parents=True)
    key_file.write_text("dummy-private-key\n")

    config_file = tmp_path / ".dbllm.env"

    def write_config(
        *,
        db_host: str | None = "localhost",
        db_port: str | None = "15432",
        ssh_host: str | None = "jump.example.com",
        ssh_remote_host: str | None = "10.0.0.5",
        ssh_key_file: str | None = str(key_file),
        ssh_password: str | None = None,
        extra_lines: list[str] | None = None,
    ) -> None:
        # db_host/db_port default to values a pre-T74 consuming project would
        # have written; pass None to omit the line entirely (the T74 target
        # shape for tunnel mode, where both are derived rather than supplied).
        lines = []
        if db_host is not None:
            lines.append(f"DB_HOST={db_host}")
        if db_port is not None:
            lines.append(f"DB_PORT={db_port}")
        lines += [
            "DB_NAME=basedb",
            "DB_USER=llm_readonly",
            "DB_PASSWORD=ropass",
        ]
        if ssh_host is not None:
            lines.append(f"SSH_HOST={ssh_host}")
        if ssh_remote_host is not None:
            lines.append(f"SSH_REMOTE_HOST={ssh_remote_host}")
        if ssh_key_file is not None:
            lines.append(f"SSH_KEY_FILE={ssh_key_file}")
        if ssh_password is not None:
            lines.append(f"SSH_PASSWORD={ssh_password}")
        if extra_lines:
            lines.extend(extra_lines)
        config_file.write_text("\n".join(lines) + "\n")

    write_config()

    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["PATH"] = f"{pg_isready_dir}:{env['PATH']}"

    def run(
        run_env: dict[str, str],
        *,
        dump_ssh_vars: Path | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess:
        dump_snippet = ""
        if dump_ssh_vars is not None:
            dump_snippet = textwrap.dedent(
                f'''
                {{
                    printf 'DBS_SSH_HOST=%s\\n' "${{DBS_SSH_HOST-<unset>}}"
                    printf 'DBS_SSH_PORT=%s\\n' "${{DBS_SSH_PORT-<unset>}}"
                    printf 'DBS_SSH_USER=%s\\n' "${{DBS_SSH_USER-<unset>}}"
                    printf 'DBS_SSH_LOCAL_PORT=%s\\n' "${{DBS_SSH_LOCAL_PORT-<unset>}}"
                    printf 'DBS_SSH_REMOTE_HOST=%s\\n' "${{DBS_SSH_REMOTE_HOST-<unset>}}"
                    printf 'DBS_SSH_REMOTE_PORT=%s\\n' "${{DBS_SSH_REMOTE_PORT-<unset>}}"
                    printf 'DBS_SSH_KEY_FILE=%s\\n' "${{DBS_SSH_KEY_FILE-<unset>}}"
                    printf 'DBS_SSH_PASSWORD=%s\\n' "${{DBS_SSH_PASSWORD-<unset>}}"
                }} > "{dump_ssh_vars}"
                '''
            )
        script = textwrap.dedent(
            f'''
            set -u
            source "{shared_dir / "config.sh"}"
            db_llm_load_config "{config_file}" || exit 10
            {dump_snippet}
            db_llm_ensure_tunnel
            exit $?
            '''
        )
        return subprocess.run(
            ["bash", "-c", script],
            env=run_env,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=30,
        )

    return TunnelProject(
        env=env,
        write_config=write_config,
        run=run,
        config_file=config_file,
        shared_dir=shared_dir,
        key_file=key_file,
        home_dir=home_dir,
    )


def _dump_to_dict(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


# --- REQ-ST-1: parsing, defaults, ~/ expansion ------------------------------


def test_ssh_fields_parsed_with_defaults(tunnel_project: TunnelProject, tmp_path: Path):
    """Only SSH_HOST/SSH_REMOTE_HOST/SSH_KEY_FILE set -> the other four
    SSH_* keys fall back to their documented defaults."""
    tp = tunnel_project
    dump = tmp_path / "ssh_vars.env"
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env, dump_ssh_vars=dump)

    assert result.returncode == 0, result.stderr
    dumped = _dump_to_dict(dump)
    assert dumped["DBS_SSH_HOST"] == "jump.example.com"
    assert dumped["DBS_SSH_PORT"] == "22"
    assert dumped["DBS_SSH_USER"] == "root"
    assert dumped["DBS_SSH_LOCAL_PORT"] == "15432"
    assert dumped["DBS_SSH_REMOTE_HOST"] == "10.0.0.5"
    assert dumped["DBS_SSH_REMOTE_PORT"] == "5432"


def test_ssh_fields_explicit_overrides_respected(tunnel_project: TunnelProject, tmp_path: Path):
    tp = tunnel_project
    tp.write_config(
        db_port="16432",
        extra_lines=["SSH_PORT=2222", "SSH_USER=deploy", "SSH_LOCAL_PORT=16432", "SSH_REMOTE_PORT=6543"],
    )
    dump = tmp_path / "ssh_vars.env"
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env, dump_ssh_vars=dump)

    assert result.returncode == 0, result.stderr
    dumped = _dump_to_dict(dump)
    assert dumped["DBS_SSH_PORT"] == "2222"
    assert dumped["DBS_SSH_USER"] == "deploy"
    assert dumped["DBS_SSH_LOCAL_PORT"] == "16432"
    assert dumped["DBS_SSH_REMOTE_PORT"] == "6543"


def test_ssh_key_file_tilde_expansion(tunnel_project: TunnelProject, tmp_path: Path):
    """`~/` is a literal prefix substitution to $HOME, not shell expansion."""
    tp = tunnel_project
    tp.write_config(ssh_key_file="~/.ssh/id_test")
    dump = tmp_path / "ssh_vars.env"
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env, dump_ssh_vars=dump)

    assert result.returncode == 0, result.stderr
    dumped = _dump_to_dict(dump)
    assert dumped["DBS_SSH_KEY_FILE"] == str(tp.key_file)


# --- REQ-ST-1: enablement gate / zero side effects when disabled -----------


def test_disabled_when_ssh_host_absent(tunnel_project: TunnelProject, tmp_path: Path):
    tp = tunnel_project
    tp.write_config(ssh_host=None, ssh_remote_host=None, ssh_key_file=None)
    called_marker = tmp_path / "engine-called.marker"
    tp.env["DBLLM_TEST_ENGINE_CALLED"] = str(called_marker)

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr
    assert not called_marker.exists(), "engine must not be invoked when tunnel mode is disabled"


def test_disabled_when_ssh_host_is_change_me(tunnel_project: TunnelProject, tmp_path: Path):
    tp = tunnel_project
    tp.write_config(ssh_host="CHANGE_ME", ssh_remote_host=None, ssh_key_file=None)
    called_marker = tmp_path / "engine-called.marker"
    tp.env["DBLLM_TEST_ENGINE_CALLED"] = str(called_marker)

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr
    assert not called_marker.exists()


# --- REQ-ST-2: structural validation ----------------------------------------


def test_fails_when_remote_host_empty(tunnel_project: TunnelProject):
    """SSH_HOST set but SSH_REMOTE_HOST empty -> rc 1. This is the direct
    replacement for the brief's requested (but, at this checkpoint, not yet
    wireable) ro-session.sh-driven negative case — see module docstring."""
    tp = tunnel_project
    tp.write_config(ssh_remote_host=None)

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert "SSH_REMOTE_HOST 为空" in result.stderr
    assert "SSH_REMOTE_HOST=" in result.stderr


def _export_pg_env(tp: TunnelProject) -> subprocess.CompletedProcess:
    """Run db_llm_export_pg_env and print the PGHOST/PGPORT it settled on."""
    script = textwrap.dedent(
        f'''
        set -u
        source "{tp.shared_dir / "config.sh"}"
        db_llm_load_config "{tp.config_file}" || exit 10
        db_llm_export_pg_env || exit $?
        printf 'PGHOST=%s\\nPGPORT=%s\\n' "${{PGHOST}}" "${{PGPORT}}"
        '''
    )
    return subprocess.run(
        ["bash", "-c", script], env=tp.env,
        capture_output=True, text=True, timeout=30,
    )


def test_tunnel_mode_does_not_need_db_host_or_db_port(tunnel_project: TunnelProject):
    """T74 target shape: in tunnel mode both values are fully determined by the
    tunnel, so the config need not carry them at all."""
    tp = tunnel_project
    tp.write_config(db_host=None, db_port=None)

    assert tp.run(tp.env).returncode == 0

    exported = _export_pg_env(tp)
    assert exported.returncode == 0, exported.stderr
    assert "PGHOST=localhost" in exported.stdout
    assert "PGPORT=15432" in exported.stdout  # SSH_LOCAL_PORT


def test_tunnel_mode_ignores_supplied_db_host_and_db_port(tunnel_project: TunnelProject):
    """Backward compatibility, and the easiest thing to get wrong here: existing
    consuming projects still carry these two lines — sometimes disagreeing with
    the tunnel, since the old cross-field validation is what used to catch that.
    Upgrading MUST NOT start failing on them; they are simply not read, and the
    derived values win."""
    tp = tunnel_project
    tp.write_config(db_host="10.0.0.9", db_port="9999")

    result = tp.run(tp.env)
    assert result.returncode == 0, result.stderr

    exported = _export_pg_env(tp)
    assert exported.returncode == 0, exported.stderr
    assert "PGHOST=localhost" in exported.stdout
    assert "PGPORT=15432" in exported.stdout


def test_direct_mode_still_requires_db_host_and_db_port(tunnel_project: TunnelProject):
    """The other half of the branch: with no SSH_HOST there is no tunnel to
    derive from, so these two stay required."""
    tp = tunnel_project
    tp.write_config(db_host=None, db_port=None, ssh_host=None, ssh_remote_host=None)

    exported = _export_pg_env(tp)

    assert exported.returncode == 2
    assert "缺少必需的连接字段" in exported.stderr


def test_direct_mode_uses_supplied_db_host_and_db_port(tunnel_project: TunnelProject):
    tp = tunnel_project
    tp.write_config(
        db_host="10.0.0.9", db_port="5433", ssh_host=None, ssh_remote_host=None
    )

    exported = _export_pg_env(tp)

    assert exported.returncode == 0, exported.stderr
    assert "PGHOST=10.0.0.9" in exported.stdout
    assert "PGPORT=5433" in exported.stdout


@pytest.mark.parametrize(
    "key,value",
    [
        ("SSH_PORT", "70000"),
        ("SSH_PORT", "0"),
        ("SSH_REMOTE_PORT", "abc"),
    ],
)
def test_fails_when_jump_or_remote_port_out_of_range(tunnel_project: TunnelProject, key: str, value: str):
    tp = tunnel_project
    tp.write_config(extra_lines=[f"{key}={value}"])

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert f"{key} 不是 1..65535 的整数" in result.stderr


def test_fails_when_local_port_out_of_range(tunnel_project: TunnelProject):
    """SSH_LOCAL_PORT is also DB_PORT's consistency partner — set both to the
    same out-of-range value so the consistency check (which runs first) does
    not mask the integer check."""
    tp = tunnel_project
    tp.write_config(db_port="abc", extra_lines=["SSH_LOCAL_PORT=abc"])

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert "SSH_LOCAL_PORT 不是 1..65535 的整数" in result.stderr


@pytest.mark.parametrize("line", [
    "SSH_PORT=22SSH_PASSWORD=glued-secret",
    "SSH_REMOTE_PORT=5432DB_PASSWORD=glued-secret",
    "SSH_KEY_FILE=/nonexistent/keySSH_PASSWORD=glued-secret",
    "SSH_KEY_FILE=$HOME/keySSH_PASSWORD=glued-secret",
])
def test_glued_secret_is_not_echoed(tunnel_project: TunnelProject, line: str):
    """漏写换行时，值里会粘着下一行的密码。"""
    tp = tunnel_project
    tp.write_config(extra_lines=[line])

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert line.split("=")[0] in result.stderr
    assert "glued-secret" not in result.stdout + result.stderr


def test_fails_when_auth_missing(tunnel_project: TunnelProject):
    tp = tunnel_project
    tp.write_config(ssh_key_file=None, ssh_password=None)

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert "未配置认证方式" in result.stderr
    assert "SSH_KEY_FILE" in result.stderr
    assert "SSH_PASSWORD" in result.stderr


# --- REQ-ST-2: environment validation ---------------------------------------


def test_fails_when_cert_file_missing(tunnel_project: TunnelProject, tmp_path: Path):
    tp = tunnel_project
    missing_key = tmp_path / "nonexistent_key"
    tp.write_config(ssh_key_file=str(missing_key))

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert f"证书文件不存在：{missing_key}" in result.stderr


def test_fails_when_password_mode_missing_sshpass(tunnel_project: TunnelProject):
    tp = tunnel_project
    tp.write_config(ssh_key_file=None, ssh_password="tunnelpw")
    tp.env["PATH"] = "/usr/bin:/bin"  # deterministically excludes sshpass

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert "密码模式需要 sshpass" in result.stderr


def test_cert_takes_priority_over_password_in_env_validation(
    tunnel_project: TunnelProject, pg_isready_dir: Path
):
    """When both SSH_KEY_FILE and SSH_PASSWORD are set, only the cert file's
    existence is checked — sshpass need not be installed. (The actual ssh
    argv-level cert-vs-password precedence lives in the real engine's
    init_connect_params, already covered by Task 1's own tests; this asserts
    the config.sh-level half of that contract: env validation does not
    demand sshpass when a valid cert is present.)"""
    tp = tunnel_project
    tp.write_config(ssh_key_file=str(tp.key_file), ssh_password="tunnelpw")
    tp.env["PATH"] = f"{pg_isready_dir}:/usr/bin:/bin"  # excludes sshpass
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr


# --- REQ-ST-3/REQ-ST-4: engine call contract + redaction --------------------


def test_engine_receives_mapped_env_vars(tunnel_project: TunnelProject, tmp_path: Path):
    tp = tunnel_project
    dump = tmp_path / "engine_env.dump"
    tp.env["DBLLM_TEST_ENGINE_ENV_DUMP"] = str(dump)
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr
    dumped = _dump_to_dict(dump)
    assert dumped["SSH_HOST"] == "jump.example.com"
    assert dumped["SSH_PORT"] == "22"
    assert dumped["SSH_USER"] == "root"
    assert dumped["SSH_LOCAL_PORT"] == "15432"
    assert dumped["SSH_REMOTE_HOST"] == "10.0.0.5"
    assert dumped["SSH_REMOTE_PORT"] == "5432"
    assert dumped["SSH_KEY_FILE"] == str(tp.key_file)


def test_engine_called_with_absolute_path_regardless_of_cwd(tunnel_project: TunnelProject, tmp_path: Path):
    """DBS_SHARED_DIR is resolved from config.sh's own BASH_SOURCE at source
    time, so the engine is found even when the caller's CWD is unrelated."""
    tp = tunnel_project
    unrelated_cwd = tmp_path / "somewhere-else"
    unrelated_cwd.mkdir()
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    result = tp.run(tp.env, cwd=unrelated_cwd)

    assert result.returncode == 0, result.stderr


def test_engine_failure_forwards_redacted_host(tunnel_project: TunnelProject):
    tp = tunnel_project
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "fail_with_host"

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert "jump.example.com" not in result.stderr
    assert "[REDACTED]" in result.stderr


def test_engine_failure_forwards_redacted_password_with_escape_chars(tunnel_project: TunnelProject):
    tp = tunnel_project
    secret = r"p\a&ss/word"
    tp.write_config(ssh_key_file=None, ssh_password=secret)
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "fail_with_pw"

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert secret not in result.stderr
    assert "[REDACTED]" in result.stderr


def test_password_not_exported_into_caller_process_or_psql_child(tunnel_project: TunnelProject, tmp_path: Path):
    """SSH_PASSWORD must reach the engine only via the variable-prefix
    single-command form — never `export`ed into config.sh's own process,
    so a later psql child spawned by the same process never inherits it."""
    tp = tunnel_project
    tp.write_config(ssh_key_file=None, ssh_password="tunnelpw")
    tp.env["DBLLM_TEST_ENGINE_MODE"] = "success"

    mock_psql = tmp_path / "mock_psql.sh"
    mock_psql.write_text(MOCK_PSQL_ENV_DUMP)
    mock_psql.chmod(mock_psql.stat().st_mode | stat.S_IEXEC)
    psql_env_dump = tmp_path / "psql_environ.dump"
    tp.env["DBLLM_TEST_PSQL_ENVIRON_DUMP"] = str(psql_env_dump)

    script = textwrap.dedent(
        f'''
        set -u
        source "{tp.shared_dir / "config.sh"}"
        db_llm_load_config "{tp.config_file}" || exit 10
        db_llm_ensure_tunnel || exit 20
        if env | grep -q '^SSH_PASSWORD='; then echo LEAK_SSH_PASSWORD_OWN_ENV; fi
        if env | grep -q '^SSHPASS='; then echo LEAK_SSHPASS_OWN_ENV; fi
        "{mock_psql}"
        '''
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env=tp.env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "LEAK_SSH_PASSWORD_OWN_ENV" not in result.stdout
    assert "LEAK_SSHPASS_OWN_ENV" not in result.stdout
    psql_environ = psql_env_dump.read_text()
    assert "SSH_PASSWORD=" not in psql_environ
    assert "SSHPASS=" not in psql_environ


# --- REQ-ST-8: 隧道就绪后探测数据库 -----------------------------------------


def _probe_calls(pg_isready_dir: Path) -> list[str]:
    calls = pg_isready_dir / "calls"
    return calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize(
    ("rcs", "expected_calls"),
    [("0", 1), ("1", 1), ("2 0", 2)],
)
def test_probe_lets_the_connection_proceed(
    tunnel_project: TunnelProject, pg_isready_dir: Path, rcs: str, expected_calls: int
):
    tp = tunnel_project
    tp.env["MOCK_PG_ISREADY_RCS"] = rcs

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr
    assert "noise" not in result.stdout + result.stderr
    # 库名与用户名走环境变量，不进 argv。
    assert _probe_calls(pg_isready_dir) == [
        "PGDATABASE=basedb PGUSER=llm_readonly args=-h localhost -p 15432 -t 5"
    ] * expected_calls


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_probe_ignores_inherited_libpq_target(
    tunnel_project: TunnelProject, pg_isready_dir: Path, name: str
):
    tp = tunnel_project
    tp.env[name] = "10.9.9.9"

    result = _export_pg_env(tp)

    assert result.returncode == 0, result.stderr
    assert (pg_isready_dir / "inherited-target").read_text() == ""


def test_probe_without_response_fails_after_one_retry(
    tunnel_project: TunnelProject, pg_isready_dir: Path
):
    tp = tunnel_project
    tp.env["MOCK_PG_ISREADY_RCS"] = "2"

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert len(_probe_calls(pg_isready_dir)) == 2
    lines = result.stderr.splitlines()
    problem, cause, fix = (
        next(line for line in lines if key in line) for key in ("problem:", "cause:", "fix:")
    )
    assert "在监听，但数据库无响应" in problem
    for reason in ("旧隧道已卡住", "跳板机到数据库不通", "端口被别的程序占用"):
        assert reason in cause
    assert "SSH_LOCAL_PORT=15432 bash " in fix
    assert "ssh-tunnel.sh stop" in fix
    assert "SSH_REMOTE_HOST/SSH_REMOTE_PORT" in fix
    for value in ("jump.example.com", "10.0.0.5", "basedb", "llm_readonly", "ropass"):
        assert value not in result.stderr


def test_probe_is_skipped_when_pg_isready_is_missing(
    tunnel_project: TunnelProject, basic_tools_dir: Path
):
    tp = tunnel_project
    tp.env["PATH"] = str(basic_tools_dir)

    result = tp.run(tp.env)

    assert result.returncode == 0, result.stderr


def test_probe_is_not_run_in_direct_mode(tunnel_project: TunnelProject, pg_isready_dir: Path):
    tp = tunnel_project
    tp.write_config(ssh_host=None)
    tp.env["MOCK_PG_ISREADY_RCS"] = "2"

    assert tp.run(tp.env).returncode == 0
    assert _probe_calls(pg_isready_dir) == []


# --- REQ-ST-4: db_llm_redact / db_llm_redact_one direct unit tests ----


def _run_config_snippet(shared_dir: Path, snippet: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    script = f'source "{shared_dir / "config.sh"}"\n{snippet}'
    return subprocess.run(
        ["bash", "-c", script],
        env=env if env is not None else dict(os.environ),
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("secret", [r"p\a&ss/word", "simplepw", r"back\slash"])
def test_redact_one_handles_escape_characters(tunnel_project: TunnelProject, secret: str):
    tp = tunnel_project
    text = f"connection failed: password={secret} host=unchanged"
    result = _run_config_snippet(
        tp.shared_dir,
        f'db_llm_redact_one {textwrap_quote(text)} {textwrap_quote(secret)}',
    )
    assert result.returncode == 0, result.stderr
    assert secret not in result.stdout
    assert "[REDACTED]" in result.stdout
    assert "host=unchanged" in result.stdout


def test_redact_scrubs_ssh_password_and_host(tunnel_project: TunnelProject):
    tp = tunnel_project
    env = dict(os.environ)
    env["DBS_SSH_PASSWORD"] = "tunnelpw"
    env["DBS_SSH_HOST"] = "jump.example.com"
    text = "auth failed for tunnelpw against jump.example.com"
    result = _run_config_snippet(
        tp.shared_dir,
        f'db_llm_redact {textwrap_quote(text)}',
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "tunnelpw" not in result.stdout
    assert "jump.example.com" not in result.stdout
    assert result.stdout.count("[REDACTED]") == 2


def textwrap_quote(value: str) -> str:
    """Shell-quote a literal string for embedding into a bash -c script."""
    return "'" + value.replace("'", "'\\''") + "'"


# ═══════════════════════════════════════════════════════════════════════════
# End-to-end tests (Task 3, tasks.md 3.1-3.3, design.md D6, specs/ssh-tunnel/
# spec.md REQ-ST-3) — db_llm_export_pg_env's own db_llm_ensure_tunnel
# call, driven through the REAL connection entry scripts against the REAL
# db-llm-shared/ssh-tunnel.sh engine (this file's MOCK_SSH stands in only for the
# `ssh` binary the engine spawns) plus a mock `psql`. No real network/DB.
#
# Why this is a stronger anchor than calling db_llm_ensure_tunnel
# directly (as the Config-segment tests above already do): it proves the
# wiring at the one call site this task actually edits
# (db_llm_export_pg_env in db-llm-shared/config.sh) is reached by walking the
# real, unmodified entry scripts end to end — not by asserting the helper
# function's contract in isolation.
# ═══════════════════════════════════════════════════════════════════════════

DB_COLLECT_SH = REPO_ROOT / "db-llm-shared" / "db-collect.sh"
RO_SESSION_SH = REPO_ROOT / "db-llm-shared" / "ro-session.sh"
RO_VERIFY_SH = REPO_ROOT / "db-llm-shared" / "ro-verify.sh"
READONLY_SETUP_SH = REPO_ROOT / "pg-readonly-setup" / "scripts" / "readonly-setup.sh"

# Mock psql for the e2e tests below. Records the PGHOST/PGPORT it was
# invoked with (proving they reflect the tunnel's local forwarded port, not
# .dbllm.env's raw DB_HOST/DB_PORT) and, separately, that it was invoked
# at all — then exits 0 with no output. Every one of the four entry
# scripts' probe/query calls treats a clean, zero-output psql run as
# success (none of the e2e assertions below depend on psql's stdout
# content).
MOCK_PSQL_E2E = r"""#!/bin/bash
if [[ -n "${DBLLM_TEST_PSQL_CALLED:-}" ]]; then
    echo called >> "${DBLLM_TEST_PSQL_CALLED}"
fi
if [[ -n "${DBLLM_TEST_PSQL_ENV_DUMP:-}" ]]; then
    {
        printf 'PGHOST=%s\n' "${PGHOST-<unset>}"
        printf 'PGPORT=%s\n' "${PGPORT-<unset>}"
    } >> "${DBLLM_TEST_PSQL_ENV_DUMP}"
fi
exit 0
"""

# Generic stand-in for db-llm-shared/ro-generate.sh / db-llm-shared/ro-verify.sh /
# db-llm-shared/ro-session.sh when a test needs to sidestep that script's own
# unrelated logic (already covered by its own dedicated test file) and
# isolate just the tunnel-wiring question.
MOCK_STUB_EXIT0 = "#!/bin/bash\nexit 0\n"


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@dataclass
class E2EProject:
    root: Path
    env: dict[str, str]
    local_port: int


@pytest.fixture()
def e2e_project(tmp_path: Path, pg_isready_dir: Path) -> E2EProject:
    """A throwaway consuming-project layout in SSH-tunnel mode: a
    .dbmeta/.dbllm.env whose DB_HOST/DB_PORT already point at the local
    forwarded port (localhost:<local_port>, matching SSH_LOCAL_PORT — the
    same "already-consistent" precondition db_llm_ensure_tunnel's own
    structural validation requires), plus a PATH pre-loaded with a mock
    `ssh` (this file's MOCK_SSH, `listen` mode by default — binds+listens
    on the real forwarded port, simulating a jump host that came up) and a
    mock `psql` (MOCK_PSQL_E2E)."""
    root = tmp_path / "e2e-project"
    (root / ".dbmeta").mkdir(parents=True)

    key_file = tmp_path / "e2e-key"
    key_file.write_text("dummy-private-key\n")

    bin_dir = tmp_path / "e2e-bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "ssh", MOCK_SSH)
    _write_exec(bin_dir / "psql", MOCK_PSQL_E2E)

    local_port = _free_port()
    (root / ".dbmeta" / ".dbllm.env").write_text(
        "SCHEMAS=public\n"
        f"DB_HOST=localhost\nDB_PORT={local_port}\nDB_NAME=appdb\n"
        "DB_USER=llm_readonly\nDB_PASSWORD=e2e-marker-pw\n"
        "SSH_HOST=jump.example.com\n"
        "SSH_REMOTE_HOST=10.0.0.5\n"
        f"SSH_LOCAL_PORT={local_port}\n"
        f"SSH_KEY_FILE={key_file}\n"
    )

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{pg_isready_dir}:{env['PATH']}"
    env["CLAUDE_PROJECT_DIR"] = str(root)
    env["MOCK_SSH_ARGV_DUMP"] = str(tmp_path / "ssh-argv.txt")
    env["SSH_TUNNEL_ENSURE_TIMEOUT"] = "5"
    return E2EProject(root=root, env=env, local_port=local_port)


def _kill_if_set(pid: int | None) -> None:
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _assert_auto_started(stderr: str) -> int:
    """Asserts the real engine's "已启动 (PID N)" success line made it
    through db_llm_ensure_tunnel's forwarding into the caller's stderr,
    and returns the spawned PID for teardown. Only db-collect.sh forwards
    db_llm_export_pg_env's stderr in real time on the success path — see
    _pid_from_pidfile for the entry scripts (ro-session.sh/ro-verify.sh/
    readonly-setup.sh) that instead capture it to a tempfile and only
    surface it on failure."""
    m = re.search(r"已启动 \(PID (\d+)\)", stderr)
    assert m, f"expected auto-start message in stderr, got: {stderr!r}"
    return int(m.group(1))


def _pid_from_pidfile(local_port: int) -> int | None:
    """Reads the real engine's own /tmp/ssh-tunnel-<port>.pid (db-llm-shared/
    ssh-tunnel.sh:25) — the auto-start proof to use for entry scripts that
    swallow db_llm_export_pg_env's success-path stderr (see
    _assert_auto_started's docstring), since a swallowed message is not
    "no tunnel started", just "not surfaced"."""
    pid_file = Path(f"/tmp/ssh-tunnel-{local_port}.pid")
    if not pid_file.exists():
        return None
    return int(pid_file.read_text().strip())


class TestE2EDbCollectAutoTunnel:
    """db-llm-shared/db-collect.sh — REQ-ST-3's primary named entry point."""

    def test_first_call_starts_tunnel_and_reaches_psql_with_local_port(self, e2e_project: E2EProject):
        p = e2e_project
        psql_dump = p.root / "psql-env.dump"
        env = dict(p.env)
        env["DBLLM_TEST_PSQL_ENV_DUMP"] = str(psql_dump)

        pid = None
        try:
            result = subprocess.run(
                ["bash", str(DB_COLLECT_SH)],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
            pid = _assert_auto_started(result.stderr)

            argv_dump = Path(env["MOCK_SSH_ARGV_DUMP"]).read_text()
            assert "jump.example.com" in argv_dump
            assert f"{p.local_port}:10.0.0.5:5432" in argv_dump

            dumped = psql_dump.read_text()
            assert "PGHOST=localhost" in dumped
            assert f"PGPORT={p.local_port}" in dumped
        finally:
            _kill_if_set(pid)

    def test_second_call_reuses_without_spawning_ssh_again(self, e2e_project: E2EProject):
        p = e2e_project
        env = dict(p.env)

        pid = None
        try:
            first = subprocess.run(
                ["bash", str(DB_COLLECT_SH)],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"
            pid = _assert_auto_started(first.stderr)
            argv_dump_path = Path(env["MOCK_SSH_ARGV_DUMP"])
            first_argv = argv_dump_path.read_text()

            second = subprocess.run(
                ["bash", str(DB_COLLECT_SH)],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
            assert "已就绪（复用）" in second.stderr
            assert "已启动" not in second.stderr
            # The mock ssh was never invoked a second time -> its argv dump
            # (overwritten on every invocation) is byte-identical.
            assert argv_dump_path.read_text() == first_argv
        finally:
            _kill_if_set(pid)


class TestE2EJumpFailure:
    def test_jump_failure_exits_nonzero_and_psql_never_called(self, e2e_project: E2EProject):
        p = e2e_project
        env = dict(p.env)
        env["MOCK_SSH_MODE"] = "exit255"
        psql_called = p.root / "psql-called.marker"
        env["DBLLM_TEST_PSQL_CALLED"] = str(psql_called)

        result = subprocess.run(
            ["bash", str(DB_COLLECT_SH)],
            cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
        )

        assert result.returncode != 0, f"stdout={result.stdout}\nstderr={result.stderr}"
        assert not psql_called.exists(), "psql must never be invoked when the tunnel fails to come up"


class TestE2EStuckTunnel:
    def test_probe_failure_skips_psql_and_leaves_the_listener_alone(
        self, e2e_project: E2EProject, real_listener
    ):
        """已有监听但数据库无响应：不连 psql，也不杀别人的隧道进程。"""
        p = e2e_project
        port = real_listener()
        config = p.root / ".dbmeta" / ".dbllm.env"
        config.write_text(config.read_text().replace(str(p.local_port), str(port)))
        psql_called = p.root / "psql-called.marker"
        env = dict(p.env, MOCK_PG_ISREADY_RCS="2", DBLLM_TEST_PSQL_CALLED=str(psql_called))

        result = subprocess.run(
            ["bash", str(DB_COLLECT_SH)],
            cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
        )

        assert result.returncode == 1, f"stdout={result.stdout}\nstderr={result.stderr}"
        assert "数据库无响应" in result.stderr
        assert f"SSH_LOCAL_PORT={port} bash " in result.stderr
        assert not psql_called.exists()
        assert not Path(env["MOCK_SSH_ARGV_DUMP"]).exists()
        assert _port_open(port)


class TestE2ESharedEntryPointsAutoTunnel:
    """One "not yet listening -> auto starts" case per remaining connection
    entry script (db-collect.sh already has dedicated coverage above),
    proving REQ-ST-3's "all four entry points share this behavior" — each
    sidesteps that script's own unrelated logic (already covered by its own
    dedicated test file) via its existing *_OVERRIDE testability seam, to
    isolate just the tunnel-wiring question."""

    def test_ro_session_sh_auto_starts_tunnel(self, e2e_project: E2EProject):
        p = e2e_project
        env = dict(p.env)
        psql_dump = p.root / "psql-env.dump"
        env["DBLLM_TEST_PSQL_ENV_DUMP"] = str(psql_dump)

        pid = None
        try:
            result = subprocess.run(
                ["bash", str(RO_SESSION_SH), "--sql", "SELECT 1"],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
            # ro-session.sh captures db_llm_export_pg_env's stderr to a
            # tempfile and only surfaces it on failure (db-llm-shared/ro-session.sh
            # ~line 229) — so the auto-start proof here is the mock ssh's
            # own argv dump + the real engine's pidfile, not stderr text.
            argv_dump = Path(env["MOCK_SSH_ARGV_DUMP"]).read_text()
            assert "jump.example.com" in argv_dump
            assert f"{p.local_port}:10.0.0.5:5432" in argv_dump
            pid = _pid_from_pidfile(p.local_port)
            assert pid is not None, "expected the real engine's pidfile to exist after auto-start"

            dumped = psql_dump.read_text()
            assert "PGHOST=localhost" in dumped
            assert f"PGPORT={p.local_port}" in dumped
        finally:
            _kill_if_set(pid)

    def test_ro_verify_sh_auto_starts_tunnel(self, e2e_project: E2EProject):
        p = e2e_project
        env = dict(p.env)
        psql_dump = p.root / "psql-env.dump"
        env["DBLLM_TEST_PSQL_ENV_DUMP"] = str(psql_dump)
        # ro-verify.sh's own six-face audit query shapes/parsing and its
        # ro-session.sh delegation are tests/test_ro_verify_shell.py's job;
        # stub the delegation out so a downstream parsing quirk in the mock
        # psql's empty responses can't mask this test's only question: did
        # the tunnel come up before ro-verify.sh's first real psql call.
        # (ro-verify.sh also captures db_llm_export_pg_env's stderr to a
        # tempfile on success — same swallowing as ro-session.sh above.)
        mock_ro_session = _write_exec(p.root / "mock-ro-session.sh", MOCK_STUB_EXIT0)
        env["RO_SESSION_SH_OVERRIDE"] = str(mock_ro_session)

        pid = None
        try:
            subprocess.run(
                ["bash", str(RO_VERIFY_SH)],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            argv_dump = Path(env["MOCK_SSH_ARGV_DUMP"]).read_text()
            assert "jump.example.com" in argv_dump
            assert f"{p.local_port}:10.0.0.5:5432" in argv_dump
            pid = _pid_from_pidfile(p.local_port)
            assert pid is not None, "expected the real engine's pidfile to exist after auto-start"

            dumped = psql_dump.read_text()
            assert "PGHOST=localhost" in dumped
            assert f"PGPORT={p.local_port}" in dumped
        finally:
            _kill_if_set(pid)

    def test_db_readonly_setup_sh_auto_starts_tunnel(self, e2e_project: E2EProject):
        p = e2e_project
        env = dict(p.env)
        psql_dump = p.root / "psql-env.dump"
        env["DBLLM_TEST_PSQL_ENV_DUMP"] = str(psql_dump)
        # Steps ②/④ (generate/verify) are orthogonal to tunnel wiring and
        # already covered by tests/test_ro_generate_shell.py /
        # tests/test_ro_verify_shell.py — stub them so only step ③'s
        # db_llm_export_pg_env call (this task's edit) is exercised.
        # Step ③'s own probe uses plain `psql` (no override in the real
        # script), which resolves via PATH to the mock installed above.
        # (Also captures db_llm_export_pg_env's stderr on success — same
        # swallowing as ro-session.sh/ro-verify.sh above.)
        stub_generate = _write_exec(p.root / "mock-ro-generate.sh", MOCK_STUB_EXIT0)
        stub_verify = _write_exec(p.root / "mock-ro-verify.sh", MOCK_STUB_EXIT0)
        env["RO_GENERATE_SH_OVERRIDE"] = str(stub_generate)
        env["RO_VERIFY_SH_OVERRIDE"] = str(stub_verify)

        pid = None
        try:
            result = subprocess.run(
                ["bash", str(READONLY_SETUP_SH)],
                cwd=p.root, env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
            argv_dump = Path(env["MOCK_SSH_ARGV_DUMP"]).read_text()
            assert "jump.example.com" in argv_dump
            assert f"{p.local_port}:10.0.0.5:5432" in argv_dump
            pid = _pid_from_pidfile(p.local_port)
            assert pid is not None, "expected the real engine's pidfile to exist after auto-start"

            dumped = psql_dump.read_text()
            assert "PGHOST=localhost" in dumped
            assert f"PGPORT={p.local_port}" in dumped
        finally:
            _kill_if_set(pid)


# The ssh-tunnel change's "six scripts untouched" anchor lived here. It asserted
# `git diff HEAD` was empty for those files — which proves a fact about that one
# change's diff, but as a standing test it reads as "these files may never be
# edited again". Its own comment already said the promise "was about that
# specific change's own diff, not a permanent freeze"; even so it was worked
# around once (ro-session.sh removed from the list for add-pg-sql-check) rather
# than retired, and it blocked the next legitimate edit too (db-collect.sh, B9).
# The change is archived and its verify-report.md records the anchor as ✅ — that
# historical fact is what git history is for, so the test is gone rather than
# whittled down a third time.


# ═══════════════════════════════════════════════════════════════════════════
# Static regression guard (Task 5) — no stale path references remain
# ═══════════════════════════════════════════════════════════════════════════


def test_no_stale_tests_ssh_tunnel_sh_path_references():
    """`tests/ssh-tunnel.sh` MUST NOT appear anywhere the file could be
    invoked or documented from — the engine now lives at
    db-llm-shared/ssh-tunnel.sh (this test file's own SSH_TUNNEL_SH constant)."""
    stale = "tests/ssh-tunnel.sh"
    candidates: list[Path] = []
    candidates.extend(REPO_ROOT.glob("*.sh"))
    candidates.extend(REPO_ROOT.glob("tests/*.sh"))
    candidates.extend(REPO_ROOT.glob("tests/*.example"))
    candidates.extend(REPO_ROOT.glob("db-llm-shared/*.sh"))
    candidates.extend(REPO_ROOT.glob("db-llm-shared/*.example"))
    # openspec/ 只存在于开发仓——公开发布的快照会剔掉它（db-llm-publish 的
    # DROP_PATHS）。那里 glob 落空返回空列表、不报错，本断言照常跑其余候选，
    # 少扫的正是不存在的东西。MUST NOT 因为「公开仓里没这个目录」就删掉这一行：
    # 删了会让开发仓真的少一块覆盖。
    candidates.extend(REPO_ROOT.glob("openspec/architecture/*.md"))

    offenders = []
    for path in candidates:
        if not path.is_file():
            continue
        text = path.read_text(errors="replace")
        if stale in text:
            offenders.append(str(path.relative_to(REPO_ROOT)))

    assert offenders == [], (
        f"stale '{stale}' reference(s) found in: {offenders} "
        "(engine moved to db-llm-shared/ssh-tunnel.sh)"
    )


def test_tunnel_stop_cmd_is_readable_and_runnable_from_any_install_path(tmp_path):
    """停隧道命令写进提示语给人复制：路径含中文、空格、单引号时要可读且能直接执行。"""
    shared_dir = tmp_path / "工具 it's"
    shared_dir.mkdir()
    shutil.copy(REAL_CONFIG_SH, shared_dir / "config.sh")
    (shared_dir / "ssh-tunnel.sh").write_text('echo "$1 $SSH_LOCAL_PORT"\n')

    # /bin/bash：macOS 自带 3.2，乱码只在它上面出现。
    printed = subprocess.run(
        ["/bin/bash", "-c", 'source "$1"; DBS_SSH_LOCAL_PORT=15555; db_llm_tunnel_stop_cmd', "_",
         str(shared_dir / "config.sh")],
        env={**os.environ, "LC_ALL": "en_US.UTF-8"},
        capture_output=True,
        check=True,
    )
    command = printed.stdout.decode("utf-8")

    assert "工具" in command
    ran = subprocess.run(["/bin/bash", "-c", command], capture_output=True, text=True, check=True)
    assert ran.stdout == "stop 15555\n"


# ═══════════════════════════════════════════════════════════════════════════
# 同一端口的隧道操作互斥（REQ-ST-7）与目标记录核对（REQ-ST-6）
# ═══════════════════════════════════════════════════════════════════════════


def _alive(pid: int) -> bool:
    """进程存在且不是僵尸。"""
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


@dataclass
class Call:
    """一次还在运行（或已结束）的引擎调用。"""

    proc: subprocess.Popen
    out: Path
    err: Path

    def finish(self, timeout: float = 30.0) -> subprocess.CompletedProcess:
        rc = self.proc.wait(timeout=timeout)
        return subprocess.CompletedProcess(
            self.proc.args, rc, self.out.read_text(), self.err.read_text()
        )


class Tunnel:
    """一个随机空闲端口上的引擎调用现场；收尾时只清理本现场启动的进程和文件。"""

    def __init__(self, env: dict, tmp_path: Path):
        self.port = _free_port()
        self.tmp = tmp_path
        self.spawn_log = tmp_path / "spawns.log"
        self.gate = tmp_path / "gate"
        self.env = dict(env)
        self.env.update(
            SSH_LOCAL_PORT=str(self.port),
            SSH_REMOTE_PORT="5432",
            MOCK_SSH_SPAWN_LOG=str(self.spawn_log),
            MOCK_SSH_GATE=str(self.gate),
            MOCK_SSH_TERM_MARKER=str(tmp_path / "term-marker"),
        )
        base = f"/tmp/ssh-tunnel-{self.port}"
        self.pid_file = Path(f"{base}.pid")
        self.target_file = Path(f"{base}.target")
        self.lock = Path(f"{base}.lock")
        self.calls: list[subprocess.Popen] = []

    def launch(self, cmd: str, **extra: str) -> Call:
        n = len(self.calls)
        out, err = self.tmp / f"call{n}.out", self.tmp / f"call{n}.err"
        with open(out, "wb") as out_f, open(err, "wb") as err_f:
            proc = subprocess.Popen(
                ["bash", str(SSH_TUNNEL_SH), cmd],
                env={**self.env, **extra},
                stdout=out_f,
                stderr=err_f,
                # pytest 本身在后台跑时 SIGINT 可能被忽略，子进程会继承，trap 不生效。
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                # 脚本误杀自己的进程组时，不连累 pytest。
                start_new_session=True,
            )
        self.calls.append(proc)
        return Call(proc, out, err)

    def run(self, cmd: str, **extra: str) -> subprocess.CompletedProcess:
        return self.launch(cmd, **extra).finish()

    def spawned(self) -> list[int]:
        if not self.spawn_log.exists():
            return []
        return [int(line) for line in self.spawn_log.read_text().split()]

    def wait_spawn(self, count: int = 1) -> int:
        _wait_until(lambda: len(self.spawned()) >= count, timeout=20)
        pid = self.spawned()[count - 1]
        # 引擎在 `&` 之后才写 PID 文件，等它写完。
        _wait_until(
            lambda: self.pid_file.exists() and self.pid_file.read_text().strip() == str(pid),
            timeout=10,
        )
        return pid

    def watch_lock_wait(self) -> tuple[Path, str]:
        """返回 (标记文件, PATH)。用这个 PATH 启动的调用，在别人持锁时睡下一轮就建标记。"""
        mark = self.tmp / "lock-wait.mark"
        bin_dir = self.tmp / "watch-sleep"
        bin_dir.mkdir()
        fake = bin_dir / "sleep"
        # $PPID 是引擎脚本自身：锁里记的是别人，才说明它在取锁循环里等。
        fake.write_text(
            "#!/bin/bash\n"
            f'holder="$(cat "{self.lock}/pid" 2>/dev/null)"\n'
            f'[[ -n "$holder" && "$holder" != "$PPID" ]] && : > "{mark}"\n'
            'exec /bin/sleep "$@"\n'
        )
        fake.chmod(0o755)
        return mark, f"{bin_dir}:{self.env['PATH']}"

    def break_ps(self) -> None:
        """之后的调用都查不到进程命令行，例如 Windows 的 Git Bash。"""
        bin_dir = self.tmp / "broken-ps"
        bin_dir.mkdir()
        _write_exec(bin_dir / "ps", "#!/bin/bash\nexit 1\n")
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"

    def open_gate(self) -> None:
        self.gate.touch()

    def plant_lock(self, pid: str | None) -> None:
        self.lock.mkdir()
        if pid is not None:
            (self.lock / "pid").write_text(pid)

    def cleanup(self) -> None:
        for proc in self.calls:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        for pid in self.spawned():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        _remove_tunnel_files(self.port)


@pytest.fixture()
def tunnel(base_env, tmp_path: Path):
    t = Tunnel(base_env, tmp_path)
    yield t
    t.cleanup()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


class TestPortLock:
    def test_concurrent_ensure_with_same_target_keeps_one_ssh(self, tunnel: Tunnel):
        first = tunnel.launch("ensure", MOCK_SSH_MODE="gated")
        pid = tunnel.wait_spawn()
        second = tunnel.launch("ensure", MOCK_SSH_MODE="gated")
        time.sleep(1.5)
        assert second.proc.poll() is None, "后到的一方应当在等锁"
        tunnel.open_gate()

        a, b = first.finish(), second.finish()

        assert (a.returncode, b.returncode) == (0, 0), a.stderr + b.stderr
        assert a.stdout == f"已启动 (PID {pid})\n"
        assert b.stdout == "已就绪（复用）\n"
        assert tunnel.spawned() == [pid]
        assert tunnel.pid_file.read_text().strip() == str(pid)
        assert not tunnel.lock.exists()

        assert tunnel.run("stop").returncode == 0
        _wait_until(lambda: not _port_open(tunnel.port))

    def test_concurrent_ensure_with_other_target_fails_the_later_one(self, tunnel: Tunnel):
        first = tunnel.launch("ensure", MOCK_SSH_MODE="gated")
        pid = tunnel.wait_spawn()
        mark, path = tunnel.watch_lock_wait()
        second = tunnel.launch(
            "ensure", MOCK_SSH_MODE="gated", SSH_REMOTE_HOST="other.example.invalid", PATH=path
        )
        _wait_until(mark.exists, timeout=10)
        assert second.proc.poll() is None, "后到的一方应当在等锁"
        tunnel.open_gate()

        a, b = first.finish(), second.finish()

        assert a.returncode == 0, a.stderr
        assert b.returncode == 1
        assert "连接的是另一个目标" in b.stderr
        assert tunnel.spawned() == [pid]
        assert _alive(pid)

    def test_stop_during_startup_waits_then_stops_that_tunnel(self, tunnel: Tunnel):
        starting = tunnel.launch("ensure", MOCK_SSH_MODE="gated")
        pid = tunnel.wait_spawn()
        stopping = tunnel.launch("stop")
        time.sleep(1.5)
        assert stopping.proc.poll() is None, "stop 应当在等锁"
        tunnel.open_gate()

        a, b = starting.finish(), stopping.finish()

        assert a.returncode == 0, a.stderr
        assert b.returncode == 0, b.stderr
        assert b.stdout == f"停止隧道 (PID: {pid}, 本地端口: {tunnel.port})...\n"
        assert not _port_open(tunnel.port)
        assert not tunnel.pid_file.exists()
        assert not tunnel.target_file.exists()

    def test_ensure_during_stop_does_not_reuse_the_closing_tunnel(self, tunnel: Tunnel):
        assert tunnel.run("ensure", MOCK_SSH_MODE="slow_exit").returncode == 0
        old = tunnel.spawned()[0]
        stopping = tunnel.launch("stop")
        _wait_until(Path(tunnel.env["MOCK_SSH_TERM_MARKER"]).exists, timeout=10)

        result = tunnel.run("ensure")

        assert stopping.finish().returncode == 0
        assert result.returncode == 0, result.stderr
        new = tunnel.spawned()[1]
        assert result.stdout == f"已启动 (PID {new})\n"
        assert not _alive(old)
        assert tunnel.pid_file.read_text().strip() == str(new)
        assert tunnel.target_file.exists()

    def test_lock_wait_times_out_without_touching_processes(self, tunnel: Tunnel):
        holder = str(os.getpid())  # 一个确定存活的持有者
        tunnel.plant_lock(holder)
        bystander = subprocess.Popen(["sleep", "60"])
        try:
            tunnel.pid_file.write_text(f"{bystander.pid}\n")
            started = time.monotonic()
            calls = [tunnel.launch(c, SSH_TUNNEL_ENSURE_TIMEOUT="0") for c in ("start", "ensure", "stop")]

            status_started = time.monotonic()
            assert tunnel.run("status").returncode == 0  # status 不拿锁
            assert time.monotonic() - status_started < 10

            results = [c.finish(timeout=40) for c in calls]

            assert time.monotonic() - started >= 14  # 就绪上限 0 + 15
            for r in results:
                assert r.returncode == 1
                assert f"等待其它进程启动或停止端口 {tunnel.port} 的隧道，超过 15 秒" in r.stderr
                assert f"{tunnel.lock}.reclaim" in r.stderr
            assert tunnel.spawned() == []
            assert _alive(bystander.pid)
            assert tunnel.pid_file.read_text() == f"{bystander.pid}\n"
            assert (tunnel.lock / "pid").read_text() == holder
        finally:
            bystander.kill()
            bystander.wait()

    def test_stale_lock_of_exited_holder_is_reclaimed(self, tunnel: Tunnel):
        tunnel.plant_lock(f"{_dead_pid()}\n")

        result = tunnel.run("ensure")

        assert result.returncode == 0, result.stderr
        assert _port_open(tunnel.port)
        assert not tunnel.lock.exists()

    @pytest.mark.parametrize("content", [None, "", "abc\n", "0\n", "-1\n"])
    def test_lock_without_valid_pid_is_reclaimed_after_grace(self, tunnel: Tunnel, content):
        tunnel.plant_lock(content)
        started = time.monotonic()

        result = tunnel.run("ensure")

        assert result.returncode == 0, result.stderr
        assert time.monotonic() - started >= 5, "刚建好、还没写 pid 的锁不能立刻回收"
        assert not tunnel.lock.exists()

    def test_concurrent_reclaimers_get_the_lock_one_at_a_time(self, tunnel: Tunnel):
        tunnel.plant_lock(f"{_dead_pid()}\n")
        calls = [tunnel.launch("ensure", MOCK_SSH_MODE="gated") for _ in range(4)]
        tunnel.wait_spawn()
        time.sleep(2.5)  # 若另一方也拿到锁，这段时间足够它再起一个 ssh
        assert len(tunnel.spawned()) == 1
        assert all(c.proc.poll() is None for c in calls)
        tunnel.open_gate()

        results = [c.finish() for c in calls]

        assert [r.returncode for r in results] == [0, 0, 0, 0]
        assert len(tunnel.spawned()) == 1
        assert not tunnel.lock.exists()

    def test_concurrent_ensure_on_a_lock_without_pid_starts_one_ssh(self, tunnel: Tunnel):
        tunnel.plant_lock(None)
        calls = [tunnel.launch("ensure", MOCK_SSH_MODE="gated") for _ in range(4)]
        tunnel.wait_spawn()
        time.sleep(2.5)  # 若另一方也拿到锁，这段时间足够它再起一个 ssh
        assert len(tunnel.spawned()) == 1
        assert all(c.proc.poll() is None for c in calls)
        tunnel.open_gate()

        results = [c.finish() for c in calls]

        assert [r.returncode for r in results] == [0, 0, 0, 0]
        assert len(tunnel.spawned()) == 1
        assert not tunnel.lock.exists()

    def test_interrupted_waiter_leaves_the_holders_lock(self, tunnel: Tunnel):
        tunnel.plant_lock(str(os.getpid()))
        mark, path = tunnel.watch_lock_wait()
        waiter = tunnel.launch("ensure", PATH=path)
        _wait_until(mark.exists, timeout=10)  # 已进入取锁循环，trap 已装好
        waiter.proc.send_signal(signal.SIGTERM)

        assert waiter.finish().returncode != 0
        assert (tunnel.lock / "pid").read_text() == str(os.getpid())


class TestInterruptedStartup:
    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    @pytest.mark.parametrize("cmd", ["ensure", "start"])
    def test_interrupt_before_ready_stops_ssh_and_releases(self, tunnel: Tunnel, sig, cmd):
        # start 只等 1 秒就返回，机器忙时信号会晚到。把这 1 秒拉长，让中断一定落在就绪前。
        slow_bin = tunnel.tmp / "slow-sleep"
        slow_bin.mkdir()
        slow_sleep = slow_bin / "sleep"
        slow_sleep.write_text(
            '#!/bin/bash\n[[ "$1" == "1" ]] && exec /bin/sleep 4\nexec /bin/sleep "$@"\n'
        )
        slow_sleep.chmod(0o755)
        path = f"{slow_bin}:{tunnel.env['PATH']}" if cmd == "start" else tunnel.env["PATH"]

        call = tunnel.launch(cmd, MOCK_SSH_MODE="hang", PATH=path)
        pid = tunnel.wait_spawn()
        call.proc.send_signal(sig)

        assert call.finish().returncode != 0
        _wait_until(lambda: not _alive(pid))
        assert not tunnel.pid_file.exists()
        assert not tunnel.target_file.exists()
        assert not tunnel.lock.exists()

        result = tunnel.run("ensure", SSH_REMOTE_HOST="other.example.invalid")

        assert result.returncode == 0, result.stderr
        assert tunnel.pid_file.read_text().strip() == str(tunnel.spawned()[1])

    def test_abnormal_exit_is_non_zero_and_cleans_up(self, tunnel: Tunnel):
        # "abc" 在算术里是未定义变量，set -u 在 ssh 启动之后中止脚本。
        result = tunnel.run("ensure", MOCK_SSH_MODE="hang", SSH_TUNNEL_ENSURE_TIMEOUT="abc")

        assert result.returncode != 0
        for pid in tunnel.spawned():
            _wait_until(lambda: not _alive(pid))
        assert not tunnel.pid_file.exists()
        assert not tunnel.target_file.exists()
        assert not tunnel.lock.exists()

    def _kill_engine_mid_handshake(self, tunnel: Tunnel, mode: str) -> int:
        call = tunnel.launch("ensure", MOCK_SSH_MODE=mode)
        pid = tunnel.wait_spawn()
        call.proc.kill()
        call.proc.wait(timeout=5)
        assert _alive(pid)
        return pid

    def test_after_sigkill_other_target_is_reported_not_started(self, tunnel: Tunnel):
        pid = self._kill_engine_mid_handshake(tunnel, "gated")
        later = tunnel.launch("ensure", SSH_REMOTE_HOST="other.example.invalid")
        time.sleep(2)
        tunnel.open_gate()

        result = later.finish()

        assert result.returncode == 1
        assert "连接的是另一个目标" in result.stderr
        assert "已启动" not in result.stdout
        assert tunnel.spawned() == [pid]

    def test_after_sigkill_same_target_waits_and_reuses(self, tunnel: Tunnel):
        pid = self._kill_engine_mid_handshake(tunnel, "gated")
        later = tunnel.launch("ensure")
        time.sleep(2)
        tunnel.open_gate()

        result = later.finish()

        assert result.returncode == 0, result.stderr
        assert result.stdout == "已就绪（复用）\n"
        assert tunnel.spawned() == [pid]

    def test_after_sigkill_never_listening_ssh_is_reported(self, tunnel: Tunnel):
        pid = self._kill_engine_mid_handshake(tunnel, "hang")

        result = tunnel.run("ensure", SSH_TUNNEL_ENSURE_TIMEOUT="2")

        assert result.returncode == 1
        assert f"本机端口 {tunnel.port} 的隧道（PID {pid}）正在启动，端口还没有监听" in result.stderr
        lines = result.stderr.splitlines()
        assert "已等待 2 秒" in next(line for line in lines if "problem:" in line)
        assert "SSH_TUNNEL_ENSURE_TIMEOUT" in next(line for line in lines if "fix:" in line)
        assert f"SSH_LOCAL_PORT={tunnel.port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh stop" in result.stderr
        assert tunnel.spawned() == [pid]
        assert _alive(pid)
        assert tunnel.pid_file.read_text().strip() == str(pid)

    def test_second_start_during_handshake_changes_nothing(self, tunnel: Tunnel):
        assert tunnel.run("start", MOCK_SSH_MODE="hang").returncode == 0
        pid = tunnel.wait_spawn()
        record = tunnel.target_file.read_text()

        result = tunnel.run("start", MOCK_SSH_MODE="hang", SSH_REMOTE_HOST="other.example.invalid")

        assert result.returncode == 1
        assert f"（PID {pid}）正在启动" in result.stderr
        assert "SSH_TUNNEL_ENSURE_TIMEOUT" not in result.stderr  # start 不等待
        assert tunnel.spawned() == [pid]
        assert tunnel.pid_file.read_text().strip() == str(pid)
        assert tunnel.target_file.read_text() == record

    def test_pid_file_naming_an_unrelated_process_does_not_block(self, tunnel: Tunnel):
        unrelated = subprocess.Popen(["sleep", "60"])
        try:
            tunnel.pid_file.write_text(f"{unrelated.pid}\n")

            result = tunnel.run("ensure")

            assert result.returncode == 0, result.stderr
            assert result.stdout == f"已启动 (PID {tunnel.spawned()[0]})\n"
            assert _alive(unrelated.pid)
        finally:
            unrelated.kill()
            unrelated.wait()


class TestTargetRecord:
    def test_record_is_written_before_ssh_with_0600_and_no_secrets(self, tunnel: Tunnel):
        dump = tunnel.tmp / "target.dump"

        result = tunnel.run(
            "ensure",
            MOCK_SSH_TARGET_DUMP=str(dump),
            SSH_PORT="2222",
            SSH_USER="tunneluser",
        )

        assert result.returncode == 0, result.stderr
        assert dump.read_text() == (
            "-rw-------\njump.example.invalid:2222 internal-db.example.invalid:5432\n"
        )

    @pytest.mark.parametrize(
        "changed", [{"SSH_REMOTE_HOST": "other.example.invalid"}, {"SSH_HOST": "jump2.example.invalid"}]
    )
    def test_other_target_on_the_port_is_refused(self, tunnel: Tunnel, changed):
        assert tunnel.run("ensure").returncode == 0
        pid = tunnel.spawned()[0]
        record = tunnel.target_file.read_text()

        result = tunnel.run("ensure", **changed)

        assert result.returncode == 1
        assert result.stdout == ""
        assert f"本机端口 {tunnel.port} 上的隧道连接的是另一个目标" in result.stderr
        assert f"SSH_LOCAL_PORT={tunnel.port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh stop" in result.stderr
        assert "换一个 SSH_LOCAL_PORT" in result.stderr
        assert "example.invalid" not in result.stderr
        assert _alive(pid)
        assert tunnel.spawned() == [pid]
        assert tunnel.target_file.read_text() == record

    def test_same_target_and_unspecified_jump_host_are_reused(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0

        for extra in ({}, {"SSH_HOST": "", "SSH_REMOTE_HOST": ""}):
            result = tunnel.run("ensure", **extra)
            assert (result.returncode, result.stdout) == (0, "已就绪（复用）\n"), result.stderr
        assert len(tunnel.spawned()) == 1

    def test_stale_record_does_not_block_reuse(self, tunnel: Tunnel):
        tunnel.pid_file.write_text(f"{_dead_pid()}\n")
        tunnel.target_file.write_text("old.example.invalid:22 old-db.example.invalid:5432\n")
        listener = subprocess.Popen(
            [sys.executable, "-c", LISTENER_SNIPPET],
            env={**os.environ, "LISTEN_PORT": str(tunnel.port)},
        )
        try:
            _wait_until(lambda: _port_open(tunnel.port))

            result = tunnel.run("ensure")

            assert (result.returncode, result.stdout) == (0, "已就绪（复用）\n"), result.stderr
        finally:
            listener.kill()
            listener.wait()

    def test_planted_symlink_is_not_written_through(self, tunnel: Tunnel):
        victim = tunnel.tmp / "victim"
        victim.write_text("keep me\n")
        tunnel.target_file.symlink_to(victim)

        result = tunnel.run("ensure")

        assert result.returncode == 0, result.stderr
        assert victim.read_text() == "keep me\n"
        assert not tunnel.target_file.is_symlink()

    def test_symlinked_record_counts_as_no_record(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0
        tunnel.break_ps()  # 查不到命令行时才看记录
        other = tunnel.tmp / "other-record"
        other.write_text("x.example.invalid:22 y.example.invalid:5432\n")
        tunnel.target_file.unlink()
        tunnel.target_file.symlink_to(other)

        result = tunnel.run("ensure")

        assert (result.returncode, result.stdout) == (0, "已就绪（复用）\n"), result.stderr

    @pytest.mark.parametrize("cmd", ["ensure", "start"])
    def test_unwritable_record_means_no_ssh(self, tunnel: Tunnel, cmd):
        tunnel.target_file.mkdir()

        result = tunnel.run(cmd)

        assert result.returncode == 1
        assert f"无法写入 {tunnel.target_file}" in result.stderr
        assert tunnel.spawned() == []
        assert not tunnel.pid_file.exists()
        assert list(tunnel.target_file.iterdir()) == []

    def test_stop_removes_the_record(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0
        assert tunnel.target_file.exists()

        assert tunnel.run("stop").returncode == 0

        assert not tunnel.target_file.exists()

    @pytest.mark.parametrize("cmd", ["ensure", "start"])
    def test_failed_startup_removes_the_record(self, tunnel: Tunnel, cmd):
        result = tunnel.run(cmd, MOCK_SSH_MODE="exit255")

        assert result.returncode == 1
        assert not tunnel.target_file.exists()
        assert not tunnel.pid_file.exists()
        assert not tunnel.lock.exists()


class TestProcessSurvivesKill:
    """终止信号发出后进程还在时，PID 文件与目标记录要保留，否则下次复用时不再核对目标。"""

    def _assert_still_guarded(self, tunnel: Tunnel, pid: int) -> None:
        assert _alive(pid)
        assert tunnel.pid_file.read_text().strip() == str(pid)
        assert tunnel.target_file.exists()
        assert not tunnel.lock.exists()

    def test_stop_keeps_the_records(self, tunnel: Tunnel):
        assert tunnel.run("ensure", MOCK_SSH_IGNORE_TERM="1").returncode == 0
        pid = tunnel.spawned()[0]

        result = tunnel.run("stop")

        assert result.returncode == 0
        assert result.stdout == f"停止隧道 (PID: {pid}, 本地端口: {tunnel.port})...\n"
        assert f"进程仍未退出 (PID: {pid})" in result.stderr
        self._assert_still_guarded(tunnel, pid)

        later = tunnel.run("ensure", SSH_REMOTE_HOST="other.example.invalid")

        assert later.returncode == 1
        assert "连接的是另一个目标" in later.stderr

    def test_failed_startup_keeps_the_records(self, tunnel: Tunnel):
        result = tunnel.run(
            "ensure", MOCK_SSH_MODE="hang", MOCK_SSH_IGNORE_TERM="1", SSH_TUNNEL_ENSURE_TIMEOUT="2"
        )

        assert result.returncode == 1
        pid = tunnel.spawned()[0]
        assert f"进程仍未退出 (PID: {pid})" in result.stderr
        self._assert_still_guarded(tunnel, pid)


class TestPortSpelling:
    """015432 和 15432 是同一个端口，记录文件和目标比对都要认成一个。"""

    def test_other_spelling_of_port_with_other_target_is_refused(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0

        result = tunnel.run(
            "ensure", SSH_LOCAL_PORT=f"0{tunnel.port}", SSH_REMOTE_HOST="other.example.invalid"
        )

        assert result.returncode == 1, result.stdout
        assert f"本机端口 {tunnel.port} 上的隧道连接的是另一个目标" in result.stderr
        assert len(tunnel.spawned()) == 1

    def test_other_spelling_of_ports_with_same_target_is_reused(self, tunnel: Tunnel):
        assert tunnel.run("ensure", SSH_LOCAL_PORT=f"0{tunnel.port}", SSH_PORT="022").returncode == 0

        result = tunnel.run("ensure", SSH_PORT="22", SSH_REMOTE_PORT="05432")

        assert (result.returncode, result.stdout) == (0, "已就绪（复用）\n"), result.stderr
        assert tunnel.pid_file.exists()
        assert tunnel.target_file.read_text() == (
            "jump.example.invalid:22 internal-db.example.invalid:5432\n"
        )
        assert tunnel.run("stop", SSH_LOCAL_PORT=f"00{tunnel.port}").returncode == 0
        _wait_until(lambda: not _port_open(tunnel.port))


class TestEnsureTimeoutAndCleanupMessage:
    def test_timeout_with_leading_zero_is_decimal(self, tunnel: Tunnel):
        result = tunnel.run("ensure", SSH_TUNNEL_ENSURE_TIMEOUT="08")

        assert result.returncode == 0, result.stderr

    def test_fix_line_after_a_clean_up_is_unchanged(self, tunnel: Tunnel):
        result = tunnel.run("ensure", MOCK_SSH_MODE="exit255")

        assert result.returncode == 1
        assert (
            f"fix: SSH_LOCAL_PORT={tunnel.port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh status 查看详情；已清理本次启动的 ssh 进程；"
            "握手较慢时可设环境变量 SSH_TUNNEL_ENSURE_TIMEOUT=<秒数> 放宽等待\n"
        ) in result.stderr

    def test_fix_line_says_when_ssh_survived(self, tunnel: Tunnel):
        result = tunnel.run(
            "ensure", MOCK_SSH_MODE="hang", MOCK_SSH_IGNORE_TERM="1", SSH_TUNNEL_ENSURE_TIMEOUT="2"
        )

        assert result.returncode == 1
        pid = tunnel.spawned()[0]
        assert "已清理本次启动的 ssh 进程" not in result.stderr
        assert f"kill -9 {pid}" in result.stderr


def _fake_mkdir(tunnel: Tunnel, body: str) -> str:
    """在 PATH 最前放一个只拦截锁目录的 mkdir，返回新的 PATH。"""
    bin_dir = tunnel.tmp / "fake-mkdir"
    bin_dir.mkdir()
    fake = bin_dir / "mkdir"
    fake.write_text(
        f'#!/bin/bash\nif [[ "$1" == "{tunnel.lock}" ]]; then\n{body}\nfi\nexec /bin/mkdir "$@"\n'
    )
    fake.chmod(0o755)
    return f"{bin_dir}:{tunnel.env['PATH']}"


class TestLockCannotBeCreated:
    def _assert_reported(self, tunnel: Tunnel, result, started: float) -> None:
        assert result.returncode == 1
        assert time.monotonic() - started < 12
        assert f"无法创建锁目录 {tunnel.lock}" in result.stderr
        assert "另一个进程正在操作同一端口" not in result.stderr
        assert tunnel.spawned() == []

    def test_lock_path_is_a_regular_file(self, tunnel: Tunnel):
        tunnel.lock.write_text("x")
        started = time.monotonic()

        result = tunnel.run("ensure")

        self._assert_reported(tunnel, result, started)
        assert tunnel.lock.read_text() == "x"

    def test_lock_path_is_a_symlink(self, tunnel: Tunnel):
        tunnel.lock.symlink_to(tunnel.tmp)
        started = time.monotonic()

        result = tunnel.run("ensure")

        self._assert_reported(tunnel, result, started)
        assert tunnel.lock.is_symlink()

    def test_mkdir_keeps_failing_with_nothing_there(self, tunnel: Tunnel):
        path = _fake_mkdir(tunnel, "exit 1")
        started = time.monotonic()

        result = tunnel.run("ensure", PATH=path)

        self._assert_reported(tunnel, result, started)

    def test_lock_released_right_after_mkdir_failed_is_not_an_error(self, tunnel: Tunnel):
        flag = tunnel.tmp / "mkdir-failed-once"
        path = _fake_mkdir(tunnel, f'[[ -e "{flag}" ]] || {{ : > "{flag}"; exit 1; }}')

        result = tunnel.run("ensure", PATH=path)

        assert result.returncode == 0, result.stderr
        assert flag.exists()


@pytest.mark.parametrize(
    "key,value,expected_port", [("ssh_local_port", "09000", "9000"), ("ssh_local_port", "015432", "15432")]
)
def test_local_port_with_leading_zero_is_exported_as_decimal(
    tunnel_project: TunnelProject, key: str, value: str, expected_port: str
):
    tp = tunnel_project
    tp.write_config(extra_lines=[f"{key.upper()}={value}"])

    exported = _export_pg_env(tp)

    assert exported.returncode == 0, exported.stderr
    assert f"PGPORT={expected_port}\n" in exported.stdout
    assert "value too great" not in exported.stderr


@pytest.mark.parametrize("key", ["ssh_port", "ssh_local_port", "ssh_remote_port"])
def test_out_of_range_port_with_leading_zero_is_refused(tunnel_project: TunnelProject, key: str):
    tp = tunnel_project
    tp.write_config(extra_lines=[f"{key.upper()}=099999"])

    result = tp.run(tp.env)

    assert result.returncode == 1
    assert f"{key.upper()} 不是 1..65535 的整数" in result.stderr


@pytest.fixture()
def squatter():
    """在指定端口上监听的外部程序。返回启动函数。"""
    procs: list[subprocess.Popen] = []

    def _start(port: int, title: str | None = None) -> subprocess.Popen:
        proc = subprocess.Popen(
            [title or sys.executable, "-c", LISTENER_SNIPPET],
            executable=sys.executable,
            env={**os.environ, "LISTEN_PORT": str(port)},
        )
        procs.append(proc)
        _wait_until(lambda: _port_open(port))
        return proc

    yield _start
    for proc in procs:
        proc.kill()
        proc.wait(timeout=5)


@pytest.fixture()
def unrelated():
    proc = subprocess.Popen(["sleep", "60"])
    yield proc
    proc.kill()
    proc.wait(timeout=5)


class TestDefaultPorts:
    """不带端口时与 .dbllm.env 的缺省一致。只用 status，不碰本机真实端口上的隧道。"""

    def _route(self, base_env: dict, **extra: str) -> str:
        env = {k: v for k, v in base_env.items() if not k.startswith("SSH_")}
        result = subprocess.run(
            ["bash", str(SSH_TUNNEL_SH), "status"], env={**env, **extra}, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        return next(line for line in result.stdout.splitlines() if "路由" in line)

    def test_no_port_matches_the_config_defaults(self, base_env):
        assert self._route(base_env).endswith("localhost:15432 → root@?:22 → ?:5432")

    def test_explicit_local_port_keeps_the_remote_default(self, base_env):
        assert self._route(base_env, SSH_LOCAL_PORT="6432").endswith("localhost:6432 → root@?:22 → ?:6432")


class TestHintCommands:
    def test_status_hint_runs_from_a_path_with_spaces_and_quotes(self, tunnel: Tunnel):
        shared = tunnel.tmp / "it's a dir"
        shared.mkdir()
        shutil.copy(SSH_TUNNEL_SH, shared / "ssh-tunnel.sh")
        result = subprocess.run(
            ["bash", str(shared / "ssh-tunnel.sh"), "ensure"],
            env={**tunnel.env, "MOCK_SSH_MODE": "exit255"}, capture_output=True, text=True,
        )
        assert result.returncode == 1
        hint = re.search(r"fix: (.+? status) 查看详情", result.stderr).group(1)
        env = {k: v for k, v in tunnel.env.items() if not k.startswith("SSH_")}
        shown = subprocess.run(["bash", "-c", hint], env=env, capture_output=True, text=True)
        assert shown.returncode == 0, shown.stderr
        assert f"localhost:{tunnel.port}" in shown.stdout

    def test_start_hints_name_the_port(self, tunnel: Tunnel):
        result = tunnel.run("start")
        assert result.returncode == 0, result.stdout
        for cmd in ("status", "stop"):
            assert f"SSH_LOCAL_PORT={tunnel.port} bash '{SSH_TUNNEL_SH.parent}'/ssh-tunnel.sh {cmd}\n" in result.stdout

    def test_wrapper_name_is_kept_in_start_hints(self, tunnel: Tunnel):
        result = tunnel.run("start", TUNNEL_SCRIPT="./hack/tunnel.sh")
        assert "  停止命令：./hack/tunnel.sh stop\n" in result.stdout


class TestStopOnlyTouchesOwnTunnel:
    def test_reused_pid_is_not_killed(self, tunnel: Tunnel, unrelated):
        tunnel.pid_file.write_text(f"{unrelated.pid}\n")
        tunnel.target_file.write_text("a.example.invalid:22 b.example.invalid:5432\n")

        result = tunnel.run("stop")

        assert result.returncode == 0, result.stderr
        assert unrelated.poll() is None
        assert f"PID: {unrelated.pid}" in result.stdout and "不终止" in result.stdout
        assert not tunnel.pid_file.exists() and not tunnel.target_file.exists()

    @pytest.mark.parametrize("content", ["0\n", "-1\n", "abc\n", ""])
    def test_invalid_pid_file_is_only_removed(self, tunnel: Tunnel, content):
        tunnel.pid_file.write_text(content)
        result = tunnel.run("stop")
        assert result.returncode == 0, result.stderr
        assert "隧道进程不存在" in result.stdout
        assert not tunnel.pid_file.exists()

    def test_own_tunnel_is_stopped_when_command_line_is_unavailable(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0
        tunnel.break_ps()
        assert tunnel.run("stop").returncode == 0
        _wait_until(lambda: not _port_open(tunnel.port))

    @pytest.mark.parametrize("leftover", ["none", "dead", "reused"])
    def test_port_held_by_another_program_is_reported(self, tunnel: Tunnel, squatter, unrelated, leftover):
        proc = squatter(tunnel.port)
        if leftover != "none":
            pid = _dead_pid() if leftover == "dead" else unrelated.pid
            tunnel.pid_file.write_text(f"{pid}\n")

        result = tunnel.run("stop")

        assert result.returncode == 1
        assert f"本机端口 {tunnel.port} 仍被占用" in result.stderr
        assert f"PID {proc.pid}" in result.stderr
        assert f"lsof -nP -iTCP:{tunnel.port} -sTCP:LISTEN" in result.stderr
        assert "SSH_LOCAL_PORT" in result.stderr
        assert proc.poll() is None and unrelated.poll() is None
        assert not tunnel.pid_file.exists()

    def test_nothing_to_stop_is_still_success(self, tunnel: Tunnel):
        result = tunnel.run("stop")
        assert (result.returncode, result.stdout) == (
            0, f"未找到运行中的隧道 ({tunnel.pid_file} 不存在)\n"
        )

    def test_status_says_when_the_pid_was_reused(self, tunnel: Tunnel, unrelated):
        tunnel.pid_file.write_text(f"{unrelated.pid}\n")
        result = tunnel.run("status")
        assert result.returncode == 0
        assert "运行中" not in result.stdout
        assert "已被其它程序使用" in result.stdout


class TestTargetFromCommandLine:
    """旧版本的 stop 不删目标记录，新旧混用后记录会对不上，所以以进程命令行为准。"""

    def test_wrong_record_does_not_hide_another_target(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0
        tunnel.target_file.write_text("jump.example.invalid:22 other.example.invalid:5432\n")

        assert tunnel.run("ensure").returncode == 0
        result = tunnel.run("ensure", SSH_REMOTE_HOST="other.example.invalid")

        assert result.returncode == 1
        assert "连接的是另一个目标" in result.stderr
        assert "example.invalid" not in result.stderr

    @pytest.mark.parametrize("changed,rc", [
        ({}, 0), ({"SSH_USER": "someone"}, 0),
        ({"SSH_REMOTE_HOST": "other.example.invalid"}, 1), ({"SSH_REMOTE_PORT": "6432"}, 1),
        ({"SSH_HOST": "jump2.example.invalid"}, 1), ({"SSH_PORT": "2222"}, 1),
    ])
    def test_missing_record_is_checked_too(self, tunnel: Tunnel, changed, rc):
        assert tunnel.run("ensure").returncode == 0
        tunnel.target_file.unlink()
        assert tunnel.run("ensure", **changed).returncode == rc

    def test_ipv6_target_is_recognised(self, tunnel: Tunnel):
        assert tunnel.run("ensure", SSH_REMOTE_HOST="[fd00::1]").returncode == 0
        assert tunnel.run("ensure", SSH_REMOTE_HOST="[fd00::1]").returncode == 0
        assert tunnel.run("ensure", SSH_REMOTE_HOST="[fd00::2]").returncode == 1

    def test_reused_pid_does_not_block_reuse(self, tunnel: Tunnel, squatter, unrelated):
        squatter(tunnel.port)
        tunnel.pid_file.write_text(f"{unrelated.pid}\n")
        tunnel.target_file.write_text("old.example.invalid:22 old-db.example.invalid:5432\n")

        result = tunnel.run("ensure")

        assert (result.returncode, result.stdout) == (0, "已就绪（复用）\n"), result.stderr

    def test_record_is_used_when_command_line_is_unavailable(self, tunnel: Tunnel):
        assert tunnel.run("ensure").returncode == 0
        tunnel.break_ps()
        assert tunnel.run("ensure").returncode == 0
        assert tunnel.run("ensure", SSH_REMOTE_HOST="other.example.invalid").returncode == 1


class TestPortTakenDuringHandshake:
    def test_other_listener_is_not_reported_as_started(self, tunnel: Tunnel, squatter):
        call = tunnel.launch("ensure", MOCK_SSH_MODE="hang")
        pid = tunnel.wait_spawn()
        other = squatter(tunnel.port)

        result = call.finish()

        assert result.returncode == 1
        assert "已启动" not in result.stdout
        assert f"本机端口 {tunnel.port} 被其它程序占用" in result.stderr
        assert f"PID {other.pid}" in result.stderr
        assert not _alive(pid)
        assert other.poll() is None
        assert not tunnel.pid_file.exists() and not tunnel.target_file.exists()

    def test_other_listener_while_waiting_for_an_earlier_ssh(self, tunnel: Tunnel, squatter):
        assert tunnel.run("start", MOCK_SSH_MODE="hang").returncode == 0
        pid = tunnel.wait_spawn()
        call = tunnel.launch("ensure")
        time.sleep(1.5)
        other = squatter(tunnel.port)

        result = call.finish()

        assert result.returncode == 1
        assert f"PID {other.pid}" in result.stderr
        assert _alive(pid), "不是本次启动的进程，不终止"

    def test_password_mode_listener_is_a_child_of_sshpass(self, tunnel: Tunnel):
        _write_exec(tunnel.tmp / "bin" / "sshpass", '#!/bin/bash\nshift\n"$@" &\nwait\n')
        result = tunnel.run("ensure", SSH_KEY_FILE="", SSH_PASSWORD="pw")
        assert result.returncode == 0, result.stderr
        os.kill(int(tunnel.pid_file.read_text()), signal.SIGKILL)

    def test_shared_ssh_connection_is_accepted(self, tunnel: Tunnel, squatter):
        # 用户的 ssh 配置开了连接复用时，监听的是复用连接的主进程，不是本次启动的 ssh。
        call = tunnel.launch("ensure", MOCK_SSH_MODE="hang")
        tunnel.wait_spawn()
        squatter(tunnel.port, title="ssh: /home/u/.ssh/cm-jump [mux]")
        assert call.finish().returncode == 0


class TestRareLockWindows:
    def test_signal_between_spawn_and_recording_its_pid(self, tunnel: Tunnel):
        # DEBUG trap 在记下进程号的那条赋值之前发信号。
        hook = tunnel.tmp / "hook.sh"
        hook.write_text(
            "set -T\n"
            "trap '[[ \"$BASH_COMMAND\" != \"STARTING_PID=\\$!\" ]] || kill -TERM $$' DEBUG\n"
        )
        result = tunnel.run("ensure", MOCK_SSH_MODE="hang", BASH_ENV=str(hook), SSH_TUNNEL_ENSURE_TIMEOUT="3")

        assert result.returncode == 143, result.stderr
        time.sleep(0.5)  # 没被清理的 ssh 这时已经起来并写了启动记录
        assert [pid for pid in tunnel.spawned() if _alive(pid)] == []
        assert not tunnel.pid_file.exists() and not tunnel.lock.exists()

    def test_leftover_reclaim_dir_is_removed(self, tunnel: Tunnel):
        tunnel.plant_lock(f"{_dead_pid()}\n")
        reclaim = Path(f"{tunnel.lock}.reclaim")
        reclaim.mkdir()
        old = time.time() - 600
        os.utime(reclaim, (old, old))

        result = tunnel.run("ensure")

        assert result.returncode == 0, result.stderr
        assert not reclaim.exists() and not tunnel.lock.exists()

    def test_reclaim_dir_in_use_is_left_alone(self, tunnel: Tunnel):
        tunnel.plant_lock(f"{_dead_pid()}\n")
        reclaim = Path(f"{tunnel.lock}.reclaim")
        reclaim.mkdir()
        call = tunnel.launch("ensure")
        time.sleep(3)
        assert reclaim.exists() and call.proc.poll() is None
        assert tunnel.spawned() == []

    def test_new_lock_on_the_same_inode_is_not_reclaimed(self, tunnel: Tunnel):
        # ext4 会把刚删掉的目录的 inode 给新目录。用更新时间戳模拟「同一 inode 上的新锁」。
        tunnel.plant_lock(None)
        call = tunnel.launch("ensure")
        for _ in range(16):
            time.sleep(0.5)
            assert tunnel.lock.exists() and tunnel.spawned() == [], "把新锁当成残留锁删了"
            os.utime(tunnel.lock)
        assert call.finish().returncode == 0

    def test_waiter_outlasts_a_holder_that_waits_twice(self, tunnel: Tunnel):
        # 持有者可能先等旧 ssh、再等自己启动的 ssh，各用满一轮就绪上限。
        tunnel.plant_lock(str(os.getpid()))
        result = tunnel.run("stop", SSH_TUNNEL_ENSURE_TIMEOUT="1")
        assert "超过 17 秒" in result.stderr
