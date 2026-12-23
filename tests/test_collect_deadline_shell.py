"""db-collect.sh 的客户端总时限与连接超时文案。用 tests/conftest.py 的 mock psql，不连数据库。

超时后子进程确实不在了，由 tests/test_run_with_deadline.py 断言。
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_COLLECT_SH = REPO_ROOT / "db-llm-shared" / "db-collect.sh"


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(DB_COLLECT_SH), *args], env=env, capture_output=True, text=True, timeout=30
    )


def _line_with(text: str, needle: str) -> str:
    return next(line for line in text.splitlines() if needle in line)


def test_hung_psql_fails_fast_and_leaves_nothing_behind(project, tmp_path):
    _root, env, _write_config = project
    # macOS 的 mktemp 不理会 TMPDIR，所以用包装脚本记下它建过的文件。
    temp_log = tmp_path / "mktemp-log"
    mktemp = tmp_path / "bin" / "mktemp"
    mktemp.write_text(f'#!/bin/bash\n"{shutil.which("mktemp")}" "$@" | tee -a "{temp_log}"\n')
    mktemp.chmod(0o755)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env.update(DBLLM_TEST_MODE="hang", DB_LLM_COLLECT_DEADLINE="1")
    started = time.monotonic()

    result = _run(env, "--out", str(out_dir / "collect.json"))

    assert time.monotonic() - started < 10
    assert result.returncode == 124
    assert result.stdout == ""
    assert "客户端等待超过 1 秒" in _line_with(result.stderr, "problem:")
    cause = _line_with(result.stderr, "cause:")
    assert "60 秒" in cause
    assert "网络或隧道链路卡住" in cause
    fix = _line_with(result.stderr, "fix:")
    assert "网络与 VPN" in fix
    assert "ssh-tunnel.sh" not in fix
    assert "凭据" not in result.stderr
    assert "ropass" not in result.stderr
    assert list(out_dir.iterdir()) == []
    temp_files = temp_log.read_text().splitlines()
    assert temp_files
    assert not any(Path(path).exists() for path in temp_files)


def test_hung_psql_in_tunnel_mode_suggests_stopping_the_tunnel(project, tunnel):
    _root, env, write_config = project
    ssh_lines, port = tunnel
    write_config(extra_lines=ssh_lines)
    env.update(DBLLM_TEST_MODE="hang", DB_LLM_COLLECT_DEADLINE="1")

    result = _run(env)

    assert result.returncode == 124
    fix = _line_with(result.stderr, "fix:")
    assert f"SSH_LOCAL_PORT={port} bash " in fix
    assert "ssh-tunnel.sh stop" in fix
    assert "凭据" not in result.stderr


@pytest.mark.parametrize("bad", ["0", "-5", "1.5", "abc"])
def test_invalid_deadline_fails_before_connecting(project, tmp_path, bad):
    _root, env, _write_config = project
    marker = tmp_path / "psql-called"
    env.update(DB_LLM_COLLECT_DEADLINE=bad, DBLLM_TEST_MARKER=str(marker))

    result = _run(env)

    assert result.returncode == 1
    assert f"DB_LLM_COLLECT_DEADLINE={bad} 不是正整数" in result.stderr
    for part in ("problem:", "cause:", "fix:"):
        assert part in result.stderr
    assert not marker.exists()


def test_missing_python3_fails_loud(project, tmp_path, basic_tools_dir):
    _root, env, _write_config = project
    marker = tmp_path / "psql-called"
    env["DBLLM_TEST_MARKER"] = str(marker)
    env["PATH"] = f"{tmp_path / 'bin'}:{basic_tools_dir}"

    result = _run(env)

    assert result.returncode == 1
    assert "python3 未安装" in _line_with(result.stderr, "problem:")
    assert "cause:" in result.stderr
    assert "fix:" in result.stderr
    assert not marker.exists()


def test_connection_timeout_is_not_blamed_on_credentials(project):
    _root, env, write_config = project
    # 库名 time 是 timeout 的子串，脱敏后的文本里认不出超时。
    write_config(db_name="time")
    env["DBLLM_TEST_MODE"] = "conn_timeout"

    result = _run(env)

    assert result.returncode == 2
    assert "problem: 无法连接开发库" in result.stderr
    assert "连接超时，网络或隧道不通" in _line_with(result.stderr, "cause:")
    assert "网络与 VPN" in _line_with(result.stderr, "fix:")
    assert "凭据" not in result.stderr
    assert "ropass" not in result.stderr


def test_connection_timeout_in_tunnel_mode_suggests_stopping_the_tunnel(project, tunnel):
    _root, env, write_config = project
    ssh_lines, port = tunnel
    write_config(extra_lines=ssh_lines)
    env["DBLLM_TEST_MODE"] = "conn_timeout"

    result = _run(env)

    assert result.returncode == 2
    assert "连接超时，网络或隧道不通" in _line_with(result.stderr, "cause:")
    assert f"SSH_LOCAL_PORT={port} bash " in _line_with(result.stderr, "fix:")


@pytest.mark.parametrize("mode", ["conn_refused", "conn_timeout_then_auth_failed"])
def test_other_connection_errors_keep_the_credentials_message(project, mode):
    _root, env, _write_config = project
    env["DBLLM_TEST_MODE"] = mode

    result = _run(env)

    assert result.returncode == 2
    assert "psql 连接被拒或凭据缺失" in _line_with(result.stderr, "cause:")
    assert "连接超时" not in result.stderr
