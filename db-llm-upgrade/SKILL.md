---
name: db-llm-upgrade
description: 升级 db-llm 套件运行 checkout（~/.skills/db-llm-skills）：git pull → bash setup.sh → 显示版本与最新变更。当用户说"升级 db-llm"、"更新 db-llm skills"、"db-llm upgrade"、"db-llm 有新版本吗"、"刷新 db-llm"、"升级数据字典"，或使用 /db-llm-upgrade 时触发。
---

# db-llm-upgrade — 运行 checkout 一键升级

对**运行 checkout** 执行升级三连：pull → setup → 显示版本。pull 与 setup 必须连跑——skill 软链即时生效，
只 pull 不 setup 不会刷新新增的 skill 目录。

## 步骤

**用绝对路径运行**（MUST NOT 先 `cd` 进 skill 目录——Windows 上原生进程的工作目录会锁住该目录）：

```bash
bash ~/.claude/skills/db-llm-upgrade/scripts/upgrade.sh
```

Codex / Cursor 侧若装在 `~/.agents/skills`：

```bash
bash ~/.agents/skills/db-llm-upgrade/scripts/upgrade.sh
```

退出码 0 成功 / 1 定位、远端核对或 pull 失败 / 2 setup.sh 失败。每个失败分支输出 problem/cause/fix 三行。

脚本依次做（下文 `<checkout>` 指脚本输出的「运行 checkout」目录）：

1. **定位**：按顺序取第一个成立的目录，不看当前目录。
   - ① 固定目录 `~/.skills/db-llm-skills`。
   - ② 脚本自身所在的仓（解析软链后往上两级）。
   - 成立要三项都有：`.git`、`setup.sh`、`db-llm-upgrade/SKILL.md`。
   - 都不成立 → 停下，给出安装公开仓的命令。
2. **核对远端**：`origin` 必须是公开仓 `laodao-ai/db-llm-skills`。不符就停下，不再试下一个目录，不 pull，不跑 `setup.sh`。
   - 指向开发仓 `laodao-ai/db-llm`（PRIVATE）时单独报错。
   - 开发仓名是公开仓名的前缀，所以判定锚在串尾，别改成子串匹配。
3. **pull**：`git -C <checkout> pull --ff-only`
   - 非 ff（本地被改过）→ 停下报告，不强推；提示"运行 checkout 只读，改动应发生在开发 checkout"。
   - detached HEAD → 提示先 `git -C <checkout> checkout main`。
4. **setup**：`bash <checkout>/setup.sh`
   - 刷 skills 软链到 `~/.claude/skills/` 和 `~/.agents/skills/`（并清理 `~/.codex/skills` 本仓自属旧项）。
5. **展示**：`git -C <checkout> describe --tags --always --dirty` + `git -C <checkout> log --oneline -5`。向用户汇报用的是哪个目录、版本与最新变更。
6. **提示**：Unix 软链模式下 git pull 自动反映最新；Windows 拷贝模式需重跑 setup.sh。

## 回滚

推坏一版时：`git -C ~/.skills/db-llm-skills checkout <上一已知良好 commit> && bash ~/.skills/db-llm-skills/setup.sh`。
运行 checkout 不在固定目录时，把路径换成脚本输出的目录。

## 注意

- 只升级公开仓 `laodao-ai/db-llm-skills` 的 checkout。开发 checkout（编辑代码的 clone）即使被定位到，也会在核对远端时拒绝。
- 脚本不删除目录。固定目录被别的仓占用时，修复命令用 `mv` 把它移到旁边再 clone。
- 姊妹仓 `pg-ops` 的运维线 skill 由 `/pg-ops-upgrade` 单独升级，两者各自只动自己的 checkout。
