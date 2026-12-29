"""多库项目的字典生成与库清单（change multi-database-support，Task 3）。

用假的 psql 返回预置的采集结果，跑 pg-dict.sh。不连任何数据库。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_DICT = REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh"

# 返回 FAKE_PAYLOAD 指向的采集结果；FAKE_PSQL_FAIL 非空时模拟采集失败。
FAKE_PSQL = """#!/bin/bash
[[ -z "${FAKE_PSQL_FAIL:-}" ]] || { echo "psql: error: boom" >&2; exit 2; }
cat "${FAKE_PAYLOAD}"
"""


def _table(name: str) -> dict:
    return {"name": name, "columns": [{"name": "id", "type": "bigint"}]}


def _schema(name: str, *tables: str) -> dict:
    return {"schema": name, "tables": [_table(t) for t in tables], "views": [], "functions": []}


@pytest.fixture(autouse=True)
def _clean_dbllm_env(monkeypatch):
    monkeypatch.delenv("DBLLM_DB", raising=False)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    """空的 git 项目，忽略规则是多库形式。"""
    path = tmp_path / "multi project"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".gitignore").write_text(".dbmeta/**/.dbllm.env\n.dbmeta/**/db-readonly/\n")
    return path


def _configure(root: Path, lib: str) -> None:
    directory = root / ".dbmeta" / lib
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".dbllm.env").write_text(
        f"DB_HOST=127.0.0.1\nDB_PORT=6432\nDB_NAME={lib or 'solo'}_db\n"
        "DB_USER=llm_readonly\nDB_PASSWORD=pw\n"
    )


def _pg_dict(root: Path, *args: str, schemas=(), fail: bool = False, payload=None,
             **top_level) -> subprocess.CompletedProcess:
    work = root.parent
    bin_dir = work / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("psql", FAKE_PSQL), ("pg_isready", "#!/bin/bash\nexit 0\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    doc = {"collect_version": 1, "requested_schemas": None, "schemas": list(schemas), **top_level}
    payload_file = work / "payload.json"
    payload_file.write_text(json.dumps(doc) if payload is None else payload)
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        CLAUDE_PROJECT_DIR=str(root),
        FAKE_PAYLOAD=str(payload_file),
        FAKE_PSQL_FAIL="1" if fail else "",
    )
    return subprocess.run(
        ["bash", str(PG_DICT), *args], cwd=root, env=env,
        capture_output=True, text=True, timeout=60,
    )


def _ok(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _tree(directory: Path) -> dict:
    return {
        str(p.relative_to(directory)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(directory.rglob("*")) if p.is_file()
    }


def test_generated_files_point_at_selected_database(root):
    _configure(root, "erp")
    _ok(_pg_dict(
        root, "--db", "erp", schemas=[_schema("public", "events", "bad-name")],
        collect_partitions=False,
        skipped_partitions=[{"schema": "public", "table": "events", "count": 3}],
    ))
    erp = root / ".dbmeta" / "erp"
    note = (erp / "public" / "tables" / "events.sql").read_text()
    assert ".dbmeta/erp/.dbllm.env" in note and "/pg-dict --db erp" in note
    assert "删除后重跑 /pg-dict --db erp。" in (erp / "_gaps.md").read_text()
    assert " .dbmeta/erp/_relations.pending.sql\n" in (erp / "_relations.pending.sql").read_text()


def test_render_error_points_at_selected_database(root):
    _configure(root, "erp")
    result = _pg_dict(root, "--db", "erp", payload='{"collect_version": 2}')
    assert result.returncode == 1
    assert "直接跑 DBLLM_DB=erp db-llm-shared/db-collect.sh" in result.stderr


def test_multi_run_updates_database_index(root):
    _configure(root, "erp")
    _configure(root, "crm")
    out = _ok(_pg_dict(root, "--db", "erp", schemas=[_schema("public", "orders")]))
    index = root / ".dbmeta" / "README.md"
    assert "| crm | 未生成 |\n| erp | [erp/README.md](erp/README.md) |\n" in index.read_text()
    assert ".dbmeta/README.md" in out


def test_two_databases_get_complete_independent_trees(root):
    _configure(root, "erp")
    _configure(root, "crm")
    # erp 里有一个和库名相同的 schema。
    _ok(_pg_dict(root, "--db", "erp", schemas=[_schema("erp", "orders"), _schema("public", "a")]))
    erp = root / ".dbmeta" / "erp"
    before = _tree(erp)
    _ok(_pg_dict(root, "--db", "crm", schemas=[_schema("public", "customers")]))

    assert _tree(erp) == before
    for lib, tables in (("erp", ["erp/tables/orders.sql", "public/tables/a.sql"]),
                        ("crm", ["public/tables/customers.sql"])):
        directory = root / ".dbmeta" / lib
        for name in ["README.md", "_relations.md", "_gaps.md", *tables]:
            assert (directory / name).is_file(), f"{lib}/{name}"
    index = (root / ".dbmeta" / "README.md").read_text()
    assert "| crm | [crm/README.md](crm/README.md) |\n| erp | [erp/README.md](erp/README.md) |" in index
    assert sorted(p.name for p in (root / ".dbmeta").iterdir()) == ["README.md", "crm", "erp"]


@pytest.mark.parametrize("failure", [
    {"fail": True}, {"payload": '{"collect_version": 2}'},
], ids=["collect", "render"])
def test_failed_run_leaves_database_index_alone(root, failure):
    _configure(root, "erp")
    index = root / ".dbmeta" / "README.md"
    index.write_text("只有人写的内容\n")
    result = _pg_dict(root, "--db", "erp", **failure)
    assert result.returncode == 1, result.stdout + result.stderr
    assert index.read_text() == "只有人写的内容\n"


def test_index_failure_is_reported_with_nonzero_exit(root):
    _configure(root, "erp")
    (root / ".dbmeta" / "README.md").symlink_to(root / "elsewhere.md")
    result = _pg_dict(root, "--db", "erp", schemas=[_schema("public", "orders")])
    assert result.returncode == 1
    assert "库清单更新失败" in result.stdout and "/pg-dict --db erp" in result.stdout
    assert "符号链接" in result.stderr
    assert not (root / "elsewhere.md").exists()


@pytest.mark.parametrize("lib,meta,suffix", [
    ("erp", ".dbmeta/erp", " --db erp"), ("", ".dbmeta", ""),
], ids=["multi", "single"])
def test_summary_hints_for_skipped_partitions_and_objects(root, lib, meta, suffix):
    _configure(root, lib)
    args = ("--db", lib) if lib else ()
    out = _ok(_pg_dict(
        root, *args, schemas=[_schema("public", "events", "bad-name")],
        collect_partitions=False,
        skipped_partitions=[{"schema": "public", "table": "events", "count": 3}],
    ))
    assert f"在 {meta}/.dbllm.env 设 COLLECT_PARTITIONS=true 后重跑 /pg-dict{suffix}\n" in out
    assert f"后重跑 /pg-dict{suffix}（完整清单在 {meta}/_gaps.md）" in out


def test_single_project_readme_is_not_a_database_index(root):
    _configure(root, "")
    out = _ok(_pg_dict(root, schemas=[_schema("public", "orders")]))
    readme = (root / ".dbmeta" / "README.md").read_text()
    assert readme.startswith("# dbmeta 数据字典\n")
    assert "pg-dict:databases" not in readme
    assert "库清单" not in out
