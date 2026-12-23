"""库里有名字不合法的对象时，pg-dict.sh 的收尾摘要与退出码。

用 tests/conftest.py 的 mock psql，不连数据库。跳过逻辑本身由
pg-dict/scripts/render_test.py 覆盖。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_DICT_SH = REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh"


def _table(name: str) -> dict:
    return {"name": name, "columns": [{"name": "id", "type": "bigint"}]}


def _function(name: str, identity_args: str = "") -> dict:
    return {
        "name": name,
        "identity_args": identity_args,
        "definition": f"CREATE OR REPLACE FUNCTION {name}() RETURNS void AS $$ $$",
    }


def _run_pg_dict(project, tmp_path, *, tables=(), functions=(), **top_level) -> tuple[Path, str]:
    root, env, _write_config = project
    schema = {
        "schema": "public",
        "tables": list(tables),
        "views": [],
        "functions": list(functions),
    }
    doc = {"collect_version": 1, "requested_schemas": None, "schemas": [schema], **top_level}
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(doc))
    env["DBLLM_TEST_TEXT_FILE"] = str(payload_file)
    env["CLAUDE_PROJECT_DIR"] = str(root)

    result = subprocess.run(
        [str(PG_DICT_SH)], env=env, capture_output=True, text=True, timeout=30
    )

    assert result.returncode == 0, result.stdout + result.stderr
    return root / ".dbmeta", result.stdout


def test_skipped_objects_are_warned_and_exit_code_stays_zero(project, tmp_path):
    malformed = "fn_x(p_user_id int8, p_start_date text, p_end_"
    dbmeta, out = _run_pg_dict(
        project,
        tmp_path,
        tables=[_table("users"), _table("evil\n\x1b[31mname")],
        functions=[_function(malformed, "date text"), _function("fn_ok")],
    )

    assert "[WARN] 未收录对象: 2 个" in out
    assert f"- 函数 public.{malformed}(date text)：" in out
    # 控制字符转义后打印，不会断行或改变终端颜色。
    assert r"- 表 public.evil\n\x1b[31mname：" in out
    assert "\x1b[31mname" not in out
    assert "[WARN] fix: 在库里重命名或删除这些对象后重跑 /pg-dict" in out
    assert (dbmeta / "public" / "tables" / "users.sql").exists()
    assert (dbmeta / "public" / "functions" / "fn_ok.sql").exists()


def test_terminal_lists_at_most_20_skipped_objects(project, tmp_path):
    dbmeta, out = _run_pg_dict(
        project, tmp_path, functions=[_function(f"bad-{i:02d}") for i in range(25)]
    )

    assert "[WARN] 未收录对象: 25 个" in out
    assert out.count("- 函数 public.bad-") == 20
    assert "只列前 20 个，共 25 个" in out
    assert (dbmeta / "_gaps.md").read_text(encoding="utf-8").count("bad-") == 25


def test_no_warning_without_malformed_objects(project, tmp_path):
    _dbmeta, out = _run_pg_dict(
        project, tmp_path, tables=[_table("users")], functions=[_function("fn_ok")]
    )

    assert "字典生成完成" in out
    assert "未收录对象" not in out
    assert "[WARN]" not in out


def test_partition_parent_name_is_escaped_in_the_skipped_partitions_list(project, tmp_path):
    _dbmeta, out = _run_pg_dict(
        project,
        tmp_path,
        tables=[_table("p\nq")],
        collect_partitions=False,
        skipped_partitions=[{"schema": "public", "table": "p\nq", "count": 3}],
    )

    assert r"- public.p\nq（3 张）" in out
