"""db-llm-upgrade/scripts/upgrade.sh 的离线测试。

HOME、checkout、远端和 setup.sh 都是临时造的，不联网。
被测脚本先拷进临时目录再跑：它会把自己所在的仓当候选，
直接跑仓里的原件，出错时可能动到真实的 checkout。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

UPGRADE_SH = Path(__file__).resolve().parents[1] / "db-llm-upgrade" / "scripts" / "upgrade.sh"
SKILL = "db-llm-upgrade"
PUBLIC = "db-llm-skills"
DEV = "db-llm"
PUBLIC_URL = f"https://github.com/laodao-ai/{PUBLIC}.git"

FAKE_SETUP = '#!/bin/bash\necho ran >> "$(dirname "$0")/setup-ran"\n'

REJECTED_URLS = [
    pytest.param(f"https://github.com/laodao-ai/{DEV}.git", "指向开发仓", id="dev-https"),
    pytest.param(f"https://github.com/laodao-ai/{DEV}", "指向开发仓", id="dev-no-suffix"),
    pytest.param(f"git@github.com:laodao-ai/{DEV}.git", "指向开发仓", id="dev-ssh"),
    pytest.param("https://github.com/someone/unrelated.git", "不是官方仓库", id="unrelated"),
    pytest.param(f"https://github.com/laodao-ai/{PUBLIC}-dev.git", "不是官方仓库", id="longer-name"),
    pytest.param(f"https://github.com/not-laodao-ai/{PUBLIC}.git", "不是官方仓库", id="longer-owner"),
]


class World:
    """一个临时 HOME、一个本地裸仓，以及若干从它 clone 的 checkout。"""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.home.mkdir(parents=True)
        self.fixed = self.home / ".skills" / PUBLIC
        self.gitconfig = root / "gitconfig"
        self.gitconfig.write_text(
            "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            HOME=str(self.home),
            GIT_CONFIG_GLOBAL=str(self.gitconfig),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
        )
        self.bare = root / "remote.git"
        self.seed = root / "seed"
        self.git(root, "init", "-q", "--bare", str(self.bare))
        self.git(root, "init", "-q", str(self.seed))
        self.write(self.seed / "setup.sh", FAKE_SETUP)
        self.write(self.seed / SKILL / "SKILL.md", "fake\n")
        self.write(
            self.seed / SKILL / "scripts" / "upgrade.sh", UPGRADE_SH.read_text(encoding="utf-8")
        )
        self.old = self.publish("v1")

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        ).stdout.strip()

    def publish(self, text: str) -> str:
        """往裸仓推一个新提交，返回它的 sha。"""
        self.write(self.seed / "version.txt", text + "\n")
        self.git(self.seed, "add", "-A")
        self.git(self.seed, "commit", "-q", "-m", text)
        self.git(self.seed, "push", "-q", str(self.bare), "HEAD:main")
        return self.git(self.seed, "rev-parse", "HEAD")

    def redirect(self, url: str) -> None:
        """让 git 访问 url 时改走本地裸仓。被拒绝的地址也重写，这样误 pull 会成功并被发现。"""
        with self.gitconfig.open("a", encoding="utf-8") as fh:
            fh.write(f'[url "{self.bare.as_posix()}"]\n\tinsteadOf = {url}\n')

    def checkout(self, path: Path, url: str = PUBLIC_URL) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.root, "clone", "-q", str(self.bare), str(path))
        self.git(path, "remote", "set-url", "origin", url)
        self.redirect(url)
        return path

    def link_skill(self, checkout: Path) -> Path:
        """照 setup.sh 的装法建目录软链，返回经软链的脚本路径。"""
        link = self.home / ".claude" / "skills" / SKILL
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(checkout / SKILL, target_is_directory=True)
        return link / "scripts" / "upgrade.sh"

    def copied_script(self) -> Path:
        """照 Windows 的装法拷贝脚本，往上两级不是仓。"""
        script = self.home / ".agents" / "skills" / SKILL / "scripts" / "upgrade.sh"
        self.write(script, UPGRADE_SH.read_text(encoding="utf-8"))
        return script

    def run(self, script: Path, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script)], cwd=cwd or self.root, env=self.env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )

    def head(self, checkout: Path) -> str:
        return self.git(checkout, "rev-parse", "HEAD")

    def assert_upgraded(self, checkout: Path, new: str) -> None:
        assert self.head(checkout) == new
        assert (checkout / "setup-ran").exists()

    def assert_untouched(self, checkout: Path) -> None:
        assert self.head(checkout) == self.old
        assert not (checkout / "setup-ran").exists()


@pytest.fixture()
def world(tmp_path: Path) -> World:
    return World(tmp_path.resolve())


def fix_command(stderr: str) -> str:
    """取出 fix 行里可直接执行的命令。"""
    fix = next(line for line in stderr.splitlines() if "fix: " in line)
    match = re.search(r"(mv \"|git clone ).*$", fix)
    assert match, fix
    return match.group(0)


def assert_never_tells_to_delete(stderr: str) -> None:
    assert "删" not in stderr
    assert not re.search(r"\brm\b", stderr)


class TestCwdGuard:
    """工作目录在 skills 安装根下时，在任何 git 操作前停下。"""

    @pytest.mark.parametrize("host", [".claude", ".agents"])
    def test_refuses_cwd_under_skills_root(self, world: World, host: str):
        checkout = world.checkout(world.fixed)
        world.publish("v2")
        skill_dir = world.home / host / "skills" / SKILL
        skill_dir.mkdir(parents=True)

        result = world.run(checkout / SKILL / "scripts" / "upgrade.sh", cwd=skill_dir)

        assert result.returncode == 1
        assert "problem:" in result.stderr
        assert "skills 安装目录" in result.stderr
        assert "绝对路径" in result.stderr
        world.assert_untouched(checkout)


class TestLocateCheckout:
    def test_fixed_dir_wins_over_script_repo(self, world: World):
        fixed = world.checkout(world.fixed)
        other = world.checkout(world.root / "elsewhere")
        new = world.publish("v2")

        result = world.run(other / SKILL / "scripts" / "upgrade.sh")

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(fixed, new)
        world.assert_untouched(other)

    def test_falls_back_to_script_repo_through_dir_symlink(self, world: World):
        other = world.checkout(world.root / "elsewhere")
        script = world.link_skill(other)
        new = world.publish("v2")

        result = world.run(script)

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(other, new)
        assert re.search(r"运行 checkout: .*/elsewhere$", result.stderr, re.M)

    @pytest.mark.parametrize("missing", [".git", "setup.sh", f"{SKILL}/SKILL.md"])
    def test_skips_fixed_dir_missing_one_marker(self, world: World, missing: str):
        fixed = world.checkout(world.fixed)
        (fixed / missing).rename(world.root / "moved-away")
        other = world.checkout(world.root / "elsewhere")
        new = world.publish("v2")

        result = world.run(other / SKILL / "scripts" / "upgrade.sh")

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(other, new)
        assert not (fixed / "setup-ran").exists()
        if missing != ".git":
            assert world.head(fixed) == world.old

    def test_accepts_git_file_of_a_worktree(self, world: World):
        main = world.checkout(world.root / "elsewhere")
        tree = world.root / "tree"
        world.git(main, "switch", "-q", "-c", "parked")
        world.git(main, "worktree", "add", "-q", str(tree), "main")
        new = world.publish("v2")

        result = world.run(tree / SKILL / "scripts" / "upgrade.sh")

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(tree, new)

    @pytest.mark.parametrize("has_checkout", [True, False])
    def test_never_touches_project_in_cwd(self, world: World, has_checkout: bool):
        # 三项标志和公开仓 origin 都具备，只因为是当前目录才不该动。
        project = world.checkout(world.root / "project")
        if has_checkout:
            world.checkout(world.fixed)
        new = world.publish("v2")

        result = world.run(world.copied_script(), cwd=project)

        world.assert_untouched(project)
        if has_checkout:
            assert result.returncode == 0, result.stderr
            world.assert_upgraded(world.fixed, new)
        else:
            assert result.returncode == 1

    def test_reports_both_places_when_nothing_found(self, world: World):
        world.redirect(PUBLIC_URL)
        script = world.copied_script()

        result = world.run(script)

        assert result.returncode == 1
        assert "找不到运行 checkout" in result.stderr
        assert f".skills/{PUBLIC} 和 " in result.stderr
        assert ".agents/skills，" in result.stderr
        assert fix_command(result.stderr).startswith(f"git clone {PUBLIC_URL} ")
        assert_never_tells_to_delete(result.stderr)


class TestRemoteCheck:
    @pytest.mark.parametrize(("url", "problem"), REJECTED_URLS)
    def test_rejects_fixed_dir_and_does_not_try_next(self, world: World, url: str, problem: str):
        fixed = world.checkout(world.fixed, url)
        other = world.checkout(world.root / "elsewhere")
        world.publish("v2")

        result = world.run(other / SKILL / "scripts" / "upgrade.sh")

        assert result.returncode == 1
        assert problem in result.stderr
        world.assert_untouched(fixed)
        world.assert_untouched(other)
        assert fix_command(result.stderr).startswith('mv "')
        assert_never_tells_to_delete(result.stderr)

    @pytest.mark.parametrize(("url", "problem"), REJECTED_URLS)
    def test_rejects_script_repo(self, world: World, url: str, problem: str):
        other = world.checkout(world.root / "elsewhere", url)
        world.publish("v2")

        result = world.run(world.link_skill(other))

        assert result.returncode == 1
        assert problem in result.stderr
        world.assert_untouched(other)
        # 开发仓留在原地，只在固定目录新装一份。
        assert fix_command(result.stderr).startswith(f"git clone {PUBLIC_URL} ")
        assert_never_tells_to_delete(result.stderr)

    def test_rejects_missing_origin(self, world: World):
        fixed = world.checkout(world.fixed)
        world.git(fixed, "remote", "remove", "origin")

        result = world.run(world.copied_script())

        assert result.returncode == 1
        assert "不是官方仓库" in result.stderr
        world.assert_untouched(fixed)

    @pytest.mark.parametrize(
        "url",
        [
            f"https://github.com/laodao-ai/{PUBLIC}.git",
            f"https://github.com/laodao-ai/{PUBLIC}",
            f"https://github.com/laodao-ai/{PUBLIC}/",
            f"git@github.com:laodao-ai/{PUBLIC}.git",
            f"git@github.com:laodao-ai/{PUBLIC}",
        ],
    )
    def test_accepts_public_urls(self, world: World, url: str):
        fixed = world.checkout(world.fixed, url)
        new = world.publish("v2")

        result = world.run(world.copied_script())

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(fixed, new)

    def test_rejection_hides_credentials_in_the_url(self, world: World):
        world.checkout(world.fixed, "https://me:tok-marker@example.invalid/x/y.git")
        result = world.run(world.copied_script())
        assert result.returncode == 1
        assert "https://example.invalid/x/y.git" in result.stderr
        assert "tok-marker" not in result.stdout + result.stderr

    def test_fix_command_works_and_keeps_old_dir(self, world: World):
        fixed = world.checkout(world.fixed, f"https://github.com/laodao-ai/{DEV}.git")
        world.write(fixed / "unsaved.txt", "work\n")
        world.redirect(PUBLIC_URL)
        script = world.copied_script()
        command = fix_command(world.run(script).stderr)

        subprocess.run(["bash", "-c", command], cwd=world.root, env=world.env, check=True)

        kept = [p for p in world.fixed.parent.iterdir() if (p / "unsaved.txt").exists()]
        assert len(kept) == 1 and kept[0] != world.fixed
        assert (world.fixed / "setup-ran").exists()
        assert world.run(script).returncode == 0


class TestUpgrade:
    def test_fast_forwards_runs_setup_and_shows_version(self, world: World):
        fixed = world.checkout(world.fixed)
        new = world.publish("v2")

        result = world.run(world.link_skill(fixed))

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(fixed, new)
        assert "当前版本:" in result.stderr
        assert "最近变更:" in result.stderr
        assert "v2" in result.stdout

    @pytest.mark.parametrize("use_fixed", [True, False])
    def test_paths_with_spaces(self, tmp_path: Path, use_fixed: bool):
        world = World(tmp_path.resolve() / "with space")
        checkout = world.checkout(world.fixed if use_fixed else world.root / "else where")
        new = world.publish("v2")

        result = world.run(world.link_skill(checkout))

        assert result.returncode == 0, result.stderr
        world.assert_upgraded(checkout, new)

    def test_fix_command_works_with_spaces(self, tmp_path: Path):
        world = World(tmp_path.resolve() / "with space")
        world.redirect(PUBLIC_URL)
        world.write(world.fixed / "leftover.txt", "x\n")
        command = fix_command(world.run(world.copied_script()).stderr)

        subprocess.run(["bash", "-c", command], cwd=world.root, env=world.env, check=True)

        assert (world.fixed / "setup-ran").exists()

    def test_setup_failure_exits_2(self, world: World):
        world.checkout(world.fixed)
        world.write(world.seed / "setup.sh", "#!/bin/bash\nexit 7\n")
        world.publish("v2")

        result = world.run(world.copied_script())

        assert result.returncode == 2
        assert "安装脚本执行失败" in result.stderr

    def test_detached_head_stops_before_setup(self, world: World):
        fixed = world.checkout(world.fixed)
        world.git(fixed, "checkout", "-q", "--detach")
        world.publish("v2")

        result = world.run(world.copied_script())

        assert result.returncode == 1
        assert "detached HEAD" in result.stderr
        assert "checkout main" in result.stderr
        world.assert_untouched(fixed)

    def test_non_fast_forward_stops_before_setup(self, world: World):
        fixed = world.checkout(world.fixed)
        world.git(fixed, "commit", "-q", "--allow-empty", "-m", "local")
        local = world.head(fixed)
        world.publish("v2")

        result = world.run(world.copied_script())

        assert result.returncode == 1
        assert "升级拉取失败" in result.stderr
        assert "运行 checkout 只读" in result.stderr
        assert world.head(fixed) == local
        assert not (fixed / "setup-ran").exists()
