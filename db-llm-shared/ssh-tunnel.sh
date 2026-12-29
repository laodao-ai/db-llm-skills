#!/usr/bin/env bash
# SSH 本地端口转发隧道
#
# 所有参数均通过环境变量配置，支持同时运行多个实例：
#
#   SSH_HOST      跳板机地址         （启动时必填）
#   SSH_PORT      跳板机 SSH 端口    （默认 22）
#   SSH_USER       跳板机登录用户     （默认 root）
#   SSH_LOCAL_PORT     本地监听端口       （默认 15432，与 .dbllm.env 一致）
#   SSH_REMOTE_HOST    目标内网地址       （启动时必填）
#   SSH_REMOTE_PORT    目标内网端口       （默认同 SSH_LOCAL_PORT；两个端口都没给时是 5432）
#
# 认证模式（二选一，证书优先，启动时必填）：
#   SSH_KEY_FILE   私钥路径 → 证书模式
#   SSH_PASSWORD   登录密码 → 密码模式（需安装 sshpass）
#
# Usage:
#   ./hack/ssh-tunnel.sh start        # 启动隧道（后台运行）
#   ./hack/ssh-tunnel.sh stop         # 停止隧道（仅需 SSH_LOCAL_PORT）
#   ./hack/ssh-tunnel.sh status       # 查看隧道状态（仅需 SSH_LOCAL_PORT）
#   ./hack/ssh-tunnel.sh ensure       # 已就绪则复用，否则启动并等端口监听
#
# start / stop / ensure 按本地端口互斥。复用端口前核对隧道目标，避免连到别的库：
# 先看 ssh 进程的命令行，看不到时才用启动前记在 /tmp/ssh-tunnel-<端口>.target 的目标。

set -euo pipefail

# ── 旧键名迁移守卫（2026-09-09 统一为 SSH_* 前缀）────────────────
# 旧名：JUMP_HOST / JUMP_PORT / LOCAL_PORT / REMOTE_HOST / REMOTE_PORT
# 不加这道守卫的话，还用旧名的调用方会**静默**落到下面的默认值上
# （SSH_LOCAL_PORT 回落 15432，SSH_PORT 回落 22），比报错难查得多。
for _old in JUMP_HOST JUMP_PORT LOCAL_PORT REMOTE_HOST REMOTE_PORT; do
    if [[ -n "${!_old:-}" ]]; then
        echo "problem: 检测到已废弃的环境变量 ${_old}" >&2
        echo "cause:   隧道键名已统一为 SSH_* 前缀，与 .dbmeta/.dbllm.env 一致；旧名不再被读取" >&2
        echo "fix:     改名 JUMP_HOST->SSH_HOST  JUMP_PORT->SSH_PORT  LOCAL_PORT->SSH_LOCAL_PORT" >&2
        echo "         REMOTE_HOST->SSH_REMOTE_HOST  REMOTE_PORT->SSH_REMOTE_PORT" >&2
        exit 1
    fi
done
unset _old

# 015432 和 15432 是同一个端口。10# 不能省：bash 把前导零当八进制。不是纯数字的原样打印。
decimal_port() {
    if [[ "$1" =~ ^[0-9]+$ ]]; then
        printf '%s' "$((10#$1))"
    else
        printf '%s' "$1"
    fi
}

# 本地监听端口（stop/status 只需要这个）。缺省值与 config.sh 一致，否则不带端口的
# stop/status 找不到按 .dbllm.env 启动的隧道。
if [[ -z "${SSH_LOCAL_PORT:-}" ]]; then
    SSH_LOCAL_PORT=15432
    SSH_REMOTE_PORT="${SSH_REMOTE_PORT:-5432}"
fi
# 记录和锁的文件名带端口号，写法不归一就找不到同一端口上的那一份。
SSH_LOCAL_PORT="$(decimal_port "${SSH_LOCAL_PORT}")"
PID_FILE="/tmp/ssh-tunnel-${SSH_LOCAL_PORT}.pid"
TARGET_FILE="/tmp/ssh-tunnel-${SSH_LOCAL_PORT}.target"
LOCK_DIR="/tmp/ssh-tunnel-${SSH_LOCAL_PORT}.lock"
RECLAIM_DIR="${LOCK_DIR}.reclaim"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

READY_TIMEOUT_DEFAULT=30  # 就绪等待上限缺省秒数；首次握手经多级跳板时会超过 10 秒
LOCK_EXTRA_WAIT=15      # 锁等待上限在两轮就绪上限之外多出的秒数，否则后到的一方会比持有者先超时
LOCK_NO_PID_GRACE=5     # 锁目录连续这么多秒没有有效 pid 才算残留
STOP_WAIT_SECONDS=5     # 发出终止信号后最多等进程退出的秒数
LOCK_ABSENT_TRIES=3     # mkdir 失败而锁路径上又没有目录，连续这么多次才算建不出来

LOCK_HELD=0
RECLAIM_HELD=0
STARTING_PID=""         # 本次启动、尚未确认就绪的 ssh 进程
SURVIVED_PID=""         # 本次启动、发了终止信号仍没退出的 ssh 进程
EXIT_OK=0
DEFERRED_SIGNAL_RC=0    # 启动 ssh 的瞬间收到信号时先记在这里

# fail problem cause fix
fail() {
    printf '\033[0;31m[FAIL]\033[0m problem: %s\n' "$1" >&2
    printf '\033[0;31m[FAIL]\033[0m cause: %s\n' "$2" >&2
    printf '\033[0;31m[FAIL]\033[0m fix: %s\n' "$3" >&2
    exit 1
}

# 写法与 config.sh 的 db_llm_tunnel_stop_cmd 一致：单引号包目录，不用 printf %q。
self_cmd() {
    local dir
    dir="$(printf '%s' "${SCRIPT_DIR}" | sed "s/'/'\\\\''/g")"
    printf "SSH_LOCAL_PORT=%s bash '%s'/ssh-tunnel.sh %s" "${SSH_LOCAL_PORT}" "${dir}" "$1"
}

# 打印文件里的进程号；缺失、为空或不是正整数时打印空串。
# 0 和负数必须排除：kill 会把它们当成进程组。
read_pid() {
    local pid=""
    if [[ -f "$1" ]]; then
        pid="$(cat "$1" 2>/dev/null || true)"
    fi
    if [[ "${pid}" =~ ^[1-9][0-9]*$ ]]; then
        printf '%s' "${pid}"
    fi
}

# 进程的完整命令行；取不到时为空（如 Windows 的 Git Bash）。
pid_command() {
    ps -ww -o command= -p "$1" 2>/dev/null || true
}

# pid_owner <进程号>：打印 ours / other / unknown / gone。
# 进程号会被系统复用，只看进程在不在会误停或误判别的程序。
pid_owner() {
    local command_line
    if [[ -z "$1" ]] || ! kill -0 "$1" 2>/dev/null; then
        echo gone
        return 0
    fi
    command_line="$(pid_command "$1")"
    if [[ -z "${command_line}" ]]; then
        echo unknown
    elif [[ "${command_line}" == *" -L ${SSH_LOCAL_PORT}:"* ]]; then
        echo ours
    else
        echo other
    fi
}

# 最多等 STOP_WAIT_SECONDS 秒让进程退出。返回非 0 表示进程还在，
# 调用方要保留 PID 文件和目标记录，否则下次 ensure 不核对目标就复用它。
wait_exit() {
    local tries=$(( STOP_WAIT_SECONDS * 10 ))
    while (( tries > 0 )) && kill -0 "$1" 2>/dev/null; do
        sleep 0.1
        tries=$(( tries - 1 ))
    done
    if kill -0 "$1" 2>/dev/null; then
        echo "进程仍未退出 (PID: $1)，保留 PID 文件与目标记录" >&2
        return 1
    fi
}

# 终止本次启动的 ssh 并删掉它的记录。只信本次 spawn 的 pid，不按 PID 文件杀进程。
discard_started_ssh() {
    local pid="${STARTING_PID}"
    [[ -n "${pid}" ]] || return 0
    STARTING_PID=""
    if kill -0 "${pid}" 2>/dev/null; then
        kill "${pid}" 2>/dev/null || true
        wait_exit "${pid}" || { SURVIVED_PID="${pid}"; return 0; }
    fi
    if [[ "$(read_pid "${PID_FILE}")" == "${pid}" ]]; then
        rm -f "${PID_FILE}" || true
    fi
    rm -f "${TARGET_FILE}" 2>/dev/null || true
}

# EXIT trap。先清理 ssh，再放锁，且只释放自己持有的。
on_exit() {
    local rc=$?
    trap '' INT TERM HUP
    # 清理不能被 errexit 打断。bash 3.2 在等管道时收到信号，trap 里的命令会拿到
    # 那条管道的退出码（macOS 的 `netstat -ano` 是 64）。
    set +e
    # bash 3.2 设了 EXIT trap 后，set -u 报错的退出码可能变成 0。
    if [[ ${EXIT_OK} -ne 1 && ${rc} -eq 0 ]]; then
        rc=1
    fi
    discard_started_ssh
    if [[ ${RECLAIM_HELD} -eq 1 ]]; then
        rmdir "${RECLAIM_DIR}" 2>/dev/null || true
    fi
    if [[ ${LOCK_HELD} -eq 1 && "$(read_pid "${LOCK_DIR}/pid")" == "$$" ]]; then
        rm -f "${LOCK_DIR}/pid" || true
        rmdir "${LOCK_DIR}" 2>/dev/null || true
    fi
    exit "${rc}"
}

# 成功退出统一走这里，让 on_exit 能区分异常中止。
done_ok() {
    EXIT_OK=1
    exit 0
}

# 就绪等待上限（秒）。非法值在取锁阶段按缺省处理，ensure 的等待循环照旧报错。
ready_timeout() {
    local value="${SSH_TUNNEL_ENSURE_TIMEOUT:-${READY_TIMEOUT_DEFAULT}}"
    [[ "${value}" =~ ^[0-9]+$ ]] || value="${READY_TIMEOUT_DEFAULT}"
    printf '%s' "$(( 10#${value} ))"
}

# 锁目录的身份：inode 加修改时间。只比 inode 不够，ext4 会把刚删掉的目录的 inode
# 给新目录。GNU stat 用 -c，macOS 的 stat 用 -f。
lock_identity() {
    stat -c '%i:%Y' "${LOCK_DIR}" 2>/dev/null || stat -f '%i:%m' "${LOCK_DIR}" 2>/dev/null || true
}

# reclaim_lock <观察到的 pid> <观察到的身份>
# 在第二把锁里复核后再删：直接删会误删另一个等待者刚建的锁。
# 没有 pid 时再比身份，区分「原来那个锁」和「刚建好还没写 pid 的新锁」。
reclaim_lock() {
    local removed=1
    if ! mkdir "${RECLAIM_DIR}" 2>/dev/null; then
        # 第二把锁正常只持有一瞬间。一两分钟前就在的，是持有者被强制终止留下的，下一轮再取。
        if [[ -n "$(find "${RECLAIM_DIR}" -prune -type d -mmin +1 2>/dev/null)" ]]; then
            rmdir "${RECLAIM_DIR}" 2>/dev/null || true
        fi
        return 1
    fi
    RECLAIM_HELD=1
    if [[ "$(read_pid "${LOCK_DIR}/pid")" == "$1" ]] && [[ -n "$1" || "$(lock_identity)" == "$2" ]]; then
        rm -f "${LOCK_DIR}/pid" 2>/dev/null || true
        if rmdir "${LOCK_DIR}" 2>/dev/null; then
            removed=0
        fi
    fi
    rmdir "${RECLAIM_DIR}" 2>/dev/null || true
    RECLAIM_HELD=0
    return ${removed}
}

fail_cannot_lock() {
    fail "无法创建锁目录 ${LOCK_DIR}" \
        "该路径被普通文件或符号链接占用，或 /tmp 不可写" \
        "检查 ${LOCK_DIR} 和 /tmp 的权限；路径上有别的文件时移走后重跑，或换一个 SSH_LOCAL_PORT"
}

install_signal_traps() {
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
}

acquire_lock() {
    local absent=0 max waited=0 no_pid_for=0 no_pid_identity="" identity holder
    # 持有者可能先等旧 ssh、再等自己启动的 ssh，各用满一轮就绪上限。
    max=$(( 2 * $(ready_timeout) + LOCK_EXTRA_WAIT ))

    trap on_exit EXIT
    install_signal_traps

    while true; do
        if mkdir "${LOCK_DIR}" 2>/dev/null; then
            LOCK_HELD=1
            echo "$$" > "${LOCK_DIR}/pid"
            return 0
        fi

        # 别人持锁只会留下目录。链接和普通文件各用一次判断，锁刚被释放时不会误中。
        if [[ -L "${LOCK_DIR}" || -f "${LOCK_DIR}" ]]; then
            fail_cannot_lock
        fi
        # 路径上什么都没有：可能是锁刚被释放，也可能根本建不出来，重试几次区分。
        if [[ -d "${LOCK_DIR}" ]]; then
            absent=0
        else
            absent=$(( absent + 1 ))
            (( absent < LOCK_ABSENT_TRIES )) || fail_cannot_lock
        fi

        if [[ -d "${LOCK_DIR}" && ! -L "${LOCK_DIR}" ]]; then
            holder="$(read_pid "${LOCK_DIR}/pid")"
            if [[ -n "${holder}" ]]; then
                no_pid_for=0
                if ! kill -0 "${holder}" 2>/dev/null && reclaim_lock "${holder}" ""; then
                    continue
                fi
            else
                identity="$(lock_identity)"
                if [[ "${identity}" != "${no_pid_identity}" ]]; then
                    no_pid_identity="${identity}"
                    no_pid_for=0
                elif (( no_pid_for >= LOCK_NO_PID_GRACE )) && reclaim_lock "" "${identity}"; then
                    continue
                fi
                no_pid_for=$(( no_pid_for + 1 ))
            fi
        fi

        if (( waited >= max )); then
            fail "等待其它进程启动或停止端口 ${SSH_LOCAL_PORT} 的隧道，超过 ${max} 秒" \
                "另一个进程正在操作同一端口" \
                "稍后重跑；持续出现时，确认没有其它进程在启动隧道，再删除 ${LOCK_DIR} 和 ${RECLAIM_DIR}"
        fi
        sleep 1
        waited=$(( waited + 1 ))
    done
}

# 隧道目标。写记录与比对都用它，端口缺省值在这里补齐。
target_string() {
    printf '%s:%s %s:%s' "${SSH_HOST:-}" "$(decimal_port "${SSH_PORT:-22}")" \
        "${SSH_REMOTE_HOST:-}" "$(decimal_port "${SSH_REMOTE_PORT:-${SSH_LOCAL_PORT}}")"
}

# /tmp 下的路径可以预测：用 mktemp + mv，不用 `>`，避免写穿别人预放的符号链接。
# mktemp 建出的文件权限是 0600。
write_target() {
    local tmp=""
    if [[ -L "${TARGET_FILE}" ]]; then
        rm -f "${TARGET_FILE}" 2>/dev/null || true
    fi
    # 目标是目录时 mv 会把文件移进目录里并返回成功，所以先排除。
    if [[ ! -d "${TARGET_FILE}" ]] \
        && tmp="$(mktemp "${TARGET_FILE}.XXXXXX" 2>/dev/null)" \
        && chmod 600 "${tmp}" \
        && target_string > "${tmp}" \
        && echo >> "${tmp}" \
        && mv -f "${tmp}" "${TARGET_FILE}" 2>/dev/null; then
        return 0
    fi
    if [[ -n "${tmp}" ]]; then
        rm -f "${tmp}" || true
    fi
    fail "无法写入 ${TARGET_FILE}" \
        "/tmp 不可写，或同名文件属于其它用户" \
        "检查该文件；或换一个 SSH_LOCAL_PORT"
}

# 从命令行里取隧道目标，写法与 target_string 相同；认不出时打印空串。
# 依赖 init_connect_params 里 SSH_OPTS 的参数顺序，改顺序要同时改这里。
command_target() {
    local pattern=' -p ([0-9]+) -N -L [0-9]+:(.+):([0-9]+) -o StrictHostKeyChecking'
    if [[ "$1" =~ ${pattern} ]]; then
        printf '%s:%s %s:%s' "${1##*@}" "$(decimal_port "${BASH_REMATCH[1]}")" \
            "${BASH_REMATCH[2]}" "$(decimal_port "${BASH_REMATCH[3]}")"
    fi
}

# 端口已在监听时调用：本引擎的隧道还在、目标又不同，才拒绝复用。
# 以命令行为准：旧版本的 stop 不删目标记录，新旧混用后记录会对不上。
check_target() {
    local pid actual=""
    pid="$(read_pid "${PID_FILE}")"
    [[ -n "${SSH_HOST:-}" && -n "${pid}" ]] || return 0
    case "$(pid_owner "${pid}")" in
        ours) actual="$(command_target "$(pid_command "${pid}")")" ;;
        unknown) ;;
        *) return 0 ;;
    esac
    if [[ -z "${actual}" ]]; then
        [[ -f "${TARGET_FILE}" && ! -L "${TARGET_FILE}" && -O "${TARGET_FILE}" && -r "${TARGET_FILE}" ]] || return 0
        actual="$(cat "${TARGET_FILE}")"
    fi
    if [[ "${actual}" != "$(target_string)" ]]; then
        fail "本机端口 ${SSH_LOCAL_PORT} 上的隧道连接的是另一个目标" \
            "改过本库的 SSH_* 而旧隧道还开着，或端口被其它项目占用" \
            "改过配置：执行 $(self_cmd stop) 后重跑。被其它项目占用：换一个 SSH_LOCAL_PORT"
    fi
}

# 打印仍存活的本引擎 ssh 进程号（脚本被强制终止后它可能还在握手）。
# 取不到命令行时按没有该进程处理。
pending_ssh_pid() {
    local pid
    pid="$(read_pid "${PID_FILE}")"
    if [[ "$(pid_owner "${pid}")" == "ours" ]]; then
        printf '%s' "${pid}"
    fi
}

# 正在监听本地端口的进程号，每行一个。没有工具或进程属于其它用户时查不到，什么都不打印。
listener_pids() {
    local pids
    pids="$(lsof -nP -t -iTCP:"${SSH_LOCAL_PORT}" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -z "${pids}" ]]; then
        pids="$(ss -tlnp "sport = :${SSH_LOCAL_PORT}" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 || true)"
    fi
    printf '%s' "${pids}"
}

# other_listener <ssh 进程号>：端口被别的程序监听时打印它的进程号。
# 握手期间，手工开的 ssh -L 或 IDE 的端口转发可能抢先占用端口。查不清楚时不打印。
other_listener() {
    local pid parent command_line
    for pid in $(listener_pids); do
        [[ "${pid}" != "$1" ]] || continue
        # 密码模式下 $1 是 sshpass，监听的是它启动的 ssh。
        parent="$(ps -o ppid= -p "${pid}" 2>/dev/null | tr -d ' ' || true)"
        [[ -n "${parent}" && "${parent}" != "$1" ]] || continue
        # 用户的 ssh 配置开了连接复用时，监听的是复用连接的主进程，命令行里没有 -L。
        command_line="$(pid_command "${pid}")"
        if [[ "${command_line}" =~ ^([^\ ]*/)?ssh[:\ ] && "${command_line}" != *" -L "* ]]; then
            continue
        fi
        printf '%s' "${pid}"
        return 0
    done
}

fail_port_taken() {
    fail "本机端口 ${SSH_LOCAL_PORT} 被其它程序占用（PID $1），没有连到本次配置的数据库" \
        "隧道握手期间，另一个程序先监听了这个端口，如手工开的 ssh -L 或 IDE 的端口转发" \
        "停掉那个程序后重跑，或换一个 SSH_LOCAL_PORT"
}

# fail_still_starting <pid> [已等待秒数]
# 只有 ensure 会等待，所以只有它传秒数；start 不等待，文案不带这两项。
fail_still_starting() {
    local waited_note="" timeout_hint=""
    if [[ -n "${2:-}" ]]; then
        waited_note="（已等待 $2 秒）"
        timeout_hint="；握手较慢时可设环境变量 SSH_TUNNEL_ENSURE_TIMEOUT=<秒数> 放宽等待"
    fi
    fail "本机端口 ${SSH_LOCAL_PORT} 的隧道（PID $1）正在启动，端口还没有监听${waited_note}" \
        "刚执行过启动，或连接跳板机卡住" \
        "稍后重跑；一直不就绪时，执行 $(self_cmd stop) 后重跑${timeout_hint}"
}

# 写记录、启动 ssh、记 PID。调用方确认就绪或放弃后清空 STARTING_PID。
spawn_tunnel() {
    write_target
    # 记下进程号之前退出，就清理不到刚启动的 ssh，所以这一段先把信号存着。
    trap 'DEFERRED_SIGNAL_RC=130' INT
    trap 'DEFERRED_SIGNAL_RC=143' TERM
    trap 'DEFERRED_SIGNAL_RC=129' HUP
    "${SSH_COMMAND[@]}" "${SSH_OPTS[@]}" &
    STARTING_PID=$!
    install_signal_traps
    if [[ ${DEFERRED_SIGNAL_RC} -ne 0 ]]; then
        exit "${DEFERRED_SIGNAL_RC}"
    fi
    echo "${STARTING_PID}" > "${PID_FILE}"
}

# ── 停止后台隧道（不需要认证参数）────────────────────────────
stop_tunnel() {
    local pid others had_record=0
    if [[ -f "$PID_FILE" ]]; then
        had_record=1
        # 经 read_pid 取值：内容是 0 时，kill 会终止调用方的整个进程组。
        pid="$(read_pid "$PID_FILE")"
        case "$(pid_owner "$pid")" in
            ours | unknown)
                echo "停止隧道 (PID: $pid, 本地端口: $SSH_LOCAL_PORT)..."
                kill "$pid"
                # 等进程退出再放锁，避免紧接着的 ensure 复用将要关闭的隧道。
                wait_exit "$pid" || return 0
                rm -f "$PID_FILE"
                rm -f "$TARGET_FILE" 2>/dev/null || true
                return 0
                ;;
            other)
                echo "隧道进程不存在 (PID: $pid 已被其它程序使用，不终止它)"
                ;;
            *)
                echo "隧道进程不存在 (PID: ${pid:-无效} 已退出)"
                ;;
        esac
        rm -f "$PID_FILE"
    fi
    rm -f "$TARGET_FILE" 2>/dev/null || true

    if port_listening; then
        others="$(listener_pids | tr '\n' ' ')"
        others="${others% }"
        fail "本机端口 ${SSH_LOCAL_PORT} 仍被占用${others:+（PID ${others}）}，不是本脚本启动的隧道，没有停止它" \
            "端口由别的程序监听，如手工开的 ssh -L 或 IDE 的端口转发；或启动时的记录已丢失" \
            "执行 lsof -nP -iTCP:${SSH_LOCAL_PORT} -sTCP:LISTEN 查看是哪个程序（属于其它用户时加 sudo），确认后自行停止；或换一个 SSH_LOCAL_PORT"
    fi
    if [[ ${had_record} -eq 0 ]]; then
        echo "未找到运行中的隧道 (${PID_FILE} 不存在)"
    fi
}

# ── 查看隧道状态（不需要认证参数）────────────────────────────
status_tunnel() {
    local jump_host="${SSH_HOST:-?}"
    local jump_port="${SSH_PORT:-22}"
    local jump_user="${SSH_USER:-root}"
    local remote_host="${SSH_REMOTE_HOST:-?}"
    local remote_port="${SSH_REMOTE_PORT:-${SSH_LOCAL_PORT}}"

    echo "── SSH 隧道状态 ──────────────────────────────"
    echo "  路由：localhost:${SSH_LOCAL_PORT} → ${jump_user}@${jump_host}:${jump_port} → ${remote_host}:${remote_port}"

    # 1. 检查 PID 文件
    echo ""
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(read_pid "$PID_FILE")"
        case "$(pid_owner "$pid")" in
            ours | unknown) echo "  进程：运行中 (PID: $pid)" ;;
            other) echo "  进程：PID 文件存在但隧道已退出 (PID: $pid 已被其它程序使用)" ;;
            *) echo "  进程：PID 文件存在但进程已退出 (PID: ${pid:-无效}，可能已崩溃)" ;;
        esac
    else
        echo "  进程：未通过本脚本启动（无 PID 文件）"
    fi

    # 2. 检查本地端口是否在监听（兼容 Linux ss/lsof 和 Windows netstat）
    echo ""
    if ss -tlnp "sport = :${SSH_LOCAL_PORT}" 2>/dev/null | grep -q LISTEN; then
        echo "  端口：localhost:${SSH_LOCAL_PORT} 正在监听 ✓"
    elif lsof -i ":${SSH_LOCAL_PORT}" 2>/dev/null | grep -q LISTEN; then
        echo "  端口：localhost:${SSH_LOCAL_PORT} 正在监听 ✓"
    elif netstat -ano 2>/dev/null | grep -q ":${SSH_LOCAL_PORT}.*LISTENING"; then
        echo "  端口：localhost:${SSH_LOCAL_PORT} 正在监听 ✓"
    else
        echo "  端口：localhost:${SSH_LOCAL_PORT} 未监听 ✗"
    fi

    # 3. 查找 SSH 进程（兼容 Linux pgrep 和 Windows tasklist）
    echo ""
    local ssh_procs=""
    local ssh_list=""
    local pgrep_status=1
    if command -v pgrep &>/dev/null; then
        if ssh_list=$(pgrep -a ssh 2>/dev/null); then
            pgrep_status=0
            ssh_procs=$(grep -F "${remote_host}:${remote_port}" <<<"$ssh_list" || true)
        else
            pgrep_status=2
        fi
    fi
    if [[ -n "$ssh_procs" ]]; then
        echo "  SSH 进程："
        echo "$ssh_procs" | while read -r line; do echo "    $line"; done
    elif [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(read_pid "$PID_FILE")"
        if [[ "$(pid_owner "$pid")" == ours || "$(pid_owner "$pid")" == unknown ]]; then
            # Windows 下用 tasklist 显示进程详情
            local proc_info
            proc_info=$(tasklist /FI "PID eq $pid" /FO LIST 2>/dev/null | grep -E "^(映像名称|Image Name|PID)" || true)
            echo "  SSH 进程：PID $pid 运行中"
            [[ -n "$proc_info" ]] && echo "$proc_info" | while read -r line; do echo "    $line"; done
        fi
    else
        if [[ "$pgrep_status" -eq 0 ]]; then
            echo "  SSH 进程：未发现匹配进程"
        elif [[ "$pgrep_status" -eq 2 ]]; then
            echo "  SSH 进程：无法查询（pgrep 查询失败）"
        else
            echo "  SSH 进程：无法查询（pgrep 不可用）"
        fi
    fi
    echo "──────────────────────────────────────────────"
}

# ── 判断本地端口是否正在监听（0=监听，非0=未监听）──────────────
port_listening() {
    ss -tlnp "sport = :${SSH_LOCAL_PORT}" 2>/dev/null | grep -q LISTEN || \
    lsof -i ":${SSH_LOCAL_PORT}" 2>/dev/null | grep -q LISTEN || \
    netstat -ano 2>/dev/null | grep -q ":${SSH_LOCAL_PORT}.*LISTENING"
}

# ── 检查端口是否已被占用 ──────────────────────────────────────
check_port() {
    if port_listening; then
        echo "警告：本地端口 ${SSH_LOCAL_PORT} 已被占用，可能隧道已在运行"
        echo "  先停止旧隧道：$(self_cmd stop)"
        echo "  查看详情：$(self_cmd status)"
        exit 1
    fi
}

# ── 初始化连接参数（仅启动时调用）────────────────────────────
init_connect_params() {
    SSH_HOST="${SSH_HOST:-}"
    SSH_PORT="${SSH_PORT:-22}"
    JUMP_USER="${SSH_USER:-root}"
    SSH_REMOTE_HOST="${SSH_REMOTE_HOST:-}"
    SSH_REMOTE_PORT="${SSH_REMOTE_PORT:-${SSH_LOCAL_PORT}}"

    if [[ -z "$SSH_HOST" ]]; then
        echo "错误：必须设置 SSH_HOST（跳板机地址）"
        exit 1
    fi
    if [[ -z "$SSH_REMOTE_HOST" ]]; then
        echo "错误：必须设置 SSH_REMOTE_HOST（目标内网地址）"
        exit 1
    fi

    # 认证模式：证书优先，其次密码，否则报错
    AUTH_LABEL=""
    SSH_COMMAND=(ssh)
    SSH_AUTH_OPTS=()

    if [[ -n "${SSH_KEY_FILE:-}" ]]; then
        if [[ ! -f "${SSH_KEY_FILE}" ]]; then
            echo "错误：证书文件不存在：${SSH_KEY_FILE}"
            exit 1
        fi
        AUTH_LABEL="证书：${SSH_KEY_FILE}"
        SSH_AUTH_OPTS=(
            -i "${SSH_KEY_FILE}"
            -o PreferredAuthentications=publickey
            -o PasswordAuthentication=no
        )
    elif [[ -n "${SSH_PASSWORD:-}" ]]; then
        if ! command -v sshpass &>/dev/null; then
            echo "错误：密码模式需要安装 sshpass"
            echo "  Ubuntu/Debian: sudo apt install sshpass"
            echo "  macOS:         brew install sshpass"
            exit 1
        fi
        AUTH_LABEL="密码模式（sshpass）"
        export SSHPASS="${SSH_PASSWORD}"
        SSH_COMMAND=(sshpass -e ssh)
        SSH_AUTH_OPTS=(
            -o PreferredAuthentications=password
            -o PubkeyAuthentication=no
        )
    else
        echo "错误：未配置认证方式，请设置以下任一环境变量："
        echo "  证书模式：export SSH_KEY_FILE=~/.ssh/your_private_key"
        echo "  密码模式：export SSH_PASSWORD=your_password"
        exit 1
    fi

    SSH_OPTS=(
        "${SSH_AUTH_OPTS[@]}"
        -p "${SSH_PORT}"
        -N
        -L "${SSH_LOCAL_PORT}:${SSH_REMOTE_HOST}:${SSH_REMOTE_PORT}"
        -o StrictHostKeyChecking=accept-new
        -o ServerAliveInterval=30
        -o ServerAliveCountMax=3
        -o ExitOnForwardFailure=yes
        "${JUMP_USER}@${SSH_HOST}"
    )
}

# ── 入口逻辑 ──────────────────────────────────────────────────
case "${1:-}" in
    status)
        status_tunnel
        ;;
    stop)
        acquire_lock
        stop_tunnel
        done_ok
        ;;
    start)
        acquire_lock
        init_connect_params
        check_port
        pending="$(pending_ssh_pid)"
        if [[ -n "${pending}" ]]; then
            fail_still_starting "${pending}"
        fi
        echo "启动 SSH 隧道..."
        echo "  ${JUMP_USER}@${SSH_HOST}:${SSH_PORT}  →  localhost:${SSH_LOCAL_PORT} ⇒ ${SSH_REMOTE_HOST}:${SSH_REMOTE_PORT}"
        echo "  认证：${AUTH_LABEL}"
        spawn_tunnel
        sleep 1
        if kill -0 "${STARTING_PID}" 2>/dev/null; then
            echo "隧道已启动 (PID: ${STARTING_PID})"
            if [[ -n "${TUNNEL_SCRIPT:-}" ]]; then
                echo "  查看状态：${TUNNEL_SCRIPT} status"
                echo "  停止命令：${TUNNEL_SCRIPT} stop"
            else
                echo "  查看状态：$(self_cmd status)"
                echo "  停止命令：$(self_cmd stop)"
            fi
            STARTING_PID=""   # ssh 留在后台继续运行
            done_ok
        else
            echo "隧道启动失败，请检查 SSH 连接或端口占用"
            discard_started_ssh
            exit 1
        fi
        ;;
    ensure)
        acquire_lock
        ensure_timeout="${SSH_TUNNEL_ENSURE_TIMEOUT:-${READY_TIMEOUT_DEFAULT}}"
        # 与 ready_timeout 一样按十进制取值；非数字值留给下面的算术报错。
        if [[ "${ensure_timeout}" =~ ^[0-9]+$ ]]; then
            ensure_timeout=$(( 10#${ensure_timeout} ))
        fi

        # 端口没监听但已有本引擎的 ssh：等它就绪，不另起一条。
        pending=""
        if ! port_listening; then
            pending="$(pending_ssh_pid)"
        fi
        if [[ -n "${pending}" ]]; then
            waited=0
            while (( waited < ensure_timeout )) && ! port_listening && kill -0 "${pending}" 2>/dev/null; do
                sleep 1
                waited=$(( waited + 1 ))
            done
            if ! port_listening && kill -0 "${pending}" 2>/dev/null; then
                fail_still_starting "${pending}" "${ensure_timeout}"
            fi
            if kill -0 "${pending}" 2>/dev/null; then
                taken_by="$(other_listener "${pending}")"
                [[ -z "${taken_by}" ]] || fail_port_taken "${taken_by}"
            fi
        fi

        if port_listening; then
            check_target
            echo "已就绪（复用）"
            done_ok
        fi

        init_connect_params
        spawn_tunnel
        ensure_pid="${STARTING_PID}"

        ensure_ready=0
        ensure_elapsed=0
        while (( ensure_elapsed < ensure_timeout )); do
            if port_listening; then
                ensure_ready=1
                break
            fi
            if ! kill -0 "$ensure_pid" 2>/dev/null; then
                break
            fi
            sleep 1
            ensure_elapsed=$(( ensure_elapsed + 1 ))
        done

        if [[ "$ensure_ready" -eq 1 ]]; then
            taken_by="$(other_listener "${ensure_pid}")"
            if [[ -n "${taken_by}" ]]; then
                discard_started_ssh
                fail_port_taken "${taken_by}"
            fi
            echo "已启动 (PID ${ensure_pid})"
            STARTING_PID=""   # ssh 留在后台继续运行
            done_ok
        fi

        discard_started_ssh
        cleanup_note="已清理本次启动的 ssh 进程"
        if [[ -n "${SURVIVED_PID}" ]]; then
            cleanup_note="本次启动的 ssh 进程（PID ${SURVIVED_PID}）没有退出，执行 kill -9 ${SURVIVED_PID} 结束它"
        fi
        fail "SSH 隧道 ${ensure_timeout}s 内未就绪（localhost:${SSH_LOCAL_PORT}）" \
            "ssh 进程退出或握手挂起（跳板不可达 / 认证失败 / 转发被拒）" \
            "$(self_cmd status) 查看详情；${cleanup_note}；握手较慢时可设环境变量 SSH_TUNNEL_ENSURE_TIMEOUT=<秒数> 放宽等待"
        ;;
    *)
        echo "用法: $0 {start|stop|status|ensure}"
        exit 1
        ;;
esac
