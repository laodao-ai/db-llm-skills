"""项目根的判定：只认 CLAUDE_PROJECT_DIR、git 仓库和当前目录，不认继承来的 ROOT_DIR。

ROOT_DIR 是常见的变量名，Makefile 和 CI 常会导出它。脚本若采用它，在项目 B 里查询会静默用到
项目 A 的配置和数据库。用假 psql，不连任何数据库。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SHARED = REPO_ROOT / "db-llm-shared"
PREFLIGHT = REPO_ROOT / "pg-readonly-setup" / "scripts" / "preflight.sh"
RO_GENERATE = SHARED / "ro-generate.sh"

# 记下每次连接的库名。退出 0，输出一行数据。
MOCK_PSQL = """#!/bin/bash
echo "${PGDATABASE-}" >> "${MOCK_LOG}"
printf 'col\\n1\\n'
"""

SQL = ("--sql", "SELECT 1")
CONNECTING = [
    pytest.param(REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh", (), id="pg-dict"),
    pytest.param(REPO_ROOT / "pg-query-ro" / "scripts" / "pg-query-ro.sh", SQL, id="pg-query-ro"),
    pytest.param(REPO_ROOT / "pg-sql-check" / "scripts" / "pg-sql-check.sh", SQL, id="pg-sql-check"),
    pytest.param(
        REPO_ROOT / "pg-readonly-setup" / "scripts" / "readonly-setup.sh", (), id="readonly-setup"
    ),
    pytest.param(SHARED / "db-collect.sh", (), id="db-collect"),
    pytest.param(SHARED / "ro-session.sh", SQL, id="ro-session"),
    pytest.param(SHARED / "ro-verify.sh", (), id="ro-verify"),
]


def _project(path: Path, name: str) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".gitignore").write_text(".dbmeta/.dbllm.env\n.dbmeta/db-readonly/\nbuild/\n")
    (path / ".dbmeta").mkdir()
    (path / ".dbmeta" / ".dbllm.env").write_text(
        f"DB_HOST=127.0.0.1\nDB_PORT=6432\nDB_NAME={name}_db\n"
        f"DB_USER=llm_readonly\nDB_PASSWORD={name}-pw\n"
    )
    return path


def _files(root: Path) -> dict:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*")) if p.is_file() and ".git" not in p.relative_to(root).parts
    }


@pytest.fixture()
def projects(tmp_path: Path):
    """当前所在的项目 here，与 ROOT_DIR 指向的另一个项目 other。返回 (here, other, env)。"""
    here = _project(tmp_path / "here", "here")
    other = _project(tmp_path / "other", "other")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("psql", MOCK_PSQL), ("pg_isready", "#!/bin/bash\nexit 0\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "DBLLM_DB")}
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}", MOCK_LOG=str(tmp_path / "psql.log"), ROOT_DIR=str(other)
    )
    return here, other, env


def _run(script: Path, env: dict, cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )


@pytest.mark.parametrize("script,args", CONNECTING)
def test_connects_to_the_project_it_runs_in(projects, script, args):
    here, other, env = projects
    before = _files(other)

    result = _run(script, env, here, *args)

    connected = set(Path(env["MOCK_LOG"]).read_text().split())
    assert connected == {"here_db"}, result.stdout + result.stderr
    assert _files(other) == before


def test_generate_writes_into_the_project_it_runs_in(projects):
    here, other, env = projects
    before = _files(other)

    result = _run(RO_GENERATE, env, here)

    assert result.returncode == 0, result.stderr
    assert "'here-pw'" in (here / ".dbmeta" / "db-readonly" / "setup.sql").read_text()
    assert _files(other) == before


def test_preflight_checks_the_project_it_runs_in(projects):
    here, _other, env = projects
    (here / ".dbmeta" / ".dbllm.env").unlink()

    result = _run(PREFLIGHT, env, here)

    # other 有配置，here 没有：报告缺配置才说明检查的是 here。
    assert json.loads(result.stdout)["checks"]["config_file"]["status"] != "ok"


def test_claude_project_dir_still_selects_the_project(projects):
    here, other, env = projects
    env["CLAUDE_PROJECT_DIR"] = str(other)
    env["ROOT_DIR"] = str(here)

    _run(SHARED / "ro-session.sh", env, here, *SQL)

    assert Path(env["MOCK_LOG"]).read_text().split() == ["other_db"]
