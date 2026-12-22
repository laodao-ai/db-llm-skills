"""COLLECT_PARTITIONS 在 shell 层的行为：配置解析、传参、超时文案、终端汇总。

用 tests/conftest.py 的 mock psql，不连数据库。SQL 层是否真的跳过分区子表，
由 tests/test_db_collect_contract.py 对真库断言。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_COLLECT_SH = REPO_ROOT / "db-llm-shared" / "db-collect.sh"
PG_DICT_SH = REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh"


def _run(script: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=30)


# ---------------------------------------------------------------------------
# 配置 -> psql 变量
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_lines", "expected"),
    [
        (None, "false"),
        (["COLLECT_PARTITIONS="], "false"),
        (["COLLECT_PARTITIONS=false"], "false"),
        (["COLLECT_PARTITIONS=true"], "true"),
        (["COLLECT_PARTITIONS=TRUE"], "true"),
        (["COLLECT_PARTITIONS=False"], "false"),
    ],
)
def test_switch_reaches_psql_as_a_variable(project, tmp_path, extra_lines, expected):
    _root, env, write_config = project
    write_config(extra_lines=extra_lines)
    argv_dump = tmp_path / "argv"
    env["DBLLM_TEST_ARGV_DUMP"] = str(argv_dump)
    # 环境里的同名变量不该盖过配置文件。
    env["DBS_COLLECT_PARTITIONS"] = "true" if expected == "false" else "false"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 0, result.stderr
    argv = argv_dump.read_text().splitlines()
    value = f"collect_partitions={expected}"
    assert value in argv
    assert argv[argv.index(value) - 1] == "-v"


@pytest.mark.parametrize("bad", ["yes", "1", "true;drop", "CHANGE_ME"])
def test_invalid_value_fails_before_connecting(project, tmp_path, bad):
    _root, env, write_config = project
    write_config(extra_lines=[f"COLLECT_PARTITIONS={bad}"])
    marker = tmp_path / "psql-called"
    env["DBLLM_TEST_MARKER"] = str(marker)

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 1
    assert "COLLECT_PARTITIONS 只接受 true 或 false" in result.stderr
    # 取值可能粘着别的行（漏换行时会带上密码），不回显。
    assert f"COLLECT_PARTITIONS={bad}" not in result.stderr
    for part in ("problem:", "cause:", "fix:"):
        assert part in result.stderr
    assert not marker.exists()


# ---------------------------------------------------------------------------
# 解析失败的报错不回显配置内容
# ---------------------------------------------------------------------------

FAKE_PASSWORD = "Fake9Pass7Marker"
CONFIG_SH = REPO_ROOT / "db-llm-shared" / "config.sh"
READONLY_SETUP_SH = REPO_ROOT / "pg-readonly-setup" / "scripts" / "readonly-setup.sh"
PREFLIGHT_SH = REPO_ROOT / "pg-readonly-setup" / "scripts" / "preflight.sh"


def test_malformed_line_reports_line_number_and_never_echoes_it(project):
    root, env, _write_config = project
    config = root / ".dbmeta" / ".dbllm.env"
    # 空行与注释行计入行号，坏行在第 4 行。
    config.write_text(f"# comment\n\nDB_NAME=appdb\nDB_PASSWORD:{FAKE_PASSWORD}\n")

    loader = subprocess.run(
        ["bash", "-c", 'source "$1"; db_llm_load_config "$2"; echo "rc=$? err=${DBS_CONFIG_ERROR}"',
         "_", str(CONFIG_SH), str(config)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    setup = _run(READONLY_SETUP_SH, env)
    preflight = _run(PREFLIGHT_SH, env)

    assert "rc=1 err=第 4 行不是 KEY=VALUE 形式" in loader.stdout
    assert setup.returncode == 1
    assert "第 4 行不是 KEY=VALUE 形式" in setup.stderr
    assert "第 4 行不是 KEY=VALUE 形式" in preflight.stdout
    for result in (loader, setup, preflight):
        assert FAKE_PASSWORD not in result.stdout + result.stderr


def test_invalid_row_limit_does_not_echo_the_value(project):
    _root, env, write_config = project
    write_config(extra_lines=[f"RO_DEFAULT_LIMIT=200DB_PASSWORD={FAKE_PASSWORD}"])

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 1
    assert "RO_DEFAULT_LIMIT 必须是正整数" in result.stderr
    assert FAKE_PASSWORD not in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# 超时文案
# ---------------------------------------------------------------------------


def _timeout_stderr(project, extra_lines) -> str:
    _root, env, write_config = project
    write_config(extra_lines=extra_lines)
    env["DBLLM_TEST_MODE"] = "statement_timeout"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 3
    assert "problem: 元数据采集超时" in result.stderr
    assert "canceling statement due to statement timeout" in result.stderr
    # psql 原文照常脱敏。
    assert "ropass" not in result.stderr
    assert "[REDACTED]" in result.stderr
    return result.stderr


def _line_with(text: str, needle: str) -> str:
    return next(line for line in text.splitlines() if needle in line)


def test_timeout_with_partitions_enabled_suggests_turning_it_off(project):
    fix = _line_with(_timeout_stderr(project, ["COLLECT_PARTITIONS=true"]), "fix:")
    assert "COLLECT_PARTITIONS 改成 false" in fix
    assert "SCHEMAS" in fix


def test_timeout_with_partitions_disabled_suggests_narrowing_schemas(project):
    fix = _line_with(_timeout_stderr(project, None), "fix:")
    assert "SCHEMAS" in fix
    assert "COLLECT_PARTITIONS" not in fix


def test_timeout_is_recognized_when_redaction_would_break_the_message(project):
    # 库名 time 是 "timeout" 的子串，脱敏后的文本里认不出超时。
    _root, env, write_config = project
    write_config(db_name="time")
    env["DBLLM_TEST_MODE"] = "statement_timeout"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 3
    assert "problem: 元数据采集超时" in result.stderr
    assert "ropass" not in result.stderr
    assert "statement time" not in result.stderr


def test_timeout_is_recognized_from_sqlstate_with_localized_messages(project):
    _root, env, _write_config = project
    env["DBLLM_TEST_MODE"] = "statement_timeout_zh"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 3
    assert "problem: 元数据采集超时" in result.stderr
    assert "[REDACTED]" in result.stderr
    for secret in ("ropass", "127.0.0.1", "basedb"):
        assert secret not in result.stderr.split("cause:")[1]


@pytest.mark.parametrize("mode", ["user_cancel", "user_cancel_zh"])
def test_manual_cancel_is_not_reported_as_timeout(project, mode):
    _root, env, _write_config = project
    env["DBLLM_TEST_MODE"] = mode

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 3
    assert "采集超时" not in result.stderr
    assert "problem: 元数据采集失败" in result.stderr
    assert "ropass" not in result.stderr


def test_connection_error_is_recognized_when_redaction_would_break_it(project):
    _root, env, write_config = project
    write_config(db_name="password")
    env["DBLLM_TEST_MODE"] = "conn_refused"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 2
    assert "problem: 无法连接开发库" in result.stderr
    assert "ropass" not in result.stderr


def test_psql_is_asked_for_sqlstate_in_errors(project, tmp_path):
    _root, env, _write_config = project
    argv_dump = tmp_path / "argv"
    env["DBLLM_TEST_ARGV_DUMP"] = str(argv_dump)

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 0, result.stderr
    assert "VERBOSITY=verbose" in argv_dump.read_text().splitlines()


def test_other_sql_errors_keep_the_generic_message(project):
    _root, env, _write_config = project
    env["DBLLM_TEST_MODE"] = "sql_error"

    result = _run(DB_COLLECT_SH, env)

    assert result.returncode == 3
    assert "problem: 元数据采集失败（collect 层）" in result.stderr
    assert "采集超时" not in result.stderr


# ---------------------------------------------------------------------------
# pg-dict.sh 终端汇总
# ---------------------------------------------------------------------------


def _pg_dict_stdout(project, tmp_path, **payload) -> str:
    root, env, _write_config = project
    doc = {"collect_version": 1, "requested_schemas": None, "schemas": [], **payload}
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(doc))
    env["DBLLM_TEST_TEXT_FILE"] = str(payload_file)
    env["CLAUDE_PROJECT_DIR"] = str(root)

    result = _run(PG_DICT_SH, env)

    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _skipped(n: int) -> list[dict]:
    return [{"schema": "logs", "table": f"t{i}", "count": 10} for i in range(1, n + 1)]


def test_summary_lists_all_parents_up_to_five(project, tmp_path):
    out = _pg_dict_stdout(
        project, tmp_path, collect_partitions=False, skipped_partitions=_skipped(5)
    )
    assert "已跳过分区子表: 50 张" in out
    assert "logs.t5（10 张）" in out
    assert "只列前 5 个" not in out
    assert "COLLECT_PARTITIONS=true" in out


def test_summary_truncates_parents_beyond_five(project, tmp_path):
    out = _pg_dict_stdout(
        project, tmp_path, collect_partitions=False, skipped_partitions=_skipped(6)
    )
    assert "已跳过分区子表: 60 张" in out
    assert "logs.t5（10 张）" in out
    assert "logs.t6" not in out
    assert "只列前 5 个，共 6 个父表" in out


@pytest.mark.parametrize(
    "keys", [{}, {"collect_partitions": True, "skipped_partitions": []}]
)
def test_summary_is_silent_when_nothing_was_skipped(project, tmp_path, keys):
    out = _pg_dict_stdout(project, tmp_path, requested_schemas=["typo"], **keys)
    assert "采集结果为空的 schema: typo" in out
    assert "分区子表" not in out
    # render 在本次运行就收敛了同名目录，不能说成下次。
    assert "本次已处理：纯生成文件已删除，有手写注记的保留" in out
    assert "下次运行" not in out


def test_empty_schema_warning_mentions_partitions_when_skipped(project, tmp_path):
    out = _pg_dict_stdout(
        project,
        tmp_path,
        requested_schemas=["parts"],
        collect_partitions=False,
        skipped_partitions=_skipped(1),
    )
    assert "采集结果为空的 schema: parts" in out
    assert "也可能是该 schema 只含分区子表" in out
