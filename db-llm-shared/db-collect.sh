#!/bin/bash
# Collect pg_catalog metadata (schemas/tables/columns/indexes/constraints/triggers/
# views/functions) from the dev database into a single collect_version=1 JSON
# document (see db-llm-shared/db-collect.sql for the full contract). This is the sole
# pg_catalog read point consumed by the /pg-dict skill, the db_collect_contract
# guard, and any future db-lint tooling — collect once, render/lint separately.
#
# Usage:
#   db-llm-shared/db-collect.sh                          # write JSON to stdout
#   db-llm-shared/db-collect.sh --out /tmp/collect.json   # write JSON to a file (atomic)
#   db-llm-shared/db-collect.sh --schema auth --schema logs   # limit to given schemas
#   db-llm-shared/db-collect.sh -h | --help
#
# Credentials are declarative, not hardcoded: the consuming project's
# .dbmeta/.dbllm.env declares DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD
# directly — see db-llm-shared/config.sh. This script has zero project knowledge
# beyond that declaration.
#
# This is a development-time, read-only tool (psql -X, pure SELECT SQL) — it is
# not invoked from any server startup/deploy path and never writes to the DB.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 不采用继承来的 ROOT_DIR：这个名字很常见，别的工具导出后会静默用到另一个项目的配置。
ROOT_DIR="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || printf '%s' "$PWD")}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
pass() { echo -e "${GREEN}[PASS]${NC} $1" >&2; }
info() { echo -e "${YELLOW}[INFO]${NC} $1" >&2; }
fail() { echo -e "${RED}[FAIL]${NC} $1" >&2; }

usage() {
    cat <<'USAGE'
Usage: db-llm-shared/db-collect.sh [--out FILE] [--schema NAME]... [-h|--help]

  --out FILE       Write the collected JSON to FILE (atomic write). Default: stdout.
  --schema NAME     Limit collection to this schema; repeat for multiple. Overrides
                     the .dbllm.env SCHEMAS declaration when given. Default (no
                     --schema and no SCHEMAS declared): all non-system schemas that
                     own at least one supported object.
  -h, --help        Show this help and exit.
USAGE
}

OUT_FILE=""
CLI_SCHEMAS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --out)
            [[ $# -ge 2 ]] || { fail "problem: --out 缺少参数"; usage >&2; exit 1; }
            OUT_FILE="$2"
            shift 2
            ;;
        --schema)
            [[ $# -ge 2 ]] || { fail "problem: --schema 缺少参数"; usage >&2; exit 1; }
            CLI_SCHEMAS+=("$2")
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "problem: 未知参数 $1"
            usage >&2
            exit 1
            ;;
    esac
done

CONFIG_LIB="${SCRIPT_DIR}/config.sh"
if [[ ! -f "${CONFIG_LIB}" ]]; then
    fail "problem: 找不到 db-llm-shared/config.sh（${CONFIG_LIB}）"
    fail "cause: 本地 db-llm 安装不完整（config.sh 与 db-collect.sh 应同在 db-llm-shared/ 下）"
    fail "fix: 重新跑一次 db-llm 仓的 setup.sh，或核对该仓是否完整 clone"
    exit 1
fi
# shellcheck source=/dev/null
source "${CONFIG_LIB}"
# 本脚本不认 --db，缺库名时的修法要写环境变量。
DBS_NO_DB_ARG=1

# 采集的客户端总时限（秒）。服务端的 60 秒上限管不到链路卡住：报错传不回来，psql 会
# 一直等。须大于建连 10 秒 + 查询 60 秒。环境变量只供测试与慢链路放宽，不是 .dbllm.env 的键。
COLLECT_DEADLINE="${DB_LLM_COLLECT_DEADLINE:-120}"
if ! [[ "${COLLECT_DEADLINE}" =~ ^[1-9][0-9]*$ ]]; then
    fail "problem: DB_LLM_COLLECT_DEADLINE=${COLLECT_DEADLINE} 不是正整数"
    fail "cause: 该环境变量是采集的客户端总时限，单位为秒"
    fail "fix: 改成正整数（如 300），或取消设置以使用缺省值 120"
    exit 1
fi

db_llm_resolve_db "${ROOT_DIR}" existing || exit 1
db_llm_load_config "${DBS_META_DIR}/.dbllm.env" || exit 1

# Priority: CLI --schema > .dbllm.env SCHEMAS > full DB (empty CSV).
# Comma-join for psql -v schemas_csv=... (SQL side does string_to_array + ANY;
# MUST NOT paste values into SQL text here — see db-llm-shared/db-collect.sql header and
# hack/llm-readonly.sh's ":'var' only, never string-build SQL" precedent).
SCHEMAS_CSV=""
if [[ ${#CLI_SCHEMAS[@]} -gt 0 ]]; then
    SCHEMAS_CSV="$(IFS=,; echo "${CLI_SCHEMAS[*]}")"
elif [[ -n "${DBS_SCHEMAS}" ]]; then
    SCHEMAS_CSV="${DBS_SCHEMAS}"
fi

# Partition children are skipped unless .dbllm.env sets COLLECT_PARTITIONS=true.
# There is deliberately no CLI flag for it: the choice changes which files
# .dbmeta/ ends up with, so it belongs in the config every run shares. The value
# is already normalized to true/false by db_llm_load_config, and it travels as a
# psql variable for the same reason schemas_csv does.

# Resolve credentials and export PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD +
# PGCONNECT_TIMEOUT=10 (unsetting DATABASE_URL) — reads DBS_DB_* globals set
# by db_llm_load_config above.
db_llm_export_pg_env || exit $?

# psql has no default connect/statement timeout — a stuck TCP handshake or a query
# fighting a lock would otherwise hang db-collect.sh indefinitely (PGCONNECT_TIMEOUT
# is exported by db_llm_export_pg_env above).
# statement_timeout/lock_timeout are set via SQL (SET ..., issued as -c args right
# before -f below), NOT via PGOPTIONS='-c statement_timeout=...'. Deliberate: a
# PGOPTIONS `options` startup parameter goes through PgBouncer's fixed allowlist of
# forwarded GUCs (client_encoding/datestyle/timezone/application_name/search_path —
# confirmed by reading the installed pgbouncer 1.25.2 binary's known-parameter table),
# which does NOT include statement_timeout/lock_timeout — PgBouncer rejects the whole
# connection with "unsupported startup parameter in options: statement_timeout"
# (verified against this project's actual PgBouncer, on the 6432 instance). The
# rejection happens at PgBouncer's startup-parameter allowlist, i.e. before and
# independent of pool_mode, so it applies to both instances alike. A plain `SET`
# issued after connect is a normal query, not a startup parameter, so it always
# works — through PgBouncer (this deployment defaults to the session-mode
# instance, 7432) and against a bare postgres alike.
#
# `--single-transaction` is what makes those SETs actually reach the payload's
# backend. Without it each -c and the -f are separate implicit transactions, and
# PgBouncer's *transaction* pooling assigns a server connection per transaction —
# the two SETs can land on backend A while the collect payload runs on backend B,
# which then has no timeout at all, with no error and no warning to say so (B9).
# One explicit transaction pins all three to the same backend under either pool
# mode, so the guard no longer depends on DB_PORT pointing at a session-mode
# instance. Same shape as db-llm-shared/ro-session.sh, which wraps SET LOCAL + payload
# in a single BEGIN.

if ! command -v psql >/dev/null 2>&1; then
    fail "problem: psql 未安装或不在 PATH 中"
    fail "cause: 本机缺少 PostgreSQL 客户端"
    fail "fix: 安装 psql（如 brew install libpq）后重试"
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    fail "problem: python3 未安装或不在 PATH 中"
    fail "cause: 采集的总时限由 run_with_deadline.py 实现，需要 python3"
    fail "fix: 安装 python3 后重试"
    exit 1
fi

# 网络或隧道不通时的处理办法，连接超时与总时限超时共用。
fail_network_fix() {
    if db_llm_tunnel_enabled; then
        fail "fix: 先停掉旧隧道再重跑：$(db_llm_tunnel_stop_cmd)"
    else
        fail "fix: 检查网络与 VPN 是否连通，并核对 DB_HOST/DB_PORT，然后重跑"
    fi
}

# psql stderr is untreated text from the server/driver and may echo back connection
# parameters verbatim (e.g. a "password authentication failed for user X" style
# message, or a broken pipe error including PGPASSWORD via some driver versions) —
# treat it as untrusted and redact known-secret values before it ever hits the
# terminal, via db_llm_redact/db_llm_redact_one (db-llm-shared/config.sh).

info "=== db-collect ==="
info "数据库: ${PGDATABASE}@${PGHOST}:${PGPORT}"
[[ -n "${SCHEMAS_CSV}" ]] && info "限定 schema: ${SCHEMAS_CSV}"

STDERR_FILE="$(mktemp)"
TMP_OUT=""
# 两个临时文件共用一个 EXIT trap：mv 之前任何异常退出都不残留 ${OUT_FILE}.XXXXXX（T28）
trap 'rm -f "${STDERR_FILE}" "${TMP_OUT}"' EXIT

# VERBOSITY=verbose 让报错带 SQLSTATE：服务端用中文消息时只能靠它认出超时。
# 它只影响错误与提示信息，不影响 stdout。
RESULT="$(python3 "${SCRIPT_DIR}/run_with_deadline.py" "${COLLECT_DEADLINE}" \
    psql -At -X -q -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -v schemas_csv="${SCHEMAS_CSV}" \
    -v collect_partitions="${DBS_COLLECT_PARTITIONS}" \
    --single-transaction \
    -c "SET statement_timeout = '60s'" -c "SET lock_timeout = '10s'" \
    -f "${SCRIPT_DIR}/db-collect.sql" 2>"${STDERR_FILE}")" || {
    STATUS=$?
    STDERR_RAW="$(cat "${STDERR_FILE}" 2>/dev/null || true)"
    # 分类用原文、打印用脱敏文本：库名或用户名是报错里某个词的一部分时
    # （如库名 time），脱敏后的文本匹配不上。
    STDERR_CONTENT="$(db_llm_redact "${STDERR_RAW}")"
    # 124 是 run_with_deadline.py 的超时退出码，psql 自己不会返回它。
    if [[ ${STATUS} -eq 124 ]]; then
        fail "problem: 元数据采集无响应，客户端等待超过 ${COLLECT_DEADLINE} 秒，已终止 psql"
        fail "cause: 服务端 60 秒查询上限已过仍无结果，多为网络或隧道链路卡住"
        [[ -n "${STDERR_CONTENT}" ]] && echo "${STDERR_CONTENT}" >&2
        fail_network_fix
    elif db_llm_is_conn_timeout "${STDERR_RAW}"; then
        fail "problem: 无法连接开发库（${PGHOST}:${PGPORT}/${PGDATABASE}）"
        fail "cause: 连接超时，网络或隧道不通"
        fail_network_fix
    elif printf '%s' "${STDERR_RAW}" | grep -qiE "${DB_LLM_CONN_ERROR_RE}"; then
        fail "problem: 无法连接开发库（${PGHOST}:${PGPORT}/${PGDATABASE}）"
        fail "cause: psql 连接被拒或凭据缺失（${DBS_META_REL}/.dbllm.env 未正确配置或 PgBouncer 未起）"
        fail "fix: 核对 ${DBS_META_REL}/.dbllm.env 的连接信息（不回显密码）"
    # 57014 是超时的 SQLSTATE；英文原文是拿不到 SQLSTATE 时的后备。人工取消查询也是
    # 57014，只能按文字排除：说成超时会让人去改采集范围。
    elif printf '%s' "${STDERR_RAW}" | grep -qiE '(^|[^0-9])57014: |canceling statement due to statement timeout' \
        && ! printf '%s' "${STDERR_RAW}" | grep -qE 'due to user request|由于用户请求'; then
        # 超时与 SQL 报错分开说：重跑复现没有用，要改的是采集范围。
        fail "problem: 元数据采集超时（collect 层，上限 60 秒）"
        if [[ "${DBS_COLLECT_PARTITIONS}" == "true" ]]; then
            fail "cause: 已开启 COLLECT_PARTITIONS，会逐张采集分区子表；子表很多时 60 秒内采不完"
            echo "${STDERR_CONTENT}" >&2
            fail "fix: 在 ${DBS_META_REL}/.dbllm.env 把 COLLECT_PARTITIONS 改成 false，或用 SCHEMAS 只列需要的 schema"
        else
            fail "cause: 采集范围内的对象太多，60 秒内采不完（分区子表已跳过，不是它造成的）"
            echo "${STDERR_CONTENT}" >&2
            fail "fix: 在 ${DBS_META_REL}/.dbllm.env 用 SCHEMAS 缩小范围，只列需要的 schema"
        fi
    else
        fail "problem: 元数据采集失败（collect 层）"
        fail "cause: psql 执行 db-collect.sql 报错（详见下方 stderr，已脱敏）"
        echo "${STDERR_CONTENT}" >&2
        fail "fix: 单独重跑 ${DBS_DB_ENV_PREFIX}db-llm-shared/db-collect.sh 复现"
    fi
    exit "${STATUS}"
}

if [[ -n "${OUT_FILE}" ]]; then
    mkdir -p "$(dirname "${OUT_FILE}")"
    TMP_OUT="$(mktemp "${OUT_FILE}.XXXXXX")"
    printf '%s\n' "${RESULT}" > "${TMP_OUT}"
    mv "${TMP_OUT}" "${OUT_FILE}"
    TMP_OUT=""
    pass "已写入 ${OUT_FILE}"
else
    printf '%s\n' "${RESULT}"
fi
