# db-llm

A standalone, globally-installed skill repo for **letting a large language model access a
PostgreSQL database** — `pg-readonly-setup`, `pg-dict`, `pg-query-ro`, `pg-sql-check`: collect
`pg_catalog` metadata from any PostgreSQL database and render it into a human/LLM-readable data
dictionary (`.dbmeta/`), plus a provisioned read-only role, an ad-hoc read-only query channel, and
a zero-write `PREPARE`-based SQL validation channel.

> **The positioning is intentionally not nailed to "read-only"**: today's role provisioning
> implementation is read-only (`llm_readonly`), but the problem this repo solves is "how does an
> LLM access a database safely" — the permission tier is an implementation detail. See
> `openspec/issues/open/todo/T77.md` for the planned dev-writable / prod-read-only tier split.

The ops line — provisioning and operating the PostgreSQL service itself — lives in the sibling
repo `laodao-ai/pg-ops-skills`. The two repos are connected only by a **documentation-level
consuming relationship** (see ADR-0008) — no code dependency: this repo uses `pg-ops`'s
`/pg-dev-init` to provision its own dev/test database, and nothing else. See `README.md`
(Chinese, the primary/canonical doc) for the full skill table, directory layout, and per-key
configuration reference.

This repo is the **engine**: consuming projects wire it in through a single seam at their own
project root — `.dbmeta/.dbllm.env` (read-only-role credentials, readable by the model; projects
with several databases have one per database, see below). It is
also **its own consuming project** ("testing is consumption"): it has its own dev/test database
(provisioned via `pg-ops`), its own `.pg-ops/` (pg-ops consuming credentials), and a `.dbmeta/` at
its root, and it uses its own skills to develop and test itself. That does not weaken the boundary
rule above — the rule constrains **what goes into a skill** (the engine must never name a specific
consuming project's binaries, schemas, or layout), not whether this repo happens to have a
database of its own.

## Security model

- **`.dbmeta/.dbllm.env`** (read-only-role credentials only). DBA/admin
  credentials never enter this toolchain — provisioning the read-only role is a separate
  generate/verify flow (see ADR-0006). This file is git-ignored, and is **parsed line-by-line
  as `KEY=VALUE`, never `source`d**, to avoid arbitrary code execution. Credentials reach `psql`
  only via the `PGPASSWORD` environment variable, never argv or string-interpolated SQL.
- **`.pg-ops/` (maintainer note, ADR-0002, not a runtime constraint of this repo)** — when this
  repo's own maintainers provision its dev/test database via `pg-ops`'s `/pg-dev-init`, the owner
  credentials land in this repo's own git-ignored `.pg-ops/` directory. The model MUST NOT read
  that directory's contents; retrieval goes through `pg-ops`'s helper scripts instead.

**Privileged-SQL boundary (hard rule, no exceptions):** this repo only ever *generates* privileged
SQL (`CREATE ROLE` / `GRANT` / `REVOKE` / `ALTER ROLE`) for a human DBA to execute by hand in the
consuming project's own database — no skill, script, test, or the model itself ever executes such
a statement here. See `pg-readonly-setup/SKILL.md`'s "安全边界" section and `db-llm-shared/ro-generate.sh`'s
header comment for how the generate/verify split enforces it.

Install/provisioning scripts never touch data they don't own, and re-running is always a safe
no-op.

## Install

```bash
git clone https://github.com/laodao-ai/db-llm-skills.git ~/.skills/db-llm-skills   # a real clone, not a symlink into a dev checkout
bash ~/.skills/db-llm-skills/setup.sh                                             # idempotent; symlinks on Unix, copies on Windows
```

This installs all 5 skills into both `~/.claude/skills/` and `~/.agents/skills/`. Afterwards,
upgrade with `/db-llm-upgrade` (pull → setup → show version). Development happens in a separate
dev checkout; the run checkout is pull-only, never edited in place.

## Several databases in one project

Projects with a single database need no migration. Read the three changes below, then skip the rest
of this section.

### What single-database projects may notice after upgrading

- `pg-dict.sh`, `readonly-setup.sh` and `preflight.sh` reject unknown arguments and exit 1. They
  used to ignore them.
- If the tunnel port is held by a tunnel this tool started to a different target, you get an error.
  The tunnel used to be reused.
- Starting and stopping the tunnel on one port is now mutually exclusive. You get an error when the
  wait times out, when an existing tunnel is still starting, or when the tunnel record cannot be
  written.

### Layout

Each database gets its own directory, `.dbmeta/<name>/`, with the same contents as a
single-database `.dbmeta/`:

```
.dbmeta/
├── README.md     # database list: pg-dict lists the names, you write what each one is for
├── crm/          # .dbllm.env, dictionary, db-readonly/
└── erp/
```

- The name is the directory name and need not equal `DB_NAME`. Lowercase letters, digits, `_` and
  `-` only, starting with a letter or digit; `db-readonly` is reserved.
- The root and the subdirectories must not both hold a configuration.
- PostgreSQL only. Each call connects to one database; there are no cross-database queries.

### Selecting a database

```bash
pg-query-ro.sh --db erp --sql 'SELECT 1'
```

- `pg-dict.sh`, `pg-query-ro.sh`, `pg-sql-check.sh`, `readonly-setup.sh` and `preflight.sh` accept
  `--db <name>` and the `DBLLM_DB` environment variable. `--db` wins when both are set.
- `db-collect.sh`, `ro-generate.sh` and `ro-verify.sh` read `DBLLM_DB` only.
- There is no default database. Omitting the name is an error that lists the available names.
- Results go to `build/pg-query-ro/<name>/` and `build/pg-sql-check/<name>/`. The `.meta` file gains
  a `db: <name>` line.

When talking to the agent, just name the database, for example "look up the orders table in erp".

### Ignore rules

Put these in `<project root>/.gitignore`:

```
.dbmeta/**/.dbllm.env
.dbmeta/**/db-readonly/
```

In a multi-database project the tools refuse to connect while a file containing a password is not
ignored.

### Tunnel ports

Databases on different instances that both use the SSH tunnel need different `SSH_LOCAL_PORT`
values. The default is `15432` for both, which is reported as a conflict. Databases on the same
instance can share one port and one read-only role (a human copies `DB_PASSWORD` across).

### Adding a database

Ask the agent in the project root to add another database, or run `/pg-readonly-setup` and name it.

### Moving from one database to several

Run these by hand in the project root.

First upgrade every machine that uses the project (`/db-llm-upgrade`). Older versions ignore
`--db`, create an empty configuration at the root of `.dbmeta/`, and newer versions then report a
mixed layout. If `.dbmeta` itself is a symlink, replace it with a real directory first.

1. Edit `<project root>/.gitignore` to use the two rules above. They match both the old and the new
   location. If you skip this step, the tools refuse to connect.
2. Move the directory (`erp` is the name you give the existing database):

   ```bash
   [ ! -e .dbmeta.tmp ] && mv .dbmeta .dbmeta.tmp && mkdir .dbmeta && mv .dbmeta.tmp .dbmeta/erp
   ```

   The command does nothing if `.dbmeta.tmp` already exists. Find out what is in it first; do not just
   delete it. If the move is interrupted, the password files sit in `.dbmeta.tmp/`, which the ignore
   rules do not match. Do not `git add` until you have restored.

3. Run `/pg-dict` with `--db erp`. It writes the database list and updates paths in the dictionary.
4. Run `/pg-readonly-setup` with the new database name.

### Reverting to one database

A human runs these in the project root; the agent only provides the commands.

Check `ls -A .dbmeta` first: it should list only `erp` and `README.md`. If there are other
databases, move them outside the repository: elsewhere inside it the ignore rules do not match and
password files could be committed. The notes in the database list are deleted, so back them up if
you need them.

```bash
[ ! -e .dbmeta.tmp ] && mv .dbmeta/erp .dbmeta.tmp && rm -f .dbmeta/README.md && rmdir .dbmeta && mv .dbmeta.tmp .dbmeta
```

The command does nothing if `.dbmeta.tmp` already exists. Find out what is in it first; do not just
delete it.

If `rmdir` reports a non-empty directory, restore at once with `mv .dbmeta.tmp .dbmeta/erp`. Then
remove the extra files and revert again.

After such a failure the password files sit in `.dbmeta.tmp/`, which the ignore rules do not match.
Do not `git add` until you have restored.

After reverting, run `/pg-dict` once to change the paths in the dictionary back to `.dbmeta/`.

Revert before rolling back to an older db-llm release: it cannot read the multi-database layout.

## Tests

The offline lane needs no database:

```bash
pytest --ignore=tests/test_db_collect_contract.py --ignore=tests/test_sql_check_contract.py
```

The two ignored files are real-PostgreSQL contract tests. Without a test database they fail
rather than skip.

The real-PostgreSQL lane (contract tests + e2e smoke) needs a dev server. This repo ships no test
database and uses no containers; build one with the sister repo
[`pg-ops-skills`](https://github.com/laodao-ai/pg-ops-skills), in this order:

1. `/pg-dev-server` (from pg-ops) installs an Ubuntu dev server: PostgreSQL + PgBouncer, SSH-only.
2. `/pg-dev-init` (from pg-ops), run in this repo's root with database name `dbllm`.
3. A human runs `tests/provision-test-db.sql` against `dbllm` with a `CREATEROLE` account. It
   creates the test role `dbllm_test` and the e2e fixtures. Do this before step 4.
4. `/pg-readonly-setup` in this repo's root provisions `llm_readonly`.
5. Copy `tests/.env.test.example` to `tests/.env.test` and fill in the passwords and SSH tunnel.
6. Run `bash tests/run-contract-test.sh` and `bash tests/run-e2e-smoke.sh`.

Privileged SQL in steps 3 and 4 is always run by a human; no script or test in this repo runs
`CREATE ROLE` or `GRANT`.
