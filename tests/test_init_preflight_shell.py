"""Offline (zero-DB, zero-network) tests for pg-readonly-setup/scripts/preflight.sh.

Every test drives the real script against a throwaway consuming-project
layout in tmp_path and asserts on its stdout JSON and exit code. No real
Postgres, no mock psql needed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PREFLIGHT_SH = REPO_ROOT / "pg-readonly-setup" / "scripts" / "preflight.sh"

REAL_PASSWORD_MARKER = "z9REAL7SECRET1PASSWORD5MARKER3"


def _config_lines(**overrides: str | None) -> str:
    fields: dict[str, str | None] = {
        "SCHEMAS": "public",
        "DB_HOST": "CHANGE_ME",
        "DB_PORT": "5432",
        "DB_NAME": "CHANGE_ME",
        "DB_USER": "llm_readonly",
        "DB_PASSWORD": "CHANGE_ME",
    }
    fields.update(overrides)
    # A None override omits the line entirely — the T74 target shape for tunnel
    # mode, where DB_HOST/DB_PORT are derived rather than supplied.
    return "\n".join(f"{k}={v}" for k, v in fields.items() if v is not None) + "\n"


@pytest.fixture()
def project(tmp_path: Path):
    """A throwaway git-initialized consuming-project layout with a .gitignore
    that covers .dbmeta/db-readonly/ and .dbmeta/.dbllm.env. Returns (root, env)."""
    root = tmp_path / "project"
    root.mkdir()
    (root / ".dbmeta").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text(".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\n")

    env = dict(os.environ)
    env["CLAUDE_PROJECT_DIR"] = str(root)
    return root, env


def _run(env: dict, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(PREFLIGHT_SH)], env=env, capture_output=True, text=True, timeout=timeout
    )


def _write_config(root: Path, **overrides: str) -> None:
    (root / ".dbmeta" / ".dbllm.env").write_text(_config_lines(**overrides))


def _minimal_path_without(*omit: str) -> str:
    bin_dir = Path(
        subprocess.run(["mktemp", "-d"], capture_output=True, text=True, check=True).stdout.strip()
    )
    tools = [
        "bash", "sh", "git", "sed", "awk", "grep", "cut", "cat", "mkdir", "rm",
        "mv", "cp", "chmod", "mktemp", "tr", "head", "dirname", "basename",
        "find", "xargs", "readlink", "stat", "env", "printf", "python3", "wc",
        "psql",
    ]
    for tool in tools:
        if tool in omit:
            continue
        real = shutil.which(tool)
        if real:
            (bin_dir / tool).symlink_to(real)
    return str(bin_dir)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)


# =============================================================================
# 含密码文件已在 git 索引：.gitignore 规则对它无效，细节要给出移出索引的步骤
# =============================================================================


def test_staged_config_tells_how_to_unstage_and_command_works(project):
    root, env = project
    cfg = root / ".dbmeta" / ".dbllm.env"
    _write_config(root)
    _git(root, "add", "-f", ".dbmeta/.dbllm.env")
    # 暂存后又改过：不带 -f 的 git rm --cached 会被拒绝。
    _write_config(root, DB_NAME="appdb")
    modified = cfg.read_text()

    data = json.loads(_run(env).stdout)

    check = data["checks"]["gitignore_config"]
    assert check["status"] == "fail"
    assert "gitignore_config" in data["blockers"]
    assert data["stage"] == "gitignore"
    command = "git rm --cached -f .dbmeta/.dbllm.env"
    assert "已在 git 索引" in check["detail"]
    assert command in check["detail"]
    assert "ALTER ROLE" in check["detail"]
    assert "SSH_PASSWORD" in check["detail"]
    assert "auth_file" in check["detail"]
    assert "userlist.txt" in check["detail"]
    assert "加一行" not in check["detail"]

    _git(root, *command.split()[1:])

    assert _git(root, "ls-files").stdout == ""
    assert cfg.read_text() == modified


@pytest.mark.parametrize(
    "check_id,path",
    [
        ("gitignore_setup_sql", ".dbmeta/db-readonly/setup.sql"),
        ("gitignore_userlist_fragment", ".dbmeta/db-readonly/userlist-fragment.txt"),
    ],
)
def test_indexed_provision_artifact_tells_how_to_unstage(project, check_id, path):
    root, env = project
    (root / ".dbmeta" / "db-readonly").mkdir()
    (root / path).write_text("secret\n")
    _git(root, "add", "-f", path)

    data = json.loads(_run(env).stdout)

    check = data["checks"][check_id]
    assert check["status"] == "fail"
    assert check_id in data["blockers"]
    assert data["stage"] == "gitignore"
    assert "已在 git 索引" in check["detail"]
    assert f"git rm --cached -f {path}" in check["detail"]
    assert "ALTER ROLE" in check["detail"]
    assert "auth_file" in check["detail"]
    assert "userlist.txt" in check["detail"]
    assert "SSH_PASSWORD" not in check["detail"]


def test_missing_rule_detail_does_not_mention_git_rm(project):
    root, env = project
    (root / ".gitignore").write_text(".dbmeta/db-readonly/\n")
    _write_config(root)

    data = json.loads(_run(env).stdout)

    check = data["checks"]["gitignore_config"]
    assert check["status"] == "fail"
    assert "未被 .gitignore 覆盖" in check["detail"]
    assert "git rm --cached" not in check["detail"]


def test_missing_rule_and_indexed_gives_both_steps_in_order(project):
    root, env = project
    (root / ".gitignore").write_text(".dbmeta/db-readonly/\n")
    _write_config(root)
    _git(root, "add", ".dbmeta/.dbllm.env")

    data = json.loads(_run(env).stdout)

    detail = data["checks"]["gitignore_config"]["detail"]
    assert "在 .gitignore 加一行 .dbmeta/.dbllm.env" in detail
    assert detail.index("加一行") < detail.index("git rm --cached -f .dbmeta/.dbllm.env")


def test_only_reserved_dir_in_dbmeta_still_needs_collect(project):
    root, env = project
    _write_config(
        root, DB_HOST="127.0.0.1", DB_NAME="appdb", DB_PASSWORD="alreadyGeneratedRealPassword123"
    )
    (root / ".dbmeta" / "db-readonly").mkdir()

    data = json.loads(_run(env).stdout)

    assert data["checks"]["dbmeta_tree"]["status"] == "skip"
    assert data["stage"] == "collect"


# =============================================================================
# Fresh repo
# =============================================================================


def test_fresh_repo_exit0_stage_config_no_blockers(project):
    root, env = project

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["stage"] == "config"
    assert data["blockers"] == []
    assert data["checks"]["config_file"]["status"] == "skip"
    assert data["checks"]["git_repo"]["status"] == "ok"
    assert data["checks"]["gitignore_setup_sql"]["status"] == "ok"
    assert data["checks"]["gitignore_config"]["status"] == "ok"


def test_output_is_a_single_valid_json_object(project):
    root, env = project

    result = _run(env)

    data = json.loads(result.stdout)
    assert isinstance(data, dict)
    assert set(data.keys()) == {"checks", "stage", "blockers"}


# =============================================================================
# Dependency missing
# =============================================================================


def test_missing_psql_still_exit0_one_pass_full_picture(project):
    root, env = project
    env = dict(env)
    env["PATH"] = _minimal_path_without("psql")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["dep_psql"]["status"] == "fail"
    assert "dep_psql" in data["blockers"]
    assert data["stage"] == "deps"
    assert data["checks"]["dep_python3"]["status"] == "ok"
    assert data["checks"]["git_repo"]["status"] == "ok"
    assert data["checks"]["config_file"]["status"] == "skip"


def test_missing_python3_still_exit0(project):
    root, env = project
    env = dict(env)
    env["PATH"] = _minimal_path_without("python3")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["dep_python3"]["status"] == "fail"
    assert "dep_python3" in data["blockers"]
    assert data["stage"] == "deps"


# =============================================================================
# Non-git repo
# =============================================================================


def test_non_git_repo_fails_and_blocks(tmp_path: Path):
    root = tmp_path / "not_a_repo"
    root.mkdir()
    env = dict(os.environ)
    env["CLAUDE_PROJECT_DIR"] = str(root)

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["git_repo"]["status"] == "fail"
    assert "git_repo" in data["blockers"]
    assert data["stage"] == "gitignore"


# =============================================================================
# Config file with placeholder fields -> stage config
# =============================================================================


def test_config_with_placeholders_stage_config(project):
    root, env = project
    _write_config(root)  # defaults have CHANGE_ME for host/db/password

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["config_file"]["status"] == "ok"
    assert data["checks"]["config_fields"]["status"] == "ok"
    assert "host=placeholder" in data["checks"]["config_fields"]["detail"]
    assert "password=placeholder" in data["checks"]["config_fields"]["detail"]
    assert data["stage"] == "config"


# =============================================================================
# setup.sql in-flight
# =============================================================================


def test_setup_sql_inflight_detected_stage_provision(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="127.0.0.1",
        DB_PORT="5432",
        DB_NAME="appdb",
        DB_PASSWORD="alreadyGeneratedRealPassword123",
    )
    build_dir = root / ".dbmeta" / "db-readonly"
    build_dir.mkdir(parents=True)
    (build_dir / "setup.sql").write_text("-- placeholder setup.sql\n")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["setup_sql_inflight"]["status"] == "ok"
    assert data["stage"] == "provision"


def test_setup_sql_absent_reports_skip(project):
    root, env = project
    _write_config(root)

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["checks"]["setup_sql_inflight"]["status"] == "skip"


# =============================================================================
# Password zero-leak + three-state
# =============================================================================


def test_password_never_leaks_and_reports_set(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="127.0.0.1",
        DB_PORT="5432",
        DB_NAME="appdb",
        DB_PASSWORD=REAL_PASSWORD_MARKER,
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert REAL_PASSWORD_MARKER not in result.stdout
    assert REAL_PASSWORD_MARKER not in result.stderr
    data = json.loads(result.stdout)
    assert "password=set" in data["checks"]["config_fields"]["detail"]
    for check in data["checks"].values():
        assert REAL_PASSWORD_MARKER not in check["detail"]


def test_placeholder_password_reports_placeholder_state(project):
    root, env = project
    _write_config(root, DB_HOST="127.0.0.1", DB_PORT="5432", DB_NAME="appdb")

    result = _run(env)

    data = json.loads(result.stdout)
    assert "password=placeholder" in data["checks"]["config_fields"]["detail"]
    assert data["stage"] == "provision"


def test_real_conn_placeholder_password_no_setup_sql_stage_provision(project):
    root, env = project
    _write_config(root, DB_HOST="127.0.0.1", DB_PORT="5432", DB_NAME="appdb")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["stage"] == "provision"
    assert data["blockers"] == []
    assert "password=placeholder" in data["checks"]["config_fields"]["detail"]


def test_empty_password_stage_config(project):
    root, env = project
    _write_config(root, DB_HOST="127.0.0.1", DB_PORT="5432", DB_NAME="appdb", DB_PASSWORD="")

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["stage"] == "config"


def test_stale_setup_sql_detail_mentions_older_than_config(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="127.0.0.1",
        DB_PORT="5432",
        DB_NAME="appdb",
        DB_PASSWORD="alreadyGeneratedRealPassword123",
    )
    config_path = root / ".dbmeta" / ".dbllm.env"
    build_dir = root / ".dbmeta" / "db-readonly"
    build_dir.mkdir(parents=True)
    setup_sql_path = build_dir / "setup.sql"
    setup_sql_path.write_text("-- placeholder setup.sql\n")

    # Explicitly spread mtimes >=2s apart: filesystem timestamp granularity
    # (often 1s) means sequential creation alone can yield equal mtimes,
    # which would make the `-ot` comparison silently false. os.utime pins
    # both times unambiguously instead of depending on wall-clock creation
    # order.
    now = __import__("time").time()
    os.utime(setup_sql_path, (now - 10, now - 10))
    os.utime(config_path, (now, now))

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["setup_sql_inflight"]["status"] == "ok"
    assert "早于当前配置" in data["checks"]["setup_sql_inflight"]["detail"]
    assert data["stage"] == "provision"


def test_absent_config_reports_skip_not_fail(project):
    root, env = project
    # Config file not created at all.

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["checks"]["config_file"]["status"] == "skip"
    assert data["blockers"] == []
    assert data["stage"] == "config"


# =============================================================================
# gitignore predicate agreement (preflight and ro-generate use same check)
# =============================================================================


def test_gitignore_predicate_agrees_with_ro_generate_same_fixture(project):
    root, env = project
    (root / ".gitignore").write_text(".dbmeta/db-readonly/\n")  # config NOT covered
    _write_config(root)

    pf_result = _run(env)
    pf_data = json.loads(pf_result.stdout)
    assert pf_data["checks"]["gitignore_config"]["status"] == "fail"
    assert "gitignore_config" in pf_data["blockers"]

    ro_generate_env = dict(env)
    rog_result = subprocess.run(
        [str(REPO_ROOT / "db-llm-shared" / "ro-generate.sh")],
        env=ro_generate_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rog_result.returncode != 0


def test_gitignore_predicate_agrees_when_covered(project):
    root, env = project
    _write_config(root)

    pf_result = _run(env)
    pf_data = json.loads(pf_result.stdout)
    assert pf_data["checks"]["gitignore_config"]["status"] == "ok"
    assert pf_data["checks"]["gitignore_setup_sql"]["status"] == "ok"

    rog_result = subprocess.run(
        [str(REPO_ROOT / "db-llm-shared" / "ro-generate.sh")],
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rog_result.returncode == 0, rog_result.stderr


# =============================================================================
# A2: wizard-created config file undergoes ro-generate password replacement
# =============================================================================


def test_a2_wizard_precreated_config_replaced_by_ro_generate(project):
    """The init wizard copies the template as .dbllm.env with CHANGE_ME
    password. After the user fills in host/port/db, ro-generate.sh's REPLACE
    branch must replace the password in-place."""
    root, env = project
    _write_config(
        root,
        DB_HOST="10.0.0.42",
        DB_PORT="5433",
        DB_NAME="appdb_prod",
        DB_USER="llm_readonly",
        DB_PASSWORD="CHANGE_ME",
    )
    config = root / ".dbmeta" / ".dbllm.env"

    result = subprocess.run(
        [str(REPO_ROOT / "db-llm-shared" / "ro-generate.sh")],
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "已替换" in result.stderr

    fields: dict[str, str] = {}
    for line in config.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            fields[k] = v

    assert fields["DB_HOST"] == "10.0.0.42"
    assert fields["DB_PORT"] == "5433"
    assert fields["DB_NAME"] == "appdb_prod"
    assert fields["DB_USER"] == "llm_readonly"
    assert fields["DB_PASSWORD"] != "CHANGE_ME"
    assert len(fields["DB_PASSWORD"]) >= 32
    assert fields["DB_PASSWORD"].isalnum()


# =============================================================================
# Zero-connection sanity
# =============================================================================


def test_runs_to_completion_quickly_no_hang(project):
    root, env = project
    result = _run(env, timeout=10)
    assert result.returncode == 0, result.stderr


# =============================================================================
# SSH tunnel preflight checks (REQ-IN-7): ssh_fields + dep_sshpass
# =============================================================================


def test_tunnel_not_configured_ssh_checks_skip_stage_unaffected(project):
    root, env = project
    _write_config(
        root, DB_HOST="127.0.0.1", DB_PORT="5432", DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890"
    )  # no SSH_* keys at all

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["ssh_fields"]["status"] == "skip"
    assert data["checks"]["dep_sshpass"]["status"] == "skip"
    assert "ssh_fields" not in data["blockers"]
    assert "dep_sshpass" not in data["blockers"]
    # tunnel disabled must not perturb the otherwise-fully-configured stage
    # (no .dbmeta/ schema dirs yet -> collect, same as without SSH_* at all).
    assert data["stage"] == "collect"


def test_password_mode_missing_sshpass_fails_blocking_stage_deps(project):
    root, env = project
    env = dict(env)
    env["PATH"] = _minimal_path_without("sshpass")
    _write_config(
        root,
        DB_HOST="localhost",
        DB_PORT="15432",
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        SSH_PASSWORD="jumppw",
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["dep_sshpass"]["status"] == "fail"
    assert "dep_sshpass" in data["blockers"]
    assert data["stage"] == "deps"
    # ssh_fields itself is otherwise fully consistent (fail is dep_sshpass's job).
    assert data["checks"]["ssh_fields"]["status"] == "ok"


def test_cert_mode_missing_sshpass_is_skip_not_blocking(project):
    root, env = project
    key_file = root / "id_rsa"
    key_file.write_text("fake-key-contents\n")
    env = dict(env)
    env["PATH"] = _minimal_path_without("sshpass")
    _write_config(
        root,
        DB_HOST="localhost",
        DB_PORT="15432",
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        SSH_KEY_FILE=str(key_file),
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["dep_sshpass"]["status"] == "skip"
    assert "dep_sshpass" not in data["blockers"]
    assert data["checks"]["ssh_fields"]["status"] == "ok"
    assert data["stage"] == "collect"


def test_tunnel_enabled_no_auth_blocks_stage_config(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="localhost",
        DB_PORT="15432",
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        # neither SSH_KEY_FILE nor SSH_PASSWORD set
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["checks"]["ssh_fields"]["status"] == "fail"
    assert "ssh_auth=absent" in data["checks"]["ssh_fields"]["detail"]
    assert "ssh_fields" in data["blockers"]
    assert data["stage"] == "config"
    # not password mode -> dep_sshpass is not the blocker here.
    assert data["checks"]["dep_sshpass"]["status"] == "skip"


def test_tunnel_enabled_missing_remote_host_blocks_stage_config(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="localhost",
        DB_PORT="15432",
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_PASSWORD="jumppw",
        # SSH_REMOTE_HOST omitted
    )

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["checks"]["ssh_fields"]["status"] == "fail"
    assert "ssh_fields" in data["blockers"]
    assert data["stage"] == "config"


def test_tunnel_enabled_stale_db_host_and_port_are_not_blockers(project):
    """T74: preflight used to mirror config.sh's two cross-field validations
    (DB_HOST must be loopback, DB_PORT must equal SSH_LOCAL_PORT). Both fields
    are now derived from the tunnel and never read, so an existing project
    carrying stale values must not be blocked — otherwise preflight would stop
    a configuration config.sh itself is happy to run."""
    root, env = project
    _write_config(
        root,
        DB_HOST="10.0.0.5",   # not loopback
        DB_PORT="5432",       # disagrees with SSH_LOCAL_PORT
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        SSH_PASSWORD="jumppw",
    )

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["checks"]["ssh_fields"]["status"] == "ok"
    assert "host_port_consistent" not in data["checks"]["ssh_fields"]["detail"]
    assert "ssh_fields" not in data["blockers"]
    assert data["stage"] != "config"


def test_tunnel_enabled_without_db_host_or_port_advances_past_config(project):
    """The target shape: tunnel mode need not carry DB_HOST/DB_PORT at all.
    Requiring them to be `set` would strand such a project at stage=config."""
    root, env = project
    _write_config(
        root,
        DB_HOST=None,
        DB_PORT=None,
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        SSH_PASSWORD="jumppw",
    )

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["stage"] != "config", data["checks"]
    assert "ssh_fields" not in data["blockers"]


def test_direct_mode_without_db_host_or_port_stays_at_config(project):
    """The other half of the branch: with no tunnel there is nothing to derive
    from, so the address fields still gate stage=config."""
    root, env = project
    _write_config(
        root,
        DB_HOST=None,
        DB_PORT=None,
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
    )

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["stage"] == "config"


def test_absent_config_ssh_checks_skip(project):
    root, env = project
    # .dbllm.env not created at all.

    result = _run(env)

    data = json.loads(result.stdout)
    assert data["checks"]["ssh_fields"]["status"] == "skip"
    assert data["checks"]["dep_sshpass"]["status"] == "skip"


def test_ssh_password_never_leaks(project):
    root, env = project
    _write_config(
        root,
        DB_HOST="localhost",
        DB_PORT="15432",
        DB_NAME="appdb",
        DB_PASSWORD="realpassword1234567890",
        SSH_HOST="jump.example.com",
        SSH_REMOTE_HOST="10.0.0.5",
        SSH_PASSWORD=REAL_PASSWORD_MARKER,
    )

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert REAL_PASSWORD_MARKER not in result.stdout
    assert REAL_PASSWORD_MARKER not in result.stderr
    data = json.loads(result.stdout)
    for check in data["checks"].values():
        assert REAL_PASSWORD_MARKER not in check["detail"]


def test_unparseable_config_names_the_key_and_allowed_values(project):
    root, env = project
    _write_config(root, DB_HOST="db.invalid", DB_NAME="appdb", COLLECT_PARTITIONS="yes")

    data = json.loads(_run(env).stdout)

    check = data["checks"]["config_fields"]
    assert check["status"] == "fail"
    assert check["detail"] == "配置文件解析失败：COLLECT_PARTITIONS 只接受 true 或 false"
    assert data["stage"] == "config"


# =============================================================================
# 多库（REQ-IN-8 / REQ-IN-9）
# =============================================================================


_NEW_RULES = ".dbmeta/**/.dbllm.env\n.dbmeta/**/db-readonly/\n"


def _write_db(root: Path, lib: str, **overrides: str) -> None:
    directory = root / ".dbmeta" / lib
    directory.mkdir(parents=True, exist_ok=True)
    fields = {"DB_HOST": "db.internal.invalid", "DB_NAME": "app", "DB_PASSWORD": "pw", **overrides}
    config = directory / ".dbllm.env"
    config.write_text(_config_lines(**fields))
    config.chmod(0o600)


@pytest.fixture()
def multi_project(project, tmp_path):
    """有 erp、crm 两个库、忽略规则正确的项目。"""
    root, env = project
    env.pop("DBLLM_DB", None)
    # 开发机的全局忽略规则（如 *.env）会让忽略检查总是通过。
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    (root / ".gitignore").write_text(_NEW_RULES)
    _write_db(root, "erp")
    _write_db(root, "crm")
    return root, env


def _preflight(env: dict, *args: str) -> dict:
    result = subprocess.run(
        [str(PREFLIGHT_SH), *args], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_PATH_CHECKS = (
    "gitignore_setup_sql", "gitignore_userlist_fragment", "gitignore_config", "config_file",
    "config_fields", "ssh_fields", "dep_sshpass", "dbmeta_tree", "setup_sql_inflight",
)


def _assert_db_select_failed(data: dict, stage: str = "config") -> str:
    assert data["checks"]["db_select"]["status"] == "fail"
    assert "db_select" in data["blockers"]
    assert data["stage"] == stage
    for check in _PATH_CHECKS:
        assert data["checks"][check]["status"] == "skip", check
    assert "port_conflict" not in data["checks"]
    return data["checks"]["db_select"]["detail"]


def test_multi_without_database_name_reports_db_select(multi_project):
    root, env = multi_project

    detail = _assert_db_select_failed(_preflight(env))

    assert "没有指定数据库" in detail and "crm, erp" in detail


@pytest.mark.parametrize("args,env_db,reason", [
    (("--db",), "crm", "--db 后面没有库名"),
    (("--db", ""), "crm", "--db 后面没有库名"),
    (("--db", "../x"), None, "库名不合法（来自 --db）"),
    ((), "ERP", "库名不合法（来自 DBLLM_DB）"),
])
def test_bad_db_value_is_a_db_select_failure(multi_project, args, env_db, reason):
    root, env = multi_project
    if env_db:
        env["DBLLM_DB"] = env_db

    detail = _assert_db_select_failed(_preflight(env, *args))

    assert reason in detail


@pytest.mark.parametrize("args,env_db,reason", [
    (("--db", "erp"), None, "不能指定库名 erp（来自 --db）"),
    ((), "erp", "不能指定库名 erp（来自 DBLLM_DB）"),
])
def test_single_project_with_database_name_is_a_db_select_failure(project, args, env_db, reason):
    root, env = project
    env.pop("DBLLM_DB", None)
    if env_db:
        env["DBLLM_DB"] = env_db
    _write_config(root)

    detail = _assert_db_select_failed(_preflight(env, *args))

    assert reason in detail
    assert not (root / ".dbmeta" / "erp").exists()


def test_mixed_layout_is_a_db_select_failure(multi_project):
    root, env = multi_project
    _write_config(root)

    detail = _assert_db_select_failed(_preflight(env, "--db", "erp"))

    assert "根目录和子目录 crm, erp 都有配置" in detail


def test_unknown_argument_still_exits_1(multi_project):
    _root, env = multi_project
    result = subprocess.run(
        [str(PREFLIGHT_SH), "--bd", "erp"], env=env, capture_output=True, text=True, timeout=30
    )
    assert (result.returncode, result.stdout) == (1, "")


def test_non_git_with_db_select_failure_stays_at_gitignore(multi_project):
    root, env = multi_project
    shutil.rmtree(root / ".git")

    data = _preflight(env)

    _assert_db_select_failed(data, stage="gitignore")
    assert data["checks"]["git_repo"]["status"] == "fail"


def test_missing_python3_with_db_select_failure_outputs_full_json(multi_project):
    _root, env = multi_project
    env["PATH"] = _minimal_path_without("python3")

    data = _preflight(env)

    _assert_db_select_failed(data, stage="deps")
    assert data["checks"]["dep_python3"]["status"] == "fail"


def test_multi_selected_database_reports_name_and_passes(multi_project):
    root, env = multi_project

    data = _preflight(env, "--db", "erp")

    assert data["checks"]["db_select"] == {"status": "ok", "detail": "已选库 erp"}
    assert data["checks"]["port_conflict"]["status"] == "ok"
    assert data["checks"]["config_file"]["detail"] == f"{root}/.dbmeta/erp/.dbllm.env 已存在"
    assert data["blockers"] == []
    assert data["stage"] == "collect"


def test_multi_dictionary_check_reads_selected_database(multi_project):
    root, env = multi_project
    (root / ".dbmeta" / "erp" / "public").mkdir()

    erp = _preflight(env, "--db", "erp")
    crm = _preflight(env, "--db", "crm")

    assert erp["checks"]["dbmeta_tree"]["status"] == "ok"
    assert crm["checks"]["dbmeta_tree"]["status"] == "skip"


def test_new_database_passes_and_creates_nothing(multi_project):
    root, env = multi_project

    data = _preflight(env, "--db", "hr")

    assert data["checks"]["db_select"]["status"] == "ok"
    assert data["checks"]["config_file"]["status"] == "skip"
    assert "port_conflict" not in data["checks"]
    assert data["stage"] == "config"
    assert not (root / ".dbmeta" / "hr").exists()


def test_single_project_has_no_multi_database_checks(project):
    root, env = project
    env.pop("DBLLM_DB", None)
    _write_config(root)

    data = _preflight(env)

    assert "db_select" not in data["checks"]
    assert "port_conflict" not in data["checks"]


def test_multi_port_conflict_blocks_at_config_without_hosts(multi_project, tmp_path):
    root, env = multi_project
    key = tmp_path / "key"
    key.write_text("x\n")
    for lib in ("erp", "crm"):
        _write_db(
            root, lib, SSH_HOST=f"jump-{lib}.invalid", SSH_REMOTE_HOST=f"db-{lib}.invalid",
            SSH_KEY_FILE=str(key),
        )

    data = _preflight(env, "--db", "erp")

    check = data["checks"]["port_conflict"]
    assert check["status"] == "fail"
    assert "erp 和 crm 都使用本机端口 15432" in check["detail"]
    assert "crm=15432" in check["detail"]
    assert "jump-" not in check["detail"] and "db-" not in check["detail"]
    assert "port_conflict" in data["blockers"]
    assert data["stage"] == "config"


_GITIGNORE_CHECKS = ("gitignore_setup_sql", "gitignore_userlist_fragment", "gitignore_config")


def test_multi_old_ignore_rules_fail_with_actual_paths_and_new_rules(multi_project):
    root, env = multi_project
    (root / ".gitignore").write_text(".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\n")

    data = _preflight(env, "--db", "erp")

    assert data["stage"] == "gitignore"
    for check in _GITIGNORE_CHECKS:
        assert data["checks"][check]["status"] == "fail"
        detail = data["checks"][check]["detail"]
        assert ".dbmeta/erp/" in detail
        rule = ".dbmeta/**/.dbllm.env" if check == "gitignore_config" else ".dbmeta/**/db-readonly/"
        assert f"在 {root}/.gitignore 加一行 {rule}" in detail


def test_multi_missing_rule_and_indexed_gives_wildcard_rule(multi_project):
    root, env = multi_project
    (root / ".gitignore").write_text("")
    (root / ".dbmeta" / "erp" / "db-readonly").mkdir()
    (root / ".dbmeta" / "erp" / "db-readonly" / "setup.sql").write_text("secret\n")
    _git(root, "add", "-f", ".dbmeta/erp")

    checks = _preflight(env, "--db", "erp")["checks"]

    for check, rule, path in (
        ("gitignore_config", ".dbmeta/**/.dbllm.env", ".dbmeta/erp/.dbllm.env"),
        ("gitignore_setup_sql", ".dbmeta/**/db-readonly/", ".dbmeta/erp/db-readonly/setup.sql"),
    ):
        detail = checks[check]["detail"]
        assert f"先在 {root}/.gitignore 加一行 {rule}；再处理索引" in detail
        assert f"git rm --cached -f {path}" in detail


# --- 配置文件权限 ---------------------------------------------------------------


@pytest.mark.parametrize("mode,warned", [
    (0o644, True), (0o640, True), (0o604, True), (0o600, False), (0o400, False),
])
def test_config_readable_by_others_is_pointed_out(project, mode, warned):
    root, env = project
    _write_config(root)
    config = root / ".dbmeta" / ".dbllm.env"
    config.chmod(mode)

    check = _preflight(env)["checks"]["config_file"]

    # 只提示，不阻断：文件能用，只是同机其他用户也能读到密码。
    assert check["status"] == "ok"
    assert (f"chmod 600 {config}" in check["detail"]) is warned


# --- .dbmeta/ 被整目录忽略 ------------------------------------------------------


@pytest.mark.parametrize("rule", [".dbmeta/", ".dbmeta", "/.dbmeta/", ".dbmeta/*", ".dbmeta/**"])
def test_whole_directory_ignored_is_reported_without_blocking(project, rule):
    root, env = project
    (root / ".gitignore").write_text(f"build/\n{rule}\n")

    data = json.loads(_run(env).stdout)

    check = data["checks"]["gitignore_config"]
    assert check["status"] == "ok"
    assert data["blockers"] == []
    assert data["stage"] != "gitignore"
    assert "数据字典" in check["detail"] and ".dbmeta/.dbllm.env.example" in check["detail"]
    assert f".gitignore:2 的 {rule}" in check["detail"]
    assert "换成 .dbmeta/.dbllm.env 和 .dbmeta/db-readonly/ 两条" in check["detail"]


def test_whole_directory_fix_from_the_detail_works(project):
    root, env = project
    (root / ".gitignore").write_text(".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\n")
    _write_config(root)
    (root / ".dbmeta" / ".dbllm.env.example").write_text("DB_HOST=CHANGE_ME\n")
    (root / ".dbmeta" / "README.md").write_text("x\n")

    detail = json.loads(_run(env).stdout)["checks"]["gitignore_config"]["detail"]

    assert detail == ".dbmeta/.dbllm.env 已被 .gitignore 覆盖"
    _git(root, "add", ".dbmeta")
    assert _git(root, "ls-files", ".dbmeta").stdout.split() == [
        ".dbmeta/.dbllm.env.example", ".dbmeta/README.md",
    ]


def test_only_the_example_ignored_gives_an_exception_rule_that_works(project):
    root, env = project
    ignore = root / ".gitignore"
    ignore.write_text(".dbmeta/db-readonly/\n*.env*\n")
    (root / ".dbmeta" / ".dbllm.env.example").write_text("DB_HOST=CHANGE_ME\n")

    check = json.loads(_run(env).stdout)["checks"]["gitignore_config"]

    assert check["status"] == "ok"
    assert "加一行 !.dbmeta/.dbllm.env.example" in check["detail"]
    ignore.write_text(ignore.read_text() + "!.dbmeta/.dbllm.env.example\n")
    detail = json.loads(_run(env).stdout)["checks"]["gitignore_config"]["detail"]
    assert detail == ".dbmeta/.dbllm.env 已被 .gitignore 覆盖"


def test_tracked_example_needs_no_exception_rule(project):
    root, env = project
    (root / ".gitignore").write_text(".dbmeta/db-readonly/\n*.env*\n")
    (root / ".dbmeta" / ".dbllm.env.example").write_text("DB_HOST=CHANGE_ME\n")
    _git(root, "add", "-f", ".dbmeta/.dbllm.env.example")

    detail = json.loads(_run(env).stdout)["checks"]["gitignore_config"]["detail"]

    assert detail == ".dbmeta/.dbllm.env 已被 .gitignore 覆盖"


@pytest.mark.parametrize("rule", [".dbmeta/", ".dbmeta/erp/"])
def test_multi_whole_directory_ignored_gives_wildcard_rules(multi_project, rule):
    root, env = multi_project
    (root / ".gitignore").write_text(f"{rule}\n")

    data = _preflight(env, "--db", "erp")

    detail = data["checks"]["gitignore_config"]["detail"]
    assert data["checks"]["gitignore_config"]["status"] == "ok"
    assert f".gitignore:1 的 {rule}" in detail
    assert "换成 .dbmeta/**/.dbllm.env 和 .dbmeta/**/db-readonly/ 两条" in detail
