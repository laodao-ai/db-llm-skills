#!/bin/bash
# Generate/refresh .dbmeta/<schema>/... data dictionary files from the dev database's
# live pg_catalog metadata (tables/columns/types/defaults/nullability/indexes/COMMENT
# ON comments/reltuples row estimate/分区子表折叠), plus the whole-repo knowledge base
# entry points documented by dbmeta's spec (root/schema README, _relations.md,
# _gaps.md, per-schema _collect.json). One PG schema per subdirectory; every
# non-system schema owning at least one supported object is auto-discovered — no
# per-schema registration needed.
#
# Managed-block merge: each non-partition table's block (<!-- pg-dict:<table>:start/
# end -->) is fully rewritten; text outside blocks is hand-maintained and preserved
# verbatim, in place. A dropped table's block is removed and any directly-adjacent
# hand-written note is flagged as orphaned rather than silently dropped (the file's
# own leading header is never flagged). See render.py (same dir).
#
# 表/视图/函数名不能当文件名时，只跳过该对象：收尾打印 [WARN]，退出码仍为 0。
#
# This script no longer talks to pg_catalog itself — it delegates all metadata
# collection to db-llm-shared/db-collect.sh (db-collect-foundation), the sole pg_catalog read
# point shared with the contract guard and any future db-lint tooling. collect and
# render stay two separate steps (rather than one pipeline) so a failure can be
# pinned to a specific layer instead of a generic "generation failed".
#
# Usage:
#   ./pg-dict.sh [--db NAME]           # regenerate .dbmeta/ (run via the /pg-dict skill; from the skill scripts/ dir)
#
# This is a development-time tool (invoked by the /pg-dict skill), not part of the
# server's boot path — no long-running/always-on validation is introduced.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# ROOT_DIR_SOURCE records which fallback branch actually
# fired, surfaced in the closing summary — CLAUDE_PROJECT_DIR/git-toplevel/$PWD
# resolve to the same directory in the common case, but silently diverge when a
# tool sets CLAUDE_PROJECT_DIR to something stale or a wrapper runs this outside
# a git worktree.
if [[ -n "${CLAUDE_PROJECT_DIR:-}" ]]; then
    ROOT_DIR="${CLAUDE_PROJECT_DIR}"
    ROOT_DIR_SOURCE="CLAUDE_PROJECT_DIR"
elif ROOT_DIR="$(git rev-parse --show-toplevel 2>/dev/null)"; then
    ROOT_DIR_SOURCE="git toplevel"
else
    ROOT_DIR="${PWD}"
    ROOT_DIR_SOURCE='$PWD'
fi
export ROOT_DIR
DB_COLLECT_SH="${SCRIPT_DIR}/../../db-llm-shared/db-collect.sh"
CONFIG_LIB="${SCRIPT_DIR}/../../db-llm-shared/config.sh"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
pass() { echo -e "${GREEN}[PASS]${NC} $1"; }
fail() { echo -e "${RED}[FAIL]${NC} $1"; }
info() { echo -e "${YELLOW}[INFO]${NC} $1"; }
step() { echo -e "${CYAN}[STEP]${NC} $1"; }
warn3() {
    echo -e "${YELLOW}[WARN]${NC} problem: $1"
    echo -e "${YELLOW}[WARN]${NC} cause: $2"
    echo -e "${YELLOW}[WARN]${NC} fix: $3"
}

if [[ ! -f "${CONFIG_LIB}" ]]; then
    fail "problem: 找不到 db-llm-shared/config.sh（${CONFIG_LIB}）"
    fail "cause: 该脚本随 db-llm 仓一起安装，路径不对说明本地安装不完整"
    fail "fix: 确认 db-llm 仓的 db-llm-shared/config.sh 存在，或核对 CLAUDE_PROJECT_DIR/git toplevel 是否指向正确仓库"
    exit 1
fi
# shellcheck source=/dev/null
source "${CONFIG_LIB}"

usage() {
    cat <<'USAGE'
Usage: pg-dict.sh [--db NAME] [-h|--help]

  --db NAME    Database to use when the project has several (default: DBLLM_DB).
  -h, --help   Show this help and exit.
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            usage; exit 0 ;;
        --db)
            db_llm_take_db_arg "$@"; shift "${DBS_ARG_SHIFT}" ;;
        *)
            db_llm_reject_unknown_arg "$1"; exit 1 ;;
    esac
done

info "=== 数据字典生成 ==="
step "项目根: ${ROOT_DIR}（来源: ${ROOT_DIR_SOURCE}）"

# 输出目录 + 配置文件位置只由所选的库决定（单库 .dbmeta/，多库 .dbmeta/<库名>/），
# 见 config.sh 的 db_llm_resolve_db。凭据（DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD）
# 与配置（SCHEMAS）统一在该目录的 .dbllm.env 里，pg-dict.sh 自己只读 SCHEMAS，凭据
# 由 db-llm-shared/db-collect.sh 在采集时解析。先跑 /pg-readonly-setup 供给只读角色，
# 通道可用后再跑本 skill。
db_llm_apply_db_arg || exit 1
db_llm_resolve_db "${ROOT_DIR}" allow-new || exit 1
[[ -z "${DBS_DB_ALIAS}" ]] || step "当前数据库: ${DBS_DB_ALIAS}"
DBMETA_DIR="${DBS_META_DIR}"
NEW_CONFIG="${DBMETA_DIR}/.dbllm.env"
CONFIG_TEMPLATE="${DBLLM_TEMPLATE_OVERRIDE:-${SCRIPT_DIR}/../../db-llm-shared/.dbllm.env.example}"

# 自动初始化判定表，MUST 在 db_llm_load_config 之前跑：
#   .dbllm.env 存在      -> 正常流程
#   不存在 + 模版存在        -> 自动建 .dbmeta/ + 从模版生成配置与 example，提示填写后重跑
#   不存在 + 模版也不存在    -> fail-loud（安装不完整）
# 所有"缺失"分支均 exit 1，不继续执行采集/渲染。
if [[ ! -f "${NEW_CONFIG}" ]]; then
    if [[ -e "${NEW_CONFIG}" ]]; then
        fail "problem: ${NEW_CONFIG} 存在但不是普通文件（可能是目录）"
        fail "cause: 该路径被占用，pg-dict.sh 无法在此创建/读取配置文件"
        fail "fix: 删除或移走 ${NEW_CONFIG}（该路径本应是配置文件，不应是目录或其它类型）后重跑"
        exit 1
    fi
    if [[ -f "${CONFIG_TEMPLATE}" ]]; then
        db_llm_bootstrap_config "${DBMETA_DIR}" "${CONFIG_TEMPLATE}" || exit 1
        fail "problem: 未找到配置文件 ${NEW_CONFIG}，已自动从模版创建一份"
        fail "cause: 首次在本项目运行 pg-dict，需要只读角色凭据才能连接开发库"
        fail "fix: 编辑 ${NEW_CONFIG} 填入连接信息（直连填 DB_HOST/DB_PORT/DB_NAME，隧道填 SSH_* 段与 DB_NAME），然后跑 /pg-readonly-setup${DBS_DB_ARG} 供给只读角色，通道报「只读通道可用」后再重跑本 skill${DBS_DB_ARG_NOTE}"
        exit 1
    fi
    fail "problem: 未找到配置文件 ${NEW_CONFIG}，也未找到安装模版 ${CONFIG_TEMPLATE}"
    fail "cause: 本地 db-llm 安装不完整（随 skill 安装的 .dbllm.env.example 缺失）"
    fail "fix: 重新执行 db-llm 仓的 setup.sh 完整安装后重跑"
    exit 1
fi

db_llm_load_config "${NEW_CONFIG}" || exit 1
step "输出目录: ${DBMETA_DIR}"

# pg-dict.sh 本身从不给 db-llm-shared/db-collect.sh 传 --schema
# （范围三级取值 CLI>SCHEMAS>全量中的 CLI 档只服务手工/契约测试等直接调用
# db-collect.sh 的场景）——因此这里的覆盖范围来源只会落在 SCHEMAS 配置或全量二选一。
if [[ -n "${DBS_SCHEMAS}" ]]; then
    COVERAGE_SOURCE="SCHEMAS 配置（.dbllm.env: ${DBS_SCHEMAS}）"
else
    COVERAGE_SOURCE="全量（.dbllm.env 未声明 SCHEMAS）"
fi
step "覆盖范围来源: ${COVERAGE_SOURCE}"

if [[ ! -x "${DB_COLLECT_SH}" ]]; then
    fail "problem: 找不到可执行的 db-llm-shared/db-collect.sh（${DB_COLLECT_SH}）"
    fail "cause: 该脚本随 db-llm 仓一起安装，路径不对或权限缺失"
    fail "fix: 确认 db-llm 仓的 db-llm-shared/db-collect.sh 存在且可执行（chmod +x），或核对 CLAUDE_PROJECT_DIR/git toplevel 是否指向正确仓库"
    exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
    fail "problem: python3 未安装或不在 PATH 中"
    fail "cause: render.py 需要 python3 才能运行"
    fail "fix: 安装 python3 后重试"
    exit 1
fi

# collect（db-llm-shared/db-collect.sh 采集）与 render（python 渲染）分两步跑：合并成一根管道时
# || 捕获不到具体哪层失败，报错只能笼统说「生成失败」，排查得靠猜（T9）。采集层失败时
# MUST NOT 写任何 .dbmeta/ 文件（下面这个分支在 render.py 跑之前就 exit）。
COLLECTED="$("${DB_COLLECT_SH}")" || {
    fail "problem: 元数据采集失败（collect 层）"
    fail "cause: db-llm-shared/db-collect.sh 非零退出（详见上方 stderr）"
    fail "fix: 单独重跑 ${DBS_DB_ENV_PREFIX}db-llm-shared/db-collect.sh 复现；不写任何 ${DBS_META_REL}/ 文件"
    exit 1
}
# 多库时把实际路径和选库写法交给渲染器，写进生成文件与报错。单库不传，输出与原来一致。
DISPLAY_ARGS=()
if [[ -n "${DBS_DB_ALIAS}" ]]; then
    DISPLAY_ARGS=(--display-dir "${DBS_META_REL}" --display-db-arg "${DBS_DB_ARG}"
        --display-env-prefix "${DBS_DB_ENV_PREFIX}")
fi
RESULT="$(printf '%s' "${COLLECTED}" | python3 "${SCRIPT_DIR}/render.py" \
    --dbmeta-dir "${DBMETA_DIR}" ${DISPLAY_ARGS[@]+"${DISPLAY_ARGS[@]}"})" || {
    fail "problem: 字典渲染失败（render 层）"
    fail "cause: render.py 处理元数据报错（详见上方 stderr 的 problem/cause/fix）"
    fail "fix: 按 render.py 给出的 fix 排查；必要时把 ${DBS_DB_ENV_PREFIX}db-llm-shared/db-collect.sh 的输出存文件后手动喂给 render.py 复现"
    exit 1
}

pass "字典生成完成"
echo "${RESULT}" | python3 -c '
import json, sys
r = json.load(sys.stdin)
# 所选库目录的相对路径，以及接在命令后的 --db 参数。
meta_rel, db_arg = sys.argv[1], sys.argv[2]

# 库里的名字可能带换行或终端控制序列，打印前转义。
def esc(text):
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)

schemas = ", ".join(r["schemas"]) or "(无)"
print(f"       覆盖 schema: {schemas}")
if r["written"]:
    print("       已更新:")
    for p in r["written"]:
        print(f"         - {p}")
if r["deleted"]:
    print("       已删除:")
    for p in r["deleted"]:
        print(f"         - {p}")
unchanged = r["unchanged"]
if unchanged:
    print(f"       无变化: {len(unchanged)} 个文件")

# 范围外未更新的 schema（磁盘有、但不在 requested_schemas
# 内——render 本次运行未删未改）与「范围里声明了但采集结果为空」的 schema（拼写错误
# 或零对象，属于 requested_schemas 但不在 schemas[] 内——render 本次运行就已收敛
# 磁盘上的同名目录：纯生成文件删除，有手写注记的保留）分开报告，任一非空都 MUST NOT 静默略过。
sep = ","
sep += " "
requested = r.get("requested_schemas")
skipped = r.get("skipped_partitions") or []
out_of_scope = r.get("out_of_scope_schemas") or []
if out_of_scope:
    print(f"       范围外未更新 schema: {sep.join(out_of_scope)}")
if requested is not None:
    declared_empty = sorted(set(requested) - set(r["schemas"]))
    if declared_empty:
        print(
            f"       [WARN] 范围内已声明但采集结果为空的 schema: {sep.join(declared_empty)}"
            "（拼写错误或零对象；磁盘上若有同名目录，本次已处理：纯生成文件已删除，有手写注记的保留）"
        )
        if skipped:
            print("              也可能是该 schema 只含分区子表：缺省不采集分区子表，见下方提示")
# 缺省不采集分区子表。这里必须说出来，否则读者会以为字典是全的。
if skipped:
    total = sum(s["count"] for s in skipped)
    print(f"       已跳过分区子表: {total} 张（缺省不采集），涉及 {len(skipped)} 个父表:")
    for s in skipped[:5]:
        name = esc("{schema}.{table}".format(**s))
        print("         - {}（{} 张）".format(name, s["count"]))
    if len(skipped) > 5:
        print(f"         - …只列前 5 个，共 {len(skipped)} 个父表")
    print("       要采集分区子表：在 " + meta_rel + "/.dbllm.env 设 COLLECT_PARTITIONS=true 后重跑 /pg-dict" + db_arg)
skipped_objects = r.get("skipped_objects") or []
if skipped_objects:
    labels = {"table": "表", "view": "视图", "fn": "函数"}
    print(f"       [WARN] 未收录对象: {len(skipped_objects)} 个（没有生成字典文件）:")
    # 分区子表的名字可能成百上千个都不合法，终端只列前 20 个。
    for o in skipped_objects[:20]:
        name = "{schema}.{name}".format(**o)
        if o["kind"] == "fn":
            name += "({})".format(o["identity_args"])
        print("         - {} {}：{}".format(labels[o["kind"]], esc(name), o["reason"]))
    if len(skipped_objects) > 20:
        print(f"         - …只列前 20 个，共 {len(skipped_objects)} 个")
    print("       [WARN] fix: 在库里重命名或删除这些对象后重跑 /pg-dict" + db_arg + "（完整清单在 " + meta_rel + "/_gaps.md）")
g = r.get("gaps", {})
print(
    "       缺注释：表 {tables} / 列 {columns} / 函数 {functions} / 敏感 warning {sensitive}".format(
        tables=g.get("tables", 0),
        columns=g.get("columns", 0),
        functions=g.get("functions", 0),
        sensitive=g.get("sensitive", 0),
    )
)
' "${DBS_META_REL}" "${DBS_DB_ARG}"

# 多库时更新库清单 README.md（在各库目录的上一层）。采集或渲染失败时脚本早已退出，清单保持原样。
if [[ -n "${DBS_DB_ALIAS}" ]]; then
    python3 "${SCRIPT_DIR}/render.py" --db-index "$(dirname "${DBMETA_DIR}")" \
        --db-names "${DBS_DB_NAMES}" >/dev/null || {
        fail "problem: 库清单更新失败（本库字典已生成）"
        fail "cause: render.py --db-index 报错（详见上方 stderr）"
        fail "fix: 按上方提示处理后重跑 /pg-dict${DBS_DB_ARG}"
        exit 1
    }
    pass "库清单: $(dirname "${DBS_META_REL}")/README.md"
fi
