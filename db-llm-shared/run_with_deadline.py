#!/usr/bin/env python3
"""给一条命令加总时限。macOS 没有 timeout 命令，所以用标准库实现。

用法：run_with_deadline.py <秒> <命令...>

stdin/stdout/stderr 由子进程直接继承。退出码：
  子进程的退出码   子进程自行结束
  128+信号         子进程被信号杀死，或本脚本收到 SIGINT/SIGTERM/SIGHUP
  124              超时，子进程已被终止
  125              用法错误
  126 / 127        命令不可执行 / 找不到

只管直接子进程，不管它再启动的进程：psql 不会另起进程；而放进独立进程组会让它
失去前台终端。
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time

EXIT_TIMEOUT = 124
EXIT_USAGE = 125
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127

# 等待分片。信号处理函数只记录信号，由主循环在下一片处理。
POLL_SECONDS = 0.1
# terminate 之后留给子进程的退出时间，过后 kill。
TERMINATE_GRACE_SECONDS = 2


def stop_child(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run(seconds: int, command: list[str]) -> int:
    received: list[int] = []

    # 先装处理函数再启动子进程：处理函数不抛异常，启动途中来的信号也不会让子进程失管。
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # 调用方已忽略的信号（如 nohup 的 SIGHUP）保持忽略。
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, lambda signum, _frame: received.append(signum))

    try:
        proc = subprocess.Popen(command)
    except FileNotFoundError as exc:
        print(f"run_with_deadline: {exc}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except OSError as exc:
        print(f"run_with_deadline: {exc}", file=sys.stderr)
        return EXIT_NOT_EXECUTABLE

    deadline = time.monotonic() + seconds
    while True:
        try:
            returncode = proc.wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        else:
            # Popen 用负数表示被信号杀死，换成 shell 的写法。
            return 128 - returncode if returncode < 0 else returncode

        if received:
            stop_child(proc)
            return 128 + received[0]
        if time.monotonic() >= deadline:
            stop_child(proc)
            return EXIT_TIMEOUT


def main(argv: list[str]) -> int:
    if len(argv) < 3 or not argv[1].isdecimal() or int(argv[1]) <= 0:
        print("用法: run_with_deadline.py <秒（正整数）> <命令...>", file=sys.stderr)
        return EXIT_USAGE
    return run(int(argv[1]), argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
