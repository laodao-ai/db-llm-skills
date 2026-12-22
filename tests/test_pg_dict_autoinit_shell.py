"""Shell-layer tests for pg-dict/scripts/pg-dict.sh's auto-initialization
branches: the check of `.dbmeta/.dbllm.env` that runs before
`db_llm_load_config` is ever called.

Three of the branches ("missing" branches) MUST exit non-zero before reaching
db_llm_load_config, python3, or db-llm-shared/db-collect.sh — so these tests never
touch a real database. The "normal" branch is covered indirectly: it must get
past the auto-init check and reach the point where DBMETA_DIR is reported.

No mocked psql needed here — every "missing" branch exits before
db-llm-shared/db-collect.sh is ever invoked.

自举实现在 db-llm-shared/config.sh，readonly-setup.sh 与 pg-dict.sh 共用，
所以异常目标等用例对两个入口各跑一遍。
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PG_DICT_SH = REPO_ROOT / "pg-dict" / "scripts" / "pg-dict.sh"
READONLY_SETUP_SH = REPO_ROOT / "pg-readonly-setup" / "scripts" / "readonly-setup.sh"
TEMPLATE = REPO_ROOT / "db-llm-shared" / ".dbllm.env.example"
ENTRIES = [PG_DICT_SH, READONLY_SETUP_SH]


@pytest.fixture()
def project(tmp_path: Path):
    """A throwaway consuming-project root with no .dbmeta/ — the "nothing
    exists yet" starting point."""
    root = tmp_path / "project"
    root.mkdir()
    env = dict(os.environ)
    env["CLAUDE_PROJECT_DIR"] = str(root)
    return root, env


def _run(env: dict[str, str], script: Path = PG_DICT_SH) -> subprocess.CompletedProcess:
    # readonly-setup.sh 优先读 ROOT_DIR，钉到同一个临时项目上。
    env = dict(env, ROOT_DIR=env["CLAUDE_PROJECT_DIR"])
    return subprocess.run(
        [str(script)],
        env=env,
        cwd=env["CLAUDE_PROJECT_DIR"],
        # 固定 umask，让权限断言不依赖跑测试的机器。
        preexec_fn=lambda: os.umask(0o022),
        capture_output=True,
        text=True,
        timeout=30,
    )


def _assert_problem_cause_fix(result: subprocess.CompletedProcess) -> None:
    combined = result.stdout + result.stderr
    for label in ("problem:", "cause:", "fix:"):
        assert label in combined


def test_template_missing_fails_loud(project, tmp_path):
    """No config, no template -> fail-loud, exit non-zero, no .dbmeta/ created."""
    root, env = project
    env["DBLLM_TEMPLATE_OVERRIDE"] = str(tmp_path / "does-not-exist.template")

    result = _run(env)

    assert result.returncode != 0
    assert not (root / ".dbmeta").exists()
    assert "FAIL" in result.stdout


def test_template_autoinit_when_nothing_exists(project):
    """Neither old nor new config exists, but the install template does ->
    auto-create .dbmeta/ + copy template to .dbmeta/.dbllm.env and
    .dbllm.env.example, exit non-zero, prompt to fill credentials and rerun."""
    root, env = project

    result = _run(env)

    assert result.returncode != 0
    new_config = root / ".dbmeta" / ".dbllm.env"
    assert new_config.exists()
    content = new_config.read_text()
    assert content == TEMPLATE.read_text()
    example = root / ".dbmeta" / ".dbllm.env.example"
    assert example.read_bytes() == TEMPLATE.read_bytes()
    assert stat.S_IMODE(new_config.stat().st_mode) == 0o600
    assert stat.S_IMODE(example.stat().st_mode) == 0o644
    assert "DB_HOST" in result.stdout + result.stderr
    assert "SSH_" in result.stdout + result.stderr


def test_normal_branch_passes_autoinit_check(project):
    """.dbmeta/.dbllm.env already exists -> auto-init check is a no-op."""
    root, env = project
    dbmeta = root / ".dbmeta"
    dbmeta.mkdir()
    (dbmeta / ".dbllm.env").write_text(
        "SCHEMAS=public\n"
        "DB_HOST=127.0.0.1\nDB_PORT=1\nDB_NAME=x\nDB_USER=x\nDB_PASSWORD=x\n"
    )

    result = _run(env)

    assert "未找到配置文件" not in result.stdout + result.stderr
    assert str(dbmeta) in result.stdout


@pytest.mark.parametrize("script", ENTRIES, ids=lambda p: p.stem)
def test_autoinit_mkdir_failure_fails_loud_with_diagnostics(project, script):
    """mkdir -p .dbmeta fails -> must fail loud with diagnostics."""
    root, env = project
    root.chmod(0o555)
    try:
        result = _run(env, script)
    finally:
        root.chmod(0o755)

    assert result.returncode != 0
    assert not (root / ".dbmeta").exists()
    _assert_problem_cause_fix(result)
    output = result.stdout + result.stderr
    assert "无法创建输出目录" in output
    assert f"或手动执行 mkdir -p {root}/.dbmeta" in output


@pytest.mark.parametrize("script", ENTRIES, ids=lambda p: p.stem)
def test_existing_example_not_overwritten(project, script):
    """已有手改过的 example：原样保留，它的内容不进配置文件。"""
    root, env = project
    dbmeta = root / ".dbmeta"
    dbmeta.mkdir()
    edited = "DB_HOST=team-host\nDB_PASSWORD=fake-team-password\n"
    (dbmeta / ".dbllm.env.example").write_text(edited)

    result = _run(env, script)

    assert result.returncode != 0
    assert (dbmeta / ".dbllm.env.example").read_text() == edited
    config = dbmeta / ".dbllm.env"
    assert config.read_bytes() == TEMPLATE.read_bytes()
    assert "fake-team-password" not in config.read_text()


@pytest.mark.parametrize("script", ENTRIES, ids=lambda p: p.stem)
@pytest.mark.parametrize(
    "target, kind",
    [
        (".dbllm.env.example", "symlink"),
        (".dbllm.env.example", "dangling"),
        (".dbllm.env.example", "directory"),
        (".dbllm.env", "dangling"),
    ],
)
def test_abnormal_bootstrap_target_is_rejected(project, tmp_path, script, target, kind):
    """目标是符号链接（含悬空）或目录：报错，不写任何文件，不碰链接目标。"""
    root, env = project
    dbmeta = root / ".dbmeta"
    dbmeta.mkdir()
    outside = tmp_path / "outside"
    if kind == "directory":
        (dbmeta / target).mkdir()
    else:
        if kind == "symlink":
            outside.write_text("untouched\n")
        (dbmeta / target).symlink_to(outside)

    result = _run(env, script)

    assert result.returncode != 0
    _assert_problem_cause_fix(result)
    assert str(dbmeta / target) in result.stdout + result.stderr
    assert os.listdir(dbmeta) == [target]
    if kind == "symlink":
        assert outside.read_text() == "untouched\n"
    else:
        assert not outside.exists()


@pytest.mark.parametrize("script", ENTRIES, ids=lambda p: p.stem)
@pytest.mark.parametrize("has_example", [False, True], ids=["example-copy", "config-copy"])
def test_copy_failure_leaves_no_partial_file(project, tmp_path, script, has_example):
    """cp 写到一半失败（用 PATH 里的假 cp 模拟）：不留截断文件和临时文件。"""
    root, env = project
    dbmeta = root / ".dbmeta"
    dbmeta.mkdir()
    if has_example:
        (dbmeta / ".dbllm.env.example").write_text("kept\n")
    before = os.listdir(dbmeta)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_cp = bin_dir / "cp"
    # 最后一个参数是复制目标。
    fake_cp.write_text('#!/bin/bash\nprintf partial > "${@: -1}"\nexit 1\n')
    fake_cp.chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    result = _run(env, script)

    assert result.returncode != 0
    _assert_problem_cause_fix(result)
    assert os.listdir(dbmeta) == before


@pytest.mark.parametrize("script", ENTRIES, ids=lambda p: p.stem)
def test_config_path_is_directory_fails_loud(project, script):
    """配置路径是目录：沿用调用方既有的提示与退出码。"""
    root, env = project
    (root / ".dbmeta" / ".dbllm.env").mkdir(parents=True)

    result = _run(env, script)

    assert result.returncode == 1
    assert "存在但不是普通文件" in result.stdout + result.stderr
