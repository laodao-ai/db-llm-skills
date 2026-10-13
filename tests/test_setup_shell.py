"""Offline tests for setup.sh：装哪 5 个 skill、装成什么形态、碰不碰别人的东西。

setup.sh 只对这 5 个名字做判定与写入，宿主目录下其它任何东西一律不动——姊妹仓
pg-ops 与本仓共用同一对宿主目录，这是两仓互不干扰的唯一依据。
Windows 拷贝的所有权标记是 `.db-llm`，内含安装时的 HEAD sha。

No real ~/.claude or ~/.agents or ~/.codex touched: every test runs setup.sh
with HOME pointed at a throwaway tmp_path (TARGET_DIRS is derived from $HOME,
no override variable). The Windows branch is exercised by shadowing `uname` on
PATH with a fake binary that reports a Windows-shaped uname -s string
(MINGW64_NT-...), the same mocking pattern this repo already uses for
psql/ssh in tests/test_ssh_tunnel_shell.py.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP_SH = REPO_ROOT / "setup.sh"

# 5 个新名，顺序与 setup.sh 安装循环一致（只读通道 4 个业务 skill + upgrade）。
NEW_SKILLS = [
    "pg-readonly-setup",
    "pg-dict",
    "pg-query-ro",
    "pg-sql-check",
    "db-llm-upgrade",
]
MARKER = ".db-llm"  # 与 setup.sh 的 MARKER 常量一致（Windows 拷贝的所有权标记）
HOSTS = [".claude/skills", ".agents/skills"]
LEGACY_CODEX = ".codex/skills"


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _run_setup(home: Path, extra_path: str | None = None, stdin_data: str | None = None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    if extra_path:
        env["PATH"] = f"{extra_path}:{env['PATH']}"
    kwargs = dict(cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30)
    if stdin_data is not None:
        return subprocess.run(["bash", str(SETUP_SH)], input=stdin_data, **kwargs)
    # No stdin at all -> inherits a real (non-tty in test harness) stdin.
    return subprocess.run(
        ["bash", str(SETUP_SH)], stdin=subprocess.DEVNULL, **kwargs
    )


class TestNewNameLinkedUnix:
    """① 五个 skill 在两个宿主目录各建一条指向本仓的软链。"""

    def test_symlinks_created_in_both_hosts(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        for host in HOSTS:
            (home / host).mkdir(parents=True)

        result = _run_setup(home)
        assert result.returncode == 0, result.stderr

        for host in HOSTS:
            dest = home / host
            for skill in NEW_SKILLS:
                target = dest / skill
                assert target.is_symlink(), f"{target} should be a symlink"
                assert os.readlink(target) == str(REPO_ROOT / skill)
            # Unix 软链经物理路径直接解回仓内 db-llm-shared/，setup.sh MUST NOT 往宿主
            # 目录安装 db-llm-shared，也不碰旧名 shared（R-INST，design「Windows 安装决策」）。
            assert not (dest / "db-llm-shared").exists()
            assert not (dest / "shared").exists()


class TestForeignSymlinkPreserved:
    """② 别的仓装的软链原样不动 —— setup.sh 只碰 NEW_SKILLS 这五个名字。"""

    def test_symlink_to_another_repo_is_not_touched(self, tmp_path: Path):
        home = tmp_path / "home"
        other_repo = tmp_path / "other-repo" / "some-other-skill"
        other_repo.mkdir(parents=True)
        for host in HOSTS:
            dest = home / host
            dest.mkdir(parents=True)
            (dest / "some-other-skill").symlink_to(other_repo)

        result = _run_setup(home)
        assert result.returncode == 0, result.stderr

        for host in HOSTS:
            link = home / host / "some-other-skill"
            assert link.is_symlink()
            assert os.readlink(link) == str(other_repo)


class TestIdempotentRerun:
    """③ 幂等重跑 — running twice in a row is a clean no-op the second time."""

    def test_second_run_is_a_no_op_success(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()

        first = _run_setup(home)
        assert first.returncode == 0, first.stderr

        second = _run_setup(home)
        assert second.returncode == 0, second.stderr
        assert "全部完成" in second.stdout
        for host in HOSTS:
            dest = home / host
            for skill in NEW_SKILLS:
                target = dest / skill
                assert target.is_symlink()
                assert os.readlink(target) == str(REPO_ROOT / skill)


class TestForeignRealDirectoryFailLoud:
    """④ 非自属实体目录 fail-loud 三行文案（INST-6）—— problem / cause / fix，退出非 0，
    绝不覆盖或递归删除不认识的目录。
    """

    def test_real_directory_not_owned_fails_loud_with_three_lines(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        dest = home / HOSTS[0]
        dest.mkdir(parents=True)
        foreign_dir = dest / "pg-dict"
        foreign_dir.mkdir()
        (foreign_dir / "some-unrelated-file.txt").write_text("not ours\n")

        result = _run_setup(home)

        assert result.returncode != 0
        assert "problem:" in result.stderr
        assert "cause:" in result.stderr
        assert "fix:" in result.stderr
        fail_lines = [line for line in result.stderr.splitlines() if "[FAIL]" in line]
        assert len(fail_lines) == 3, f"expected exactly 3 [FAIL] lines, got: {fail_lines}"
        # 目录本身没被动过（不覆盖 / 不删）
        assert (foreign_dir / "some-unrelated-file.txt").exists()


class TestWindowsSameNameMarkerRefreshed:
    """⑤ Windows 自属拷贝重跑即更新：带 `.db-llm` 标记的同名 `pg-dict/` 与
    `db-llm-shared/` 都被 rm -rf 整份重拷（陈旧文件不残留），marker 都刷成当前
    HEAD——两者走同一套 install_skill 判定，不再有合并拷贝特例（R-IDEM）。
    """

    def test_owned_copies_are_recopied_with_refreshed_marker(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")

        for host in HOSTS:
            dest = home / host
            dest.mkdir(parents=True)
            for name in ("pg-dict", "db-llm-shared"):
                copy_dir = dest / name
                copy_dir.mkdir()
                (copy_dir / ".db-llm").write_text("deadbeef\n")
                (copy_dir / "stale-file.txt").write_text("from the old copy\n")

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")
        assert result.returncode == 0, result.stderr

        for host in HOSTS:
            dest = home / host
            for name in ("pg-dict", "db-llm-shared"):
                copy_dir = dest / name
                assert copy_dir.is_dir()
                assert (copy_dir / ".db-llm").exists(), f"{copy_dir} should carry the marker"
                assert (copy_dir / ".db-llm").read_text() != "deadbeef\n", (
                    f"{copy_dir} marker should have been refreshed to the current HEAD"
                )
                assert not (copy_dir / "stale-file.txt").exists(), (
                    f"{copy_dir} should have been rm -rf'd and recopied fresh, not merged"
                )
            assert (dest / "pg-dict" / "SKILL.md").exists()
            assert (dest / "db-llm-shared" / "config.sh").exists()


class TestPgOpsUpgradeSymlinkNeverTouched:
    """⑥ 姊妹仓 pg-ops 装的 `pg-ops-upgrade` 软链，跑 db-llm 的 setup.sh 后原样存活。
    两仓共用同一对宿主目录，谁也不许动对方的软链。
    """

    def test_pg_ops_upgrade_symlink_survives_db_llm_setup(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        pg_ops_root = home / ".skills" / "pg-ops-skills"
        for host in HOSTS:
            dest = home / host
            dest.mkdir(parents=True)
            (dest / "pg-ops-upgrade").symlink_to(pg_ops_root / "pg-ops-upgrade")

        result = _run_setup(home)
        assert result.returncode == 0, result.stderr

        for host in HOSTS:
            link = home / host / "pg-ops-upgrade"
            assert link.is_symlink(), "pg-ops-upgrade symlink must survive db-llm's setup.sh"
            assert os.readlink(link) == str(pg_ops_root / "pg-ops-upgrade")


class TestWindowsFreshInstall:
    """⑦ Windows 全新安装：两宿主各得到 `db-llm-shared/` 与 5 个 skill 目录，六者都
    带 `.db-llm` 标记，宿主目录下不存在旧名 `shared`（R-INST，tasks 3.2）。
    """

    def test_fresh_windows_install_gets_db_llm_shared_and_five_skills(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")
        for host in HOSTS:
            (home / host).mkdir(parents=True)

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")
        assert result.returncode == 0, result.stderr
        assert "mode: copy (Windows)" in result.stdout

        for host in HOSTS:
            dest = home / host
            for name in [*NEW_SKILLS, "db-llm-shared"]:
                target = dest / name
                assert target.is_dir(), f"{target} should be a directory copy"
                assert (target / ".db-llm").exists(), f"{target} should carry the .db-llm marker"
            assert (dest / "db-llm-shared" / "config.sh").exists()
            assert not (dest / "shared").exists()


class TestWindowsForeignSharedDirSkippedOtherSkillsInstall:
    """⑧ Windows 下非自属 `db-llm-shared` ⇒ SKIP 该项、目录不变；同轮其余自属
    skill 仍可事务替换（与姊妹仓 pg-ops 一致：Windows 非自属不再 fail-loud）。
    """

    def test_foreign_db_llm_shared_skipped_other_skills_install(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")

        dest = home / HOSTS[0]
        dest.mkdir(parents=True)
        foreign_shared = dest / "db-llm-shared"
        foreign_shared.mkdir()
        (foreign_shared / "not-ours.txt").write_text("foreign content\n")

        stale_pg_dict = dest / "pg-dict"
        stale_pg_dict.mkdir()
        (stale_pg_dict / MARKER).write_text("deadbeef\n")
        (stale_pg_dict / "stale-file.txt").write_text("from the old copy\n")

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")

        assert result.returncode == 0, result.stderr
        assert "[SKIP]" in result.stdout

        # db-llm-shared 内容未被改动
        assert not (foreign_shared / MARKER).exists()
        assert (foreign_shared / "not-ours.txt").read_text() == "foreign content\n"
        # 自属 pg-dict 仍被事务替换刷新
        assert (stale_pg_dict / MARKER).read_text() != "deadbeef\n"
        assert not (stale_pg_dict / "stale-file.txt").exists()
        assert (stale_pg_dict / "SKILL.md").exists()

class TestWindowsForeignPlainSharedDirUntouched:
    """⑨ 他仓（pg-ops）留下的 `shared/`（只带 `.pg-ops` 标记）：db-llm 的 setup.sh
    只探测本仓自己的 `.db-llm` 标记，不识别、不动这个目录（R-ONLY、R-RESID，
    tasks 3.5——3.6 的反例）。
    """

    def test_foreign_marker_only_shared_dir_untouched_and_no_residual_notice(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")

        for host in HOSTS:
            dest = home / host
            dest.mkdir(parents=True)
            shared_dir = dest / "shared"
            shared_dir.mkdir()
            (shared_dir / ".pg-ops").write_text("pg-ops-marker\n")
            (shared_dir / "pgops-fetch.sh").write_text("#!/bin/bash\necho pg-ops\n")

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")
        assert result.returncode == 0, result.stderr
        assert "[FAIL]" not in result.stderr
        assert "残留" not in result.stdout

        for host in HOSTS:
            shared_dir = home / host / "shared"
            assert sorted(p.name for p in shared_dir.iterdir()) == [
                ".pg-ops",
                "pgops-fetch.sh",
            ]
            assert (shared_dir / ".pg-ops").read_text() == "pg-ops-marker\n"
            assert (shared_dir / "pgops-fetch.sh").read_text() == "#!/bin/bash\necho pg-ops\n"


class TestWindowsResidualDbLlmSharedNoticeOnly:
    """⑩ 带本仓 `.db-llm` 标记的旧 `shared/`：每宿主打印一行残留提示，`shared/`
    只探测不删不改（R-RESID，tasks 3.6）。
    """

    def test_own_marker_shared_dir_gets_one_residual_notice_per_host_and_is_untouched(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")

        for host in HOSTS:
            dest = home / host
            dest.mkdir(parents=True)
            shared_dir = dest / "shared"
            shared_dir.mkdir()
            (shared_dir / ".db-llm").write_text("deadbeef\n")
            (shared_dir / "config.sh").write_text("# old merged copy\n")

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")
        assert result.returncode == 0, result.stderr

        for host in HOSTS:
            dest = home / host
            shared_dir = dest / "shared"
            assert str(dest / "shared") in result.stdout, (
                "expected one residual-install notice mentioning this host's shared dir"
            )
            assert sorted(p.name for p in shared_dir.iterdir()) == [".db-llm", "config.sh"]
            assert (shared_dir / ".db-llm").read_text() == "deadbeef\n"
            assert (shared_dir / "config.sh").read_text() == "# old merged copy\n"

        notice_lines = [
            line for line in result.stdout.splitlines() if "旧安装残留" in line or "残留" in line
        ]
        assert len(notice_lines) == len(HOSTS), (
            f"expected exactly one residual notice per host, got: {notice_lines}"
        )


def _installed_engine_checks(dest: Path, project: Path) -> dict:
    """从宿主目录里装好的 preflight.sh 起跑，返回它报告的引擎完整性检查结果。

    preflight 零 DB、零网络，它的 engine_* 检查经 `../../db-llm-shared` 定位共用脚本，
    所以能直接说明「装出来的布局在运行期能不能找到 db-llm-shared」。
    """
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    result = subprocess.run(
        ["bash", str(dest / "pg-readonly-setup" / "scripts" / "preflight.sh")],
        cwd=project, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["checks"]


class TestInstalledLayoutReachesDbLlmShared:
    """⑪ 装完之后从宿主目录里调入口脚本，`../../db-llm-shared` 在运行期可达（R-INST）。
    静态布局断言证明不了这一点：Unix 下宿主目录里没有 db-llm-shared，靠软链解回仓内；
    Windows 下靠拷贝出的兄弟目录。[impl-review-fix]
    """

    @pytest.mark.parametrize("windows", [False, True], ids=["unix-symlink", "windows-copy"])
    def test_installed_preflight_finds_db_llm_shared(self, tmp_path: Path, windows: bool):
        home = tmp_path / "home"
        home.mkdir()
        for host in HOSTS:
            (home / host).mkdir(parents=True)
        extra_path = None
        if windows:
            bin_dir = tmp_path / "fake-bin"
            bin_dir.mkdir()
            _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")
            extra_path = str(bin_dir)

        result = _run_setup(home, extra_path=extra_path, stdin_data="")
        assert result.returncode == 0, result.stderr

        checks = _installed_engine_checks(home / HOSTS[0], tmp_path / "project")
        assert checks["engine_shared_scripts"]["status"] == "ok", checks["engine_shared_scripts"]
        assert checks["engine_template"]["status"] == "ok", checks["engine_template"]


class TestLegacyCodexMigrated:
    """旧 ~/.codex/skills 自属项：新落点 ~/.agents/skills 装妥后清理；第三方不动。"""

    def test_unix_own_codex_symlinks_removed_after_agents_install(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        legacy = home / LEGACY_CODEX
        legacy.mkdir(parents=True)
        for skill in NEW_SKILLS:
            (legacy / skill).symlink_to(REPO_ROOT / skill)
        foreign = legacy / "someone-elses-skill"
        foreign.symlink_to(tmp_path / "elsewhere")

        result = _run_setup(home)
        assert result.returncode == 0, result.stderr
        assert "已迁移到" in result.stdout

        agents = home / ".agents/skills"
        for skill in NEW_SKILLS:
            assert (agents / skill).is_symlink()
            assert os.readlink(agents / skill) == str(REPO_ROOT / skill)
            assert not (legacy / skill).exists()
            assert not (legacy / skill).is_symlink()
        assert foreign.is_symlink()

    def test_foreign_codex_symlink_untouched(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        legacy = home / LEGACY_CODEX
        legacy.mkdir(parents=True)
        other = tmp_path / "other-repo" / "pg-dict"
        other.mkdir(parents=True)
        (legacy / "pg-dict").symlink_to(other)

        result = _run_setup(home)
        assert result.returncode == 0, result.stderr
        assert (legacy / "pg-dict").is_symlink()
        assert os.readlink(legacy / "pg-dict") == str(other)

    def test_windows_own_codex_copies_removed_after_agents_install(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        _write_exec(bin_dir / "uname", "#!/bin/bash\necho 'MINGW64_NT-10.0'\n")
        legacy = home / LEGACY_CODEX
        legacy.mkdir(parents=True)
        for skill in NEW_SKILLS + ["db-llm-shared"]:
            copy_dir = legacy / skill
            copy_dir.mkdir()
            (copy_dir / MARKER).write_text("oldsha\n")

        result = _run_setup(home, extra_path=str(bin_dir), stdin_data="")
        assert result.returncode == 0, result.stderr
        assert "已迁移到" in result.stdout

        agents = home / ".agents/skills"
        for skill in NEW_SKILLS + ["db-llm-shared"]:
            assert (agents / skill / MARKER).exists()
            assert not (legacy / skill).exists()
