#!/bin/bash
# Zero-DB, zero-network static preflight for the pg-readonly-setup onboarding
# wizard. Produces a single JSON object on stdout describing every judgeable
# dimension of "is this consuming project ready to onboard", a statically-
# derived resume `stage`, and a `blockers` list.
#
# Exit codes:
#   0  preflight itself completed (the verdict lives in the JSON)
#   1  preflight itself could not complete (unexpected internal error)
#
# JSON shape:
#   {"checks": {<check_id>: {"status": "ok|fail|skip", "detail": "..."}},
#    "stage": "<resume-stage>", "blockers": [<check_id>, ...]}
#
# JSON assembly MUST NOT depend on python3 — python3 is one of the things
# this script itself checks for.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 不采用继承来的 ROOT_DIR：这个名字很常见，别的工具导出后会静默用到另一个项目的配置。
ROOT_DIR="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || printf '%s' "$PWD")}"

CONFIG_LIB="${SCRIPT_DIR}/../../db-llm-shared/config.sh"
CONFIG_TEMPLATE="${DBLLM_TEMPLATE_OVERRIDE:-${SCRIPT_DIR}/../../db-llm-shared/.dbllm.env.example}"

# 选库。config.sh 缺失时（安装不完整）仍要产出 JSON，按单库路径继续，下面的引擎
# 完整性检查会报出缺失。
DBS_META_REL=".dbmeta"
DBS_META_DIR="${ROOT_DIR}/${DBS_META_REL}"
DBS_DB_ARG_NOTE=""
CONFIG_LIB_OK=0
# shellcheck source=/dev/null
if [[ -f "${CONFIG_LIB}" ]] && source "${CONFIG_LIB}"; then
    CONFIG_LIB_OK=1
fi

usage() {
    cat <<'USAGE'
Usage: preflight.sh [--db NAME] [-h|--help]

  --db NAME    Database to use when the project has several (default: DBLLM_DB).
  -h, --help   Show this help and exit.
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            usage; exit 0 ;;
        --db)
            # config.sh 缺失时不选库，只把参数吃掉，JSON 照常产出。
            if [[ ${CONFIG_LIB_OK} -eq 1 ]]; then
                db_llm_take_db_arg "$@"; shift "${DBS_ARG_SHIFT}"
            else
                shift; [[ $# -eq 0 ]] || shift
            fi ;;
        *)
            if [[ ${CONFIG_LIB_OK} -eq 1 ]]; then
                db_llm_reject_unknown_arg "$1"
            else
                echo "problem: 未知参数 $1" >&2
            fi
            exit 1 ;;
    esac
done

# 选库失败不退出：结论写进 JSON 的 db_select，向导据此决定怎么问人。
DB_SELECT_OK=1
if [[ ${CONFIG_LIB_OK} -eq 1 ]]; then
    if db_llm_apply_db_arg && db_llm_resolve_db "${ROOT_DIR}" allow-new; then
        db_llm_show_db
    else
        DB_SELECT_OK=0
    fi
fi
CONFIG_FILE="${DBS_META_DIR}/.dbllm.env"
EXAMPLE_FILE="${DBS_META_DIR}/.dbllm.env.example"

# --- ordered check accumulation ---------------------------------------------
CHECK_IDS=()
CHECK_STATUS=()
CHECK_DETAIL=()
BLOCKERS=()

add_check() {
    local id="$1" status="$2" detail="$3" blocking="${4:-no}"
    CHECK_IDS+=("${id}")
    CHECK_STATUS+=("${status}")
    CHECK_DETAIL+=("${detail}")
    if [[ "${status}" == "fail" && "${blocking}" == "yes" ]]; then
        BLOCKERS+=("${id}")
    fi
}

check_status() {
    local want="$1" i
    for i in "${!CHECK_IDS[@]}"; do
        if [[ "${CHECK_IDS[$i]}" == "${want}" ]]; then
            printf '%s' "${CHECK_STATUS[$i]}"
            return 0
        fi
    done
    printf '%s' ""
}

json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\t'/\\t}"
    printf '%s' "${s}"
}

# field_state value placeholder
# Returns absent|placeholder|set.
field_state() {
    local val="$1" placeholder="$2"
    if [[ -z "${val}" ]]; then
        printf 'absent'
    elif [[ "${val}" == "${placeholder}" ]]; then
        printf 'placeholder'
    else
        printf 'set'
    fi
}

# 单库成功时不输出 db_select，保持单库项目的 JSON 不变。
if [[ ${DB_SELECT_OK} -eq 0 ]]; then
    add_check "db_select" "fail" "${DBS_RESOLVE_ERROR}" "yes"
elif [[ -n "${DBS_DB_ALIAS:-}" ]]; then
    add_check "db_select" "ok" "已选库 ${DBS_DB_ALIAS}"
fi

# skip_checks <细节> <check_id>...
skip_checks() {
    local detail="$1" id
    shift
    for id in "$@"; do
        add_check "${id}" "skip" "${detail}"
    done
}

# =============================================================================
# 1. Dependency + engine completeness checks
# =============================================================================

if command -v psql >/dev/null 2>&1; then
    add_check "dep_psql" "ok" "psql 在 PATH 中"
else
    add_check "dep_psql" "fail" "psql 未安装或不在 PATH 中——按平台安装（如 brew install libpq）" "yes"
fi

if command -v python3 >/dev/null 2>&1; then
    add_check "dep_python3" "ok" "python3 在 PATH 中"
else
    add_check "dep_python3" "fail" "python3 未安装或不在 PATH 中" "yes"
fi

SHARED_SCRIPTS=(
    "${SCRIPT_DIR}/../../db-llm-shared/config.sh"
    "${SCRIPT_DIR}/../../db-llm-shared/db-collect.sh"
    "${SCRIPT_DIR}/../../db-llm-shared/db-collect.sql"
    "${SCRIPT_DIR}/../../db-llm-shared/ro-generate.sh"
    "${SCRIPT_DIR}/../../db-llm-shared/ro-verify.sh"
    "${SCRIPT_DIR}/../../db-llm-shared/ro-session.sh"
    "${SCRIPT_DIR}/../../db-llm-shared/ro_guard.py"
)
_missing_shared=()
for _f in "${SHARED_SCRIPTS[@]}"; do
    [[ -f "${_f}" ]] || _missing_shared+=("$(basename "${_f}")")
done
if [[ ${#_missing_shared[@]} -eq 0 ]]; then
    add_check "engine_shared_scripts" "ok" "db-llm-shared/ 引擎脚本齐全"
else
    add_check "engine_shared_scripts" "fail" "db-llm-shared/ 缺失: $(IFS=,; echo "${_missing_shared[*]}")——本地 db-llm 安装不完整，重跑该仓 setup.sh" "yes"
fi

SKILL_ENTRIES=(
    "${SCRIPT_DIR}/../../pg-dict/scripts/pg-dict.sh"
    "${SCRIPT_DIR}/readonly-setup.sh"
    "${SCRIPT_DIR}/../../pg-query-ro/scripts/pg-query-ro.sh"
)
_missing_entries=()
for _f in "${SKILL_ENTRIES[@]}"; do
    [[ -f "${_f}" ]] || _missing_entries+=("$(basename "${_f}")")
done
if [[ ${#_missing_entries[@]} -eq 0 ]]; then
    add_check "engine_skill_entries" "ok" "pg-dict / readonly-setup / pg-query-ro 三个入口脚本齐全"
else
    add_check "engine_skill_entries" "fail" "缺失入口脚本: $(IFS=,; echo "${_missing_entries[*]}")——本地 db-llm 安装不完整" "yes"
fi

if [[ -f "${CONFIG_TEMPLATE}" ]]; then
    add_check "engine_template" "ok" "db-llm-shared/.dbllm.env.example 存在"
else
    add_check "engine_template" "fail" "找不到 db-llm-shared/.dbllm.env.example（${CONFIG_TEMPLATE}）——本地 db-llm 安装不完整" "yes"
fi

# =============================================================================
# 2. git repo + .gitignore coverage
# =============================================================================

GIT_REPO_OK=0
if git -C "${ROOT_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    GIT_REPO_OK=1
    add_check "git_repo" "ok" "${ROOT_DIR} 是 git 仓"
else
    add_check "git_repo" "fail" "${ROOT_DIR} 不是 git 仓——向导需要 git 仓做 gitignore 守卫；非 git 消费仓走 README 手工路径" "yes"
fi

is_git_ignored() {
    git -C "${ROOT_DIR}" check-ignore -q -- "$1" 2>/dev/null
}

# fail_gitignore <check_id> <path> <缺规则时的细节> [附加提示]
# 三项 gitignore_* 检查的 fail 分支共用。文件已在索引时 .gitignore 规则对它无效，
# 只补规则解决不了，细节要换成移出索引的步骤。
fail_gitignore() {
    local id="$1" path="$2" detail="$3" extra="${4:-}"
    if git -C "${ROOT_DIR}" ls-files --error-unmatch -- "${path}" >/dev/null 2>&1; then
        detail="${path} 已在 git 索引，.gitignore 规则对它无效——执行 git rm --cached -f ${path}（只动索引，保留工作区文件）后重跑预检${DBS_DB_ARG_NOTE}。若它曾被 commit 过，视文件内的密码已泄露：把 ${DBS_META_REL}/.dbllm.env 的 DB_PASSWORD 改回 CHANGE_ME 重跑供给${DBS_DB_ARG_NOTE}生成新密码，再由 DBA 执行 setup.sql 末尾注释态的 ALTER ROLE ... PASSWORD（只重跑供给不会改掉库里已有角色的密码；角色被其它项目共用时先通知对方）。经 PgBouncer 静态认证（auth_file）的，旧密码在 userlist.txt 里仍有效，还要用重新生成的 ${DBS_META_REL}/db-readonly/userlist-fragment.txt 更新 userlist.txt 并 reload${extra}"
        # --no-index 忽略索引状态，只回答「规则在不在」。
        if ! git -C "${ROOT_DIR}" check-ignore -q --no-index -- "${path}" 2>/dev/null; then
            local rule="${path}" ignore_file=".gitignore"
            case "${path}" in
                "${DBS_META_REL}"/db-readonly/*) rule="${DBS_META_REL}/db-readonly/" ;;
            esac
            if [[ -n "${DBS_DB_ALIAS:-}" ]]; then
                ignore_file="${ROOT_DIR}/.gitignore"
                rule="${DBS_IGNORE_RULE_CONFIG}"
                [[ "${path}" != "${DBS_META_REL}"/db-readonly/* ]] || rule="${DBS_IGNORE_RULE_PROVISION}"
            fi
            detail="先在 ${ignore_file} 加一行 ${rule}；再处理索引：${detail}"
        fi
    fi
    add_check "${id}" "fail" "${detail}" "yes"
}

# missing_rule_detail <path> <单库细节> <多库要加的规则>
# 多库给对所有库生效的规则，并写明加到哪个文件：写在仓根匹配不到子目录里的项目。
missing_rule_detail() {
    if [[ -z "${DBS_DB_ALIAS:-}" ]]; then
        printf '%s' "$2"
    else
        printf '%s' "$1 未被 .gitignore 覆盖——该文件含明文密码（在 ${ROOT_DIR}/.gitignore 加一行 $3）"
    fi
}

# 字典和 .dbllm.env.example 被一起忽略时给出提示，没有这个问题时输出空串。
# 只提示：不把字典放进 git 可能是有意的，也不涉及密码。
# --no-index 只看规则，不受个别文件已强制加进 git 的影响。
dictionary_ignored_note() {
    local example="${DBS_META_REL}/.dbllm.env.example" readme="${DBS_META_REL}/README.md"
    local config_rule="${DBS_META_REL}/.dbllm.env" provision_rule="${DBS_META_REL}/db-readonly/" exempt="!${DBS_META_REL}/.dbllm.env.example"
    local matched source line_no pattern
    if [[ -n "${DBS_DB_ALIAS:-}" ]]; then
        config_rule="${DBS_IGNORE_RULE_CONFIG}"
        provision_rule="${DBS_IGNORE_RULE_PROVISION}"
        exempt="!${DBS_IGNORE_RULE_CONFIG}.example"
    fi
    if git -C "${ROOT_DIR}" check-ignore -q --no-index -- "${example}" 2>/dev/null \
        && matched="$(git -C "${ROOT_DIR}" -c core.quotePath=false check-ignore -v --no-index -- "${readme}" 2>/dev/null)"; then
        # 形如 <文件>:<行号>:<规则><TAB><路径>
        matched="${matched%%$'\t'*}"
        source="${matched%%:*}"
        matched="${matched#*:}"
        line_no="${matched%%:*}"
        pattern="${matched#*:}"
        printf '%s' "；但数据字典和 ${example} 也被忽略（${source}:${line_no} 的 ${pattern}），进不了 git，其他人拿不到——要共享就把这条规则换成 ${config_rule} 和 ${provision_rule} 两条；有意不入库可以不管"
    elif is_git_ignored "${example}"; then
        printf '%s' "；但 ${example} 也被忽略，其他人拿不到配置模板——在 ${ROOT_DIR}/.gitignore 末尾加一行 ${exempt}"
    fi
}

if [[ ${DB_SELECT_OK} -eq 0 ]]; then
    skip_checks "选库失败，跳过 gitignore 判定" gitignore_setup_sql gitignore_userlist_fragment gitignore_config
elif [[ ${GIT_REPO_OK} -eq 1 && -n "${DBS_DB_ALIAS:-}" && -L "${DBS_META_DIR%/*}" ]]; then
    # check-ignore 对链接后面的路径直接报错，只提示加规则会让人一直重跑。
    for _id in gitignore_setup_sql gitignore_userlist_fragment gitignore_config; do
        add_check "${_id}" "fail" ".dbmeta 是符号链接，git 不检查链接后面的文件——把 .dbmeta 换成真实目录后重跑预检${DBS_DB_ARG_NOTE}" "yes"
    done
elif [[ ${GIT_REPO_OK} -eq 1 ]]; then
    _setup_rel="${DBS_META_REL}/db-readonly/setup.sql"
    if is_git_ignored "${_setup_rel}"; then
        add_check "gitignore_setup_sql" "ok" "${_setup_rel} 已被 .gitignore 覆盖"
    else
        fail_gitignore "gitignore_setup_sql" "${_setup_rel}" "$(missing_rule_detail "${_setup_rel}" \
            "${_setup_rel} 未被 .gitignore 覆盖——该文件含明文密码（在 .gitignore 加一行 ${DBS_META_REL}/db-readonly/）" \
            "${DBS_IGNORE_RULE_PROVISION:-}")"
    fi

    _fragment_rel="${DBS_META_REL}/db-readonly/userlist-fragment.txt"
    if is_git_ignored "${_fragment_rel}"; then
        add_check "gitignore_userlist_fragment" "ok" "${_fragment_rel} 已被 .gitignore 覆盖"
    else
        fail_gitignore "gitignore_userlist_fragment" "${_fragment_rel}" "$(missing_rule_detail "${_fragment_rel}" \
            "${_fragment_rel} 未被 .gitignore 覆盖——该文件含明文密码" \
            "${DBS_IGNORE_RULE_PROVISION:-}")"
    fi

    # Config file contains credentials — MUST be git-ignored.
    _config_rel="${DBS_META_REL}/.dbllm.env"
    if is_git_ignored "${_config_rel}"; then
        add_check "gitignore_config" "ok" "${_config_rel} 已被 .gitignore 覆盖$(dictionary_ignored_note)"
    else
        fail_gitignore "gitignore_config" "${_config_rel}" "$(missing_rule_detail "${_config_rel}" \
            "${_config_rel} 未被 .gitignore 覆盖——该文件含数据库凭据" \
            "${DBS_IGNORE_RULE_CONFIG:-}")" "；${_config_rel} 里填过 SSH_PASSWORD 的一并更换"
    fi
else
    add_check "gitignore_setup_sql" "skip" "非 git 仓，跳过 gitignore 判定"
    add_check "gitignore_userlist_fragment" "skip" "非 git 仓，跳过 gitignore 判定"
    add_check "gitignore_config" "skip" "非 git 仓，跳过 gitignore 判定"
fi

# =============================================================================
# 3. Config file + field states
# =============================================================================

CONFIG_LOAD_RC=1
_st_host="" _st_port="" _st_db="" _st_user="" _st_pw=""
_st_ssh_host="" _st_ssh_remote="" _st_ssh_auth=""

if [[ ${DB_SELECT_OK} -eq 0 ]]; then
    skip_checks "选库失败" config_file config_fields ssh_fields dep_sshpass
elif [[ -f "${CONFIG_FILE}" ]]; then
    _config_detail="${CONFIG_FILE} 已存在"
    # 只提示不阻断。Windows 的 Git Bash 上权限位恒为可读，chmod 也改不了，不提示。
    case "$(uname -s)" in
        MINGW* | MSYS* | CYGWIN*) ;;
        *)
            if [[ -n "$(find "${CONFIG_FILE}" -prune \( -perm -040 -o -perm -004 \) 2>/dev/null)" ]]; then
                _config_detail="${_config_detail}，但同机其他用户可读，里面有密码——执行 chmod 600 ${CONFIG_FILE}"
            fi
            ;;
    esac
    add_check "config_file" "ok" "${_config_detail}"

    if [[ ${CONFIG_LIB_OK} -eq 1 ]]; then
        _load_err_file="$(mktemp)"
        if db_llm_load_config "${CONFIG_FILE}" 2>"${_load_err_file}"; then
            CONFIG_LOAD_RC=0
        else
            CONFIG_LOAD_RC=$?
        fi
        rm -f "${_load_err_file}"

        if [[ ${CONFIG_LOAD_RC} -eq 0 ]]; then
            _st_host="$(field_state "${DBS_DB_HOST:-}" "CHANGE_ME")"
            _st_port="$(field_state "${DBS_DB_PORT:-}" "CHANGE_ME")"
            _st_db="$(field_state "${DBS_DB_NAME:-}" "CHANGE_ME")"
            _st_user="$(field_state "${DBS_DB_USER:-}" "CHANGE_ME")"
            _st_pw="$(field_state "${DBS_DB_PASSWORD:-}" "CHANGE_ME")"
            add_check "config_fields" "ok" "host=${_st_host},port=${_st_port},db=${_st_db},user=${_st_user},password=${_st_pw}"

            # -- SSH tunnel fields (REQ-IN-7): computed only after a successful
            # load_config, since they read the DBS_SSH_* globals it sets.
            _st_ssh_host="$(field_state "${DBS_SSH_HOST:-}" "CHANGE_ME")"
            _st_ssh_remote="$(field_state "${DBS_SSH_REMOTE_HOST:-}" "CHANGE_ME")"
            if [[ -n "${DBS_SSH_KEY_FILE:-}" ]]; then
                _st_ssh_auth="key"
            elif [[ -n "${DBS_SSH_PASSWORD:-}" ]]; then
                _st_ssh_auth="password"
            else
                _st_ssh_auth="absent"
            fi

            if [[ "${_st_ssh_host}" != "set" ]]; then
                add_check "ssh_fields" "skip" "SSH_HOST 未配置——隧道模式未启用"
                add_check "dep_sshpass" "skip" "隧道模式未启用，跳过 sshpass 判定"
            else
                # 这里曾判 host_port_consistent（DB_HOST 是回环且 DB_PORT ==
                # SSH_LOCAL_PORT），与 config.sh 的两条跨字段校验成对。T74 之后
                # 隧道模式不再读这两个字段（由隧道推导），预检若还拦就会出现
                # 「preflight 报 blocker、config.sh 却已放行」的两层不一致。
                _ssh_detail="ssh_remote=${_st_ssh_remote},ssh_auth=${_st_ssh_auth}"

                if [[ "${_st_ssh_auth}" == "absent" || "${_st_ssh_remote}" != "set" ]]; then
                    add_check "ssh_fields" "fail" "${_ssh_detail}" "yes"
                else
                    add_check "ssh_fields" "ok" "${_ssh_detail}"
                fi

                if [[ "${_st_ssh_auth}" == "password" ]]; then
                    if command -v sshpass >/dev/null 2>&1; then
                        add_check "dep_sshpass" "ok" "sshpass 在 PATH 中"
                    else
                        add_check "dep_sshpass" "fail" "SSH_PASSWORD 已设但 sshpass 未安装或不在 PATH 中——macOS: brew install sshpass；Debian/Ubuntu: sudo apt install sshpass；或改用 SSH_KEY_FILE" "yes"
                    fi
                else
                    add_check "dep_sshpass" "skip" "非密码认证模式，跳过 sshpass 判定"
                fi
            fi
        else
            # 不带原因的话，用户不知道改哪个键，只能反复重跑。
            add_check "config_fields" "fail" "配置文件解析失败${DBS_CONFIG_ERROR:+：${DBS_CONFIG_ERROR}}"
            add_check "ssh_fields" "skip" "配置文件解析失败，跳过隧道字段判定"
            add_check "dep_sshpass" "skip" "配置文件解析失败，跳过 sshpass 判定"
        fi
    else
        add_check "config_fields" "skip" "db-llm-shared/config.sh 不可用，跳过解析"
        add_check "ssh_fields" "skip" "db-llm-shared/config.sh 不可用，跳过隧道字段判定"
        add_check "dep_sshpass" "skip" "db-llm-shared/config.sh 不可用，跳过 sshpass 判定"
    fi
elif [[ -f "${EXAMPLE_FILE}" ]]; then
    add_check "config_file" "skip" "${CONFIG_FILE} 尚未创建（.example 模板已就位）"
    add_check "config_fields" "skip" "config 尚未创建"
    add_check "ssh_fields" "skip" "config 尚未创建"
    add_check "dep_sshpass" "skip" "config 尚未创建"
else
    add_check "config_file" "skip" "${CONFIG_FILE} 与 .example 均不存在，等待初始化"
    add_check "config_fields" "skip" "config 尚未创建"
    add_check "ssh_fields" "skip" "config 尚未创建"
    add_check "dep_sshpass" "skip" "config 尚未创建"
fi

# 与连库前检查用同一个函数，避免预检通过而真实入口报错。
if [[ ${CONFIG_LOAD_RC} -eq 0 && -n "${DBS_DB_ALIAS:-}" ]]; then
    if db_llm_check_port_conflict 2>/dev/null; then
        add_check "port_conflict" "ok" "本机端口与本项目其它库没有冲突"
    else
        add_check "port_conflict" "fail" "${DBS_PORT_ERROR}" "yes"
    fi
fi

# =============================================================================
# 4. .dbmeta/ dictionary tree + setup.sql in-flight
# =============================================================================

if [[ ${DB_SELECT_OK} -eq 0 ]]; then
    skip_checks "选库失败" dbmeta_tree setup_sql_inflight
else
    _dbmeta_dirs=0
    if [[ -d "${DBS_META_DIR}" ]]; then
        # 有无权限的子目录时 find 返回非 0，不能让 pipefail 中止预检。
        _dbmeta_dirs="$({ find "${DBS_META_DIR}" -mindepth 1 -maxdepth 1 -type d ! -name db-readonly 2>/dev/null || true; } | wc -l | tr -d ' ')"
    fi
    if [[ "${_dbmeta_dirs}" -gt 0 ]]; then
        add_check "dbmeta_tree" "ok" "${DBS_META_REL}/ 下已有 ${_dbmeta_dirs} 个 schema 目录"
    else
        add_check "dbmeta_tree" "skip" "${DBS_META_REL}/ 尚无字典树"
    fi

    if [[ -f "${DBS_META_DIR}/db-readonly/setup.sql" ]]; then
        if [[ -f "${CONFIG_FILE}" && "${DBS_META_DIR}/db-readonly/setup.sql" -ot "${CONFIG_FILE}" ]]; then
            # Advisory only — mtime is unreliable across git checkout/cp/container
            # mounts and MUST NOT participate in any stage judgment (status stays
            # "ok" either way; only the human-facing detail text changes).
            add_check "setup_sql_inflight" "ok" "${DBS_META_REL}/db-readonly/setup.sql 在途，但早于当前配置——重跑供给会重新生成"
        else
            add_check "setup_sql_inflight" "ok" "${DBS_META_REL}/db-readonly/setup.sql 在途——供给已生成，等待 DBA 执行"
        fi
    else
        add_check "setup_sql_inflight" "skip" "setup.sql 不存在"
    fi
fi

# =============================================================================
# 5. Stage derivation
#    deps -> gitignore -> config -> provision -> collect -> smoke -> done-unknown
# =============================================================================

STAGE="done-unknown"

# DB_HOST/DB_PORT 只在直连模式下是必填项。隧道模式下它们由隧道推导（T74），
# 配置里不写正是目标态——若仍要求它们 set，这类配置会永远卡在 config 阶段。
_addr_fields_ok=1
if [[ "${_st_ssh_host:-}" != "set" ]]; then
    [[ "${_st_host:-}" == "set" && "${_st_port:-}" == "set" ]] || _addr_fields_ok=0
fi

if [[ "$(check_status dep_psql)" == "fail" || "$(check_status dep_python3)" == "fail" \
    || "$(check_status engine_shared_scripts)" == "fail" \
    || "$(check_status engine_skill_entries)" == "fail" \
    || "$(check_status engine_template)" == "fail" \
    || "$(check_status dep_sshpass)" == "fail" ]]; then
    STAGE="deps"
elif [[ "$(check_status git_repo)" == "fail" \
    || "$(check_status gitignore_setup_sql)" == "fail" \
    || "$(check_status gitignore_userlist_fragment)" == "fail" \
    || "$(check_status gitignore_config)" == "fail" ]]; then
    STAGE="gitignore"
elif [[ "$(check_status config_file)" != "ok" \
    || "$(check_status config_fields)" != "ok" \
    || ${_addr_fields_ok} -eq 0 \
    || "${_st_db:-}" != "set" \
    || "${_st_pw:-}" == "absent" \
    || "$(check_status ssh_fields)" == "fail" \
    || "$(check_status port_conflict)" == "fail" ]]; then
    STAGE="config"
elif [[ "$(check_status setup_sql_inflight)" == "ok" || "${_st_pw:-}" == "placeholder" ]]; then
    # password=placeholder means connection fields are fully filled in but the
    # channel itself hasn't been provisioned yet ⇒ provision, not config/collect.
    STAGE="provision"
elif [[ "$(check_status dbmeta_tree)" != "ok" ]]; then
    STAGE="collect"
else
    STAGE="smoke"
fi

# =============================================================================
# 6. JSON assembly (pure bash/printf, no python3)
# =============================================================================

checks_json="{"
for i in "${!CHECK_IDS[@]}"; do
    [[ ${i} -gt 0 ]] && checks_json+=","
    checks_json+="\"$(json_escape "${CHECK_IDS[$i]}")\":{\"status\":\"$(json_escape "${CHECK_STATUS[$i]}")\",\"detail\":\"$(json_escape "${CHECK_DETAIL[$i]}")\"}"
done
checks_json+="}"

blockers_json="["
for i in "${!BLOCKERS[@]}"; do
    [[ ${i} -gt 0 ]] && blockers_json+=","
    blockers_json+="\"$(json_escape "${BLOCKERS[$i]}")\""
done
blockers_json+="]"

printf '{"checks":%s,"stage":"%s","blockers":%s}\n' "${checks_json}" "$(json_escape "${STAGE}")" "${blockers_json}"
exit 0
