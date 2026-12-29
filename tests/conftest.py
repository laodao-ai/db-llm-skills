"""Shared pytest fixtures for the shell-layer test suite.

Extracted from tests/test_ro_session_shell.py and
tests/test_pg_query_ro_shell.py, where MOCK_PSQL and the `project` fixture
used to be duplicated verbatim (code-review Standards-axis finding,
skill-completeness-gaps Task 2 fix). pytest auto-discovers this file for
every test module under tests/.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
from pathlib import Path

import pytest

MOCK_PSQL = r"""#!/bin/bash
# Controllable mock psql for the shell-layer test suite — never connects to
# a real database. Behavior selected by DBLLM_TEST_MODE (default: success).
if [[ -n "${DBLLM_TEST_MARKER:-}" ]]; then
    echo called >> "${DBLLM_TEST_MARKER}"
fi
if [[ -n "${DBLLM_TEST_ARGV_DUMP:-}" ]]; then
    printf '%s\n' "$@" > "${DBLLM_TEST_ARGV_DUMP}"
fi

script_file=""
prev=""
for arg in "$@"; do
    if [[ "${prev}" == "-f" ]]; then
        script_file="${arg}"
    fi
    prev="${arg}"
done

if [[ -n "${script_file}" && -n "${DBLLM_TEST_SCRIPT_DUMP:-}" ]]; then
    cp "${script_file}" "${DBLLM_TEST_SCRIPT_DUMP}"
fi

if [[ -n "${DBLLM_TEST_CRED_DUMP:-}" ]]; then
    {
        printf 'PGHOST=%s\n' "${PGHOST-<unset>}"
        printf 'PGPORT=%s\n' "${PGPORT-<unset>}"
        printf 'PGDATABASE=%s\n' "${PGDATABASE-<unset>}"
        printf 'PGUSER=%s\n' "${PGUSER-<unset>}"
        printf 'PGPASSWORD=%s\n' "${PGPASSWORD-<unset>}"
    } > "${DBLLM_TEST_CRED_DUMP}"
fi

mode="${DBLLM_TEST_MODE:-success}"

case "${mode}" in
    mismatch)
        echo RO_ROLE_MISMATCH
        exit 2
        ;;
    conn_refused)
        echo "psql: error: connection to server at \"${PGHOST}\" (${PGHOST}), port ${PGPORT} failed: FATAL: password authentication failed for user \"${PGUSER}\" (secret=${PGPASSWORD})" >&2
        exit 2
        ;;
    sasl_auth_failed)
        echo "psql: error: connection to server at \"${PGHOST}\" (${PGHOST}), port ${PGPORT} failed: FATAL:  SASL authentication failed" >&2
        exit 2
        ;;
    conn_timeout)
        echo "psql: error: connection to server at \"${PGHOST}\" (${PGHOST}), port ${PGPORT} failed: timeout expired (secret=${PGPASSWORD})" >&2
        exit 2
        ;;
    conn_timeout_then_auth_failed)
        # 主机名解析出两个地址：第一个超时，第二个连上了但认证失败。
        echo "psql: error: connection to server at \"${PGHOST}\" (::1), port ${PGPORT} failed: timeout expired" >&2
        echo "connection to server at \"${PGHOST}\" (127.0.0.1), port ${PGPORT} failed: FATAL:  password authentication failed for user \"${PGUSER}\"" >&2
        exit 2
        ;;
    hang)
        # 模拟链路卡住：已输出一部分，然后不再有任何动静。exec 保证被终止的就是本进程。
        echo '{"collect_version": 1,'
        exec sleep 60
        ;;
    conn_limit)
        echo "psql: error: FATAL: sorry, too many clients already (SQLSTATE 53300) host=${PGHOST} user=${PGUSER}" >&2
        exit 2
        ;;
    sql_error)
        echo "psql:${script_file}:9: ERROR: some sql error host=${PGHOST}" >&2
        exit 3
        ;;
    statement_timeout)
        echo "psql:${script_file}:9: ERROR:  canceling statement due to statement timeout (host=${PGHOST} secret=${PGPASSWORD})" >&2
        exit 3
        ;;
    statement_timeout_zh)
        echo "psql:${script_file}:9: 错误:  57014: 由于语句执行超时，正在取消查询命令 (host=${PGHOST} db=${PGDATABASE} secret=${PGPASSWORD})" >&2
        exit 3
        ;;
    user_cancel)
        echo "psql:${script_file}:9: ERROR:  57014: canceling statement due to user request (secret=${PGPASSWORD})" >&2
        exit 3
        ;;
    user_cancel_zh)
        echo "psql:${script_file}:9: 错误:  57014: 由于用户请求而正在取消查询 (secret=${PGPASSWORD})" >&2
        exit 3
        ;;
    success)
        if grep -q 'COPY (' "${script_file}" 2>/dev/null; then
            if [[ -n "${DBLLM_TEST_CSV_FILE:-}" ]]; then
                cat "${DBLLM_TEST_CSV_FILE}"
            else
                printf 'col\n1\n'
            fi
        else
            if [[ -n "${DBLLM_TEST_TEXT_FILE:-}" ]]; then
                cat "${DBLLM_TEST_TEXT_FILE}"
            else
                printf 'line1\n'
            fi
        fi
        exit 0
        ;;
    *)
        echo "unknown DBLLM_TEST_MODE=${mode}" >&2
        exit 1
        ;;
esac
"""


MOCK_PG_ISREADY = r"""#!/bin/bash
# 模拟 pg_isready：每次调用在同目录的 calls 文件记一行，按 MOCK_PG_ISREADY_RCS
# （空格分隔，缺省 0）依次返回，用完后重复最后一个。
calls="$(dirname "$0")/calls"
printf 'PGDATABASE=%s PGUSER=%s args=%s\n' "${PGDATABASE-<unset>}" "${PGUSER-<unset>}" "$*" >> "${calls}"
printf '%s' "${PGHOSTADDR-}${PGSERVICE-}${PGSERVICEFILE-}" >> "$(dirname "$0")/inherited-target"
echo "pg_isready-stdout-noise"
echo "pg_isready-stderr-noise" >&2
rcs=(${MOCK_PG_ISREADY_RCS:-0})
index=$(( $(wc -l < "${calls}") - 1 ))
last=$(( ${#rcs[@]} - 1 ))
(( index > last )) && index=${last}
exit "${rcs[${index}]}"
"""


@pytest.fixture()
def pg_isready_dir(tmp_path: Path) -> Path:
    """装有 mock pg_isready 的目录，调用方把它放到 PATH 最前。隧道模式的用例都要用，
    否则结果取决于本机有没有真实的 pg_isready。"""
    mock_dir = tmp_path / "pg-isready-bin"
    mock_dir.mkdir()
    mock = mock_dir / "pg_isready"
    mock.write_text(MOCK_PG_ISREADY)
    mock.chmod(0o755)
    return mock_dir


@pytest.fixture()
def basic_tools_dir(tmp_path: Path) -> Path:
    """只含脚本所需基础命令的目录。单独用作 PATH，可模拟缺少 pg_isready 或 python3。"""
    tools_dir = tmp_path / "basic-tools"
    tools_dir.mkdir()
    for name in ("awk", "bash", "cat", "dirname", "grep", "mktemp", "rm", "sed"):
        (tools_dir / name).symlink_to(shutil.which(name))
    return tools_dir


@pytest.fixture()
def project(tmp_path: Path, pg_isready_dir: Path):
    """A throwaway consuming-project layout: .dbllm.env (single config+credential
    file) + a mock `psql` shim first on PATH. Returns (root_dir, env, write_config)."""
    root = tmp_path / "project"
    root.mkdir()
    (root / ".dbmeta").mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mock_psql_path = bin_dir / "psql"
    mock_psql_path.write_text(MOCK_PSQL)
    mock_psql_path.chmod(mock_psql_path.stat().st_mode | stat.S_IEXEC)

    def write_config(
        *,
        db_host: str = "127.0.0.1",
        db_port: str = "6432",
        db_name: str = "basedb",
        db_user: str = "llm_readonly",
        db_password: str = "ropass",
        extra_lines: list[str] | None = None,
    ) -> None:
        lines = [
            f"DB_HOST={db_host}",
            f"DB_PORT={db_port}",
            f"DB_NAME={db_name}",
            f"DB_USER={db_user}",
            f"DB_PASSWORD={db_password}",
        ]
        if extra_lines:
            lines.extend(extra_lines)
        (root / ".dbmeta" / ".dbllm.env").write_text("\n".join(lines) + "\n")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{pg_isready_dir}:{env['PATH']}"
    env["CLAUDE_PROJECT_DIR"] = str(root)
    env.pop("USE_TEST_ENV", None)

    write_config()  # sane default

    return root, env, write_config


@pytest.fixture()
def tunnel(tmp_path: Path):
    """隧道模式的配置行。本地端口由测试进程监听，`ssh-tunnel.sh ensure` 见端口
    已监听就直接复用，不起真实 ssh。返回 (配置行列表, 本地端口)。"""
    key_file = tmp_path / "fake_key"
    key_file.write_text("not a real key\n")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    lines = [
        "SSH_HOST=jump.invalid",
        "SSH_REMOTE_HOST=db.invalid",
        f"SSH_KEY_FILE={key_file}",
        f"SSH_LOCAL_PORT={port}",
    ]
    yield lines, port
    listener.close()
