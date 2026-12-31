# db-llm

独立、全局安装的 **大模型访问 PostgreSQL 数据库 skill 仓**：从任意 PG 库的 `pg_catalog` 采集元数据，
渲染成消费仓可读的数据字典（`.dbmeta/`），并提供只读角色开通、只读即席查询与单条 SQL 预校验通道。
从一个消费项目里抽出，成为可服务任意 PostgreSQL 项目的独立引擎（见
ADR-0003）。

> **定位不焊死「只读」**：当前实现的角色供给是只读（`llm_readonly`），但本仓要解决的问题是
> 「大模型怎么安全地访问数据库」——权限档位是实现细节，见
> `openspec/issues/open/todo/T77.md`（dev 库允许写、生产库
> 仍只读的档位规划）。

> **姊妹仓**：运维线（把 PostgreSQL 服务本身立起来并运维）在
> [`laodao-ai/pg-ops-skills`](https://github.com/laodao-ai/pg-ops-skills)。两仓经**文档级消费关系**
> 相连（ADR-0008），无代码依赖：本仓
> 用 pg-ops 的 `/pg-dev-init` 建自己的开发/测试库，除此之外互不引用。

`setup.sh` 把各 skill symlink 到 `~/.claude/skills/` 与 `~/.agents/skills/`，任何 PG 项目全局可用。

**边界判据（唯一一条）**：不知道消费项目存在的东西才在这里。凡是引用某个项目的二进制、
schema 名、CLI 子命令、制品布局的，留在那个项目的 `hack/`，通过薄包装调用本仓。这条判据同样把
「把 PG 服务本身立起来并运维」的职能挡在外面——那是 `pg-ops` 的边界，不是本仓的。

本仓是**引擎**：消费项目经 `.dbmeta/.dbllm.env`（只读口令，模型可读、按行解析不 `source`，
ADR-0006）接入。同时它也是**自己的消费仓**（「测试也是消费」）——有自己的开发/测试库、自己的
`.pg-ops/`（pg-ops 消费凭据）与仓根 `.dbmeta/`，用自己的 skill 做自己的开发与测试。这与上面那条
边界判据不矛盾：判据约束的是 **skill 的内容**（引擎一行都不能提某个消费项目的名字与布局），不是
仓里有没有库和 `.dbmeta/`——引擎自己吃狗粮是对的。

## Skills

| skill | 做什么 |
|---|---|
| `pg-readonly-setup` | 消费仓只读通道的单一、可重入入口：环境预检 → `.dbmeta/.dbllm.env` 自动创建 → 只读角色（`DB_USER`，缺省 `llm_readonly`）生成/verify 供给 → 首次 `/pg-dict` 采集 → `/pg-query-ro` 冒烟，由预检定位从哪一阶段接话 |
| `pg-dict` | 从开发库 `pg_catalog` 生成/再生数据字典到仓根 `.dbmeta/`（按 schema / 按对象分文件，人与 LLM 双读），并处理孤立注记的人工判断 |
| `pg-query-ro` | 面向 agent 的即席只读查询唯一入口：以只读角色跑单条 SELECT/WITH/EXPLAIN/SHOW，结果落 `build/pg-query-ro/`，不进终端刷屏 |
| `pg-sql-check` | 对单条即席 SQL 语句（含写语句）用只读角色跑 `PREPARE` 核验，验列名 / 类型 / 参数占位是否对得上真实 schema——只 `PREPARE`，不 `EXPLAIN`、不执行、零写入 |
| `db-llm-upgrade` | 升级本机运行 checkout（`~/.skills/db-llm-skills` 优先，其次是脚本所在的仓）：pull → setup → 显示版本 |

规划中的 skill、实施顺序、卡点与规格来源，见 **[`docs/skills-roadmap.md`](docs/skills-roadmap.md)**——那是 skill 规划的唯一真相源，新增 / 改名 / 去重先在那里落位。

## 安装

```bash
git clone https://github.com/laodao-ai/db-llm-skills.git ~/.skills/db-llm-skills   # 运行 checkout（真 clone，不是软链）
bash ~/.skills/db-llm-skills/setup.sh            # 幂等；Unix symlink，Windows 拷贝
```

之后升级用 `/db-llm-upgrade`（pull → setup → 显示版本）。开发改动在另一份开发 checkout 里做、push 后
在运行机跑升级；运行 checkout 只读，勿在其中改代码。

## 使用

五个 skill 的总览（我该用哪个 · 按什么顺序 · 卡住了在哪一格，含流程图）见
**[`docs/skills-guide.md`](docs/skills-guide.md)**。

接入向导见上表 `pg-readonly-setup`——在消费仓根说「接入向导」/「配置只读通道」即可触发，
或直接 `/pg-readonly-setup`。

## Credential architecture（凭据架构）

每个数据库的配置与凭据集中在消费仓一个 git-ignored 文件里。单库项目是 `.dbmeta/.dbllm.env`，多库项目每库
一份 `.dbmeta/<库名>/.dbllm.env`（见下文「一个项目连多个数据库」）。仓内提供 git-tracked 的
`.dbllm.env.example` 模板供团队参考。DBA / 管理员凭据永不进入本工具链——见
ADR-0006。

**推荐入口**：跑 `/pg-readonly-setup`——只读通道唯一、可重入的入口。从零项目会走完整 onboarding
路径（建 `.dbmeta/`、生成配置文件与它的 example，接着串联供给 → 首次 `/pg-dict` 采集 → `/pg-query-ro` 冒烟）；已接入
项目（如 `SCHEMAS` 改了，或密码漂移了）则直接从供给阶段重入。大模型不经手凭据——由用户自己在编辑器里
填写 `.dbllm.env`。

只读角色的供给本身拆成两步：**generate**（纯文本生成器产出幂等的 `setup.sql`，由人类 DBA 手动执行）与
**verify**（工具链用只读凭据连接，跑一次六面有效权限审计——角色标志、schema/temp CREATE、非 SELECT 的
表与序列权限、越权残留、ownership/dblink 逃逸面、PUBLIC + **SECURITY DEFINER 函数 EXECUTE** 暴露面
——并探测完整会话路径）。消费项目应依赖此审计而非自建同类检查脚本；完整审计面清单见
`pg-readonly-setup/SKILL.md` 第④步与 `db-llm-shared/ro-verify.sh` 头注释。

**同一物理数据库被多个消费仓共用时，每个仓 MUST 用不同的 `DB_USER`**——`/pg-readonly-setup` 的作用域
收敛会 `REVOKE` 掉不再属于本仓 `SCHEMAS` 的任何 schema，两个仓共用一个角色会互相清掉对方的权限。

**开发库怎么来**：本仓自己的开发/测试库由姊妹仓 `pg-ops` 的 `/pg-dev-init` 建立——那是开发库 owner
凭据的供给方，本仓从不建库、不建 owner，产物写进仓根 `.pg-ops/`（模型 MUST NOT 读其内容——这是给
维护者的约束，规则原文在 pg-ops 仓侧）。

## `.dbmeta/` 与 Configuration

单库项目需要一个 git-ignored 的 `.dbmeta/.dbllm.env`——唯一同时装配置与数据库凭据的文件。输出
目录与配置文件被收拢进同一个固定的 `.dbmeta/` 目录（仓根，不可配置）。本节的路径按单库写；
多库项目换成 `.dbmeta/<库名>/`。`pg-dict`/`db-collect` 拒绝在没有
它的情况下运行，也不会回退猜测路径。按行解析为 `KEY=VALUE`（从不 `source`——原因见 `db-llm-shared/config.sh`
头注释）。未知 key 会被忽略。

首次运行（`.dbmeta/.dbllm.env` 缺失）时，`pg-dict.sh` 会自动建 `.dbmeta/`，并从
`db-llm-shared/.dbllm.env.example` 生成两个文件：`.dbmeta/.dbllm.env.example`（供参考，已存在不覆盖）与
`.dbmeta/.dbllm.env`（实际使用的配置，权限 0600）。然后退出请你填连接信息并跑 `/pg-readonly-setup`。
`/pg-readonly-setup` 首次运行生成同样两个文件。

消费项目的 `.gitignore` MUST NOT 整份忽略 `.dbmeta/`——`.dbmeta/.dbllm.env.example` 与
`.dbmeta/_relations.confirmed.yaml` 需要 git 跟踪。MUST 忽略 `.dbmeta/.dbllm.env`（凭据）与
`.dbmeta/db-readonly/setup.sql` / `.dbmeta/db-readonly/userlist-fragment.txt`（一行 `.dbmeta/db-readonly/` 覆盖两者）。
`db-llm-shared/ro-generate.sh` 在这些文件被 git-ignore 前拒绝写含口令的文件。

```
SCHEMAS=
DB_HOST=CHANGE_ME
DB_PORT=5432
DB_NAME=CHANGE_ME
DB_USER=llm_readonly
DB_PASSWORD=CHANGE_ME
RO_DEFAULT_LIMIT=200
RO_DENY_TABLES=
COLLECT_PARTITIONS=false
```

| Key | 必填 | 含义 |
|---|---|---|
| `SCHEMAS` | 否 | 逗号分隔的 schema 名，采集/渲染范围，也是 `/pg-readonly-setup` 授权只读角色的同一范围。空/缺省 = 全库。可被 CLI `--schema` 覆盖（仅 db-collect）。 |
| `DB_HOST` | 直连模式 | PostgreSQL host。`SSH_HOST` 有真值时不读取。 |
| `DB_PORT` | 直连模式 | PostgreSQL port，模板默认 `5432`。`SSH_HOST` 有真值时不读取。 |
| `DB_NAME` | **是** | 数据库名。 |
| `DB_USER` | 否 | 待供给/使用的只读角色名，默认 `llm_readonly`。同库多消费仓场景每仓 MUST 用不同值——见上「Credential architecture」。同时也是 `CREATE ROLE` 生成时的角色名。 |
| `DB_PASSWORD` | **是** | 只读角色密码。首次配置留 `CHANGE_ME`——`/pg-readonly-setup` 会生成随机 `[A-Za-z0-9]` 密码并写回。 |
| `RO_DEFAULT_LIMIT` | 否 | `pg-query-ro` 在查询未带 `--limit`/`--no-limit` 时的默认行数上限，默认 200。 |
| `RO_DENY_TABLES` | 否 | 禁止 `pg-query-ro` 查询的表，逗号分隔，每项写成 `schema.表名`，默认不限制。引用这些表的语句（含 `EXPLAIN`）在连库前被拒绝，退出码 3。只防误用，不是权限：经视图或函数间接读取查不出来，要真正禁止读取还需收回授权。`pg-sql-check` 不受影响。 |
| `COLLECT_PARTITIONS` | 否 | `pg-dict` 是否采集分区子表，只接受 `true`/`false`，默认 `false`。`false` 时只采集分区父表，并提示跳过了多少张子表；子表自有的索引、约束和存储参数不会进字典。`true` 时子表多的库可能超过 60 秒采集上限。旧版本升级后会删除哪些字典文件，见 `pg-dict/SKILL.md`「分区子表」节。 |
| `SSH_HOST` | 否 | 跳板机地址。非空且 `!= CHANGE_ME` 时启用 SSH 隧道模式——连接层会在每次连接前自动确保隧道（未监听则起、已监听则复用），并探测数据库有无响应。启用后 `DB_HOST`/`DB_PORT` 不必填——两个值由隧道确定（引擎取 `localhost` 与 `SSH_LOCAL_PORT`），配置里留着旧值也只是被忽略。完整 `SSH_*` 字段集（端口/用户/本地端口/远端 host/远端端口/密钥文件/密码）见 `db-llm-shared/.dbllm.env.example`。 |

凭据只经 `PGPASSWORD` 环境变量传给 `psql`/libpq（从不进 argv、从不字符串拼进 SQL）。连接受
`PGCONNECT_TIMEOUT=10` 限制；查询受连接后立即 `SET statement_timeout` / `SET lock_timeout` 限制。元数据采集另有 120 秒的
客户端总时限：链路卡住时服务端的超时报错传不回来，到时由客户端终止 `psql`。链路很慢时可用环境变量
`DB_LLM_COLLECT_DEADLINE=<秒数>` 放宽，它不是 `.dbllm.env` 的键。

### SSH 连接场景

`SSH_HOST` 有真值时启用隧道，此时 `DB_HOST`/`DB_PORT` 不被读取。`DB_NAME`/`DB_USER`/`DB_PASSWORD` 各场景都照常填。

| 场景 | 适用条件 | 关键配置 |
|---|---|---|
| 1 直连 | 本机能直接连到数据库 | `SSH_*` 保持注释，填 `DB_HOST`/`DB_PORT` |
| 2 经跳板机 | 只有跳板机能连到数据库 | `SSH_REMOTE_HOST=<内网库地址>` |
| 3 库在 SSH 主机上 | 库只监听 SSH 主机的回环地址 | `SSH_REMOTE_HOST=127.0.0.1` |
| 4 多级跳板 | 要经跳板才能到 SSH 主机 | `SSH_HOST=<ssh config 别名>` |
| 5 密码认证 | SSH 主机只能用密码登录 | `SSH_PASSWORD`，本机装 `sshpass` |
| 6 外部管理隧道 | 你自己负责起停隧道 | `SSH_*` 保持注释，`DB_HOST=127.0.0.1` |

最小配置如下。值后面不要写行尾注释，它会被当成值的一部分。

场景 1，直连：

```
DB_HOST=db.internal
DB_PORT=5432
```

场景 2，经跳板机访问内网数据库：

```
SSH_HOST=bastion.example.com
SSH_USER=deploy
SSH_KEY_FILE=~/.ssh/id_ed25519
SSH_REMOTE_HOST=db.internal
```

场景 3，数据库在 SSH 主机上。`SSH_REMOTE_HOST` 是从 SSH 主机看的地址：

```
SSH_HOST=dbhost.example.com
SSH_USER=deploy
SSH_KEY_FILE=~/.ssh/id_ed25519
SSH_REMOTE_HOST=127.0.0.1
```

场景 4，多级跳板。`SSH_HOST` 填别名，由 `ProxyJump` 带路。此方式已实测可用。

```
SSH_HOST=dbhost
SSH_USER=deploy
SSH_KEY_FILE=~/.ssh/id_ed25519
SSH_REMOTE_HOST=127.0.0.1
```

对应的 `~/.ssh/config`：

```
Host bastion
    HostName bastion.example.com
    User jumpuser
    IdentityFile ~/.ssh/id_ed25519

Host dbhost
    HostName dbhost.internal
    User deploy
    ProxyJump bastion
```

场景 5，密码认证：

```
SSH_HOST=bastion.example.com
SSH_USER=deploy
SSH_PASSWORD=CHANGE_ME
SSH_REMOTE_HOST=db.internal
```

场景 6，隧道由外部脚本或工具管理。引擎不会起隧道，`DB_PORT` 填本地转发端口：

```
DB_HOST=127.0.0.1
DB_PORT=15432
```

缺省值：`SSH_PORT=22`、`SSH_USER=root`、`SSH_LOCAL_PORT=15432`、`SSH_REMOTE_PORT=5432`。

注意事项：

- 引擎总是显式传 `-p` 和 `user@host`。别名的 `User`/`Port` 因此不生效。
- `SSH_USER`/`SSH_PORT` 须照实填。可用 `ssh -G <别名>` 查实际值。
- 用别名时仍须填 `SSH_KEY_FILE` 或 `SSH_PASSWORD`，否则报错。
- `SSH_KEY_FILE` 只用于 `SSH_HOST` 这一级。各级跳板靠 `~/.ssh/config` 和 `ssh-agent` 认证。
- 首次使用先手动 `ssh <SSH_USER>@<别名或主机>` 连一次，核对各级指纹。
- 私钥有口令时先执行 `ssh-add`。
- 本地端口已被监听时复用。监听者是本引擎启动的、目标不同的隧道时报错。外部隧道不做这项核对。
- 直连本机端口时，不检查该端口是否是别的项目的隧道。
- 隧道就绪后会用 `pg_isready` 探测数据库，本机没有该命令时跳过。
- 数据库无响应时报错并给出停隧道的命令。引擎不会自动停掉已有隧道，别的会话可能在用。
- 启动隧道最多等 30 秒，可用环境变量 `SSH_TUNNEL_ENSURE_TIMEOUT=<秒数>` 放宽。
- 连不同实例的库时（同一项目或多个项目），各用不同的 `SSH_LOCAL_PORT`。
- 隧道不会自动关闭。停止命令如下：

```bash
SSH_LOCAL_PORT=<端口> bash ~/.skills/db-llm-skills/db-llm-shared/ssh-tunnel.sh stop
```

`stop` 只停本引擎启动的隧道。端口被别的程序占用时，它退出 1 并列出进程号，由你自行停止。
脚本不读 `.dbllm.env`，不带 `SSH_LOCAL_PORT` 时按缺省端口 15432 查找。

### 非 git 消费项目（手动路径，`--allow-unignored`）

当项目不是 git 仓库时 `/pg-readonly-setup` 会停下：生成器拒绝写它无法证明已被 git-ignore 的含口令文件，
编排器也不转发 bypass 参数。只有 generate 这一步被拦；collect、verify 与只读会话不需要任何 git 前提。
手动路径：

1. 手工建配置并填连接信息（直连模式填 `DB_HOST`/`DB_PORT`/`DB_NAME`；隧道模式填 `SSH_*` 段与
   `DB_NAME`），想收窄范围可加 `SCHEMAS`，`DB_PASSWORD` 留 `CHANGE_ME`。

   ```bash
   mkdir -p .dbmeta
   cp <db-llm checkout>/db-llm-shared/.dbllm.env.example .dbmeta/.dbllm.env
   chmod 600 .dbmeta/.dbllm.env
   ```

2. 从项目根直接跑生成器并带 bypass 参数。它会把生成的密码写回 `.dbmeta/.dbllm.env`，产出
   `.dbmeta/db-readonly/setup.sql` + `userlist-fragment.txt`（权限 0600）。

   ```bash
   bash <db-llm checkout>/db-llm-shared/ro-generate.sh --allow-unignored
   ```

3. 让 DBA 执行 `.dbmeta/db-readonly/setup.sql`，然后删掉它。

4. 校验只读通道（六面审计 + 全链路探测；退出 0 表示「只读通道可用」）：

   ```bash
   bash <db-llm checkout>/db-llm-shared/ro-verify.sh
   ```

5. 之后 `/pg-dict` 与 `/pg-query-ro` 照常可用。

带上这个参数，你就自己接管了原本由 guard 强制的凭据卫生：`.dbmeta/.dbllm.env` 与 `.dbmeta/db-readonly/` 要自己确保
不进任何 VCS / 同步 / 备份覆盖的范围。`--allow-unignored` 只为这种情形存在——git 仓库内应直接修
`.gitignore`。

## 一个项目连多个数据库

只接一个库的项目不需要迁移。看完下面三条变化，本节其余部分可以跳过。

### 升级后单库项目可能看到的变化

- `pg-dict.sh`、`readonly-setup.sh`、`preflight.sh` 拒绝未知参数，退出 1。原来是忽略。
- 隧道端口被本工具启动的、目标不同的隧道占用时报错。原来直接复用。
- 同一端口的隧道启停互斥。等待超时、已有隧道仍在启动、写不进隧道记录时报错。

### 布局

每个库占一个目录 `.dbmeta/<库名>/`，内部结构与单库时的 `.dbmeta/` 相同：

```
.dbmeta/
├── README.md     # 库清单：库名由 pg-dict 列出，用途由人写在托管块（工具每次重写的标记区间）外
├── crm/          # .dbllm.env、字典、db-readonly/
└── erp/
```

- 库名是目录名，不必等于 `DB_NAME`。只能用小写字母、数字、`_`、`-`，以字母或数字开头，且不能是
  `db-readonly`。
- 根目录和子目录不能同时有配置。
- 只支持 PostgreSQL。一次调用只连一个库，不支持跨库查询。

### 选库

```bash
pg-query-ro.sh --db erp --sql 'SELECT 1'
```

- `pg-dict.sh`、`pg-query-ro.sh`、`pg-sql-check.sh`、`readonly-setup.sh`、`preflight.sh` 接受
  `--db <库名>`，也认环境变量 `DBLLM_DB`。两者都有时以 `--db` 为准。
- `db-collect.sh`、`ro-generate.sh`、`ro-verify.sh` 只认 `DBLLM_DB`。
- 没有默认库。漏写库名会报错并列出库名。
- 查询和校验结果在 `build/pg-query-ro/<库名>/` 与 `build/pg-sql-check/<库名>/`。`.meta` 多一行
  `db: <库名>`。

对 agent 说话时直接说库名，比如「查一下 erp 里的订单表」。

### 忽略规则

写在 `<项目根>/.gitignore`：

```
.dbmeta/**/.dbllm.env
.dbmeta/**/db-readonly/
```

多库项目里，含密码的文件没被忽略时，工具拒绝连库。

### 隧道端口

两个库在不同实例上且都走隧道时，各填不同的 `SSH_LOCAL_PORT`。缺省都是 `15432`，撞上会报错。
同一实例上的库可以共用一个端口和一个只读角色（`DB_PASSWORD` 由人拷贝过去）。

### 新增一个库

在消费仓根说「再接一个数据库」，或直接运行 `/pg-readonly-setup` 并给出库名。

### 单库转多库

在项目根由人执行。

开始前先升级所有使用本项目的机器（`/db-llm-upgrade`）。旧版本忽略 `--db`，会在 `.dbmeta/` 根下生成
空配置，之后报布局混用。`.dbmeta` 本身是符号链接时，先换成真实目录。

1. 改 `<项目根>/.gitignore`，换成上面两条规则。新规则同时匹配新旧位置。漏改时工具拒绝连库。
2. 移动目录（`erp` 是给现有库起的名字）：

   ```bash
   [ ! -e .dbmeta.tmp ] && mv .dbmeta .dbmeta.tmp && mkdir .dbmeta && mv .dbmeta.tmp .dbmeta/erp
   ```

   `.dbmeta.tmp` 已存在时命令不执行。先弄清里面是什么，不要直接删。
   中断时密码文件停在 `.dbmeta.tmp/`，忽略规则匹配不到它。恢复之前不要 `git add`。

3. 运行 `/pg-dict`，指定 `--db erp`。它生成库清单，并更新字典里的路径。
4. 运行 `/pg-readonly-setup`，指定新库名。

### 撤回到单库

撤回由人在项目根执行。agent 只给命令。

先看 `ls -A .dbmeta`，应当只有 `erp` 和 `README.md`。还有别的库时，先把它们移到仓库之外：留在仓库里的
其它位置，忽略规则匹配不到，密码文件可能被提交。库清单里写的用途会被删除，需要的话先备份。

```bash
[ ! -e .dbmeta.tmp ] && mv .dbmeta/erp .dbmeta.tmp && rm -f .dbmeta/README.md && rmdir .dbmeta && mv .dbmeta.tmp .dbmeta
```

`.dbmeta.tmp` 已存在时命令不执行。先弄清里面是什么，不要直接删。

`rmdir` 报目录非空时，立即用 `mv .dbmeta.tmp .dbmeta/erp` 恢复。然后清掉多出的文件，重做撤回。

失败时密码文件停在 `.dbmeta.tmp/` 里，忽略规则匹配不到它。恢复之前不要 `git add`。

撤回后运行一次 `/pg-dict`，把字典里的路径改回 `.dbmeta/`。

退回旧版本的 db-llm 之前也要先撤回，旧版本读不到多库配置。

## 目录

```
setup.sh              全局安装（symlink 到两宿主）
pg-readonly-setup/     只读通道从零 onboarding + 供给编排入口（SKILL.md + scripts/preflight.sh 等）
pg-dict/               数据字典引擎（SKILL.md + scripts/pg-dict.sh 编排 + scripts/render.py 渲染 + render_test.py）
pg-query-ro/           只读即席查询通道（SKILL.md + scripts/）
pg-sql-check/          单条 SQL 语句 PREPARE 校验（SKILL.md + scripts/pg-sql-check.sh + scripts/candidate_match.py 候选名补全）
db-llm-upgrade/        运行 checkout 升级三连（pull → setup → 显示版本）
db-llm-shared/                跨 skill 共用的 shell / Python 库：
                        config.sh / db-collect.sh / db-collect.sql / ro-generate.sh / ro-session.sh / ro-verify.sh / ro_guard.py / run_with_deadline.py / ssh-tunnel.sh
tests/                 pytest：render 合并/幂等 + shell 层集成 + pg_catalog 契约测试（唯一入口 tests/run-contract-test.sh）
docs/                  人读文档
  skills-roadmap.md     规划唯一真相源：目标态 / 规划 skill / 顺序 / 规格来源
  skills-guide.md       五个 skill 总览：执行流程 / 安全边界（md + 同内容 html）
LICENSE                Apache-2.0
```

## 消费方接缝（以一个 Go 服务为例）

- 只读线经 `.dbmeta/.dbllm.env` 声明式接入，见上「Credential architecture」「Configuration」两节。
- 开发库/运维职能经姊妹仓 `pg-ops` 的 `hack/` 薄包装接入，与本仓无关（ADR-0008）。

## 跑测试

离线泳道不需要数据库，clone 后直接跑：

```bash
pytest --ignore=tests/test_db_collect_contract.py --ignore=tests/test_sql_check_contract.py
```

这两份是真 PG 契约测试。没有测试库时它们直接报错，不会跳过，所以离线跑要排除。

真 PG 泳道（契约测试 + e2e 冒烟）需要一台 PostgreSQL 开发服务器。本仓不自带测试库，也不用
容器——测试库用姊妹仓 [`pg-ops-skills`](https://github.com/laodao-ai/pg-ops-skills) 自建，
与维护者用的是同一套形态。按顺序做一次：

1. **立服务器**：用 pg-ops 的 `/pg-dev-server` 装一台 Ubuntu 开发服务器（PostgreSQL +
   PgBouncer，只对外开 SSH）。
2. **建库**：在本仓根跑 pg-ops 的 `/pg-dev-init`，库名填 `dbllm`。它建库和同名 owner 角色。
3. **建测试角色**：人用有 `CREATEROLE` 的账号连 `dbllm` 库，执行 `tests/provision-test-db.sql`。
   它建测试专用角色 `dbllm_test` 和 e2e 常驻 fixture。这一步必须在第 4 步之前。
4. **建只读角色**：在本仓根跑 `/pg-readonly-setup`，供给 `llm_readonly`（generate → 人执行
   `setup.sql` → verify）。
5. **填测试凭据**：复制 `tests/.env.test.example` 为 `tests/.env.test`，填 `dbllm_test` 与
   `llm_readonly` 的口令、SSH 隧道参数。端口指向 PgBouncer 的 session 池（原因见该文件注释）。
6. **跑**：

   ```bash
   bash tests/run-contract-test.sh   # 契约测试，脚本自动开 SSH 隧道
   bash tests/run-e2e-smoke.sh       # e2e 冒烟，首次会停下让人执行一次 setup.sql
   ```

第 3、4 步的特权 SQL 只由人执行，本仓的脚本和测试不执行任何 `CREATE ROLE` / `GRANT`。

## 许可

Apache-2.0，见 [LICENSE](./LICENSE)。
