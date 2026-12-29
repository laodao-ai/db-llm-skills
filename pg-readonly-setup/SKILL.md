---
name: pg-readonly-setup
description: 消费仓只读通道的单一入口——首次接入与重跑同一个入口：环境预检、配置文件自动创建、只读角色（`DB_USER`，缺省 `llm_readonly`）供给/收敛、首次字典采集、只读查询冒烟，由预检定位从哪一阶段接话。当用户说"接入向导"、"新项目接入 db-llm"、"onboarding 这个仓"、"从零配置只读通道"、"配置只读角色"、"初始化只读通道"、"llm_readonly 角色"、"SCHEMAS 改了重跑供给"、"密码漂移了"、"再接一个数据库"、"单库转多库"、"/pg-readonly-setup"时触发。不做查询——查询走 /pg-query-ro。开发库与其 owner 角色由 pg-ops 的 `/pg-dev-init` 建立（本仓是它的消费仓）；本 skill 只管只读通道 / 字典 / 查询这条线，不建库、不建 owner。
license: MIT
metadata:
  author: db-llm
  version: "3.0"
---

## 定位

消费仓只读通道的**单一入口**。把「环境预检 → 配置文件自动创建 → 用户填写连接信息 →
只读角色供给编排 → 首次字典采集 → 只读查询冒烟」串成一条可重入的流程，首次接入与重跑走
同一入口，由 preflight 定位从哪一阶段接话。快乐路径下人只需要在两个坐席里出现：一次填写
`.dbllm.env` 配置文件，一次（异步）由 DBA 执行生成好的 `setup.sql`。

本 skill 自己**不**发明任何新的判定或写库逻辑——预检是新脚本，其余全部编排既有的
`pg-dict` / `pg-query-ro` 两个 skill 入口与自身的供给编排脚本，原样尊重它们的退出码契约。

**敏感信息不进对话**：数据库连接信息（host/port/db/password）不通过访谈收集——配置文件由
脚本按引擎模版生成，用户在编辑器中自行填写。

## 单库与多库

一个项目可以接一个库（单库），也可以接多个库（多库）。预检之前先在项目根列出配置文件名。
只看文件名，MUST NOT 读内容。

```bash
find .dbmeta/ -mindepth 1 -maxdepth 2 -name '.dbllm.env*' -not -path '*/db-readonly/*'
```

| 列出的文件在哪 | 布局 | 做什么 |
|---|---|---|
| 一个都没有（或没有 `.dbmeta/`） | 未接入 | 只接一个库：不带 `--db`。一开始就要接多个：带 `--db <库名>` |
| 只在 `.dbmeta/` 根下 | 单库 | 不带 `--db`。要加第二个库：先走「单库转多库」 |
| 只在 `.dbmeta/<库名>/` 下 | 多库 | 先选库，带 `--db <库名>` |
| 两处都有 | 混用 | 跑预检，按 `db_select` 处理 |

只有 `.dbllm.env` 与 `.dbllm.env.example` 这两个确切文件名算配置，`.bak` 之类不算。子目录名不合规
（如 `ERP/`）时，不带 `--db` 跑一次预检并转述报错。不要拿这个目录名当库名传。

多库时：

- 本文其余各处的 `.dbmeta/` 一律指 `.dbmeta/<库名>/`。下列几处例外，按原文写的位置理解：
  - 库清单 `.dbmeta/README.md`
  - `.gitignore` 里的忽略规则
  - 「单库转多库」与「撤回到单库」两节
  - 说明「其它项目」取值位置的地方
- 没有默认库。用户没说清接哪个库时 MUST 问，不要猜。
- **同一次接入的每个命令 MUST 带同一个 `--db`**：预检、供给、`pg-dict.sh`、`pg-query-ro.sh`。
- `.dbmeta/README.md` 是库清单，只用来看各库用途。刚迁移或新克隆时它可能不存在。
- 库名是目录名，不必等于 `DB_NAME`。只能用小写字母、数字、`_`、`-`，以字母或数字开头，且不能是
  `db-readonly`。

## 执行

```bash
<skill-dir>/scripts/preflight.sh [--db <库名>]
```

零 DB、零网络，stdout 输出单个 JSON 对象：

```json
{"checks": {"<check_id>": {"status": "ok|fail|skip", "detail": "..."}},
 "stage": "<resume-stage>",
 "blockers": ["<check_id>", ...]}
```

退出码语义：`0` = 预检本身完成（结论都在 JSON 里）；`1` = 预检自身跑崩了（内部错误），
把 stderr 贴给人，不往下走。

`stage` 值域固定：`deps → gitignore → config → provision → collect → smoke →
done-unknown`。这是**起点建议**，不是权威判定——`provision` 及之后的真实进度预检静态不可知，
权威判定来自实际跑一次底层脚本的退出码。

密码字段在 JSON 里只呈现 `absent|placeholder|set` 三态，**永远不含值**。

多库时多两个检查项。单库项目正常时不出现它们。

- `db_select`：选库结果。`ok` 时细节含所选库名。
- `port_conflict`：所选库与其它库的本机端口是否冲突。所选库的配置可解析时才有。

`preflight.sh`、`readonly-setup.sh`、`pg-dict.sh` 只接受 `--db` 和 `-h`/`--help`，其它参数退出 1。
`--db` 允许指定还不存在的库，预检不创建任何文件。库名不在已列出的库里时，先向用户确认是要新增库，
还是写错了。

## `db_select` 失败时

先看这一项，再看 `stage`。按 `detail` 里的原因问人，**MUST NOT 调用 `readonly-setup.sh`**。
预检的 stderr 里有对应的 fix，一并转给用户。

| `detail` 里的原因 | 做什么 |
|---|---|
| 没有指定数据库 | 列出库名问用户接哪个，再带 `--db` 重跑预检 |
| 本项目只有一个数据库 | 库名来自 `DBLLM_DB`：让用户 `unset DBLLM_DB`。来自 `--db`：去掉参数。确实要第二个库：走「单库转多库」 |
| 根目录和子目录都有配置 | 把 fix 里的两种处理方法转给用户，由人处理 |
| 库名不合法、`--db` 后面没有库名 | 问用户正确的库名 |
| 目录名不能用作库名、是符号链接或不是目录、只差大小写 | 把 fix 转给用户，由人改目录 |

## stage 处置

拿到 JSON 后先看 `blockers` 是不是空的——这是唯一决定「能不能往下走」的字段。再看 `stage`
决定从哪一步接话：

- `deps` → 缺 psql/python3，或本地 db-llm 安装不完整。按 `checks` 里对应项的 `detail`
  给出该平台的安装指令（macOS: `brew install libpq`，Linux: `apt`/`yum`）；引擎安装不完整
  则指向 `./setup.sh` 重装。**不要自动执行任何安装命令**——只给指令，等人装完重跑预检。

- `gitignore` → `.gitignore` 未覆盖 `.dbmeta/.dbllm.env` 或 `.dbmeta/db-readonly/` 路径，
  或这些文件已进 git 索引。按 `gitignore_*` 各项的细节分两种处置：
  - 缺规则：**自动写入** `.gitignore` 追加行（不需要人确认），写入后**重跑预检**确认 `blockers` 清空。
  - 细节含「已在 git 索引」：把细节原文转述给人，由人执行移出索引与换密，agent 不代做；完成后重跑
    预检。该项同时缺规则时，规则仍由向导自动追加；只是不缺规则时 MUST NOT 追加 `.gitignore` 行。

  多库时追加的是下面两条，写在 `<项目根>/.gitignore`。项目根是 git 仓的子目录时，写在仓根
  匹配不到。以细节里给出的路径为准。

  ```
  .dbmeta/**/.dbllm.env
  .dbmeta/**/db-readonly/
  ```

  `gitignore_config` 为 `ok` 但细节说「也被忽略」时，字典或 `.dbllm.env.example` 进不了 git。
  这不阻断，也可能是用户有意的：把细节转给用户，由用户决定，agent 不自动改这条规则。
  整个 `.dbmeta/` 被忽略时，只加 `!…example` 例外规则不生效，要按细节换成两条具体规则。

- `config` → 配置文件缺失或字段仍为占位符。执行配置文件创建规则（见下方）：仅当
  `checks.config_file` 不为 `ok` 时调用 `readonly-setup.sh` 一次；文件已存在则不调脚本。然后告诉用户
  编辑 `.dbmeta/.dbllm.env` 填入连接信息，等用户确认后重跑预检验证。
  `config_file` 的细节提到「同机其他用户可读」时，把其中的 `chmod 600` 命令转给用户执行。这一项不阻断，
  重跑供给也会自动收紧权限。
  `port_conflict` 失败时也停在这一步：把细节转给用户，由人给其中一个库换端口（隧道模式改
  `SSH_LOCAL_PORT`），改完重跑预检。

- `provision` → 只读通道未就绪（密码仍为占位符，或 `setup.sql` 在途）。跳过配置，直接跑
  `<skill-dir>/scripts/readonly-setup.sh`，由它判定是首次生成还是等 DBA。

- `collect` → 只读通道已就绪但 `.dbmeta/` 还没有字典树。直接调用 `pg-dict.sh`。

- `smoke` → 字典树已存在。跑一次冒烟查询确认全链路。

  `collect` 与 `smoke` 有同一个例外：本次接入刚填入已有密码、还没跑过 `readonly-setup.sh` 时，先按
  「配置文件创建规则」第 5 步跑一次。

- `done-unknown` → 静态信息已经看不出更多，把 `checks` 全量转述给人自己判断。

## 配置文件创建规则

当 `stage` 为 `config` 时，按以下顺序执行：

1. **文件不存在**（`checks.config_file` 不为 `ok`）：调用 `<skill-dir>/scripts/readonly-setup.sh`
   一次。脚本退出码 1 并提示填写，这是预期结果。
2. **两个文件由脚本生成**：`.dbmeta/.dbllm.env.example`（git-tracked，供团队参考格式；已存在不覆盖）
   与 `.dbmeta/.dbllm.env`（权限 0600），内容都取自引擎模版。agent MUST NOT 自己 `mkdir` 或复制。
3. **文件已存在**（`checks.config_file` 为 `ok`）：MUST NOT 调用脚本，只让用户编辑。脚本此时会直接
   进入生成步，抢先写入密码。
4. **告知用户需要填写的字段**：
   - `DB_HOST` — PostgreSQL 主机地址（直连模式必填；`SSH_HOST` 有真值时不读取）
   - `DB_PORT` — 端口（直连模式必填，已有默认值 5432；`SSH_HOST` 有真值时不读取）
   - `DB_NAME` — 数据库名（必填）
   - `DB_USER` — 只读角色名（默认 `llm_readonly`）；若集群上该名可能已被其它项目或旧脚本占用，
     改成带项目名的值如 `llm_readonly_<project>`
   - `DB_PASSWORD` — 三选一：新建角色 → 留 `CHANGE_ME` 不动，后续自动生成；复用同集群其它项目
     经本套件建的角色 → 从该项目 `.dbmeta/.dbllm.env` 拷 `DB_PASSWORD`（前提：不同库，
     或同库且 `SCHEMAS` 一致）；密码拿不到 → 把 `DB_USER` 改为专用名并留 `CHANGE_ME`。
     本项目另一个库的角色同理，见「同一实例上的两个库复用只读角色」
   - `SCHEMAS` — 采集范围（可选，留空 = 全库）
   - `SSH_HOST` 等 SSH 段（可选，仅数据库在跳板机之后时需要）——填好即可，连接层会在采集/查询前
     自动确保隧道就绪，不需要额外命令；字段说明见 `db-llm-shared/.dbllm.env.example` SSH 段注释。
     按用户的网络情况指向该段的场景编号（1 直连 … 6 外部管理隧道）

   以上选择由用户在编辑器里完成，agent 不替用户选、不改文件。
5. **等用户确认**填写完成后，重跑预检验证必填连接字段已从 `placeholder` 变为 `set`（直连模式为
   `DB_HOST`/`DB_PORT`/`DB_NAME`；隧道模式只看 `DB_NAME`，且 `ssh_fields` 为 `ok`）。`DB_PASSWORD`
   留 `CHANGE_ME` 时 `stage` 应为 `provision`。填的是已有真实密码时预检会给 `collect`（仓里
   已有字典时给 `smoke`），两种都先运行一次 `<skill-dir>/scripts/readonly-setup.sh`（生成脚本、检查连接、
   做权限审计），退出码 0 才继续采集或冒烟，非 0 按「退出码翻译」处理。退出码 0 后直接进「采集与冒烟」（`setup.sql` 已生成，重跑预检会给
   `provision`）。该角色在本库没授权过时，脚本退出码 2，`needs-human.md` 会写明请 DBA 在本库执行
   `setup.sql`

**MUST NOT 在对话中收集 host/port/db 等连接信息**——这些信息由用户在编辑器中直接写入
配置文件，不经过大模型。

## 供给编排（REQ-IN-3）

把开发库的只读角色（缺省 `llm_readonly`）从零供给到「探针可用」收拢成一个可重复运行、直到成功为止的
入口。跑之前不需要知道 SQL——本 skill 不执行任何用户查询，那是 `/pg-query-ro` 的职责。

**工具链自身不再持有或使用任何管理员/DBA 凭据**（ADR-0006）：本 skill 只生成一份人可读的 SQL 脚本，
特权语句由 DBA 亲手执行；本 skill 进程发起的每一次数据库连接都只用 `.dbllm.env` 里的只读凭据。

### 五步编排

```bash
<skill-dir>/scripts/readonly-setup.sh [--db <库名>]
```

多库时，连库前还会检查两项，不过就退出 1：

- 所选库含密码的文件都被 git 忽略（`.dbllm.env`、`setup.sql`、`userlist-fragment.txt`）
- 所选库与其它库的本机端口不冲突

原样调用，**不重实现它的判定，不绕过任何一步**。脚本按序执行五步，在**首个未满足处停止**：

| 步骤 | 检查 | 未满足时 |
|---|---|---|
| ① 配置 | `.dbmeta/.dbllm.env` 是否存在、当前连接模式的必填字段是否填写（直连为 DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD；隧道为 DB_NAME/DB_USER/DB_PASSWORD） | 配置文件本身缺失 → 与 `pg-dict` 共用的自举：脚本生成 `.dbllm.env.example` 与 `.dbllm.env` 两个文件并提示填写，退出码 1；文件在但必需字段缺失 → 退出码 2，写 `.dbmeta/db-readonly/needs-human.md` |
| ② 生成 | 调用 `db-llm-shared/ro-generate.sh`（纯文本，零 DB 连接） | 产出 `.dbmeta/db-readonly/setup.sql`（0600）与 `userlist-fragment.txt`（0600）；`.dbllm.env` 的 DB_PASSWORD 仍是占位值 `CHANGE_ME` → 生成随机密码并写回 `.dbllm.env`（0600）与 setup.sql；已有可用密码则复用、不轮换。**本步成功不停下**，直接进 ③；生成器自身的 fail-loud（退出码 1，配置/标识符/git-ignore 守卫错误）原样传播 |
| ③ 连接就绪 | 先看 `.dbllm.env` 的必填连接字段（直连为 DB_HOST/DB_PORT/DB_NAME，隧道只有 DB_NAME）是否仍是占位值，再以其凭据尝试连接 | 退出码 2，区分三种根因：(a) 必填连接字段仍是 `CHANGE_ME`（密码能生成，连接目标猜不出来）→「编辑 `.dbllm.env` 填入真实连接信息后重跑」；(b) 角色不存在（或 PgBouncer `auth_query` 模式下的 `no such user`）→「请以 DBA 身份执行 setup.sql，完成后重跑本 skill 并删除脚本」；(c) 认证被拒（经 PgBouncer 时无法细分「角色不存在」与「密码不同」）→ `needs-human.md` 按固定顺序给六项整改：核验 `pg_roles` 是否有该角色 → 无此行转 DBA 执行 `setup.sql` → 有此行且属其它项目共享角色则从其 `.dbllm.env` 拷密码复用（前提：不同库，或同库且 `SCHEMAS` 一致）→ 密码拿不到或 `SCHEMAS` 不同则手动改 `DB_USER` 为专用名（本脚本不代改）→ 确认本仓独占该角色才请 DBA 执行 `ALTER ROLE ... PASSWORD ...`（附「会改掉其它消费方密码」警告）→ 仅 PgBouncer `auth_file` 模式才贴 `userlist-fragment.txt` 并 RELOAD |
| ④ 校验 | 调用 `db-llm-shared/ro-verify.sh`：六面有效访问审计 + 只读会话探针。六面为：① 角色标志（SUPERUSER/CREATEDB/BYPASSRLS/REPLICATION/CREATEROLE）与角色成员关系；② schema CREATE / 库级 CREATE-TEMP；③ 任何表的非 SELECT 权限、任何序列的 USAGE/UPDATE（跨全部 schema，不限 `SCHEMAS`）；④ 范围外 schema USAGE / 表 SELECT 残留；⑤ 对象所有权、dblink*/postgres_fdw 逃逸面；⑥ PUBLIC 伪角色复核 + **SECURITY DEFINER 函数对 PUBLIC 或只读角色开放 EXECUTE**（范围外 fail-closed，范围内仅报告）。另有四项附加检查（default ACL 漂移、非目标库 CONNECT、范围内表 owner 无 default-ACL 登记、范围内 schema 缺授权）。消费仓 MUST NOT 为这些面另写自己的守卫脚本 | 审计命中 → 退出码 2，`needs-human.md` 附现成整改 SQL（`REVOKE`/`ALTER`，交 DBA）；范围内 schema 没有授权 → 退出码 2，`needs-human.md` 请 DBA 在本库执行 `setup.sql`；探针失败（角色对 PG 已就绪但 PgBouncer 未认可等）→ 退出码 1，见下方「PgBouncer 两种认证模式」子节 |
| ⑤ 完成 | 全部通过 | 退出码 0，打印「只读通道可用」 |

**从零到可用需要运行两到三次**（下文「必填连接字段」直连为 DB_HOST/DB_PORT/DB_NAME，隧道只有
DB_NAME）：`.dbllm.env` 的必填连接字段已是真实值、只差角色时是**两次**——第一次
在 ③ 停下提示交 DBA 执行 `setup.sql`，DBA 执行完成后第二次运行走完 ③④，打印「只读通道可用」。
全新项目是**三次**：第一次因没有配置文件，只生成 `.dbllm.env.example` 与 `.dbllm.env` 并退出 1，
不生成 `setup.sql`；填好后第二次 ② 生成 `setup.sql`、③ 停在「角色不存在」（分支 b）；DBA 执行完
`setup.sql` 后第三次才走完 ③④。分支 a 只在配置文件已存在、必填连接字段仍是 `CHANGE_ME` 时出现。

退出码翻译：

- **exit 0**「只读通道可用」→ 直接进入下一节「采集与冒烟」。
- **exit 2** 需要人类介入，stdout 只有一行 `.dbmeta/db-readonly/needs-human.md` 路径。
  agent 读这份文件的原文，翻译成「谁做什么、做完后怎么续跑」。四种子情形只转述文件里实际
  写的整改内容，不要脑补文件之外的额外步骤：
  - **角色不存在**（坐席 1 快乐路径终点）：呈现 `setup.sql` 路径与
    `needs-human.md` 路径，明确告诉人 DBA 只需要 `CREATEROLE`（**不需要 superuser**）就能
    执行这份脚本，然后说「DBA 执行完后重跑 `/pg-readonly-setup` 续接」，本坐席到此结束。
  - **认证被拒**：按 `needs-human.md` 内的顺序完整转述六项，不挑选、不改序（核验角色是否
    存在 → 无此行转 DBA 执行 `setup.sql` → 有此行且属其它项目共享角色则拷密码复用 → 密码
    拿不到或 SCHEMAS 不同则改 `DB_USER` 专用名，仅指路、不代改 → 确认独占后才请 DBA
    `ALTER ROLE` 同步密码，`ALTER ROLE` 的共享警告必须带上 → 仅 PgBouncer `auth_file` 模式
    才贴 `userlist-fragment.txt`），落在通用指引（既非「角色不存在」也非「认证被拒」的连接
    失败）时 agent MUST 读 `<details>` 脱敏详情：若详情显示连接已建立（认证阶段错误串）
    则向人说明 needs-human.md 的 cause（网络/PgBouncer 未起/连接信息有误）不准，并指向认证
    类整改，不复述其中的连接项核对步骤。
  - **审计命中**：转述 `needs-human.md` 里的 `REVOKE`/`ALTER` 整改 SQL，只交给 DBA。
  - **在本库缺少授权**：转述缺哪些 schema，请 DBA 在本库执行 `setup.sql`，然后重跑本 skill。文件里
    同时有整改 SQL 时，先执行整改 SQL，再执行 `setup.sql`。
- **exit 1** 硬错误：按 stderr 的 problem/cause/fix 转述。若指向探针失败（④ 校验阶段，PgBouncer
  认证模式相关）——转述判别命令（`grep -E '^(auth_type|auth_file|auth_query)' <pgbouncer.ini>`）
  与分支，见下方「PgBouncer 两种认证模式」子节。

### generate 生成什么

`ro-generate.sh` 是纯文本函数——给定 `DB_USER`/`SCHEMAS`/当前密码状态，产出确定性的 `setup.sql`：
一个幂等的 `DO $$` 块，内含执行前危险角色审计（既存角色若已带 `SUPERUSER`/`CREATEDB`/`BYPASSRLS`/
`REPLICATION`/成员关系/任一表的非 SELECT 权限，直接 `RAISE EXCEPTION` 中止、零变更）、
`CREATE ROLE`（幂等，已存在不重设密码）、属性收敛（`CONNECTION LIMIT 5`、角色级超时、
`NOCREATEROLE NOINHERIT`）、以及**在执行时刻**按 `SCHEMAS` 展开的 `GRANT`/`REVOKE`/
`ALTER DEFAULT PRIVILEGES`（scope 判定发生在 DBA 执行脚本那一刻，不是生成那一刻，脚本改动后库结构
变化也能收敛）。生成阶段本身不连接数据库，脚本本身在真正被 DBA 执行前不改变任何东西。

### PgBouncer 两种认证模式

如果开发库经 PgBouncer，④ 的探针（经 `db-llm-shared/ro-session.sh` 走完整只读会话链路）失败一次（角色已在
PG 建好，但 PgBouncer 尚未认可）时，**先判别** PgBouncer 用的是哪种认证模式：

```bash
grep -E '^(auth_type|auth_file|auth_query)' <pgbouncer.ini>
```

- **仅命中 `auth_query=`（不含 `auth_file=`）**（纯 `auth_query` 模式）：`userlist-fragment.txt`
  不适用——按上方「五步编排」③ (c)「认证被拒」的六项整改顺序排查（角色可能确实没建、或密码/权限没同步到
  `auth_query` 查询的角色表）。
- **仅命中 `auth_file=`**（`auth_file` 模式）：终端会指向 ② 已生成的
  `.dbmeta/db-readonly/userlist-fragment.txt`（0600，一行 `"角色名" "密码"`），提示粘贴进
  PgBouncer 的 `userlist.txt` 并 `reload`。粘贴完成、reload 后**删除该片段文件**，再重跑本
  skill 完成 ④ 的探针。

两者都命中（**混合配置**：`auth_file` 对已列入 `userlist.txt` 的用户优先、`auth_query` 只兜底未列入者）
⇒ 角色若在 `userlist.txt` 有旧条目，仍需更新 fragment 并 `reload`；先向 DBA 确认该角色实际走静态
文件还是动态查询，**MUST NOT 仅凭 `auth_query=` 在场就判 fragment 不适用**。
两者都判不出（`auth_type=trust/hba`、键在 include 文件里、或未经 PgBouncer 直连）⇒ 先向 DBA
确认生效的认证后端，不默认贴 fragment。

### 既存角色与共享前提

`DB_USER`（缺省 `llm_readonly`）可以被同一集群的多个消费仓共享，但共享有前提：

- **跨库共享合法**：不同数据库各自独立的权限空间，同名角色在不同库里各自 `GRANT`/`REVOKE`，互不干扰。
- **同库共享须 `SCHEMAS` 一致**：同一个库被多个消费仓共用同一角色时，各仓的 `SCHEMAS` 声明必须
  一致——否则后跑的仓会把先跑的仓的授权范围之外的 schema 权限当作「越界」而 `REVOKE` 掉，
  并让 `ro-verify.sh` 的六面审计④误报。
- **同库共享还须 owner 一致**：`setup.sql` 里的 `ALTER DEFAULT PRIVILEGES FOR ROLE current_user`
  只覆盖「执行 setup.sql 的那个账号」日后新建的表。若同一个库里还有别的 owner 会在目标 schema
  建表，初始审计能过（`GRANT SELECT ON ALL TABLES` 覆盖存量表），但那个 owner 之后新建的表对只读
  角色仍会拒绝访问。共享前提因此要加一条：**所有会在目标 schema 建对象的 owner 都已配置对应默认
  权限**——做不到就请 DBA 以每个 owner 的身份各跑一次
  `ALTER DEFAULT PRIVILEGES [FOR ROLE <owner>] IN SCHEMA <s> GRANT SELECT ON TABLES TO <DB_USER>`。
  本 skill 不检测 owner 分布（与 `SCHEMAS` 冲突同为文档前提，Non-Goal）。
- **密码真相源是先接入方**：库内取不回已设置的密码（PostgreSQL 不存明文），复用密码只能从
  先接入该角色的项目的 `.dbmeta/.dbllm.env` 里拷贝。先接入方是本项目的另一个库时，从
  `.dbmeta/<另一库名>/.dbllm.env` 拷贝。由人拷贝，agent 不读这些文件。
- **`ALTER ROLE` 只在独占时执行**：确认本仓独占该角色（没有其它消费仓在用）才能请 DBA 执行
  `ALTER ROLE ... PASSWORD ...`；否则会让所有共享该角色的项目一起密码漂移。
- **改名由人手动完成**：本 skill 与 agent 都不会自动把 `DB_USER` 改成专用名——密码拿不到或
  `SCHEMAS` 冲突时，只指路让开发者在编辑器里手动改名后重跑。
- **限额由共享方分摊**：`CONNECTION LIMIT 5` 与角色级 `statement_timeout`/
  `idle_in_transaction_session_timeout` 是角色级设置，多个消费仓共享同一角色时，这些限额被
  所有使用方共同分摊，不是每仓各自 5 个连接。

### DBA 只需 CREATEROLE，不需要 superuser

`setup.sql` 只对目标只读角色执行 `NOCREATEROLE NOINHERIT CONNECTION LIMIT 5` 与角色级超时设置、
`CREATE ROLE`/`GRANT`/`ALTER DEFAULT PRIVILEGES`——这些都是持 `CREATEROLE`（非 superuser）的账号可以
完成的操作。若目标角色在库内已经带有 `SUPERUSER`/`CREATEDB`/`BYPASSRLS`/`REPLICATION`/`CREATEROLE`
中的任何一个（多半是被人手工建过），脚本内嵌的执行前审计会在任何库变更前中止（`RAISE EXCEPTION`），
交给持有相应权限的账号先手动 `ALTER ROLE ... NO...` 清掉这些危险 flag 后再重新执行。

### 失败排查

任一步失败都会给 problem/cause/fix；退出码 2 的情形（① 缺键、②/③ 需要 DBA 介入、④ 审计命中）
统一去读 `.dbmeta/db-readonly/needs-human.md`（该路径也是当次运行 stdout 的唯一内容）。退出码 1 是
④ 探针失败（如 PgBouncer 未同步）或配置/连接层面的硬错误（`psql` 未安装等），直接看 stderr/stdout
提示。

## 采集与冒烟（REQ-IN-4）

供给报告 exit 0 之后，依次跑：

```bash
<pg-dict skill 入口>/scripts/pg-dict.sh [--db <库名>]
```

失败 → 原样转述 problem/cause/fix，**不进入冒烟**。

成功 → 跑一条冒烟查询：

```bash
<pg-query-ro skill 入口>/scripts/pg-query-ro.sh [--db <库名>] --sql 'SELECT 1'
```

- exit 0 → 进入终态总结。
- exit 1/2/3 → 按退出码语义转述。

## 终态总结（三要素）

1. **覆盖 schema 清单**
2. **`.dbmeta/` 产物根路径**
3. **三个后续入口指引**：`/pg-dict` 重采、`/pg-query-ro` 查询、配置改动 / `SCHEMAS` 改动后
   重跑本 skill

## 重入规则

任意时刻都可以重新触发本 skill——第一步永远是重跑 `preflight.sh`。

- 从 `stage` 给出的起点开始接话，但如果实际调用底层脚本得到的结果和 `stage` 的静态推导不
  一致，**以实际运行结果为准**。
- 重跑 **MUST NOT** 触发密码轮换——`ro-generate.sh` 本身的幂等语义已经保证「已有可用密码
  则复用，不重新生成」。

`preflight.sh` 的静态推导看不到 `SCHEMAS` 与密码值的变化——只读通道已就绪且字典树已存在时
静态起点恒为冒烟阶段。因此向导 SHALL 额外遵守以下三条规则：

- ① 用户明示 `SCHEMAS` 改动、密码漂移或要求重跑供给时，向导 MUST 无视静态起点、从供给阶段
  起跑供给编排，且 `SCHEMAS` 改动时无论供给编排退出码（可能仍是 0）向导 MUST 停在「交 DBA 执行新 `setup.sql`」、MUST NOT 进入采集，DBA 执行后再次触发才继续。
- ② 冒烟或采集以连接或认证类错误失败时（`needs-human.md`「连接被拒」或采集「无法连接开发库」，
  不要求区分认证被拒与不可达），向导 MUST 回到供给阶段而非只转述错误。
  例外：报错写明「连接超时」「采集无响应」或「隧道端口…数据库无响应」时，是网络或隧道不通，重跑供给没有用。
  向导 MUST 按报错里的 fix 先处理网络或隧道，再从原阶段重跑。
- ③ 供给编排报「只读通道可用」之后（① 的 `SCHEMAS` 待 DBA 情形除外），向导 MUST 接着执行
  字典采集（即使字典树已存在）再冒烟——`SCHEMAS` 同时决定授权范围与采集范围，重跑供给 SHALL
  顺带重采字典，MUST NOT 让二者脱节。

`SCHEMAS` 改动后必须重跑本 skill——供给编排会重新生成一份 `setup.sql`（内嵌新范围），但
**只有 DBA 再次执行这份新脚本，收窄/新增的范围才会真正在库内生效**：生成本身零连接，不会替
你把旧范围的权限 `REVOKE` 掉。既有健康角色下脚本会退出 0，由向导（①）停在交 DBA。

## 新增第二个库

项目已是多库时直接做。项目还是单库时先做「单库转多库」。下面以新库 `crm` 为例。

1. `preflight.sh --db crm`。缺忽略规则时按 `gitignore` 处理。
2. `readonly-setup.sh --db crm`。它在 `.dbmeta/crm/` 生成两个文件后退出 1，这是预期结果。
3. 请用户编辑 `.dbmeta/crm/.dbllm.env`。提醒两点：
   - 两个库在不同实例上且都走隧道时，各用不同的 `SSH_LOCAL_PORT`。缺省都是 `15432`，不改会报冲突。
   - 两个库在同一实例上时，`SSH_*` 可以照抄已有库，只改 `DB_NAME`，两个库共用一条隧道。
4. 重跑 `preflight.sh --db crm`，之后按 `stage` 走完供给、采集、冒烟，命令都带 `--db crm`。

## 同一实例上的两个库复用只读角色

角色属于整个 PostgreSQL 实例，授权按库分开。两个库可以用同一个 `DB_USER`：

- 人从 `.dbmeta/<已接入库名>/.dbllm.env` 拷 `DB_PASSWORD`，填进新库的配置。
- 新库仍要请 DBA 在新库执行它自己的 `setup.sql`，授权才生效。
- 没拷密码时会生成一个新密码，连接时报认证被拒。`needs-human.md` 会给出取值位置。
- 工具和 agent 都不复制密码。也可以给新库换一个专用的 `DB_USER`。

## 单库转多库

**迁移由人执行。** agent 给出步骤和命令，不代为移动目录。命令在项目根执行。

开始前：

- 先把所有使用本项目的机器升级（`/db-llm-upgrade`）。旧版本忽略 `--db`，会在 `.dbmeta/` 根下
  生成一份空配置，之后报布局混用。
- `.dbmeta` 本身是符号链接时，先换成真实目录。

步骤（`erp` 是给现有库起的名字）：

1. 改 `<项目根>/.gitignore`，把单库的忽略规则换成下面两条。新规则同时匹配新旧位置。

   ```
   .dbmeta/**/.dbllm.env
   .dbmeta/**/db-readonly/
   ```

2. 移动目录。

   ```bash
   [ ! -e .dbmeta.tmp ] && mv .dbmeta .dbmeta.tmp && mkdir .dbmeta && mv .dbmeta.tmp .dbmeta/erp
   ```

   `.dbmeta.tmp` 已存在时命令不执行。先弄清里面是什么，不要直接删。
   中断时密码文件停在 `.dbmeta.tmp/`，忽略规则匹配不到它。恢复之前不要 `git add`。

3. 运行 `/pg-dict`，带 `--db erp`。它生成库清单，并更新字典文件里的旧路径。
4. 运行 `/pg-readonly-setup`，带 `--db <新库名>`，按「新增第二个库」接入第二个库。

先改规则再移动目录。漏改时，工具拒绝连库并给出这两条规则。

### 撤回到单库

**撤回由人执行。** agent 只给命令，不代为移动或删除。命令在项目根执行。

先看目录内容：

```bash
ls -A .dbmeta
```

应当只有 `erp` 和 `README.md`。还有别的库时，先把它们移到仓库之外。留在仓库里的其它位置，忽略规则
匹配不到，密码文件可能被提交。库清单里人写的用途会一起删除，需要的话先备份。然后执行：

```bash
[ ! -e .dbmeta.tmp ] && mv .dbmeta/erp .dbmeta.tmp && rm -f .dbmeta/README.md && rmdir .dbmeta && mv .dbmeta.tmp .dbmeta
```

`.dbmeta.tmp` 已存在时命令不执行。先弄清里面是什么，不要直接删。

`rmdir` 报目录非空时，立即用 `mv .dbmeta.tmp .dbmeta/erp` 恢复。然后清掉多出的文件，重做撤回。

失败时密码文件停在 `.dbmeta.tmp/` 里，忽略规则匹配不到它。恢复之前不要 `git add`。

撤回后运行一次 `/pg-dict`，把字典里的路径改回 `.dbmeta/`。

退回旧版本的 db-llm 之前也要先撤回，旧版本读不到多库配置。

## 安全边界

- **敏感信息不进对话**：数据库连接信息由用户在编辑器中直接写入 `.dbllm.env`，不通过
  访谈收集。agent 可以看到 preflight 报告的字段三态（absent/placeholder/set），但**永远
  看不到也不需要看到**密码的实际值（host/port/dbname 会出现在采集与诊断日志中，属非密钥配置信息）。
- **密码永远不进对话**：密码只出现在 0600 权限的 `.dbllm.env`/`setup.sql`/
  `userlist-fragment.txt` 三个文件里，且只由受控脚本经 `PGPASSWORD` 环境变量使用。
- **generate 之后 agent MUST NOT 读三个明文文件**：`.dbmeta/.dbllm.env`、
  `.dbmeta/db-readonly/setup.sql`、`.dbmeta/db-readonly/userlist-fragment.txt`——不管是直接
  `Read` 工具还是 `cat` 等手段，一律不做，三者都内嵌明文密码。预检的三态报告已经替代了
  "读内容确认状态"这件事。多库时每个 `.dbmeta/<库名>/` 下的同名文件同样禁读，不限本次所选的库；需要了解 `setup.sql` 逻辑时读本仓 `db-llm-shared/ro-generate.sh` 模板，
  不读产物。
- **agent MUST NOT 以任何手段（`Edit`/`Write`/`sed`/`echo` 重定向等）改写 `.dbmeta/.dbllm.env`
  的任何字段（含 `DB_USER`）**，多库时包括每个 `.dbmeta/<库名>/.dbllm.env`——复用密码、改角色名都只能指路让开发者在编辑器里改；该文件
  的唯一机器写入面是 `ro-generate.sh` 对密码字段的就地替换。
- **特权语句零执行**：本向导全链路**不执行**任何 `CREATE ROLE`/`GRANT`/`REVOKE`/`ALTER ROLE`
  ——执行永远是 DBA 拿着 `setup.sql` 手动做的事。
- **诚实边界**：「2 坐席」是快乐路径的估算描述，不是数值承诺。
