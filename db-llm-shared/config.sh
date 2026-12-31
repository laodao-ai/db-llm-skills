#!/bin/bash
# Shared `.dbllm.env` config loader, sourced by pg-dict/scripts/pg-dict.sh,
# db-llm-shared/db-collect.sh, db-llm-shared/ro-session.sh, db-llm-shared/ro-verify.sh, and
# db-llm-shared/ro-generate.sh. Not meant to be executed directly.
#
# `.dbllm.env` lives at `.dbmeta/.dbllm.env` (single database) or
# `.dbmeta/<库名>/.dbllm.env` (several databases; see db_llm_resolve_db) and
# is git-IGNORED (it contains database credentials). A git-tracked
# `.dbmeta/.dbllm.env.example` template ships alongside it for team reference.
#
# The file is parsed line-by-line as KEY=VALUE, never `source`d — a config file
# that gets `source`d is an arbitrary code execution surface.
#
# Recognized keys (unknown keys are ignored, not an error):
#   SCHEMAS            optional  — comma-separated schema names; empty/absent = full DB
#   DB_HOST            required for connection — PostgreSQL host
#   DB_PORT            required for connection — PostgreSQL port
#   DB_NAME            required for connection — database name
#   DB_USER            required for connection — read-only role name (also used as
#                      the role name for CREATE ROLE generation)
#   DB_PASSWORD        required for connection — read-only role password
#   RO_DEFAULT_LIMIT   optional  — default row-limit for read-only queries; default
#                                  `200`; must be a positive integer if given
#   RO_DENY_TABLES     optional  — comma-separated `schema.table` names that
#                                  read-only queries refuse to touch; default
#                                  empty. Not a privilege: see REQ-RS-11
#   COLLECT_PARTITIONS optional  — `true`/`false` (case-insensitive); default
#                                  `false` = db-collect skips partition children
#                                  and only reports how many were skipped
#   SSH_HOST           optional  — jump-host address; non-empty and != CHANGE_ME
#                                  enables SSH tunnel mode (all other SSH_* keys
#                                  are ignored while this is absent/CHANGE_ME)
#   SSH_PORT           optional  — jump-host SSH port; default `22`
#   SSH_USER           optional  — jump-host login user; default `root`
#   SSH_LOCAL_PORT     optional  — local forwarded port; default `15432`
#   SSH_REMOTE_HOST    required in tunnel mode — DB host behind the jump host
#   SSH_REMOTE_PORT    optional  — DB port behind the jump host; default `5432`
#   SSH_KEY_FILE       optional  — private key path; `~/` prefix is replaced
#                                  with `$HOME` (literal prefix substitution,
#                                  no other shell expansion); cert auth wins
#                                  over password auth when both are set
#   SSH_PASSWORD       optional  — jump-host login password (needs `sshpass`)
#
# On success, db_llm_load_config sets these globals:
#   DBS_SCHEMAS  DBS_DB_HOST  DBS_DB_PORT  DBS_DB_NAME
#   DBS_DB_USER  DBS_DB_PASSWORD  DBS_RO_DEFAULT_LIMIT  DBS_RO_DENY_TABLES
#   DBS_COLLECT_PARTITIONS
#   DBS_SSH_HOST  DBS_SSH_PORT  DBS_SSH_USER  DBS_SSH_LOCAL_PORT
#   DBS_SSH_REMOTE_HOST  DBS_SSH_REMOTE_PORT  DBS_SSH_KEY_FILE  DBS_SSH_PASSWORD
#
# 解析失败时另设 DBS_CONFIG_ERROR，供丢弃 stderr 的调用方（preflight）指出是哪一处。
# 它和三段报错一样只含键名、行号、合法取值，不含配置内容：写错的行或值里可能有密码。
#
# db_llm_load_config does not validate the SSH_* fields (that would break
# preflight's field-state reporting, which relies on this function to just
# parse); use db_llm_ensure_tunnel for structural/environment validation
# and to bring the tunnel up.

# Absolute directory this file lives in, resolved at source time so
# db_llm_ensure_tunnel can invoke the db-llm-shared/ssh-tunnel.sh engine by an
# absolute path regardless of the caller's CWD (callers run with CWD = the
# consuming project root, not db-llm-shared/).
DBS_SHARED_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# db_llm_config_fail problem cause fix
db_llm_config_fail() {
    echo -e "\033[0;31m[FAIL]\033[0m problem: $1" >&2
    echo -e "\033[0;31m[FAIL]\033[0m cause: $2" >&2
    echo -e "\033[0;31m[FAIL]\033[0m fix: $3" >&2
    return 1
}

# db_llm_has_config_trace dir
# 「有配置痕迹」：目录里有 .dbllm.env 或 .dbllm.env.example。-L 让悬空链接也算数。
db_llm_has_config_trace() {
    [[ -e "$1/.dbllm.env" || -L "$1/.dbllm.env" || -e "$1/.dbllm.env.example" || -L "$1/.dbllm.env.example" ]]
}

# db_llm_valid_db_name name
# 字符逐个列出，不写 [a-z]：有些区域设置下字母范围会匹配到大写或非 ASCII 字母。
db_llm_valid_db_name() {
    local re='^[abcdefghijklmnopqrstuvwxyz0123456789][abcdefghijklmnopqrstuvwxyz0123456789_-]*$'
    [[ "$1" =~ ${re} && "$1" != "db-readonly" ]]
}

DBS_DB_NAME_RULE="库名只能用小写字母、数字、_、-，以字母或数字开头，且不能是 db-readonly"
DBS_MIGRATION_DOC="按迁移步骤操作（见 db-llm 的 pg-readonly-setup/SKILL.md「单库转多库」）"

# 五个入口脚本共用的 --db 解析。分两步：参数循环里只记下取值，循环结束后再应用。
# 这样缺值和空值归在「选库失败」，和其它参数错误分开。
# 不认 --db 的脚本在 source 本文件后置 1，缺库名时给环境变量的写法。
DBS_NO_DB_ARG=0
DBS_ARG_DB_GIVEN=0
DBS_ARG_DB=""

# db_llm_take_db_arg "$@"（$1 是 --db）。设置 DBS_ARG_SHIFT 供调用方 shift。
db_llm_take_db_arg() {
    DBS_ARG_DB_GIVEN=1
    DBS_ARG_DB="${2-}"
    DBS_ARG_SHIFT=2
    # 库名不会以 - 开头。`--db $DB --sql ...` 里变量为空时，$2 是下一个选项，按缺值处理。
    if [[ $# -lt 2 || "$2" == -* ]]; then
        DBS_ARG_DB=""
        DBS_ARG_SHIFT=1
    fi
}

# db_llm_apply_db_arg
# 给了 --db 就写进 DBLLM_DB 并导出，子脚本按同一个库解析。没给时不动环境变量。
db_llm_apply_db_arg() {
    [[ "${DBS_ARG_DB_GIVEN}" == "1" ]] || return 0
    # 空值在解析函数里等于没指定，这里拦下，否则会悄悄换成别的库。
    if [[ -z "${DBS_ARG_DB}" ]]; then
        db_llm_resolve_fail "--db 后面没有库名" "可能是引用的变量没有值" "写成 --db <库名>"
        return 1
    fi
    export DBLLM_DB="${DBS_ARG_DB}"
    # 报错里的库名来源。不导出：子脚本读到的就是环境变量。
    DBS_DB_SOURCE="--db"
}

# db_llm_show_db
# 多库时在 stderr 打印当前库名。单库不打印。
db_llm_show_db() {
    [[ -z "${DBS_DB_ALIAS}" ]] || echo "[INFO] 当前数据库: ${DBS_DB_ALIAS}" >&2
}

# db_llm_reject_unknown_arg arg
# 原先忽略参数的三个入口用：--db 拼错时若被忽略，会悄悄用另一个库。
db_llm_reject_unknown_arg() {
    db_llm_config_fail "未知参数 $1" "本命令只接受 --db 和 --help" "参见 --help" || true
}

# db_llm_resolve_db root_dir existing|allow-new
# 判定单库还是多库，以及本次用哪个库目录。只读文件系统，不读配置内容。库名取自
# 环境变量 DBLLM_DB；allow-new 供会初始化配置的入口用，允许指定尚不存在的库。
# 报错里写库名来源：DBS_DB_SOURCE（解析命令行参数的入口设为 --db），缺省 DBLLM_DB。
#
# 成功时返回 0 并设置：
#   DBS_DB_ALIAS  单库为空，多库为库名
#   DBS_META_DIR  配置与字典目录（绝对路径）
#   DBS_META_REL  同一目录相对项目根的写法，用于提示文案
#   DBS_DB_NAMES  单库为空，多库为字母序逗号分隔的库名（含本次新建的库）
#   DBS_DB_ARG    单库为空，多库为 " --db <库名>"，接在提示里的命令后面
#   DBS_DB_ARG_NOTE    单库为空，多库为 "（带 --db <库名>）"，接在「重跑某某」后面
#   DBS_DB_ENV_PREFIX  单库为空，多库为 "DBLLM_DB=<库名> "，放在没有 --db 参数的脚本前面
#   DBS_DB_ENV_NOTE    单库为空，多库为 "（DBLLM_DB=<库名>）"，接在指代这类脚本的说法后面
#   DBS_CONFIG_NAME    报错里配置文件的叫法：单库 ".dbllm.env"，多库为所选库的相对路径
# 失败时返回 1，原因存入 DBS_RESOLVE_ERROR。
db_llm_resolve_db() {
    local root_dir="$1" access="$2"
    local meta="${root_dir}/.dbmeta" name="${DBLLM_DB:-}" source="${DBS_DB_SOURCE:-DBLLM_DB}"
    DBS_DB_ALIAS="" DBS_META_DIR="" DBS_META_REL="" DBS_DB_NAMES="" DBS_DB_ARG="" DBS_RESOLVE_ERROR=""
    DBS_DB_ARG_NOTE="" DBS_DB_ENV_PREFIX="" DBS_DB_ENV_NOTE="" DBS_CONFIG_NAME=".dbllm.env"

    # 库名会拼进路径，所以先校验，再访问文件系统。
    if [[ -n "${name}" ]] && ! db_llm_valid_db_name "${name}"; then
        db_llm_resolve_fail "库名不合法（来自 ${source}）" "${DBS_DB_NAME_RULE}" "换一个库名"
        return 1
    fi

    # 列不出内容时下面的通配展开不出库目录，多库会被当成单库，还可能在根目录写配置。
    # 根目录有配置的就是单库，不用列目录也能判定，照常往下走。
    if [[ -d "${meta}" && ! -r "${meta}" ]] && ! db_llm_has_config_trace "${meta}"; then
        db_llm_resolve_fail \
            ".dbmeta/ 无法列出内容" \
            "当前用户没有读权限，判断不出是单库还是多库" \
            "给当前用户加读权限（chmod u+r .dbmeta）后重跑"
        return 1
    fi

    # 子目录只看下一层。后两个模式匹配以点开头的目录。
    local entry sub libs="" nl=$'\n'
    for entry in "${meta}"/* "${meta}"/.[!.]* "${meta}"/..?*; do
        sub="${entry##*/}"
        [[ "${sub}" == "db-readonly" || -L "${entry}" || ! -d "${entry}" ]] && continue
        db_llm_has_config_trace "${entry}" || continue
        # 跳过它会把项目误判成单库，列出它又无法用 --db 选中。
        if ! db_llm_valid_db_name "${sub}"; then
            db_llm_resolve_fail \
                ".dbmeta/${sub}/ 有配置，但目录名不能用作库名" \
                "${DBS_DB_NAME_RULE}" \
                "是数据库就改名；是备份就移出 .dbmeta/"
            return 1
        fi
        libs="${libs}${sub}${nl}"
    done

    # 扫描时链接和普通文件不算库，allow-new 会当成新库，随后通过链接写密码文件。
    if [[ -n "${name}" ]] && [[ -L "${meta}/${name}" || ( -e "${meta}/${name}" && ! -d "${meta}/${name}" ) ]]; then
        db_llm_resolve_fail \
            ".dbmeta/${name} 是符号链接或不是目录" \
            "工具不通过链接读写密码文件" \
            "换成真实目录"
        return 1
    fi

    local root_has=0 names=""
    db_llm_has_config_trace "${meta}" && root_has=1
    [[ -n "${libs}" ]] && names="$(db_llm_sorted_csv "${libs}")"

    if [[ ${root_has} -eq 1 && -n "${names}" ]]; then
        db_llm_resolve_fail \
            ".dbmeta/ 根目录和子目录 ${names//,/, } 都有配置" \
            "单库和多库布局不能同时存在；旧版本在多库项目里运行也会在根目录生成一份空配置" \
            "根目录的配置是误生成的：删除 .dbmeta/.dbllm.env 和 .dbmeta/.dbllm.env.example。根目录本来就是一个库：新建 .dbmeta/<新库名>/，把根目录下属于它的文件移进去"
        return 1
    fi

    if [[ -z "${name}" ]]; then
        if [[ -n "${names}" ]]; then
            local pick="加上 --db <库名>"
            [[ "${DBS_NO_DB_ARG}" != "1" ]] || pick="在命令前加 DBLLM_DB=<库名>"
            db_llm_resolve_fail \
                "没有指定数据库" \
                "本项目有多个库：${names//,/, }，没有默认库" \
                "${pick}"
            return 1
        fi
        DBS_META_DIR="${meta}" DBS_META_REL=".dbmeta"
        return 0
    fi

    if [[ ${root_has} -eq 1 ]]; then
        local undo="去掉该参数"
        [[ "${source}" == "DBLLM_DB" ]] && undo="执行 unset DBLLM_DB"
        db_llm_resolve_fail \
            "本项目只有一个数据库，不能指定库名 ${name}（来自 ${source}）" \
            "配置在 .dbmeta/ 根目录，是单库布局" \
            "${undo}。确实要增加第二个库：${DBS_MIGRATION_DOC}"
        return 1
    fi

    # 按扫描结果精确比较，不用 -d：macOS 的文件系统不区分大小写。
    if [[ ",${names}," != *",${name},"* ]]; then
        if [[ "${access}" != "allow-new" ]]; then
            local have="已有的库：${names//,/, }"
            [[ -z "${names}" ]] && have="本项目还没有任何数据库配置"
            db_llm_resolve_fail \
                "没有名为 ${name} 的库（来自 ${source}）" \
                "${have}" \
                "改用已有的库名；要新增库，运行 /pg-readonly-setup，指定 --db ${name}"
            return 1
        fi
        # 不区分大小写的文件系统上，这个路径可能是 ERP/。写进去后下次运行会报目录名不合法。
        if [[ -e "${meta}/${name}" ]]; then
            db_llm_reject_case_variant "${meta}" "${name}" || return 1
        fi
        names="$(db_llm_sorted_csv "${libs}${name}${nl}")"
    fi

    DBS_DB_ALIAS="${name}" DBS_DB_NAMES="${names}" DBS_DB_ARG=" --db ${name}"
    DBS_META_DIR="${meta}/${name}" DBS_META_REL=".dbmeta/${name}"
    DBS_DB_ARG_NOTE="（带 --db ${name}）"
    DBS_DB_ENV_PREFIX="DBLLM_DB=${name} " DBS_DB_ENV_NOTE="（DBLLM_DB=${name}）"
    DBS_CONFIG_NAME="${DBS_META_REL}/.dbllm.env"
    return 0
}

# db_llm_reject_case_variant meta_dir name
# meta_dir/name 已存在时调用。有同名条目返回 0；否则它是另一个名字的目录，报错返回 1。
db_llm_reject_case_variant() {
    local entry actual=""
    for entry in "$1"/*; do
        [[ "${entry##*/}" == "$2" ]] && return 0
        [[ "${entry}" -ef "$1/$2" ]] && actual="${entry##*/}"
    done
    db_llm_resolve_fail \
        ".dbmeta/${actual} 与库名 $2 只差大小写" \
        "本机文件系统不区分大小写，写 .dbmeta/$2 会写进 .dbmeta/${actual}" \
        "把 .dbmeta/${actual} 改名为 $2，或移出 .dbmeta/"
    return 1
}

# db_llm_sorted_csv 换行分隔的名字 -> 字母序逗号分隔
db_llm_sorted_csv() {
    local line out="" sorted
    # sort 失败时用原顺序：结果为空会把多库项目误判成单库。
    sorted="$(printf '%s' "$1" | LC_ALL=C sort)" || sorted="$1"
    while IFS= read -r line; do
        [[ -n "${line}" ]] && out="${out:+${out},}${line}"
    done <<< "${sorted}"
    printf '%s' "${out}"
}

# db_llm_resolve_fail problem cause fix
# 原因同时存进 DBS_RESOLVE_ERROR，供丢弃 stderr 的调用方读取。
db_llm_resolve_fail() {
    DBS_RESOLVE_ERROR="$1；$2"
    db_llm_config_fail "$1" "$2" "$3"
}

# db_llm_copy_atomic src dest mode
# 先写同目录的临时文件再 mv：中途失败时 dest 不会是半截内容，临时文件也被删掉。
db_llm_copy_atomic() {
    local src="$1" dest="$2" mode="$3" tmp
    tmp="$(mktemp "${dest}.XXXXXX")" || return 1
    if cp "${src}" "${tmp}" && chmod "${mode}" "${tmp}" && mv "${tmp}" "${dest}"; then
        return 0
    fi
    rm -f "${tmp}"
    return 1
}

# db_llm_bootstrap_config lib_dir engine_template
# 首次接入时在库目录（DBS_META_DIR）生成 .dbllm.env.example 与 .dbllm.env，两个入口脚本
# （pg-dict.sh、readonly-setup.sh）共用。已存在的文件不覆盖。两个文件都取自引擎
# 模板：项目里的 example 可能过期，也可能含已入 git 的密码。只复制，不读内容。
# 调用方用 `|| exit 1` 调用，set -e 在函数内失效，所以每一步都显式检查。
db_llm_bootstrap_config() {
    local dir="$1" template="$2"
    local example="${dir}/.dbllm.env.example"
    local config="${dir}/.dbllm.env"
    local target spec mode

    if ! mkdir -p "${dir}"; then
        db_llm_config_fail \
            "自动初始化失败——无法创建输出目录 ${dir}" \
            "目录创建失败（权限不足或磁盘已满）" \
            "检查 ${dir%/*} 的写权限与磁盘剩余空间后重跑；或手动执行 mkdir -p ${dir}"
        return 1
    fi

    # 两个目标都检查完才开始写。符号链接要先判：-f 会跟随链接，cp 会写到链接目标。
    for target in "${example}" "${config}"; do
        if [[ -L "${target}" ]] || [[ -e "${target}" && ! -f "${target}" ]]; then
            db_llm_config_fail \
                "${target} 是符号链接或不是普通文件" \
                "自动初始化不读写链接目标，也不覆盖目录等其它类型" \
                "删除或移走 ${target} 后重跑"
            return 1
        fi
    done

    # example 进 git 供团队参考，用 0644；配置文件会装密码，用 0600。
    for spec in "${example}:644" "${config}:600"; do
        target="${spec%:*}"
        mode="${spec##*:}"
        [[ -f "${target}" ]] && continue
        if ! db_llm_copy_atomic "${template}" "${target}" "${mode}"; then
            db_llm_config_fail \
                "自动初始化失败——无法复制模版到 ${target}" \
                "文件复制失败（权限不足或磁盘已满）" \
                "检查 ${dir} 的写权限与磁盘剩余空间后重跑"
            return 1
        fi
    done
    return 0
}

# db_llm_load_config config_file
# Parses config_file line-by-line. Blank lines and lines whose first
# non-whitespace char is `#` are skipped. Any other line MUST be KEY=VALUE
# (leading/trailing whitespace around KEY and VALUE is trimmed) or parsing
# fails loud.
db_llm_load_config() {
    local config_file="$1"
    unset DBS_SCHEMAS DBS_DB_HOST DBS_DB_PORT DBS_DB_NAME \
        DBS_DB_USER DBS_DB_PASSWORD DBS_RO_DEFAULT_LIMIT DBS_RO_DENY_TABLES \
        DBS_COLLECT_PARTITIONS \
        DBS_SSH_HOST DBS_SSH_PORT DBS_SSH_USER DBS_SSH_LOCAL_PORT \
        DBS_SSH_REMOTE_HOST DBS_SSH_REMOTE_PORT DBS_SSH_KEY_FILE DBS_SSH_PASSWORD
    local _schemas_raw=""
    DBS_CONFIG_ERROR=""

    if [[ ! -f "${config_file}" ]]; then
        db_llm_config_fail \
            "找不到配置文件 ${config_file}" \
            "db-llm 需要 ${DBS_META_REL:-.dbmeta}/.dbllm.env 声明连接信息" \
            "运行 /pg-readonly-setup${DBS_DB_ARG:-} 初始化"
        return 1
    fi

    local line key value
    local line_no=0
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line_no=$((line_no + 1))
        [[ "${line}" =~ ^[[:space:]]*$ ]] && continue
        [[ "${line}" =~ ^[[:space:]]*# ]] && continue

        if [[ "${line}" != *"="* ]]; then
            # 只报行号：例如把等号写成冒号时，整行就是密码。
            DBS_CONFIG_ERROR="第 ${line_no} 行不是 KEY=VALUE 形式"
            db_llm_config_fail \
                "${config_file}：${DBS_CONFIG_ERROR}" \
                "配置解析是逐行 KEY=VALUE，不接受任何其它语法（不 source，避免任意代码执行）" \
                "把该行改成 KEY=VALUE 形式，或删除"
            return 1
        fi

        key="${line%%=*}"
        value="${line#*=}"
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"

        case "${key}" in
            SCHEMAS) _schemas_raw="${value}" ;;
            DB_HOST) DBS_DB_HOST="${value}" ;;
            DB_PORT) DBS_DB_PORT="${value}" ;;
            DB_NAME) DBS_DB_NAME="${value}" ;;
            DB_USER) DBS_DB_USER="${value}" ;;
            DB_PASSWORD) DBS_DB_PASSWORD="${value}" ;;
            RO_DEFAULT_LIMIT) DBS_RO_DEFAULT_LIMIT="${value}" ;;
            RO_DENY_TABLES) DBS_RO_DENY_TABLES="${value}" ;;
            COLLECT_PARTITIONS) DBS_COLLECT_PARTITIONS="${value}" ;;
            SSH_HOST) DBS_SSH_HOST="${value}" ;;
            SSH_PORT) DBS_SSH_PORT="${value}" ;;
            SSH_USER) DBS_SSH_USER="${value}" ;;
            SSH_LOCAL_PORT) DBS_SSH_LOCAL_PORT="${value}" ;;
            SSH_REMOTE_HOST) DBS_SSH_REMOTE_HOST="${value}" ;;
            SSH_REMOTE_PORT) DBS_SSH_REMOTE_PORT="${value}" ;;
            SSH_KEY_FILE)
                # Literal `~/` prefix substitution only — no other expansion
                # (the parser does not `source`, so this is not a shell glob
                # or `$HOME`-style shell expansion; it is a plain string edit).
                if [[ "${value}" == "~/"* ]]; then
                    DBS_SSH_KEY_FILE="${HOME}/${value#\~/}"
                else
                    DBS_SSH_KEY_FILE="${value}"
                fi
                ;;
            SSH_PASSWORD) DBS_SSH_PASSWORD="${value}" ;;
            *) : ;; # unknown key — ignored, not an error (forward-compat)
        esac
    done < "${config_file}"

    # SCHEMAS normalization: comma-split -> trim each -> drop empty -> comma-rejoin.
    DBS_SCHEMAS=""
    if [[ -n "${_schemas_raw}" ]]; then
        local -a _parts
        IFS=',' read -ra _parts <<< "${_schemas_raw}"
        local -a _clean=()
        local _p
        for _p in "${_parts[@]}"; do
            _p="${_p#"${_p%%[![:space:]]*}"}"
            _p="${_p%"${_p##*[![:space:]]}"}"
            [[ -n "${_p}" ]] && _clean+=("${_p}")
        done
        if [[ ${#_clean[@]} -gt 0 ]]; then
            DBS_SCHEMAS="$(IFS=,; echo "${_clean[*]}")"
        fi
    fi

    # DB_USER defaults to llm_readonly if absent.
    DBS_DB_USER="${DBS_DB_USER:-llm_readonly}"

    # RO_DEFAULT_LIMIT defaults and validation.
    if [[ -z "${DBS_RO_DEFAULT_LIMIT:-}" ]]; then
        DBS_RO_DEFAULT_LIMIT=200
    elif ! [[ "${DBS_RO_DEFAULT_LIMIT}" =~ ^[0-9]+$ ]] || [[ "${DBS_RO_DEFAULT_LIMIT}" -le 0 ]]; then
        # 不回显取值：漏了换行时，值里可能粘着下一行的密码。
        DBS_CONFIG_ERROR="RO_DEFAULT_LIMIT 必须是正整数"
        db_llm_config_fail \
            "${config_file}：${DBS_CONFIG_ERROR}" \
            "RO_DEFAULT_LIMIT 控制只读查询未指定 --limit 时的默认截断行数，必须是正整数" \
            "把 RO_DEFAULT_LIMIT 改成正整数（如 200），或删掉该行使用缺省值 200"
        return 1
    fi

    # RO_DENY_TABLES 只校验格式，匹配在 ro_guard.py。写错必须报错：漏掉一张表时用户以为禁了，
    # 实际没禁。排除 `=` 是为了识别漏换行，此时值里粘着下一行。
    DBS_RO_DENY_TABLES="${DBS_RO_DENY_TABLES:-}"
    local _deny_entry
    local _deny_re='^[[:space:]]*([^[:space:],.="]+\.[^[:space:],.="]+)?[[:space:]]*$'
    local -a _deny_parts=()
    IFS=',' read -ra _deny_parts <<< "${DBS_RO_DENY_TABLES}"
    for _deny_entry in "${_deny_parts[@]+"${_deny_parts[@]}"}"; do
        if ! [[ "${_deny_entry}" =~ ${_deny_re} ]]; then
            DBS_CONFIG_ERROR="RO_DENY_TABLES 有一项不是 schema.表名 形式"
            db_llm_config_fail \
                "${config_file}：${DBS_CONFIG_ERROR}" \
                "RO_DENY_TABLES 列出禁止查询的表，用逗号分隔，每项必须带 schema，不加引号" \
                "改成 schema.表名（如 app.events,app.logs），或删掉该行表示不限制"
            return 1
        fi
    done

    # COLLECT_PARTITIONS 归一成小写 true/false，下游（psql 变量）只需比较一种写法。
    # 用 case 而不是 ${x,,}：macOS 自带的 bash 3.2 不支持后者。
    case "${DBS_COLLECT_PARTITIONS:-}" in
        "" | [Ff][Aa][Ll][Ss][Ee]) DBS_COLLECT_PARTITIONS=false ;;
        [Tt][Rr][Uu][Ee]) DBS_COLLECT_PARTITIONS=true ;;
        *)
            DBS_CONFIG_ERROR="COLLECT_PARTITIONS 只接受 true 或 false"
            db_llm_config_fail \
                "${config_file}：${DBS_CONFIG_ERROR}" \
                "COLLECT_PARTITIONS 控制是否采集分区子表，只接受 true 或 false" \
                "把 COLLECT_PARTITIONS 改成 true 或 false，或删掉该行使用缺省值 false"
            return 1
            ;;
    esac

    # SSH tunnel field defaults (design.md REQ-ST-1). DBS_SSH_HOST,
    # DBS_SSH_REMOTE_HOST, DBS_SSH_KEY_FILE, DBS_SSH_PASSWORD have no default
    # — empty means "not configured"; db_llm_ensure_tunnel treats an empty/
    # CHANGE_ME DBS_SSH_HOST as "tunnel mode disabled".
    DBS_SSH_HOST="${DBS_SSH_HOST:-}"
    DBS_SSH_PORT="${DBS_SSH_PORT:-22}"
    DBS_SSH_USER="${DBS_SSH_USER:-root}"
    DBS_SSH_LOCAL_PORT="${DBS_SSH_LOCAL_PORT:-15432}"
    DBS_SSH_REMOTE_HOST="${DBS_SSH_REMOTE_HOST:-}"
    DBS_SSH_REMOTE_PORT="${DBS_SSH_REMOTE_PORT:-5432}"
    DBS_SSH_KEY_FILE="${DBS_SSH_KEY_FILE:-}"
    DBS_SSH_PASSWORD="${DBS_SSH_PASSWORD:-}"

    return 0
}

# db_llm_redact_one text pat
# Literal (non-glob) substring replace of `pat` with [REDACTED] in `text`.
# `pat` is passed to awk via ENVIRON rather than `-v` — `-v` interprets
# backslash escapes (`\n`, `\t`, ...) in the assigned value, so a pattern
# containing a literal backslash (e.g. a password) would silently fail to
# match; ENVIRON's value is the raw string, untouched.
db_llm_redact_one() {
    local text="$1" pat="$2"
    [[ -z "${pat}" ]] && { printf '%s' "${text}"; return 0; }
    DBS_REDACT_PAT="${pat}" awk '
        BEGIN { pat = ENVIRON["DBS_REDACT_PAT"]; rep = "[REDACTED]" }
        {
            s = $0; out = ""; plen = length(pat)
            while (plen > 0) {
                i = index(s, pat)
                if (i == 0) break
                out = out substr(s, 1, i - 1) rep
                s = substr(s, i + plen)
            }
            print out s
        }' <<< "${text}"
}

# db_llm_redact text
# Redacts PGPASSWORD/PGHOST/PGPORT/PGDATABASE/PGUSER/DBS_SSH_PASSWORD/
# DBS_SSH_HOST out of `text`.
db_llm_redact() {
    local text="$1" value
    for value in "${PGPASSWORD:-}" "${PGHOST:-}" "${PGPORT:-}" "${PGDATABASE:-}" "${PGUSER:-}" \
        "${DBS_SSH_PASSWORD:-}" "${DBS_SSH_HOST:-}"; do
        [[ -n "${value}" ]] && text="$(db_llm_redact_one "${text}" "${value}")"
    done
    printf '%s' "${text}"
}

# db_llm_ensure_tunnel
# Validates SSH tunnel configuration and (if enabled) calls the
# db-llm-shared/ssh-tunnel.sh engine's `ensure` subcommand so the local forwarded
# port is ready before any psql connection. Requires db_llm_load_config to
# have been called first (reads the DBS_SSH_*/DBS_DB_HOST/DBS_DB_PORT
# globals it sets).
#
# Enablement: tunnel mode is opt-in — this is a no-op (return 0) unless
# DBS_SSH_HOST is non-empty and not the CHANGE_ME placeholder.
#
# Validation order (cheapest-first): structural (pure config, no environment
# dependency) before environment (filesystem / PATH) — design.md 「校验顺序」.
#
# Return codes:
#   0  tunnel disabled, or enabled and ready
#   1  config validation failed (db_llm_config_fail printed its own
#      three-part message), or the engine failed to bring the tunnel up
#      (the engine's redacted combined output was forwarded to stderr), or
#      the database did not answer through the tunnel (db_llm_probe_tunnel)
# db_llm_tunnel_enabled
# 隧道模式的唯一判据：SSH_HOST 填了真值。两种模式下必填字段不同、PGHOST/PGPORT
# 的来源也不同，所以这个判断有两个调用方，抽出来避免两处各写一份。
db_llm_tunnel_enabled() {
    [[ -n "${DBS_SSH_HOST:-}" && "${DBS_SSH_HOST}" != "CHANGE_ME" ]]
}

# db_llm_tunnel_stop_cmd
# 打印停掉当前本地端口上旧隧道的命令，供提示语引用。已监听的端口会被直接复用，
# 改了 SSH_* 不停旧隧道，新值不生效。端口要带上：ssh-tunnel.sh 不读配置文件，不带时按缺省端口 15432 查找。
db_llm_tunnel_stop_cmd() {
    local dir
    # 不用 printf %q：bash 3.2 会把中文路径拆成乱码。改为单引号包裹目录，目录里的单引号转义。
    dir="$(printf '%s' "${DBS_SHARED_DIR}" | sed "s/'/'\\\\''/g")"
    printf "SSH_LOCAL_PORT=%s bash '%s'/ssh-tunnel.sh stop" "${DBS_SSH_LOCAL_PORT}" "${dir}"
}

# db_llm_probe_tunnel
# 端口在监听只说明 ssh 进程还在，不说明链路是通的，所以再用 pg_isready 问一次数据库。
# 只有「无响应」（返回 2）算失败；返回 1 是服务端在线但暂拒连接，留给 psql 报准确原因。
# 不自动停掉旧隧道：别的会话可能正在用它。
db_llm_probe_tunnel() {
    local _attempt _rc
    # 只装了 psql 的机器可能没有 pg_isready，跳过探测。
    command -v pg_isready >/dev/null 2>&1 || return 0

    for _attempt in 1 2; do
        _rc=0
        PGDATABASE="${DBS_DB_NAME:-}" PGUSER="${DBS_DB_USER:-}" \
            pg_isready -h localhost -p "${DBS_SSH_LOCAL_PORT}" -t 5 >/dev/null 2>&1 || _rc=$?
        [[ ${_rc} -ne 2 ]] && return 0
    done

    db_llm_config_fail \
        "隧道端口 localhost:${DBS_SSH_LOCAL_PORT} 在监听，但数据库无响应" \
        "旧隧道已卡住，或跳板机到数据库不通，或该端口被别的程序占用" \
        "先停掉旧隧道再重跑：$(db_llm_tunnel_stop_cmd)；仍失败则核对 SSH_REMOTE_HOST/SSH_REMOTE_PORT；端口被别的程序占用时换一个 SSH_LOCAL_PORT"
    return 1
}

db_llm_ensure_tunnel() {
    if ! db_llm_tunnel_enabled; then
        return 0
    fi

    # -- structural validation ------------------------------------------------
    if [[ -z "${DBS_SSH_REMOTE_HOST:-}" ]]; then
        db_llm_config_fail \
            "SSH_HOST 已设但 SSH_REMOTE_HOST 为空" \
            "隧道需要知道跳板后面的数据库地址" \
            "在 ${DBS_CONFIG_NAME:-.dbllm.env} 填 SSH_REMOTE_HOST=<内网 PG 地址>"
        return 1
    fi

    # 这里曾有两条跨字段校验：DB_HOST 必须是回环、DB_PORT 必须等于 SSH_LOCAL_PORT。
    # 两个值在隧道模式下已被完全确定（psql 只可能连本机转发端口），却仍逼人填、
    # 填错了再拿校验把人拦下来——信息量为零，出错面为二。现在两个字段在隧道模式
    # 下不再被读取，由 db_llm_export_pg_env 直接推导，校验也就没有对象了（T74）。
    local _port_spec _port_label _port_val _port_num
    for _port_spec in "SSH_PORT:${DBS_SSH_PORT}" "SSH_LOCAL_PORT:${DBS_SSH_LOCAL_PORT}" "SSH_REMOTE_PORT:${DBS_SSH_REMOTE_PORT}"; do
        _port_label="${_port_spec%%:*}"
        _port_val="${_port_spec#*:}"
        _port_num="$(db_llm_decimal_port "${_port_val}")"
        # 报错不回显取值：漏写换行时，值里会粘着下一行的密码。
        if ! [[ "${_port_num}" =~ ^[0-9]+$ ]] || [[ "${_port_num}" -lt 1 ]] || [[ "${_port_num}" -gt 65535 ]]; then
            db_llm_config_fail \
                "${_port_label} 不是 1..65535 的整数" \
                "该值会直接交给 ssh -p / -L" \
                "改为合法端口号"
            return 1
        fi
    done

    # 之后交给 ssh、psql 和停隧道提示的都用十进制写法。
    DBS_SSH_PORT="$(db_llm_decimal_port "${DBS_SSH_PORT}")"
    DBS_SSH_LOCAL_PORT="$(db_llm_decimal_port "${DBS_SSH_LOCAL_PORT}")"
    DBS_SSH_REMOTE_PORT="$(db_llm_decimal_port "${DBS_SSH_REMOTE_PORT}")"

    if [[ -z "${DBS_SSH_KEY_FILE:-}" && -z "${DBS_SSH_PASSWORD:-}" ]]; then
        db_llm_config_fail \
            "SSH_HOST 已设但未配置认证方式" \
            "证书与密码至少填一项（两者都填时证书优先）" \
            "证书：SSH_KEY_FILE=~/.ssh/<key>；密码：SSH_PASSWORD=<pw>（需 sshpass）"
        return 1
    fi

    # -- environment validation (cert wins over password when both are set) --
    if [[ -n "${DBS_SSH_KEY_FILE:-}" ]]; then
        # 路径对排查有用，照常显示。含 = 时多半是漏写换行，后面粘着密码，不显示。
        local _key_shown="：${DBS_SSH_KEY_FILE}"
        [[ "${DBS_SSH_KEY_FILE}" != *"="* ]] || _key_shown="（值里有 =，检查 SSH_KEY_FILE 这一行是否漏了换行）"
        # An unexpanded `$` is its own diagnosis: .dbllm.env is parsed, never
        # sourced (ADR-0006), so `$HOME/...` stays literal and the file genuinely
        # is not there. Reporting that as "file not found" sends the reader off to
        # `ls` a path that does exist — the wrong cause for the right symptom.
        if [[ "${DBS_SSH_KEY_FILE}" == *'$'* ]]; then
            db_llm_config_fail \
                "SSH_KEY_FILE 含未展开的变量${_key_shown}" \
                "${DBS_CONFIG_NAME:-.dbllm.env} 是被逐行解析的、从不 source（ADR-0006），\$VAR 不会展开成路径" \
                "改用 ~/ 前缀：SSH_KEY_FILE=~/.ssh/<私钥文件名>"
            return 1
        fi
        if [[ ! -f "${DBS_SSH_KEY_FILE}" ]]; then
            db_llm_config_fail \
                "证书文件不存在${_key_shown}" \
                "SSH_KEY_FILE 指向的文件不存在或不可读（~/ 已按字面替换为 \$HOME）" \
                "核对路径或把私钥放到该位置"
            return 1
        fi
    elif [[ -n "${DBS_SSH_PASSWORD:-}" ]]; then
        if ! command -v sshpass >/dev/null 2>&1; then
            db_llm_config_fail \
                "密码模式需要 sshpass，PATH 中未找到" \
                "SSH_PASSWORD 已设、SSH_KEY_FILE 为空，引擎以 sshpass -e 喂密码" \
                "macOS: brew install sshpass；Debian/Ubuntu: sudo apt install sshpass；或改用 SSH_KEY_FILE"
            return 1
        fi
    fi

    # -- call the engine -------------------------------------------------------
    # 🔴 这段看起来是恒等映射（SSH_X="${DBS_SSH_X}"），**不是冗余，MUST NOT 删**。
    # 2026-09-09 键名统一为 SSH_* 之前，它兼做名字翻译（JUMP_HOST/LOCAL_PORT/...），
    # 统一后翻译这一层消失了，只剩下面两件与命名无关、但都必需的事：
    #
    #   ① 进程作用域：命令前缀形式让这些变量**只对下面那一个 spawned 进程可见**，
    #      从不 `export` 进 config.sh 自己的进程 —— 所以 SSH_PASSWORD 不会漏进
    #      调用方后续的 psql 子进程。删掉这段就得 `export SSH_*`，正好破掉这条。
    #   ② 命名空间：config.sh 是被 db-collect.sh 等 **source 进调用方 shell** 的，
    #      它设的变量活在调用方的 shell 里。配置值一律存 DBS_* 前缀（.dbllm.env
    #      是被解析、不被 source 的，ADR-0006），裸 SSH_* 只在这一行的作用域里出现，
    #      两个命名空间不互相污染。
    #
    # MUST NOT go through `sh -c`/`eval`, which would stringify the values into argv.
    local _tmp_out _rc _forwarded
    _tmp_out="$(mktemp)"
    _rc=0
    SSH_HOST="${DBS_SSH_HOST}" \
    SSH_PORT="${DBS_SSH_PORT}" \
    SSH_USER="${DBS_SSH_USER}" \
    SSH_LOCAL_PORT="${DBS_SSH_LOCAL_PORT}" \
    SSH_REMOTE_HOST="${DBS_SSH_REMOTE_HOST}" \
    SSH_REMOTE_PORT="${DBS_SSH_REMOTE_PORT}" \
    SSH_KEY_FILE="${DBS_SSH_KEY_FILE}" \
    SSH_PASSWORD="${DBS_SSH_PASSWORD}" \
    bash "${DBS_SHARED_DIR}/ssh-tunnel.sh" ensure >"${_tmp_out}" 2>&1 || _rc=$?

    _forwarded="$(db_llm_redact "$(cat "${_tmp_out}")")"
    rm -f "${_tmp_out}"
    [[ -n "${_forwarded}" ]] && printf '%s\n' "${_forwarded}" >&2

    [[ ${_rc} -ne 0 ]] && return 1

    db_llm_probe_tunnel || return 1
    return 0
}

# 多库时 .gitignore 该有的两条规则。连库前检查、生成步和预检给同样的写法。
DBS_IGNORE_RULE_CONFIG=".dbmeta/**/.dbllm.env"
DBS_IGNORE_RULE_PROVISION=".dbmeta/**/db-readonly/"

# db_llm_has_git_dir dir
# 从 dir 向上找 .git。按物理路径找，和 git -C 的行为一致。
db_llm_has_git_dir() {
    local dir
    # 进不去目录时按「有仓」处理，让 git 的报错拦下。
    dir="$(cd -P "$1" 2>/dev/null && pwd)" || return 0
    while [[ -n "${dir}" ]]; do
        [[ -e "${dir}/.git" || -L "${dir}/.git" ]] && return 0
        dir="${dir%/*}"
    done
    [[ -e /.git ]]
}

# db_llm_project_git <git 参数...>
# git hook 里会带着 GIT_DIR 等变量，它们让 git -C 查到别的仓或索引，已跟踪的密码文件被放行。
db_llm_project_git() {
    (
        unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
        git "$@"
    )
}

# db_llm_check_config_ignored [connect|generate]
# 多库时确认所选库里含密码的文件都被 git 忽略；单库不检查。.gitignore 里单库的旧规则
# 匹配不到库子目录，迁移后密码文件会被提交。需要先调用 db_llm_resolve_db。
# connect（缺省，连库前）：只查已存在的文件；没有 git 或不在 git 仓时放行。
# generate（生成步写文件之前）：还没生成的文件也查；无法用 git 确认时按没被忽略处理。
# 返回 0 通过，1 拦下（已打印三段报错）。
db_llm_check_config_ignored() {
    local mode="${1:-connect}"
    [[ -n "${DBS_DB_ALIAS:-}" ]] || return 0

    # DBS_META_DIR 是 <项目根>/.dbmeta/<库名>。
    local root="${DBS_META_DIR%/*/*}" file rc err unignored="" tracked=""
    for file in .dbllm.env db-readonly/setup.sql db-readonly/userlist-fragment.txt; do
        [[ "${mode}" == "generate" || -e "${DBS_META_DIR}/${file}" || -L "${DBS_META_DIR}/${file}" ]] \
            || continue
        file="${DBS_META_REL}/${file}"
        rc=0
        # 已被跟踪的文件，check-ignore 也返回 1。
        err="$(db_llm_project_git -C "${root}" check-ignore -q -- "${file}" 2>&1)" || rc=$?
        [[ ${rc} -eq 0 ]] && continue
        if [[ ${rc} -ne 1 ]]; then
            # 非 git 目录和目录属主不符都返回 128，不能只看退出码。
            if command -v git >/dev/null 2>&1 && db_llm_has_git_dir "${root}"; then
                db_llm_config_fail \
                    "无法确认密码文件是否被忽略" \
                    "${err}" \
                    "按 git 的提示处理后重跑" || return 1
            fi
            [[ "${mode}" == "generate" ]] || return 0
        fi
        unignored="${unignored:+${unignored}、}${file}"
        if db_llm_project_git -C "${root}" ls-files --error-unmatch -- "${file}" >/dev/null 2>&1; then
            tracked="${tracked} ${file}"
        fi
    done
    [[ -n "${unignored}" ]] || return 0

    local untrack="" exempt=""
    [[ -z "${tracked}" ]] || untrack="；已被跟踪的，再在项目根执行 git rm --cached -f${tracked}"
    [[ "${mode}" != "generate" ]] || exempt="；非 git 消费仓可传 --allow-unignored 豁免"
    db_llm_config_fail \
        "${unignored} 含密码，但没有被 git 忽略" \
        ".gitignore 的规则没有覆盖 ${DBS_META_REL}/" \
        "在 ${root}/.gitignore 加 ${DBS_IGNORE_RULE_CONFIG} 和 ${DBS_IGNORE_RULE_PROVISION}${untrack}${exempt}"
}

# db_llm_decimal_port value
# 015432 和 15432 是同一个端口，比较前归一成十进制。10# 不能省：bash 把前导零当八进制。
# 不是纯数字的原样打印。
db_llm_decimal_port() {
    if [[ "$1" =~ ^[0-9]+$ ]]; then
        printf '%s' "$((10#$1))"
    else
        printf '%s' "$1"
    fi
}

# db_llm_local_endpoint
# 按当前已加载的 DBS_* 打印「本机端口 目标」。不参与端口比较时什么都不打印：
# 直连其它主机，或目标字段为空、仍是占位符（端口不是数字也算）。
db_llm_local_endpoint() {
    local port target field
    if db_llm_tunnel_enabled; then
        # 目标要带跳板机：SSH_REMOTE_HOST=127.0.0.1 在不同跳板机上是不同的机器。
        for field in "${DBS_SSH_PORT}" "${DBS_SSH_REMOTE_HOST}" "${DBS_SSH_REMOTE_PORT}"; do
            [[ -n "${field}" && "${field}" != "CHANGE_ME" ]] || return 0
        done
        port="${DBS_SSH_LOCAL_PORT}"
        target="${DBS_SSH_HOST}:$(db_llm_decimal_port "${DBS_SSH_PORT}")"
        target="${target} ${DBS_SSH_REMOTE_HOST}:$(db_llm_decimal_port "${DBS_SSH_REMOTE_PORT}")"
    else
        case "${DBS_DB_HOST:-}" in
            localhost | 127.0.0.1 | ::1) ;;
            *) return 0 ;;
        esac
        port="${DBS_DB_PORT:-}"
        target="本机"
    fi
    [[ "${port}" =~ ^[0-9]+$ ]] || return 0
    printf '%s %s' "$(db_llm_decimal_port "${port}")" "${target}"
}

# db_llm_check_port_conflict
# 多库时比较所选库与其它库的本机端口；单库不检查。需要先调用 db_llm_resolve_db 和
# 所选库的 db_llm_load_config。连库前检查与预检共用。
# 返回 0 通过；1 冲突（已打印三段报错，并存入 DBS_PORT_ERROR 供预检写进 JSON）。
db_llm_check_port_conflict() {
    DBS_PORT_ERROR=""
    [[ -n "${DBS_DB_ALIAS:-}" ]] || return 0

    local mine
    mine="$(db_llm_local_endpoint)"
    [[ -n "${mine}" ]] || return 0

    local meta="${DBS_META_DIR%/*}" name endpoint config used="" clash=""
    local -a names
    IFS=',' read -ra names <<< "${DBS_DB_NAMES}"
    for name in "${names[@]}"; do
        if [[ "${name}" == "${DBS_DB_ALIAS}" ]]; then
            endpoint="${mine}"
        else
            config="${meta}/${name}/.dbllm.env"
            # 在子 shell 里加载，不改当前库的变量。别的库配置有误不挡当前库，报错丢弃。
            endpoint="$({ [[ -f "${config}" ]] \
                && db_llm_load_config "${config}" \
                && db_llm_local_endpoint; } 2>/dev/null)" || endpoint=""
        fi
        [[ -n "${endpoint}" ]] || continue
        used="${used:+${used}, }${name}=${endpoint%% *}"
        if [[ "${endpoint%% *}" == "${mine%% *}" && "${endpoint#* }" != "${mine#* }" ]]; then
            clash="${clash:+${clash}、}${name}"
        fi
    done
    [[ -n "${clash}" ]] || return 0

    # 只写库名和端口，不写主机。
    local problem="${DBS_DB_ALIAS} 和 ${clash} 都使用本机端口 ${mine%% *}，但连接的不是同一个目标"
    local cause="继续连接可能查到另一个库"
    local fix="给其中一个库换端口；本项目已用端口：${used}"
    DBS_PORT_ERROR="${problem}；${cause}；${fix}"
    db_llm_config_fail "${problem}" "${cause}" "${fix}"
}

# db_llm_export_pg_env
# Exports PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD from the loaded DBS_DB_*
# globals. Requires db_llm_load_config to have been called first. Once
# credentials are confirmed present (not CHANGE_ME, not missing), calls
# db_llm_ensure_tunnel so the local forwarded port is ready before any
# caller opens a psql connection — this is the single choke point all four
# connection entry scripts (db-collect.sh / ro-session.sh / ro-verify.sh /
# readonly-setup.sh) already pass through (decision-memo D6).
#
# Return codes:
#   0  all five values present and exported, and the tunnel (if enabled) is
#      ready
#   1  config error (db_llm_config_fail printed its own message), or
#      db_llm_ensure_tunnel failed (its own problem/cause/fix message, or
#      the engine's redacted output, already went to stderr)
#   2  credentials not ready (CHANGE_ME placeholders or missing values) —
#      callers use this to decide whether to write needs-human.md
db_llm_export_pg_env() {
    local _key _val _missing=0
    # 必填清单按模式分支：隧道模式下 DB_HOST/DB_PORT 由隧道确定（见下方推导），
    # 不问人、也不读——既有消费仓的配置里多填的那两行因此只是被忽略，不报错，
    # 升级不会炸。SSH_* 各字段的完整性与合法性归 db_llm_ensure_tunnel 管，
    # 这里不重复检查。
    local -a _required=(DB_NAME DB_USER DB_PASSWORD)
    db_llm_tunnel_enabled || _required=(DB_HOST DB_PORT "${_required[@]}")
    for _key in "${_required[@]}"; do
        local _dbs_var="DBS_${_key}"
        _val="${!_dbs_var:-}"
        if [[ -z "${_val}" ]]; then
            _missing=1
            break
        fi
        if [[ "${_val}" == "CHANGE_ME" ]]; then
            db_llm_config_fail \
                ".dbllm.env 的 ${_key} 仍是占位符 CHANGE_ME" \
                "配置文件中的连接信息未填写" \
                "编辑 ${DBS_META_REL:-.dbmeta}/.dbllm.env，把 ${_key} 改成真实值（DB_PASSWORD 由 /pg-readonly-setup${DBS_DB_ARG:-} 自动生成，其余手动填写）"
            return 2
        fi
    done

    if [[ ${_missing} -eq 1 ]]; then
        db_llm_config_fail \
            ".dbllm.env 缺少必需的连接字段" \
            "本模式下 ${_required[*]} 必须全部填写才能连接数据库" \
            "编辑 ${DBS_META_REL:-.dbmeta}/.dbllm.env 补全连接信息，或运行 /pg-readonly-setup${DBS_DB_ARG:-} 重新初始化"
        return 2
    fi

    # 连库前的检查都在起隧道之前。
    db_llm_check_config_ignored || return 1
    db_llm_check_port_conflict || return 1

    # 这几个变量优先于 PGHOST，残留在环境里会让 psql 静默连到另一台服务器。
    # 放在起隧道之前：隧道就绪后的 pg_isready 探测也受它们影响。
    unset PGHOSTADDR PGSERVICE PGSERVICEFILE
    db_llm_ensure_tunnel || return 1

    if db_llm_tunnel_enabled; then
        # 隧道把本机回环的 SSH_LOCAL_PORT 转发到目标机，psql 只可能连这一个地址。
        # 用 localhost 而非 127.0.0.1：ssh-tunnel.sh 的 -L 不指定 bind 地址，ssh
        # 因此绑整个 loopback（IPv4 与 IPv6 都绑），而 libpq 连 localhost 会把解析
        # 出的地址逐个试过去——写死某一个字面地址反而在纯 IPv6 环境下更脆。
        export PGHOST="localhost"
        export PGPORT="${DBS_SSH_LOCAL_PORT}"
    else
        export PGHOST="${DBS_DB_HOST}"
        export PGPORT="${DBS_DB_PORT}"
    fi
    export PGDATABASE="${DBS_DB_NAME}"
    export PGUSER="${DBS_DB_USER}"
    export PGPASSWORD="${DBS_DB_PASSWORD}"
    unset DATABASE_URL
    export PGCONNECT_TIMEOUT=10

    return 0
}

# Shared connection-error classification pattern (T11: single source of truth).
DB_LLM_CONN_ERROR_RE='could not connect|connection refused|no password supplied|password authentication failed|SASL authentication failed|timeout expired|server closed the connection'

# db_llm_is_conn_timeout text
# 判断 psql 报错是不是单纯的连接超时，须先于 DB_LLM_CONN_ERROR_RE 判断。主机名解析出
# 多个地址时 psql 会逐个报错：其中一个报了认证失败，说明连得上，应按认证失败处理。
db_llm_is_conn_timeout() {
    printf '%s' "$1" | grep -qi 'timeout expired' \
        && ! printf '%s' "$1" | grep -qiE 'no password supplied|authentication failed'
}
