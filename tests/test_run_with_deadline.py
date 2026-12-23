"""db-llm-shared/run_with_deadline.py：退出码、标准流透传、超时与信号处理。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_WITH_DEADLINE = REPO_ROOT / "db-llm-shared" / "run_with_deadline.py"


def _command(seconds: object, *command: str) -> list[str]:
    return [sys.executable, str(RUN_WITH_DEADLINE), str(seconds), *command]


def _run(seconds: object, *command: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        _command(seconds, *command), input=stdin, capture_output=True, text=True, timeout=20
    )


def _assert_gone(pid_file: Path) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.parametrize("code", [0, 3])
def test_exit_code_is_passed_through(code):
    assert _run(10, "bash", "-c", f"exit {code}").returncode == code


def test_standard_streams_are_passed_through():
    result = _run(10, "bash", "-c", "cat; echo err >&2", stdin="input text\n")

    assert result.returncode == 0
    assert result.stdout == "input text\n"
    assert result.stderr == "err\n"


def test_child_killed_by_signal_returns_128_plus_signal():
    assert _run(10, "bash", "-c", "kill -KILL $$").returncode == 128 + signal.SIGKILL


@pytest.mark.parametrize("prelude", ["", "trap '' TERM;"], ids=["normal", "ignores-sigterm"])
def test_timeout_returns_124_and_the_child_is_gone(tmp_path, prelude):
    pid_file = tmp_path / "pid"
    started = time.monotonic()

    # 2 秒给子进程留足写 pid 文件的时间，机器繁忙时 1 秒不够稳。
    result = _run(2, "bash", "-c", f"{prelude} echo $$ > '{pid_file}'; exec sleep 60")

    assert result.returncode == 124
    assert time.monotonic() - started < 10
    _assert_gone(pid_file)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_to_the_wrapper_leaves_no_orphan(tmp_path, sig):
    pid_file = tmp_path / "pid"
    wrapper = subprocess.Popen(
        _command(30, "bash", "-c", f"echo $$ > '{pid_file}'; exec sleep 60"),
        # pytest 在后台运行时 SIGINT 可能被继承为忽略，这里恢复默认。
        preexec_fn=lambda: signal.signal(sig, signal.SIG_DFL),
    )
    try:
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "子进程没有启动"
            time.sleep(0.02)

        wrapper.send_signal(sig)

        assert wrapper.wait(timeout=10) == 128 + sig
        _assert_gone(pid_file)
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait()


@pytest.mark.parametrize("seconds", ["0", "-1", "1.5", "abc"])
def test_invalid_deadline_is_a_usage_error(tmp_path, seconds):
    marker = tmp_path / "ran"

    result = _run(seconds, "touch", str(marker))

    assert result.returncode == 125
    assert "用法" in result.stderr
    assert not marker.exists()


def test_missing_command_returns_127():
    assert _run(10, "no-such-command-for-this-test").returncode == 127
