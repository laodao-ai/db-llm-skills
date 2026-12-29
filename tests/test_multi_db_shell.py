"""多库支持的 shell 层测试（change multi-database-support，Task 1）。

两层：直接调用 config.sh 的 db_llm_resolve_db；以及用假 psql 跑脚本，
看多库时取的路径与提示文案。不连任何数据库。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_SH = REPO_ROOT / "db-llm-shared" / "config.sh"

# 打印解析结果。用 set -u 跑，和各入口脚本一致。
RESOLVE_PROBE = r"""
set -euo pipefail
source "$1"
rc=0
db_llm_resolve_db "$2" "$3" || rc=$?
printf 'rc=%s\n' "${rc}"
printf 'alias=%s\n' "${DBS_DB_ALIAS}"
printf 'dir=%s\n' "${DBS_META_DIR}"
printf 'rel=%s\n' "${DBS_META_REL}"
printf 'names=%s\n' "${DBS_DB_NAMES}"
printf 'error=%s\n' "${DBS_RESOLVE_ERROR}"
"""


@pytest.fixture(autouse=True)
def _clean_dbllm_env(monkeypatch):
    # 开发者自己的 DBLLM_DB 会改变判定结果。
    monkeypatch.delenv("DBLLM_DB", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


def _trace(root: Path, sub: str = "", name: str = ".dbllm.env") -> Path:
    """在 .dbmeta/[sub]/ 放一个配置痕迹。"""
    directory = root / ".dbmeta" / sub if sub else root / ".dbmeta"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("# x\n")
    return path


def _resolve(root: Path, mode: str = "existing", db: str | None = None, source: str | None = None):
    env = dict(os.environ)
    if db is not None:
        env["DBLLM_DB"] = db
    if source is not None:
        env["DBS_DB_SOURCE"] = source
    proc = subprocess.run(
        ["bash", "-c", RESOLVE_PROBE, "probe", str(CONFIG_SH), str(root), mode],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    values = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    return values, proc.stderr


def _snapshot(root: Path) -> dict:
    """根目录下全部条目及文件内容，用来断言「什么都没改」。"""
    out = {}
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        if path.is_symlink():
            out[key] = ("link", os.readlink(path))
        elif path.is_file():
            out[key] = ("file", path.read_bytes())
        else:
            out[key] = ("dir", b"")
    return out


class TestResolveSingle:
    @pytest.mark.parametrize("mode", ["existing", "allow-new"])
    def test_root_config_is_single(self, tmp_path: Path, mode):
        _trace(tmp_path)
        values, err = _resolve(tmp_path, mode)
        assert values == {
            "rc": "0", "alias": "", "dir": f"{tmp_path}/.dbmeta", "rel": ".dbmeta",
            "names": "", "error": "",
        }
        assert err == ""

    def test_empty_project_is_single(self, tmp_path: Path):
        values, _ = _resolve(tmp_path)
        assert (values["rc"], values["rel"], values["alias"]) == ("0", ".dbmeta", "")
        assert not (tmp_path / ".dbmeta").exists()

    def test_schema_dirs_and_db_readonly_are_not_databases(self, tmp_path: Path):
        _trace(tmp_path)
        (tmp_path / ".dbmeta" / "public").mkdir()
        (tmp_path / ".dbmeta" / "Auth").mkdir()
        _trace(tmp_path, "db-readonly")
        values, _ = _resolve(tmp_path)
        assert (values["rc"], values["rel"], values["names"]) == ("0", ".dbmeta", "")

    def test_symlinked_dir_is_not_a_database(self, tmp_path: Path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / ".dbllm.env").write_text("# x\n")
        _trace(tmp_path)
        (tmp_path / ".dbmeta" / "linked").symlink_to(outside)
        values, _ = _resolve(tmp_path)
        assert (values["rc"], values["rel"]) == ("0", ".dbmeta")

    def test_empty_env_var_means_unspecified(self, tmp_path: Path):
        _trace(tmp_path)
        values, _ = _resolve(tmp_path, db="")
        assert (values["rc"], values["rel"]) == ("0", ".dbmeta")


class TestResolveMulti:
    def test_selected_database(self, tmp_path: Path):
        _trace(tmp_path, "erp")
        _trace(tmp_path, "crm", ".dbllm.env.example")
        values, err = _resolve(tmp_path, db="erp")
        assert values == {
            "rc": "0", "alias": "erp", "dir": f"{tmp_path}/.dbmeta/erp", "rel": ".dbmeta/erp",
            "names": "crm,erp", "error": "",
        }
        assert err == ""

    def test_fresh_clone_with_only_examples_is_multi(self, tmp_path: Path):
        _trace(tmp_path, "erp", ".dbllm.env.example")
        _trace(tmp_path, "crm", ".dbllm.env.example")
        before = _snapshot(tmp_path)
        values, err = _resolve(tmp_path, "allow-new")
        assert values["rc"] == "1"
        assert "没有指定数据库" in err and "crm, erp" in err and "--db <库名>" in err
        assert "crm, erp" in values["error"]
        assert _snapshot(tmp_path) == before

    def test_allow_new_adds_database_to_sorted_names(self, tmp_path: Path):
        _trace(tmp_path, "erp")
        values, _ = _resolve(tmp_path, "allow-new", db="crm")
        assert (values["rc"], values["rel"], values["names"]) == ("0", ".dbmeta/crm", "crm,erp")
        assert not (tmp_path / ".dbmeta" / "crm").exists()

    def test_allow_new_on_empty_project_is_multi(self, tmp_path: Path):
        values, _ = _resolve(tmp_path, "allow-new", db="erp")
        assert (values["rc"], values["rel"], values["names"]) == ("0", ".dbmeta/erp", "erp")

    def test_root_path_with_spaces(self, tmp_path: Path):
        root = tmp_path / "my  project dir"
        _trace(root, "erp")
        _trace(root, "crm")
        values, _ = _resolve(root, db="crm")
        assert (values["dir"], values["names"]) == (f"{root}/.dbmeta/crm", "crm,erp")

    def test_single_root_path_with_spaces(self, tmp_path: Path):
        root = tmp_path / "my project"
        _trace(root)
        values, _ = _resolve(root)
        assert (values["rc"], values["dir"]) == ("0", f"{root}/.dbmeta")


def _rejected(root: Path, mode: str = "existing", db: str | None = None, source: str | None = None):
    """断言解析失败、什么都没改，返回 (stderr, DBS_RESOLVE_ERROR)。"""
    before = _snapshot(root)
    values, err = _resolve(root, mode, db=db, source=source)
    assert values["rc"] == "1", err
    assert (values["dir"], values["rel"], values["alias"]) == ("", "", "")
    assert "problem:" in err and "cause:" in err and "fix:" in err
    assert _snapshot(root) == before
    return err, values["error"]


class TestResolveErrors:
    @pytest.mark.parametrize("db", [None, "erp", "other"])
    @pytest.mark.parametrize("mode", ["existing", "allow-new"])
    def test_mixed_layout(self, tmp_path: Path, mode, db):
        _trace(tmp_path, name=".dbllm.env.example")
        _trace(tmp_path, "erp")
        err, reason = _rejected(tmp_path, mode, db=db)
        assert "根目录和子目录 erp 都有配置" in err and "根目录和子目录 erp" in reason
        # 两种修复方法。
        assert "删除 .dbmeta/.dbllm.env 和 .dbmeta/.dbllm.env.example" in err
        assert "新建 .dbmeta/<新库名>/" in err

    def test_multi_unknown_database_existing(self, tmp_path: Path):
        _trace(tmp_path, "erp")
        _trace(tmp_path, "crm")
        err, _ = _rejected(tmp_path, db="epr")
        assert "没有名为 epr 的库（来自 DBLLM_DB）" in err and "crm, erp" in err
        assert "--db epr" in err

    def test_existing_mode_on_empty_project_points_at_setup(self, tmp_path: Path):
        err, _ = _rejected(tmp_path, db="erp")
        assert "没有名为 erp 的库" in err and "/pg-readonly-setup" in err and "--db erp" in err

    @pytest.mark.parametrize("mode", ["existing", "allow-new"])
    def test_single_project_with_env_var(self, tmp_path: Path, mode):
        _trace(tmp_path)
        err, _ = _rejected(tmp_path, mode, db="erp")
        assert "本项目只有一个数据库，不能指定库名 erp（来自 DBLLM_DB）" in err
        assert "unset DBLLM_DB" in err and "去掉该参数" not in err

    def test_single_project_with_db_argument_source(self, tmp_path: Path):
        _trace(tmp_path)
        err, _ = _rejected(tmp_path, db="erp", source="--db")
        assert "（来自 --db）" in err and "去掉该参数" in err and "unset" not in err

    @pytest.mark.parametrize(
        "bad", ["../other", "a/b", "ERP", "-x", "_x", ".x", "erp.bak", "a b", "erp\n", "库"]
    )
    def test_invalid_name(self, tmp_path: Path, bad):
        err, _ = _rejected(tmp_path, "allow-new", db=bad)
        assert "库名不合法（来自 DBLLM_DB）" in err

    def test_reserved_name(self, tmp_path: Path):
        err, _ = _rejected(tmp_path, "allow-new", db="db-readonly")
        assert "库名不合法" in err and "db-readonly" in err

    @pytest.mark.parametrize("sub", ["ERP", "erp.bak", ".old"])
    def test_configured_subdir_with_bad_name(self, tmp_path: Path, sub):
        _trace(tmp_path, sub)
        err, _ = _rejected(tmp_path, "allow-new")
        assert f".dbmeta/{sub}/ 有配置，但目录名不能用作库名" in err

    def test_selected_dir_is_symlink(self, tmp_path: Path):
        outside = tmp_path / "outside"
        outside.mkdir()
        root = tmp_path / "project"
        _trace(root, "crm")
        (root / ".dbmeta" / "erp").symlink_to(outside)
        before = _snapshot(outside)
        err, _ = _rejected(root, "allow-new", db="erp")
        assert ".dbmeta/erp 是符号链接或不是目录" in err
        assert _snapshot(outside) == before

    def test_selected_dir_is_regular_file(self, tmp_path: Path):
        _trace(tmp_path, "crm")
        (tmp_path / ".dbmeta" / "erp").write_text("x")
        err, _ = _rejected(tmp_path, "allow-new", db="erp")
        assert ".dbmeta/erp 是符号链接或不是目录" in err

    def test_existence_is_case_sensitive(self, tmp_path: Path):
        # macOS 文件系统上 -d .dbmeta/erp 对 Erp/ 也为真，存在性只能看扫描结果。
        _trace(tmp_path, "crm")
        (tmp_path / ".dbmeta" / "Erp").mkdir()
        err, _ = _rejected(tmp_path, db="erp")
        assert "没有名为 erp 的库" in err


# =============================================================================
# 脚本层：多库时取所选库的目录，提示指向实际路径、命令带 --db
# =============================================================================

PG_DICT = REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh"
QUERY_RO = REPO_ROOT / "pg-query-ro" / "scripts" / "pg-query-ro.sh"
SQL_CHECK = REPO_ROOT / "pg-sql-check" / "scripts" / "pg-sql-check.sh"
READONLY_SETUP = REPO_ROOT / "pg-readonly-setup" / "scripts" / "readonly-setup.sh"
PREFLIGHT = REPO_ROOT / "pg-readonly-setup" / "scripts" / "preflight.sh"
DB_COLLECT = REPO_ROOT / "db-llm-shared" / "db-collect.sh"
RO_SESSION = REPO_ROOT / "db-llm-shared" / "ro-session.sh"
RO_GENERATE = REPO_ROOT / "db-llm-shared" / "ro-generate.sh"
RO_VERIFY = REPO_ROOT / "db-llm-shared" / "ro-verify.sh"

# 记录每次调用拿到的库名与密码、执行的脚本文件；按 MOCK_STDERR 模拟连接失败。
MOCK_PSQL = r"""#!/bin/bash
echo "PGDATABASE=${PGDATABASE-} PGPASSWORD=${PGPASSWORD-}" >> "${MOCK_LOG}"
prev=""
for arg in "$@"; do
    [[ "${prev}" == "-f" && -f "${arg}" ]] && cat "${arg}" >> "${MOCK_LOG}"
    prev="${arg}"
done
if [[ -n "${MOCK_STDERR:-}" ]]; then
    printf '%s\n' "${MOCK_STDERR}" >&2
    exit 2
fi
if [[ -n "${MOCK_STDOUT_FILE:-}" ]]; then
    cat "${MOCK_STDOUT_FILE}"
else
    printf 'col\n1\n'
fi
"""


def _config(root: Path, lib: str, **overrides: str) -> Path:
    fields = {
        "DB_HOST": "127.0.0.1", "DB_PORT": "6432", "DB_NAME": f"{lib or 'solo'}_db",
        "DB_USER": "llm_readonly", "DB_PASSWORD": f"{lib or 'solo'}-pw",
    }
    fields.update(overrides)
    path = root / ".dbmeta" / lib / ".dbllm.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
    return path


@pytest.fixture()
def multi(tmp_path: Path):
    """有 erp、crm 两个库的 git 项目，PATH 最前是假 psql。返回 (root, env)。"""
    root = tmp_path / "multi project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text(".dbmeta/**/.dbllm.env\n.dbmeta/**/db-readonly/\nbuild/\n")
    _config(root, "erp")
    _config(root, "crm")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("psql", MOCK_PSQL), ("pg_isready", "#!/bin/bash\nexit 0\n")):
        mock = bin_dir / name
        mock.write_text(body)
        mock.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["ROOT_DIR"] = str(root)
    env["MOCK_LOG"] = str(tmp_path / "psql.log")
    env["DBLLM_DB"] = "erp"
    return root, env


def _sh(script: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args], cwd=env["ROOT_DIR"], env=env,
        capture_output=True, text=True, timeout=60,
    )


def _psql_log(env: dict) -> str:
    path = Path(env["MOCK_LOG"])
    return path.read_text() if path.exists() else ""


def _needs_human(root: Path, lib: str = "erp") -> str:
    return (root / ".dbmeta" / lib / "db-readonly" / "needs-human.md").read_text()


def _assert_points_at_erp(text: str) -> None:
    assert ".dbmeta/.dbllm.env" not in text
    assert ".dbmeta/db-readonly" not in text
    # 每一处要人运行的 skill 命令都带库名。
    for command in ("/pg-readonly-setup", "/pg-dict"):
        assert text.count(command) == text.count(f"{command} --db erp"), text


def _assert_rejected(script: Path, result: subprocess.CompletedProcess) -> None:
    """选库失败：预检退出 0、结论写在 db_select（REQ-IN-8），其它入口退出 1。"""
    if script == PREFLIGHT:
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["checks"]["db_select"]["status"] == "fail"
    else:
        assert result.returncode == 1, result.stdout + result.stderr


class TestScriptsUseSelectedDatabase:
    def test_db_collect_uses_selected_config(self, multi):
        root, env = multi
        result = _sh(DB_COLLECT, env)
        assert result.returncode == 0, result.stderr
        assert "PGDATABASE=erp_db PGPASSWORD=erp-pw" in _psql_log(env)

    @pytest.mark.parametrize("script,args", [
        (DB_COLLECT, ()), (RO_SESSION, ("--sql", "SELECT 1")), (RO_GENERATE, ()),
        (RO_VERIFY, ()), (PG_DICT, ()), (QUERY_RO, ("--sql", "SELECT 1")),
        (SQL_CHECK, ("--sql", "SELECT 1")), (READONLY_SETUP, ()), (PREFLIGHT, ()),
    ], ids=lambda v: v.name if isinstance(v, Path) else "")
    def test_multi_project_without_database_stops_before_connecting(self, multi, script, args):
        root, env = multi
        del env["DBLLM_DB"]
        before = _snapshot(root)
        result = _sh(script, env, *args)
        _assert_rejected(script, result)
        assert "没有指定数据库" in result.stderr
        assert _psql_log(env) == ""
        assert _snapshot(root) == before

    @pytest.mark.parametrize("script,args", [
        (DB_COLLECT, ()), (RO_SESSION, ("--sql", "SELECT 1")), (RO_GENERATE, ()), (RO_VERIFY, ()),
    ], ids=lambda v: v.name if isinstance(v, Path) else "")
    def test_shared_scripts_do_not_create_unknown_database(self, multi, script, args):
        root, env = multi
        env["DBLLM_DB"] = "epr"
        result = _sh(script, env, *args)
        assert result.returncode == 1
        assert "没有名为 epr 的库" in result.stderr
        assert not (root / ".dbmeta" / "epr").exists()

    def test_ro_session_reads_row_limit_from_selected_config(self, multi):
        root, env = multi
        _config(root, "erp", RO_DEFAULT_LIMIT="7")
        result = _sh(RO_SESSION, env, "--sql", "SELECT * FROM t")
        assert result.returncode == 0, result.stderr
        # 护栏按上限加一行包 LIMIT，用来判断是否截断。
        assert "LIMIT 8" in _psql_log(env)

    @pytest.mark.parametrize("script,args", [
        (RO_SESSION, ("--sql", "SELECT 1")), (RO_VERIFY, ()), (READONLY_SETUP, ()),
    ], ids=lambda v: v.name if isinstance(v, Path) else "")
    def test_placeholder_needs_human_points_at_selected_database(self, multi, script, args):
        root, env = multi
        _config(root, "erp", DB_HOST="CHANGE_ME")
        result = _sh(script, env, *args)
        assert result.returncode == 2, result.stderr
        body = _needs_human(root)
        assert ".dbmeta/erp/.dbllm.env" in body and "/pg-readonly-setup --db erp" in body
        _assert_points_at_erp(body + result.stderr)

    @pytest.mark.parametrize("failure", ["timeout expired", "FATAL: password authentication failed"])
    def test_ro_session_connection_failure_points_at_selected_database(self, multi, failure):
        root, env = multi
        env["MOCK_STDERR"] = f"psql: error: {failure}"
        result = _sh(RO_SESSION, env, "--sql", "SELECT 1")
        assert result.returncode == 2, result.stderr
        body = _needs_human(root)
        assert ".dbmeta/erp/.dbllm.env" in body
        _assert_points_at_erp(body)

    def test_db_collect_connection_failure_points_at_selected_database(self, multi):
        root, env = multi
        env["MOCK_STDERR"] = "psql: error: FATAL: password authentication failed"
        result = _sh(DB_COLLECT, env)
        assert result.returncode != 0
        assert "核对 .dbmeta/erp/.dbllm.env" in result.stderr
        _assert_points_at_erp(result.stderr)

    def test_missing_config_message_names_selected_database(self, multi):
        root, env = multi
        (root / ".dbmeta" / "erp" / ".dbllm.env").unlink()
        _trace(root, "erp", ".dbllm.env.example")
        result = _sh(RO_SESSION, env, "--sql", "SELECT 1")
        assert result.returncode == 1
        assert ".dbmeta/erp/.dbllm.env" in result.stderr
        assert "/pg-readonly-setup --db erp" in result.stderr
        _assert_points_at_erp(result.stderr)

    def test_ro_generate_writes_into_selected_database(self, multi):
        root, env = multi
        assert _sh(RO_GENERATE, env).returncode == 0
        env["DBLLM_DB"] = "crm"
        assert _sh(RO_GENERATE, env).returncode == 0
        erp = (root / ".dbmeta" / "erp" / "db-readonly" / "setup.sql").read_text()
        crm = (root / ".dbmeta" / "crm" / "db-readonly" / "setup.sql").read_text()
        assert "'erp-pw'" in erp and "'crm-pw'" in crm
        assert ".dbmeta/erp/.dbllm.env" in erp
        _assert_points_at_erp(erp)
        assert not (root / ".dbmeta" / "db-readonly").exists()

    def test_readonly_setup_role_missing_points_at_selected_script(self, multi):
        root, env = multi
        env["MOCK_STDERR"] = 'FATAL: role "llm_readonly" does not exist'
        result = _sh(READONLY_SETUP, env)
        assert result.returncode == 2, result.stderr
        body = _needs_human(root)
        assert "psql -f .dbmeta/erp/db-readonly/setup.sql" in body
        _assert_points_at_erp(body)

    @pytest.mark.parametrize("script", [READONLY_SETUP, PG_DICT], ids=lambda p: p.name)
    def test_new_database_is_initialised_in_its_own_dir(self, multi, script):
        root, env = multi
        env["DBLLM_DB"] = "hr"
        before = _snapshot(root / ".dbmeta" / "erp")
        result = _sh(script, env)
        assert result.returncode == 1
        config = root / ".dbmeta" / "hr" / ".dbllm.env"
        assert config.exists() and (config.parent / ".dbllm.env.example").exists()
        assert str(config) in result.stdout + result.stderr
        assert not (root / ".dbmeta" / ".dbllm.env").exists()
        assert _snapshot(root / ".dbmeta" / "erp") == before
        assert _psql_log(env) == ""

    def test_pg_dict_renders_into_selected_database(self, multi, tmp_path):
        root, env = multi
        payload = tmp_path / "payload.json"
        payload.write_text(
            '{"collect_version": 1, "requested_schemas": null, "schemas": [{"schema": "public",'
            ' "tables": [{"name": "users", "columns": [{"name": "id", "type": "bigint"}]}],'
            ' "views": [], "functions": []}], "collect_partitions": false,'
            ' "skipped_partitions": [{"schema": "public", "table": "p", "count": 1}]}'
        )
        env["MOCK_STDOUT_FILE"] = str(payload)
        env["CLAUDE_PROJECT_DIR"] = str(root)
        result = _sh(PG_DICT, env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / ".dbmeta" / "erp" / "public" / "tables" / "users.sql").exists()
        assert not (root / ".dbmeta" / "public").exists()
        assert "在 .dbmeta/erp/.dbllm.env 设 COLLECT_PARTITIONS=true 后重跑 /pg-dict --db erp" in result.stdout

    def test_query_ro_uses_selected_database(self, multi):
        root, env = multi
        result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
        assert result.returncode == 0, result.stderr
        assert "PGDATABASE=erp_db PGPASSWORD=erp-pw" in _psql_log(env)

    @pytest.mark.parametrize("has_schema_dir,expected", [
        (True, "重跑 /pg-readonly-setup --db erp 核对该 schema"),
        (False, "把 sales 加进 .dbmeta/erp/.dbllm.env 的 SCHEMAS 后重跑 /pg-readonly-setup --db erp"),
    ])
    def test_sql_check_reads_schema_scope_from_selected_database(
        self, multi, tmp_path, has_schema_dir, expected
    ):
        root, env = multi
        if has_schema_dir:
            (root / ".dbmeta" / "erp" / "sales").mkdir()
        session = tmp_path / "ro-session.sh"
        session.write_text(
            '#!/bin/bash\n'
            'if [[ "$*" == *server_version_num* ]]; then echo 170000; exit 0; fi\n'
            'echo "ERROR:  42501: permission denied for schema sales" >&2\nexit 1\n'
        )
        session.chmod(0o755)
        env["RO_SESSION_SH_OVERRIDE"] = str(session)
        result = _sh(SQL_CHECK, env, "--sql", "SELECT 1 FROM sales.t")
        assert result.returncode == 2, result.stderr
        assert expected in result.stdout

    def test_preflight_checks_selected_database_paths(self, multi):
        root, env = multi
        env["DBLLM_TEMPLATE_OVERRIDE"] = str(REPO_ROOT / "db-llm-shared" / ".dbllm.env.example")
        (root / ".gitignore").write_text("build/\n")
        result = _sh(PREFLIGHT, env)
        assert result.returncode == 0, result.stderr
        checks = json.loads(result.stdout)["checks"]
        assert checks["config_file"]["detail"] == f"{root}/.dbmeta/erp/.dbllm.env 已存在"
        for check in ("gitignore_config", "gitignore_setup_sql", "gitignore_userlist_fragment"):
            assert ".dbmeta/erp/" in checks[check]["detail"]

    def test_preflight_rerun_hints_carry_database_name(self, multi):
        root, env = multi
        env["DBLLM_TEMPLATE_OVERRIDE"] = str(REPO_ROOT / "db-llm-shared" / ".dbllm.env.example")
        subprocess.run(["git", "-C", str(root), "add", "-f", ".dbmeta/erp/.dbllm.env"], check=True)
        result = _sh(PREFLIGHT, env)
        detail = json.loads(result.stdout)["checks"]["gitignore_config"]["detail"]
        assert "后重跑预检（带 --db erp）" in detail
        assert "重跑供给（带 --db erp）生成新密码" in detail


# =============================================================================
# 认证被拒的指引（REQ-RP-8）
# =============================================================================

AUTH_REJECTED = "FATAL: password authentication failed for user \"llm_readonly\""


def test_auth_rejected_in_multi_names_the_other_database(multi):
    root, env = multi
    env["MOCK_STDERR"] = AUTH_REJECTED
    result = _sh(READONLY_SETUP, env)
    assert result.returncode == 2, result.stderr
    body = _needs_human(root)
    assert "从 .dbmeta/crm/.dbllm.env 取 DB_PASSWORD" in body
    assert "crm-pw" not in body and "erp-pw" not in body
    # 不自动复制：所选库的密码原样保留。
    assert "DB_PASSWORD=erp-pw" in (root / ".dbmeta" / "erp" / ".dbllm.env").read_text()


def test_auth_rejected_in_single_project_is_unchanged(multi):
    root, env = multi
    shutil.rmtree(root / ".dbmeta")
    del env["DBLLM_DB"]
    _config(root, "")
    env["MOCK_STDERR"] = AUTH_REJECTED
    result = _sh(READONLY_SETUP, env)
    assert result.returncode == 2, result.stderr
    config = f"{root}/.dbmeta/.dbllm.env"
    # 引入多库之前的指引正文，逐行照抄。
    assert f"""## fix

请按顺序排查：

1. 用任意账号执行以下 SQL 核验角色是否存在：`SELECT rolname, rolcanlogin, rolconnlimit FROM pg_roles WHERE rolname = 'llm_readonly';`
2. 无此行 → 请 DBA 执行 `.dbmeta/db-readonly/setup.sql`（账号只需 CREATEROLE，不需要 superuser）。
3. 有此行，且该角色是由其它项目经本套件建的 → 从先接入项目的 .dbmeta/.dbllm.env 取 DB_PASSWORD，填入本仓 {config} 的同名字段（前提：不同库，或同库且 SCHEMAS 一致）。
4. 密码拿不到，或同库但 SCHEMAS 不同 → 由开发者在编辑器中把 {config} 的 DB_USER 改为带项目名的值（如 llm_readonly_<project>）后重跑（本脚本与 agent 不代改）。
5. 确认本仓独占该角色 → 请 DBA 执行 `ALTER ROLE llm_readonly PASSWORD '<取自 .dbllm.env 的 DB_PASSWORD，或 setup.sql 末尾注释态语句>';`
   ⚠ 会改掉其它消费方的密码，确认独占再执行。
6. 仅当 PgBouncer 使用 auth_file 模式 → 把 .dbmeta/db-readonly/userlist-fragment.txt 追加进 userlist.txt 并 RELOAD。

<details>""" in _needs_human(root, "")


def test_only_config_lib_spells_out_the_dbmeta_path():
    offenders = []
    for path in sorted(REPO_ROOT.glob("*/**/*.sh")):
        relative = path.relative_to(REPO_ROOT)
        if relative.parts[0] in ("tests", "build", "openspec") or relative.parts[0].startswith("."):
            continue
        if relative.as_posix() == "db-llm-shared/config.sh":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.lstrip().startswith("#") and "${ROOT_DIR}/.dbmeta" in line:
                offenders.append(f"{relative}:{number}")
    assert offenders == []


# =============================================================================
# 提示串由解析函数给出
# =============================================================================

NOTE_PROBE = r"""
set -euo pipefail
source "$1"
db_llm_resolve_db "$2" existing
printf '%s|%s|%s\n' "${DBS_DB_ARG_NOTE}" "${DBS_DB_ENV_PREFIX}" "${DBS_DB_ENV_NOTE}"
"""


@pytest.mark.parametrize("lib,expected", [
    ("", "||"),
    ("erp", "（带 --db erp）|DBLLM_DB=erp |（DBLLM_DB=erp）"),
])
def test_resolve_provides_hint_strings(tmp_path: Path, lib, expected):
    _trace(tmp_path, lib)
    env = dict(os.environ, DBLLM_DB=lib)
    proc = subprocess.run(
        ["bash", "-c", NOTE_PROBE, "probe", str(CONFIG_SH), str(tmp_path)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected + "\n"


@pytest.mark.parametrize("script", [READONLY_SETUP, PG_DICT], ids=lambda p: p.name)
def test_initialise_message_carries_database_name(multi, script):
    _root, env = multi
    env["DBLLM_DB"] = "hr"
    result = _sh(script, env)
    assert "重跑本 skill（带 --db hr）" in result.stdout + result.stderr


def test_collect_failure_hint_prefixes_database(multi):
    _root, env = multi
    env["MOCK_STDERR"] = "psql: error: something else"
    result = _sh(DB_COLLECT, env)
    assert "单独重跑 DBLLM_DB=erp db-llm-shared/db-collect.sh 复现" in result.stderr
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(PG_DICT, env)
    assert "单独重跑 DBLLM_DB=erp db-llm-shared/db-collect.sh 复现；" in result.stdout


def test_render_failure_hint_prefixes_database(multi, tmp_path):
    _root, env = multi
    payload = tmp_path / "bad.json"
    payload.write_text("not json\n")
    env["MOCK_STDOUT_FILE"] = str(payload)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(PG_DICT, env)
    assert "把 DBLLM_DB=erp db-llm-shared/db-collect.sh 的输出存文件后" in result.stdout


# =============================================================================
# 供给审计：阻断项、探针失败、身份不符
# =============================================================================

# 审计 SQL 从 stdin 进来，按语句内容返回。
MOCK_AUDIT_PSQL = r"""#!/bin/bash
sql="$(cat)"
case "${sql}" in
    *"SELECT current_user"*) echo "${MOCK_CURRENT_USER:-llm_readonly}" ;;
    *"'SUPERUSER', rolsuper"*) [[ -n "${MOCK_SUPERUSER:-}" ]] && echo 'SUPERUSER|t' ;;
esac
exit 0
"""


def _audit_env(multi, tmp_path: Path, *, single: bool = False):
    root, env = multi
    if single:
        shutil.rmtree(root / ".dbmeta")
        del env["DBLLM_DB"]
        _config(root, "")
    (tmp_path / "bin" / "psql").write_text(MOCK_AUDIT_PSQL)
    probe = tmp_path / "probe.sh"
    probe.write_text("#!/bin/bash\nexit 1\n")
    probe.chmod(0o755)
    env["RO_SESSION_SH_OVERRIDE"] = str(probe)
    return root, env


@pytest.mark.parametrize("single,rerun", [
    (False, "然后重跑 verify（DBLLM_DB=erp）："),
    (True, "然后重跑 verify："),
])
def test_verify_blocking_finding_needs_human(multi, tmp_path, single, rerun):
    root, env = _audit_env(multi, tmp_path, single=single)
    env["MOCK_SUPERUSER"] = "1"
    result = _sh(RO_VERIFY, env)
    assert result.returncode == 2, result.stderr
    lib = "" if single else "erp"
    path = root / ".dbmeta" / lib / "db-readonly" / "needs-human.md"
    assert result.stdout == f"{path}\n"
    body = path.read_text()
    assert f"以有权限账号（DBA）执行以下 SQL，{rerun}\n\n```sql\n" in body
    assert 'ALTER ROLE "llm_readonly" NOSUPERUSER;\n```\n' in body
    assert f"SQL 后重跑本脚本{'' if single else '（DBLLM_DB=erp）'}\n" in result.stderr


@pytest.mark.parametrize("has_fragment", [True, False])
def test_verify_probe_failure_points_at_selected_database(multi, tmp_path, has_fragment):
    root, env = _audit_env(multi, tmp_path)
    fragment = root / ".dbmeta" / "erp" / "db-readonly" / "userlist-fragment.txt"
    if has_fragment:
        fragment.parent.mkdir(parents=True)
        fragment.write_text("; x\n")
    result = _sh(RO_VERIFY, env)
    assert result.returncode == 1, result.stderr
    assert result.stdout == f"{fragment}\n"
    if has_fragment:
        assert "按 .dbmeta/erp/db-readonly/needs-human.md（若存在）或重跑 /pg-readonly-setup --db erp 的" in result.stderr
        assert f"把 {fragment}（0600" in result.stderr
        assert "随后重跑本脚本（DBLLM_DB=erp）\n" in result.stderr
    else:
        assert f"先运行 DBLLM_DB=erp db-llm-shared/ro-generate.sh 产出 {fragment} 再回到本步" in result.stderr


def test_verify_identity_mismatch_points_at_selected_database(multi, tmp_path):
    root, env = _audit_env(multi, tmp_path)
    env["MOCK_CURRENT_USER"] = "someone_else"
    result = _sh(RO_VERIFY, env)
    assert result.returncode == 2, result.stderr
    body = _needs_human(root)
    assert "实际认证的角色是 `someone_else`" in body
    assert "编辑 .dbmeta/erp/.dbllm.env，" in body and "/pg-readonly-setup --db erp" in body
    _assert_points_at_erp(body)


# =============================================================================
# 供给入口：连接失败的指引写所选库的配置路径
# =============================================================================

@pytest.mark.parametrize("single,label", [(False, ".dbmeta/erp/.dbllm.env"), (True, ".dbllm.env")])
@pytest.mark.parametrize("use_tunnel", [False, True], ids=["direct", "tunnel"])
def test_setup_connection_failure_names_config_file(multi, request, single, label, use_tunnel):
    root, env = multi
    lib = "erp"
    if single:
        shutil.rmtree(root / ".dbmeta")
        del env["DBLLM_DB"]
        lib = ""
    overrides = {}
    if use_tunnel:
        lines, _port = request.getfixturevalue("tunnel")
        overrides = dict(line.split("=", 1) for line in lines)
    _config(root, lib, **overrides)
    env["MOCK_STDERR"] = "psql: error: could not connect to server: Connection refused"
    result = _sh(READONLY_SETUP, env)
    assert result.returncode == 2, result.stderr
    body = _needs_human(root, lib)
    if use_tunnel:
        assert f"1. 核对 {label} 的 SSH_REMOTE_HOST、SSH_REMOTE_PORT 与 DB_NAME。\n" in body
    else:
        assert f"或 {label} 的 DB_HOST/DB_PORT/DB_NAME 填写有误。" in body
        assert f"\n核对 {label} 的连接信息与数据库/PgBouncer 是否可达后" in body


# =============================================================================
# 只差大小写的目录名
# =============================================================================

def _case_insensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.mkdir()
    try:
        return (directory / "caseprobe").exists()
    finally:
        probe.rmdir()


def test_allow_new_does_not_write_into_dir_differing_in_case(tmp_path: Path):
    _trace(tmp_path, "crm")
    (tmp_path / ".dbmeta" / "ERP").mkdir()
    if _case_insensitive(tmp_path):
        err, _ = _rejected(tmp_path, "allow-new", db="erp")
        assert ".dbmeta/ERP 与库名 erp 只差大小写" in err
        assert "不区分大小写" in err and "改名为 erp" in err
    else:
        # 区分大小写时 erp 是另一个目录，照常当新库。
        values, _ = _resolve(tmp_path, "allow-new", db="erp")
        assert (values["rc"], values["rel"]) == ("0", ".dbmeta/erp")


def test_allow_new_accepts_existing_unconfigured_dir_with_exact_name(tmp_path: Path):
    _trace(tmp_path, "crm")
    (tmp_path / ".dbmeta" / "erp").mkdir()
    values, err = _resolve(tmp_path, "allow-new", db="erp")
    assert (values["rc"], values["rel"], values["names"]) == ("0", ".dbmeta/erp", "crm,erp"), err


# =============================================================================
# 入口的 --db 参数（Task 2）
# =============================================================================

def _no_env_db(multi):
    root, env = multi
    del env["DBLLM_DB"]
    return root, env


def test_query_ro_db_argument_selects_database(multi):
    _root, env = _no_env_db(multi)
    result = _sh(QUERY_RO, env, "--db", "crm", "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=crm_db PGPASSWORD=crm-pw" in _psql_log(env)


def test_sql_check_db_argument_selects_database(multi):
    _root, env = _no_env_db(multi)
    _sh(SQL_CHECK, env, "--db", "crm", "--sql", "SELECT 1")
    assert "PGDATABASE=crm_db PGPASSWORD=crm-pw" in _psql_log(env)


def test_pg_dict_db_argument_selects_database(multi):
    _root, env = _no_env_db(multi)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    _sh(PG_DICT, env, "--db", "crm")
    # pg-dict 经 db-collect.sh 连库，拿到的库名证明 --db 传到了子脚本。
    assert "PGDATABASE=crm_db PGPASSWORD=crm-pw" in _psql_log(env)


def test_readonly_setup_db_argument_selects_database(multi):
    _root, env = _no_env_db(multi)
    _sh(READONLY_SETUP, env, "--db", "crm")
    assert "PGDATABASE=crm_db PGPASSWORD=crm-pw" in _psql_log(env)


def test_preflight_db_argument_selects_database(multi):
    root, env = _no_env_db(multi)
    result = _sh(PREFLIGHT, env, "--db", "crm")
    assert result.returncode == 0, result.stderr
    detail = json.loads(result.stdout)["checks"]["config_file"]["detail"]
    assert detail == f"{root}/.dbmeta/crm/.dbllm.env 已存在"


ENTRIES = [
    pytest.param(PG_DICT, (), id="pg-dict"),
    pytest.param(QUERY_RO, ("--sql", "SELECT 1"), id="query-ro"),
    pytest.param(SQL_CHECK, ("--sql", "SELECT 1"), id="sql-check"),
    pytest.param(READONLY_SETUP, (), id="readonly-setup"),
    pytest.param(PREFLIGHT, (), id="preflight"),
]


@pytest.mark.parametrize("db_args", [("--db", ""), ("--db",)], ids=["empty", "missing"])
@pytest.mark.parametrize("script,args", ENTRIES)
def test_db_argument_without_value_does_not_fall_back_to_env(multi, script, args, db_args):
    root, env = multi
    env["DBLLM_DB"] = "crm"
    before = _snapshot(root)
    result = _sh(script, env, *args, *db_args)
    _assert_rejected(script, result)
    assert "--db 后面没有库名" in result.stderr
    assert "写成 --db <库名>" in result.stderr
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script", [QUERY_RO, SQL_CHECK], ids=["query-ro", "sql-check"])
def test_db_argument_does_not_swallow_the_next_option(multi, script):
    root, env = multi
    before = _snapshot(root)
    result = _sh(script, env, "--db", "--sql", "SELECT 1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "--db 后面没有库名" in result.stderr
    assert "未知参数" not in result.stderr
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script,args", ENTRIES)
def test_unknown_name_from_db_argument_reports_that_source(multi, script, args):
    _root, env = multi
    result = _sh(script, env, *args, "--db", "a/b")
    _assert_rejected(script, result)
    assert "库名不合法（来自 --db）" in result.stderr
    assert _psql_log(env) == ""


NEW_PARSERS = [
    pytest.param(PG_DICT, id="pg-dict"),
    pytest.param(READONLY_SETUP, id="readonly-setup"),
    pytest.param(PREFLIGHT, id="preflight"),
]


@pytest.mark.parametrize("bad", ["--bd", "--db=erp", "erp"])
@pytest.mark.parametrize("script", NEW_PARSERS)
def test_unknown_argument_is_rejected(multi, script, bad):
    root, env = multi
    before = _snapshot(root)
    result = _sh(script, env, bad)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"problem: 未知参数 {bad}" in result.stderr
    assert "本命令只接受 --db 和 --help" in result.stderr
    assert result.stdout == ""
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script,args", [
    pytest.param(QUERY_RO, ("--sql", "SELECT 1"), id="query-ro"),
    pytest.param(SQL_CHECK, ("--sql", "SELECT 1"), id="sql-check"),
])
def test_db_equals_form_is_unknown_argument(multi, script, args):
    _root, env = multi
    result = _sh(script, env, *args, "--db=erp")
    assert result.returncode == 1
    assert "未知参数 --db=erp" in result.stderr
    assert _psql_log(env) == ""


@pytest.mark.parametrize("flag", ["-h", "--help"])
@pytest.mark.parametrize("script", NEW_PARSERS)
def test_help_exits_without_touching_anything(multi, script, flag):
    root, env = multi
    del env["DBLLM_DB"]  # 多库项目没选库也能看帮助。
    before = _snapshot(root)
    result = _sh(script, env, flag)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Usage: {script.name} [--db NAME] [-h|--help]" in result.stdout
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _current_db_line(text: str) -> list[str]:
    return [line for line in ANSI.sub("", text).splitlines() if "当前数据库" in line]


@pytest.mark.parametrize("script,args", ENTRIES)
def test_multi_shows_current_database(multi, script, args):
    _root, env = _no_env_db(multi)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(script, env, *args, "--db", "crm")
    # pg-dict 用现有的步骤输出（stdout），其它入口写 stderr，stdout 契约不变。
    shown, other = (result.stdout, result.stderr) if script == PG_DICT else (result.stderr, result.stdout)
    assert len(_current_db_line(shown)) == 1, result.stdout + result.stderr
    assert _current_db_line(shown)[0].endswith("当前数据库: crm")
    assert _current_db_line(other) == []


def _only_result(directory: Path, pattern: str) -> Path:
    found = list(directory.glob(pattern))
    assert len(found) == 1, sorted(directory.rglob("*"))
    return found[0]


def test_query_ro_result_goes_into_database_dir(multi):
    root, env = _no_env_db(multi)
    result = _sh(QUERY_RO, env, "--db", "erp", "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    path = _only_result(root / "build" / "pg-query-ro" / "erp", "*.csv")
    # stdout 契约不变：第一行是结果路径。
    assert result.stdout.splitlines()[0] == str(path)
    meta = Path(f"{path}.meta").read_text().splitlines()
    assert len(meta) == 7
    assert meta[-1] == "db: erp"
    assert not list((root / "build" / "pg-query-ro").glob("*.csv"))


def test_query_ro_single_project_result_is_unchanged(multi):
    root, env = _no_env_db(multi)
    shutil.rmtree(root / ".dbmeta")
    _config(root, "")
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    path = _only_result(root / "build" / "pg-query-ro", "*.csv")
    keys = [line.split(":", 1)[0] for line in Path(f"{path}.meta").read_text().splitlines()]
    assert keys == ["sql", "rows", "truncated", "limit", "elapsed_ms", "format"]
    assert "当前数据库" not in result.stderr


def _fake_session(tmp_path: Path, env: dict, on_prepare: str) -> None:
    """让 pg-sql-check 的版本探测通过，PREPARE 按给定片段返回。"""
    session = tmp_path / "ro-session.sh"
    session.write_text(
        '#!/bin/bash\n'
        'if [[ "$*" == *server_version_num* ]]; then echo 170000; exit 0; fi\n'
        + on_prepare
    )
    session.chmod(0o755)
    env["RO_SESSION_SH_OVERRIDE"] = str(session)


def test_sql_check_result_goes_into_database_dir(multi, tmp_path):
    root, env = _no_env_db(multi)
    _fake_session(tmp_path, env, "echo '{}|{integer}'\n")
    result = _sh(SQL_CHECK, env, "--db", "crm", "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    path = _only_result(root / "build" / "pg-sql-check" / "crm", "*.json")
    assert f"诊断详情: {path}" in result.stdout
    assert not list((root / "build" / "pg-sql-check").glob("*.json"))


def _table(root: Path, lib: str, table: str, column: str) -> None:
    tables = root / ".dbmeta" / lib / "public" / "tables"
    tables.mkdir(parents=True, exist_ok=True)
    (tables / f"{table}.sql").write_text(f"CREATE TABLE public.{table} (\n  {column} text\n);\n")


@pytest.mark.parametrize("message", [
    '42703: column "user_email" does not exist',
    # 没有达到阈值的标识符，走「无候选」那句说明。
    '42703: column "zzzzzzzz" does not exist',
    '42P01: relation "user" does not exist',
], ids=["column", "no-candidate", "table"])
def test_sql_check_candidates_come_from_selected_database_only(multi, tmp_path, message):
    root, env = _no_env_db(multi)
    # 规格场景用的列名 email 与 user_email 相似度只有 0.5，低于现有阈值，这里换成达标的名字。
    _table(root, "erp", "users", "useremail")
    _table(root, "crm", "user_", "user_mail")
    _fake_session(tmp_path, env, f"printf '%s\\n' 'ERROR:  {message}' >&2; exit 1\n")
    result = _sh(SQL_CHECK, env, "--db", "erp", "--sql", "SELECT 1")
    assert result.returncode == 4, result.stderr
    output = result.stdout + result.stderr
    assert "user_mail" not in output and "public.user_\n" not in output
    assert "public.user_（" not in output
    assert ".dbmeta/erp/" in output
    assert "与 .dbmeta/ 字典" not in output
    assert "取自 .dbmeta/，" not in output
    if "user_email" in message:
        assert "public.users.useremail" in output
    if 'relation "user"' in message:
        assert "public.users" in output


def test_sql_check_schema_named_like_another_database(multi, tmp_path):
    root, env = _no_env_db(multi)
    _fake_session(tmp_path, env, "echo 'ERROR:  42501: permission denied for schema crm' >&2; exit 1\n")
    result = _sh(SQL_CHECK, env, "--db", "erp", "--sql", "SELECT 1 FROM crm.t")
    assert result.returncode == 2, result.stderr
    assert "把 crm 加进 .dbmeta/erp/.dbllm.env 的 SCHEMAS 后重跑 /pg-readonly-setup --db erp" in result.stdout


@pytest.mark.parametrize("script,args", ENTRIES)
def test_db_argument_wins_over_invalid_env_value(multi, script, args):
    _root, env = multi
    env["DBLLM_DB"] = "../bad"
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(script, env, *args, "--db", "erp")
    assert "库名不合法" not in result.stdout + result.stderr
    if script == PREFLIGHT:
        assert ".dbmeta/erp/.dbllm.env" in json.loads(result.stdout)["checks"]["config_file"]["detail"]
    else:
        # 子脚本拿到的也是 erp：连上了 erp 库。
        assert "PGDATABASE=erp_db" in _psql_log(env)
        assert "crm_db" not in _psql_log(env)


@pytest.mark.parametrize("script,args", ENTRIES)
def test_single_project_rejects_db_argument(multi, script, args):
    root, env = _no_env_db(multi)
    shutil.rmtree(root / ".dbmeta")
    _config(root, "")
    before = _snapshot(root)
    result = _sh(script, env, *args, "--db", "erp")
    _assert_rejected(script, result)
    assert "本项目只有一个数据库，不能指定库名 erp（来自 --db）" in result.stderr
    assert "去掉该参数" in result.stderr
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script,args", ENTRIES)
def test_leftover_env_value_in_single_project(multi, script, args):
    root, env = multi
    shutil.rmtree(root / ".dbmeta")
    _config(root, "")
    result = _sh(script, env, *args)
    _assert_rejected(script, result)
    assert "unset DBLLM_DB" in result.stderr
    assert _psql_log(env) == ""


# 预检选库失败退出 0，输出另由 test_init_preflight_shell.py 覆盖。
CONNECTING_ENTRIES = [p for p in ENTRIES if p.id != "preflight"]


@pytest.mark.parametrize("script,args", CONNECTING_ENTRIES)
def test_missing_database_name_stops_before_connecting(multi, script, args):
    root, env = _no_env_db(multi)
    before = _snapshot(root)
    result = _sh(script, env, *args)
    assert result.returncode == 1
    assert "crm, erp" in result.stderr and "加上 --db <库名>" in result.stderr
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script,args", [
    pytest.param(QUERY_RO, ("--sql", "SELECT 1"), id="query-ro"),
    pytest.param(SQL_CHECK, ("--sql", "SELECT 1"), id="sql-check"),
])
def test_unknown_database_creates_no_directory(multi, script, args):
    root, env = _no_env_db(multi)
    before = _snapshot(root)
    result = _sh(script, env, *args, "--db", "epr")
    assert result.returncode == 1
    assert "没有名为 epr 的库（来自 --db）" in result.stderr and "crm, erp" in result.stderr
    assert _psql_log(env) == ""
    assert _snapshot(root) == before


@pytest.mark.parametrize("script,args", CONNECTING_ENTRIES)
def test_selected_database_without_config_does_not_fall_back(multi, script, args):
    root, env = _no_env_db(multi)
    (root / ".dbmeta" / "crm" / ".dbllm.env").unlink()
    _trace(root, "crm", ".dbllm.env.example")
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(script, env, *args, "--db", "crm")
    assert result.returncode != 0
    assert ".dbmeta/crm/.dbllm.env" in result.stdout + result.stderr
    assert _psql_log(env) == ""


@pytest.mark.parametrize("script,args", CONNECTING_ENTRIES)
def test_missing_field_is_not_borrowed_from_another_database(multi, script, args):
    root, env = _no_env_db(multi)
    config = _config(root, "erp")
    config.write_text(config.read_text().replace("DB_NAME=erp_db\n", ""))
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    result = _sh(script, env, *args, "--db", "erp")
    assert result.returncode != 0, result.stdout
    assert _psql_log(env) == ""
    if script == QUERY_RO:
        assert result.returncode == 2
        assert "缺少必需的连接字段" in _needs_human(root)
        assert "DB_NAME" in _needs_human(root)


@pytest.mark.parametrize("script", [READONLY_SETUP, PG_DICT], ids=lambda p: p.name)
@pytest.mark.parametrize("project", ["existing-erp", "fresh"])
def test_db_argument_initialises_new_database(multi, script, project):
    root, env = _no_env_db(multi)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    name = "hr"
    if project == "fresh":
        shutil.rmtree(root / ".dbmeta")
        name = "erp"
    else:
        before = _snapshot(root / ".dbmeta" / "erp")
    result = _sh(script, env, "--db", name)
    assert result.returncode == 1
    directory = root / ".dbmeta" / name
    assert str(directory / ".dbllm.env") in result.stdout + result.stderr
    assert (directory / ".dbllm.env").stat().st_mode & 0o777 == 0o600
    assert (directory / ".dbllm.env.example").exists()
    assert not (root / ".dbmeta" / ".dbllm.env").exists()
    assert not (root / ".dbmeta" / ".dbllm.env.example").exists()
    assert _psql_log(env) == ""
    if project == "existing-erp":
        assert _snapshot(root / ".dbmeta" / "erp") == before


@pytest.mark.parametrize("script", [READONLY_SETUP, PG_DICT], ids=lambda p: p.name)
def test_initialisation_keeps_existing_example(multi, script):
    root, env = _no_env_db(multi)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    example = _trace(root, "hr", ".dbllm.env.example")
    result = _sh(script, env, "--db", "hr")
    assert result.returncode == 1
    assert example.read_text() == "# x\n"
    assert (root / ".dbmeta" / "hr" / ".dbllm.env").exists()


def test_readonly_setup_artifacts_of_two_databases_do_not_overwrite(multi):
    root, env = _no_env_db(multi)
    env["MOCK_STDERR"] = 'FATAL: role "llm_readonly" does not exist'
    first = _sh(READONLY_SETUP, env, "--db", "erp")
    assert first.returncode == 2, first.stderr
    erp = _snapshot(root / ".dbmeta" / "erp")
    second = _sh(READONLY_SETUP, env, "--db", "crm")
    assert second.returncode == 2, second.stderr
    assert _snapshot(root / ".dbmeta" / "erp") == erp
    for lib, result in (("erp", first), ("crm", second)):
        directory = root / ".dbmeta" / lib / "db-readonly"
        # stdout 契约：只打印 needs-human.md 的路径。
        assert result.stdout == f"{directory / 'needs-human.md'}\n"
        assert f"'{lib}-pw'" in (directory / "setup.sql").read_text()
        assert f"psql -f .dbmeta/{lib}/db-readonly/setup.sql" in (directory / "needs-human.md").read_text()
    assert not (root / ".dbmeta" / "db-readonly").exists()


# =============================================================================
# 失败路径的整体检查（tasks 2.7）：路径都指向所选库，命令都带库名
# =============================================================================

# 这一处说的是其它项目的配置，按那个项目自己的布局写。
OTHER_PROJECT_PATH = "从先接入项目的 .dbmeta/.dbllm.env 取"


def _everything_written(root: Path) -> str:
    paths = list((root / ".dbmeta" / "erp" / "db-readonly").glob("*"))
    paths += [p for p in (root / "build").rglob("*") if p.is_file()]
    return "".join(p.read_text(errors="replace") for p in paths)


def _break(root: Path, env: dict, failure: str) -> None:
    config = root / ".dbmeta" / "erp" / ".dbllm.env"
    if failure == "no-config":
        config.unlink()
        _trace(root, "erp", ".dbllm.env.example")
    elif failure == "placeholder":
        _config(root, "erp", DB_HOST="CHANGE_ME")
    elif failure == "missing-field":
        config.write_text(config.read_text().replace("DB_NAME=erp_db\n", ""))
    else:
        env["MOCK_STDERR"] = {
            "connection": "psql: error: could not connect to server: Connection refused",
            "auth": AUTH_REJECTED,
            "permission": "ERROR:  permission denied for table t",
        }[failure]


@pytest.mark.parametrize(
    "failure", ["no-config", "placeholder", "missing-field", "connection", "auth", "permission"]
)
@pytest.mark.parametrize("script,args", CONNECTING_ENTRIES)
def test_failure_output_points_at_selected_database(multi, script, args, failure):
    root, env = _no_env_db(multi)
    env["CLAUDE_PROJECT_DIR"] = env["ROOT_DIR"]
    _break(root, env, failure)
    result = _sh(script, env, *args, "--db", "erp")
    assert result.returncode != 0, result.stdout
    text = result.stdout + result.stderr + _everything_written(root)
    _assert_points_at_erp(text.replace(OTHER_PROJECT_PATH, ""))


@pytest.mark.parametrize("error", [
    '42703: column "user_email" does not exist',
    '42P01: relation "user" does not exist',
    '42501: permission denied for schema sales',
], ids=["column", "table", "permission"])
def test_sql_check_diagnosis_points_at_selected_database(multi, tmp_path, error):
    root, env = _no_env_db(multi)
    _table(root, "erp", "users", "useremail")
    _fake_session(tmp_path, env, f"printf '%s\\n' 'ERROR:  {error}' >&2; exit 1\n")
    result = _sh(SQL_CHECK, env, "--db", "erp", "--sql", "SELECT 1")
    assert result.returncode in (2, 4), result.stderr
    _assert_points_at_erp(result.stdout + result.stderr + _everything_written(root))


# =============================================================================
# 连库前的忽略检查（REQ-MD-5）
# =============================================================================

# 只记录被调用过，然后失败退出：被拦时日志必须为空。
MOCK_SSH = '#!/bin/bash\necho "$*" >> "${SSH_LOG}"\nexit 1\n'

NEW_RULES = ".dbmeta/**/.dbllm.env\n.dbmeta/**/db-readonly/\n"
OLD_RULES = ".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\n"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def guarded(multi, tmp_path):
    """erp 走隧道且本机端口空闲：没被拦下时一定会调 ssh。"""
    root, env = multi
    ssh = Path(env["PATH"].split(":")[0]) / "ssh"
    ssh.write_text(MOCK_SSH)
    ssh.chmod(0o755)
    key = tmp_path / "fake_key"
    key.write_text("not a real key\n")
    _config(root, "erp", SSH_HOST="jump.invalid", SSH_REMOTE_HOST="db.invalid",
            SSH_KEY_FILE=str(key), SSH_LOCAL_PORT=str(_free_port()))
    env["SSH_LOG"] = str(tmp_path / "ssh.log")
    # 开发机的全局忽略规则（如 *.env）会让检查总是通过。
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    return root, env


def _assert_blocked(env: dict, result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    assert not Path(env["SSH_LOG"]).exists(), "ssh 不应被调用"
    assert _psql_log(env) == "", "psql 不应被调用"


def test_old_ignore_rules_block_before_tunnel_and_psql(guarded):
    root, env = guarded
    (root / ".gitignore").write_text(OLD_RULES)
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert ".dbmeta/erp/.dbllm.env 含密码，但没有被 git 忽略" in result.stderr
    assert ".gitignore 的规则没有覆盖 .dbmeta/erp/" in result.stderr
    assert f"在 {root}/.gitignore 加 .dbmeta/**/.dbllm.env 和 .dbmeta/**/db-readonly/" in result.stderr
    assert "git rm --cached" not in result.stderr
    assert not (root / ".dbmeta" / "erp" / "db-readonly").exists()


def _direct(root: Path) -> None:
    """erp 改回直连：放行的用例不需要隧道。"""
    _config(root, "erp")


def test_new_ignore_rules_pass(guarded):
    root, env = guarded
    _direct(root)
    (root / ".gitignore").write_text(NEW_RULES + "build/\n")
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=erp_db" in _psql_log(env)


def test_tracked_config_is_blocked_and_untrack_command_works(guarded):
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    subprocess.run(["git", "-C", str(root), "add", "-f", ".dbmeta/erp/.dbllm.env"], check=True)
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert "git rm --cached -f .dbmeta/erp/.dbllm.env" in result.stderr


@pytest.mark.parametrize("artifact", ["setup.sql", "userlist-fragment.txt"])
def test_unignored_provision_artifact_is_blocked(guarded, artifact):
    # 迁移后留下的旧产物也含明文密码。
    root, env = guarded
    (root / ".gitignore").write_text(".dbmeta/**/.dbllm.env\n.dbmeta/db-readonly/\n")
    (root / ".dbmeta" / "erp" / "db-readonly").mkdir()
    (root / ".dbmeta" / "erp" / "db-readonly" / artifact).write_text("secret\n")
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert f".dbmeta/erp/db-readonly/{artifact} 含密码" in result.stderr
    assert ".dbmeta/**/db-readonly/" in result.stderr


def test_foreign_owner_is_blocked_with_git_message(guarded):
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert "无法确认密码文件是否被忽略" in result.stderr
    assert "dubious ownership" in result.stderr


def test_project_root_below_git_root_needs_its_own_gitignore(guarded, tmp_path):
    root, env = guarded
    shutil.rmtree(root / ".git")
    (root / ".gitignore").unlink()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    # 写在仓根的同一条规则匹配不到子目录里的项目。
    (tmp_path / ".gitignore").write_text(NEW_RULES)
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert f"在 {root}/.gitignore 加" in result.stderr

    _direct(root)
    (root / ".gitignore").write_text(NEW_RULES)
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr


def test_non_git_project_is_not_blocked(guarded):
    root, env = guarded
    _direct(root)
    shutil.rmtree(root / ".git")
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=erp_db" in _psql_log(env)


def test_missing_git_is_not_blocked(multi, tmp_path):
    root, _ = multi
    empty = tmp_path / "empty-path"
    empty.mkdir()
    probe = (
        'source "$1"; DBLLM_DB=erp db_llm_resolve_db "$2" existing; PATH="$3"; '
        "db_llm_check_config_ignored"
    )
    (root / ".gitignore").write_text("")
    proc = subprocess.run(
        ["bash", "-c", probe, "probe", str(CONFIG_SH), str(root), str(empty)],
        capture_output=True, text=True, timeout=30,
    )
    assert (proc.returncode, proc.stderr) == (0, "")


def test_single_project_is_not_checked(guarded, tmp_path):
    root, env = guarded
    # 上层也是 git 仓：按多库的层数算项目根时会落到这里，误查就会被拦。
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    shutil.rmtree(root / ".dbmeta")
    del env["DBLLM_DB"]
    _config(root, "")
    (root / ".gitignore").write_text("")
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=solo_db" in _psql_log(env)


@pytest.mark.parametrize("script,args", [
    (DB_COLLECT, ()), (RO_VERIFY, ()), (PG_DICT, ()), (SQL_CHECK, ("--sql", "SELECT 1")),
    (READONLY_SETUP, ()),
], ids=lambda v: v.name if isinstance(v, Path) else "")
def test_every_connecting_entry_is_blocked_by_ignore_check(guarded, script, args):
    root, env = guarded
    (root / ".gitignore").write_text(OLD_RULES)
    result = _sh(script, env, *args)
    _assert_blocked(env, result)
    # readonly-setup 先跑生成步，由 ro-generate 的忽略检查拦下；两处给同样的规则。
    assert ".dbmeta/**/db-readonly/" in result.stderr
    assert not (root / ".dbmeta" / "erp" / "db-readonly" / "needs-human.md").exists()


@pytest.mark.parametrize("lib", ["", "erp"], ids=["single", "multi"])
def test_generate_ignore_hint(multi, lib):
    root, env = multi
    if not lib:
        shutil.rmtree(root / ".dbmeta")
        del env["DBLLM_DB"]
        _config(root, "")
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    (root / ".gitignore").write_text("")
    result = _sh(RO_GENERATE, env)
    assert result.returncode == 1
    assert (".dbmeta/**/.dbllm.env 和 .dbmeta/**/db-readonly/" in result.stderr) == bool(lib)
    (root / ".gitignore").write_text(f".dbmeta/{lib + '/' if lib else ''}.dbllm.env\n")
    result = _sh(RO_GENERATE, env)
    assert result.returncode == 1
    assert ("在 " + f"{root}/.gitignore 加 .dbmeta/**/.dbllm.env" in result.stderr) == bool(lib)
    if not lib:
        assert "通常一行 .dbmeta/db-readonly/ 即可" in result.stderr


def test_generate_hint_for_tracked_file_says_how_to_untrack(guarded):
    root, env = guarded
    config = ".dbmeta/erp/.dbllm.env"
    (root / ".gitignore").write_text(NEW_RULES)
    subprocess.run(["git", "-C", str(root), "add", "-f", config], check=True)
    result = _sh(RO_GENERATE, env)
    assert result.returncode == 1
    assert f"git rm --cached -f {config}" in result.stderr


def test_setup_entry_forwards_git_message_from_generate_step(guarded):
    # readonly-setup 先跑生成步，git 自身报错时也要转发原文（REQ-MD-5）。
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
    result = _sh(READONLY_SETUP, env)
    _assert_blocked(env, result)
    assert "无法确认密码文件是否被忽略" in result.stderr
    assert "dubious ownership" in result.stderr
    assert not (root / ".dbmeta" / "erp" / "db-readonly").exists()


def test_generate_untrack_command_lists_every_tracked_file(guarded):
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    output = root / ".dbmeta" / "erp" / "db-readonly"
    output.mkdir()
    (output / "setup.sql").write_text("secret\n")
    config = root / ".dbmeta" / "erp" / ".dbllm.env"
    files = [str(path.relative_to(root)) for path in (config, output / "setup.sql")]
    subprocess.run(["git", "-C", str(root), "add", "-f", *files], check=True)

    result = _sh(RO_GENERATE, env)

    assert result.returncode == 1
    assert f"git rm --cached -f {files[0]} {files[1]}" in result.stderr


@pytest.mark.parametrize("missing", ["setup.sql", "userlist-fragment.txt"])
def test_generate_checks_artifacts_before_writing_them(guarded, missing):
    root, env = guarded
    other = {"setup.sql": "userlist-fragment.txt", "userlist-fragment.txt": "setup.sql"}[missing]
    (root / ".gitignore").write_text(NEW_RULES.replace("db-readonly/", f"db-readonly/{other}"))

    result = _sh(RO_GENERATE, env)

    assert result.returncode == 1
    assert f".dbmeta/erp/db-readonly/{missing} 含密码" in result.stderr
    assert not (root / ".dbmeta" / "erp" / "db-readonly").exists()


def test_generate_in_non_git_project_still_needs_the_flag(guarded):
    root, env = guarded
    shutil.rmtree(root / ".git")

    result = _sh(RO_GENERATE, env)

    assert result.returncode == 1
    assert "--allow-unignored" in result.stderr
    assert not (root / ".dbmeta" / "erp" / "db-readonly").exists()

    result = _sh(RO_GENERATE, env, "--allow-unignored")
    assert result.returncode == 0, result.stderr
    assert (root / ".dbmeta" / "erp" / "db-readonly" / "setup.sql").is_file()


def test_generate_check_without_git_is_blocked(multi, tmp_path):
    root, _ = multi
    empty = tmp_path / "empty-path"
    empty.mkdir()
    probe = (
        'source "$1"; DBLLM_DB=erp db_llm_resolve_db "$2" existing; PATH="$3"; '
        "db_llm_check_config_ignored generate"
    )
    proc = subprocess.run(
        ["bash", "-c", probe, "probe", str(CONFIG_SH), str(root), str(empty)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 1
    assert "--allow-unignored" in proc.stderr


@pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"])
def test_inherited_git_variables_do_not_let_a_secret_through(guarded, tmp_path, variable):
    # git hook 里会带着这些变量，指向别处时不能放行本项目的密码文件。
    root, env = guarded
    _direct(root)
    config = str((root / ".dbmeta" / "erp" / ".dbllm.env").relative_to(root))
    other = tmp_path / "other-repo"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / ".gitignore").write_text(NEW_RULES)
    if variable == "GIT_WORK_TREE":
        # 别处的忽略规则正确，本项目没有规则。
        (root / ".gitignore").write_text("")
        env[variable] = str(other)
    else:
        # 本项目规则正确，但密码文件已被跟踪；别处的仓或索引里没有它。
        (root / ".gitignore").write_text(NEW_RULES)
        subprocess.run(["git", "-C", str(root), "add", "-f", config], check=True)
        env[variable] = str(other / ".git" if variable == "GIT_DIR" else tmp_path / "no-index")

    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")

    _assert_blocked(env, result)
    assert f"{config} 含密码" in result.stderr


# =============================================================================
# 项目内端口冲突（REQ-MD-6）
# =============================================================================


def _tunnel_fields(tmp_path: Path, jump: str, remote: str, **extra: str) -> dict:
    key = tmp_path / "fake_key"
    key.write_text("not a real key\n")
    return {"SSH_HOST": jump, "SSH_REMOTE_HOST": remote, "SSH_KEY_FILE": str(key), **extra}


def test_two_tunnels_on_default_port_conflict(guarded, tmp_path):
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    _config(root, "erp", **_tunnel_fields(tmp_path, "jump-erp.invalid", "db-erp.invalid"))
    _config(root, "crm", **_tunnel_fields(tmp_path, "jump-crm.invalid", "db-crm.invalid"))
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert "erp 和 crm 都使用本机端口 15432，但连接的不是同一个目标" in result.stderr
    assert "本项目已用端口：crm=15432, erp=15432" in result.stderr
    # 不输出主机名、用户名和密码。
    for secret in ("jump-", "db-erp", "db-crm", "llm_readonly", "erp-pw", "crm-pw", "root@"):
        assert secret not in result.stderr


def test_same_instance_sharing_a_port_passes(multi, tunnel):
    # 同一实例的两个库 SSH_* 相同，复用同一条隧道。
    root, env = multi
    lines, _port = tunnel
    shared = dict(line.split("=", 1) for line in lines)
    _config(root, "erp", **shared)
    _config(root, "crm", **shared)
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=erp_db" in _psql_log(env)


def test_tunnel_conflicts_with_direct_localhost_database(guarded, tmp_path):
    root, env = guarded
    (root / ".gitignore").write_text(NEW_RULES)
    _config(root, "erp", DB_HOST="127.0.0.1", DB_PORT="15432")
    _config(root, "crm", **_tunnel_fields(tmp_path, "jump-crm.invalid", "db.invalid"))
    env["DBLLM_DB"] = "crm"
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    _assert_blocked(env, result)
    assert "crm 和 erp 都使用本机端口 15432" in result.stderr


def _check_ports(root: Path, env: dict, db: str = "erp") -> subprocess.CompletedProcess:
    """只跑端口检查：放行类用例不需要起隧道。"""
    probe = (
        'set -euo pipefail; source "$1"; db_llm_resolve_db "$2" existing; '
        'db_llm_load_config "${DBS_META_DIR}/.dbllm.env"; db_llm_check_port_conflict'
    )
    return subprocess.run(
        ["bash", "-c", probe, "probe", str(CONFIG_SH), str(root)],
        env={**env, "DBLLM_DB": db}, capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("change", [
    {"SSH_HOST": "jump-other.invalid"},  # 目标地址相同，跳板机不同
    {"SSH_PORT": "2222"},
    {"SSH_REMOTE_HOST": "db-other.invalid"},
    {"SSH_REMOTE_PORT": "6543"},
])
def test_any_target_part_differing_is_a_conflict(multi, tmp_path, change):
    root, env = multi
    base = _tunnel_fields(tmp_path, "jump.invalid", "127.0.0.1")
    _config(root, "erp", **base)
    _config(root, "crm", **{**base, **change})
    result = _check_ports(root, env)
    assert result.returncode == 1, result.stderr
    assert "erp 和 crm 都使用本机端口 15432" in result.stderr


@pytest.mark.parametrize("other", [
    {"SSH_HOST": "jump.invalid"},  # SSH_REMOTE_HOST 为空
    {"SSH_HOST": "jump.invalid", "SSH_REMOTE_HOST": "CHANGE_ME"},
    {"SSH_HOST": "jump.invalid", "SSH_REMOTE_HOST": "x.invalid", "SSH_PORT": "CHANGE_ME"},
    {"SSH_HOST": "jump.invalid", "SSH_REMOTE_HOST": "x.invalid", "SSH_REMOTE_PORT": "CHANGE_ME"},
    {"SSH_HOST": "jump.invalid", "SSH_REMOTE_HOST": "x.invalid", "SSH_LOCAL_PORT": "CHANGE_ME"},
    {"DB_HOST": "CHANGE_ME", "DB_PORT": "15432"},
    {"DB_HOST": "db.internal.invalid", "DB_PORT": "15432"},  # 直连其它主机不参与
])
def test_half_filled_or_remote_database_is_not_compared(multi, tmp_path, other):
    root, env = multi
    _config(root, "erp", **_tunnel_fields(tmp_path, "jump.invalid", "db.invalid"))
    _config(root, "crm", **other)
    result = _check_ports(root, env)
    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize("padded,plain", [("015432", "15432"), ("09000", "9000")])
@pytest.mark.parametrize("mode", ["tunnel", "direct"])
def test_ports_with_leading_zeros_are_compared_as_decimal(multi, tmp_path, mode, padded, plain):
    root, env = multi
    if mode == "tunnel":
        _config(root, "erp", **_tunnel_fields(
            tmp_path, "jump.invalid", "db.invalid", SSH_LOCAL_PORT=padded))
    else:
        _config(root, "erp", DB_HOST="127.0.0.1", DB_PORT=padded)
    _config(root, "crm", **_tunnel_fields(
        tmp_path, "jump-crm.invalid", "db.invalid", SSH_LOCAL_PORT=plain))

    result = _check_ports(root, env)

    assert result.returncode == 1, result.stderr
    assert f"都使用本机端口 {plain}，" in result.stderr


def test_target_ports_with_leading_zeros_are_the_same_target(multi, tmp_path):
    root, env = multi
    base = _tunnel_fields(tmp_path, "jump.invalid", "db.invalid")
    _config(root, "erp", **base, SSH_PORT="022", SSH_REMOTE_PORT="05432")
    _config(root, "crm", **base)

    result = _check_ports(root, env)

    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1"])
def test_direct_localhost_spellings_are_the_same_target(multi, tmp_path, host):
    root, env = multi
    _config(root, "erp", DB_HOST="127.0.0.1", DB_PORT="15432")
    _config(root, "crm", DB_HOST=host, DB_PORT="15432")
    assert _check_ports(root, env).returncode == 0
    _config(root, "erp", **_tunnel_fields(tmp_path, "jump.invalid", "db.invalid"))
    assert _check_ports(root, env).returncode == 1


def test_unparseable_other_database_is_skipped_silently(multi, tmp_path):
    root, env = multi
    broken = root / ".dbmeta" / "crm" / ".dbllm.env"
    broken.write_text("DB_HOST=127.0.0.1\nDB_PORT=6432\nnot a key value line\n")
    # 用采集脚本：它直接透出 stderr；查询脚本成功时会丢掉连库前的 stderr。
    result = _sh(DB_COLLECT, env)
    assert result.returncode == 0, result.stderr
    assert "PGDATABASE=erp_db" in _psql_log(env)
    assert "不是 KEY=VALUE" not in result.stderr and "crm" not in result.stderr


def test_port_check_leaves_current_database_settings_alone(multi, tmp_path):
    # 别的库独有的键（SSH_*、SCHEMAS 等）不能带进当前库。
    root, env = multi
    # erp 要有本机端点，端口检查才会去读其它库。
    _config(root, "erp", DB_HOST="127.0.0.1", DB_PORT="5432")
    _config(root, "crm", **_tunnel_fields(
        tmp_path, "jump-crm.invalid", "db-crm.invalid",
        SSH_PASSWORD="crm-ssh-pw", SSH_LOCAL_PORT="6000", SCHEMAS="crm_only",
    ))
    _config(root, "hr", DB_HOST="127.0.0.1", DB_PORT="5432", RO_DEFAULT_LIMIT="7")
    probe = (
        'set -euo pipefail; source "$1"; db_llm_resolve_db "$2" existing; '
        'db_llm_load_config "${DBS_META_DIR}/.dbllm.env"; db_llm_export_pg_env; '
        'printf "%s\\n" "$PGHOST" "$PGPORT" "$PGDATABASE" "$PGPASSWORD" '
        '"[$DBS_SSH_HOST]" "[$DBS_SSH_PASSWORD]" "[$DBS_SSH_KEY_FILE]" '
        '"$DBS_SSH_LOCAL_PORT" "[$DBS_SCHEMAS]" "$DBS_RO_DEFAULT_LIMIT"'
    )
    result = subprocess.run(
        ["bash", "-c", probe, "probe", str(CONFIG_SH), str(root)],
        env={**env, "DBLLM_DB": "erp"}, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "127.0.0.1", "5432", "erp_db", "erp-pw", "[]", "[]", "[]", "15432", "[]", "200",
    ]


def test_single_project_has_no_port_check(multi):
    root, env = multi
    shutil.rmtree(root / ".dbmeta")
    del env["DBLLM_DB"]
    _config(root, "", DB_PORT="15432")
    probe = (
        'set -euo pipefail; source "$1"; db_llm_resolve_db "$2" existing; '
        'db_llm_load_config "${DBS_META_DIR}/.dbllm.env"; db_llm_check_port_conflict'
    )
    result = subprocess.run(
        ["bash", "-c", probe, "probe", str(CONFIG_SH), str(root)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert (result.returncode, result.stderr) == (0, "")


# =============================================================================
# 整体：同一个项目里两个库各走完四种操作
# =============================================================================


def test_two_databases_complete_all_four_operations_without_overwriting(multi, tmp_path):
    root, env = _no_env_db(multi)
    check_env = dict(env)  # 假会话只给 SQL 校验用，查询走真的 ro-session.sh 加假 psql。
    _fake_session(tmp_path, check_env, "echo '{}|{integer}'\n")
    payload = tmp_path / "payload.json"

    def outputs(lib: str) -> dict:
        """该库的全部产物：配置与字典、供给产物、查询和校验结果。"""
        directories = {
            "meta": root / ".dbmeta" / lib,
            "query": root / "build" / "pg-query-ro" / lib,
            "check": root / "build" / "pg-sql-check" / lib,
        }
        return {
            f"{kind}/{path.relative_to(directory)}": path.read_bytes()
            for kind, directory in directories.items()
            for path in directory.rglob("*") if path.is_file()
        }

    def run_all(lib: str) -> dict:
        payload.write_text(json.dumps({
            "collect_version": 1, "requested_schemas": None,
            "schemas": [{
                "schema": "public", "views": [], "functions": [],
                "tables": [{"name": f"{lib}_orders", "columns": [{"name": "id", "type": "bigint"}]}],
            }],
        }))
        refused = {**env, "MOCK_STDERR": 'FATAL: role "llm_readonly" does not exist'}
        # 角色还没建，供给停在交给 DBA 这一步，退出 2。
        for script, script_env, args, code in (
            (READONLY_SETUP, refused, (), 2),
            (PG_DICT, {**env, "MOCK_STDOUT_FILE": str(payload)}, (), 0),
            (QUERY_RO, env, ("--sql", f"SELECT '{lib}'"), 0),
            (SQL_CHECK, check_env, ("--sql", f"SELECT '{lib}'"), 0),
        ):
            result = _sh(script, script_env, "--db", lib, *args)
            assert result.returncode == code, f"{script.name}: {result.stdout}{result.stderr}"
        return outputs(lib)

    erp = run_all("erp")
    crm = run_all("crm")

    assert outputs("erp") == erp
    for lib, files in (("erp", erp), ("crm", crm)):
        assert f"'{lib}-pw'".encode() in files["meta/db-readonly/setup.sql"]
        assert f"meta/public/tables/{lib}_orders.sql" in files
        assert any(name.startswith("query/") and name.endswith(".csv") for name in files)
        assert any(name.startswith("check/") and name.endswith(".json") for name in files)


# ── 共用脚本的修法、配置文件路径、不可列的 .dbmeta ─────────────────────────


@pytest.mark.parametrize("script,args", [
    (DB_COLLECT, ()), (RO_SESSION, ("--sql", "SELECT 1")), (RO_GENERATE, ()), (RO_VERIFY, ()),
], ids=lambda v: v.name if isinstance(v, Path) else "")
def test_shared_script_suggests_env_variable_when_database_is_missing(multi, script, args):
    _, env = multi
    del env["DBLLM_DB"]
    result = _sh(script, env, *args)
    assert "fix: 在命令前加 DBLLM_DB=<库名>" in result.stderr
    assert "--db" not in result.stderr


def test_entry_script_still_suggests_db_argument(multi):
    _, env = multi
    del env["DBLLM_DB"]
    result = _sh(QUERY_RO, env, "--sql", "SELECT 1")
    assert "fix: 加上 --db <库名>" in result.stderr


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("script,fields,before,after", [
    (DB_COLLECT, {"SSH_HOST": "jump.example.invalid"}, "fix: 在 ", " 填 SSH_REMOTE_HOST="),
    (DB_COLLECT, {"SSH_HOST": "jump.example.invalid", "SSH_REMOTE_HOST": "db.example.invalid",
                  "SSH_KEY_FILE": "$HOME/key"}, "cause: ", " 是被逐行解析的"),
    (RO_GENERATE, {"DB_PASSWORD": ""}, "problem: ", " 的 DB_PASSWORD 字段为空"),
    (RO_GENERATE, {"DB_PASSWORD": "a'b"}, "problem: ", " 中既存密码"),
], ids=["remote-host", "key-variable", "empty-password", "unsafe-password"])
def test_config_file_in_errors_names_selected_database(multi, script, fields, before, after, single):
    root, env = multi
    lib, shown = "erp", ".dbmeta/erp/.dbllm.env"
    if single:
        shutil.rmtree(root / ".dbmeta")
        (root / ".gitignore").write_text(".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\n")
        del env["DBLLM_DB"]
        lib, shown = "", ".dbllm.env"
    _config(root, lib, **fields)

    result = _sh(script, env)

    assert result.returncode == 1
    assert f"{before}{shown}{after}" in result.stderr


@pytest.mark.parametrize("db", [None, "erp", "new"])
def test_unlistable_dbmeta_is_reported_and_nothing_written(tmp_path: Path, db):
    if os.geteuid() == 0:
        pytest.skip("root 不受目录读权限限制，构造不出不可列的目录")
    _trace(tmp_path, "erp")
    meta = tmp_path / ".dbmeta"
    before = _snapshot(tmp_path)
    meta.chmod(0o311)
    try:
        values, err = _resolve(tmp_path, "allow-new", db=db)
    finally:
        meta.chmod(0o755)
    assert values["rc"] == "1"
    assert "problem: .dbmeta/ 无法列出内容" in err
    assert _snapshot(tmp_path) == before


def test_unlistable_dbmeta_with_root_config_is_still_single(tmp_path: Path):
    """根目录有配置就是单库，不用列目录也能判定，不能因此多一种报错。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录读权限限制，构造不出不可列的目录")
    _trace(tmp_path)
    meta = tmp_path / ".dbmeta"
    meta.chmod(0o311)
    try:
        values, err = _resolve(tmp_path)
    finally:
        meta.chmod(0o755)
    assert values["rc"] == "0", err
    assert values["alias"] == "" and values["rel"] == ".dbmeta"


def test_preflight_explains_symlinked_dbmeta(multi, tmp_path):
    root, env = multi
    real = tmp_path / "real-meta"
    (root / ".dbmeta").rename(real)
    (root / ".dbmeta").symlink_to(real)

    result = _sh(PREFLIGHT, env)

    checks = json.loads(result.stdout)["checks"]
    for check_id in ("gitignore_config", "gitignore_setup_sql", "gitignore_userlist_fragment"):
        assert checks[check_id]["status"] == "fail"
        assert ".dbmeta 是符号链接" in checks[check_id]["detail"]
        assert "换成真实目录" in checks[check_id]["detail"]


@pytest.mark.parametrize("single", [False, True])
def test_preflight_survives_unreadable_schema_dir(multi, single):
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制，构造不出无权限的子目录")
    root, env = multi
    meta = root / ".dbmeta" / "erp"
    if single:
        shutil.rmtree(root / ".dbmeta")
        _config(root, "")
        del env["DBLLM_DB"]
        meta = root / ".dbmeta"
    locked = meta / "public"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = _sh(PREFLIGHT, env)
    finally:
        locked.chmod(0o755)

    checks = json.loads(result.stdout)["checks"]
    assert checks["dbmeta_tree"]["status"] == "ok"
    assert "1 个 schema 目录" in checks["dbmeta_tree"]["detail"]


def test_preflight_survives_unlistable_database_dir(multi):
    if os.geteuid() == 0:
        pytest.skip("root 不受目录读权限限制，构造不出不可列的目录")
    root, env = multi
    library = root / ".dbmeta" / "erp"
    library.chmod(0o311)
    try:
        result = _sh(PREFLIGHT, env)
    finally:
        library.chmod(0o755)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["checks"]["dbmeta_tree"]["status"] == "skip"
