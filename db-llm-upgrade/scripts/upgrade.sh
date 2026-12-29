#!/bin/bash
# 升级运行 checkout：git pull --ff-only → bash setup.sh → 显示版本与最近变更。
# pull 之后必须立刻跑 setup.sh，原因见下方 SKEW_NOTE。
#
# 运行 checkout 的定位顺序，取第一个成立的：
#   ① $HOME/.skills/<公开仓名>
#   ② 本脚本所在的仓（解析软链后往上两级）
# 不看当前目录：用户可能正在别的项目里，升级不能动那个项目。
# 选中后 origin 必须是公开仓，否则停下，不再试下一个候选。
#
# 退出码：
#   0  成功
#   1  定位、远端核对或 pull 失败
#   2  setup.sh 失败
set -euo pipefail

# 以下五行随仓不同，其余内容在三个仓里保持一致。
SKILL_NAME="db-llm-upgrade"
PUBLIC_NAME="db-llm-skills"
PUBLIC_REPO="laodao-ai/db-llm-skills"
DEV_REPO="laodao-ai/db-llm"
SKEW_NOTE="新增的 skill 目录要跑过 setup.sh 才会出现在宿主目录里"

FIXED_DIR="${HOME}/.skills/${PUBLIC_NAME}"
PUBLIC_URL="https://github.com/${PUBLIC_REPO}.git"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info() { echo -e "${YELLOW}[INFO]${NC} $1" >&2; }
pass() { echo -e "${GREEN}[PASS]${NC} $1" >&2; }
fail() { echo -e "${RED}[FAIL]${NC} $1" >&2; }

fail3() {
    # fail3 <problem> <cause> <fix>
    fail "problem: $1"
    fail "cause: $2"
    fail "fix: $3"
}

# 三项都有才算运行 checkout。
# .git 在 worktree 里是文件，所以用 -e。
# 自己的升级 skill 用来排除碰巧也有 setup.sh 的别的仓。
is_run_checkout() {
    [[ -e "$1/.git" && -f "$1/setup.sh" && -f "$1/${SKILL_NAME}/SKILL.md" ]]
}

# 打印安装公开仓的说明和命令。
# 固定目录已被占用时 clone 会失败，所以先移走。
# 只移走不删除：里面可能有没提交的改动。
install_hint() {
    local move=""
    if [[ -e "$FIXED_DIR" || -L "$FIXED_DIR" ]]; then
        printf '先把 %s 移到别处，' "$FIXED_DIR"
        move="mv \"${FIXED_DIR}\" \"${FIXED_DIR}.old-$(date +%Y%m%d-%H%M%S)\" && "
    fi
    printf '把公开仓装到固定目录，再重跑本脚本：'
    printf '%sgit clone %s "%s" && bash "%s/setup.sh"' "$move" "$PUBLIC_URL" "$FIXED_DIR" "$FIXED_DIR"
}

# Windows 上原生进程的工作目录会锁住该目录，setup 无法替换里面的 skill。
case "$PWD/" in
    "$HOME/.claude/skills/"*|"$HOME/.codex/skills/"*|"$HOME/.agents/skills/"*)
        fail3 \
            "当前工作目录在 skills 安装目录内" \
            "Windows 上原生进程的工作目录会锁住该目录，setup 无法替换" \
            "先 cd 到其他目录，再用绝对路径重跑：bash ~/.claude/skills/${SKILL_NAME}/scripts/upgrade.sh"
        exit 1
        ;;
esac

# [1] 定位运行 checkout。
# 脚本多半经目录软链调用，cd -P 与 pwd -P 得到真实目录。
# 不用 readlink -f：旧版 macOS 自带的 readlink 不支持。
# 清空 CDPATH：否则 cd 可能进到别处，还会多打印一行路径。
# Windows 是拷贝安装，往上两级不是仓，判据自然不成立。
SCRIPT_REPO=$(CDPATH='' cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)

CHECKOUT_DIR=""
for candidate in "$FIXED_DIR" "$SCRIPT_REPO"; do
    if is_run_checkout "$candidate"; then
        CHECKOUT_DIR="$candidate"
        break
    fi
done

if [[ -z "$CHECKOUT_DIR" ]]; then
    fail3 \
        "找不到运行 checkout" \
        "找过 ${FIXED_DIR} 和 ${SCRIPT_REPO}，都不同时具备 .git、setup.sh、${SKILL_NAME}/SKILL.md" \
        "$(install_hint)"
    exit 1
fi
info "运行 checkout: ${CHECKOUT_DIR}"

# [2] origin 必须是公开仓。
# 读原始配置，不用 git remote get-url：后者返回 insteadOf 改写后的地址。
# 用户配了镜像或代理时，会把正确的 checkout 判成不符。
REMOTE=$(git -C "$CHECKOUT_DIR" config --get remote.origin.url 2>/dev/null) || REMOTE=""
# 开发仓名是公开仓名的前缀，公开仓名又可能是别的仓名的前缀。
# 所以两头都要锚：前面是 / 或 :，后面到串尾，只允许多出 .git 和斜杠。
PUBLIC_PATTERN="[/:]${PUBLIC_REPO}(\.git)?/?$"
DEV_PATTERN="[/:]${DEV_REPO}(\.git)?/?$"
if [[ ! "$REMOTE" =~ $PUBLIC_PATTERN ]]; then
    if [[ "$REMOTE" =~ $DEV_PATTERN ]]; then
        # 在开发仓跑 setup.sh 会把宿主的 skill 指向开发仓，所以单独点明。
        fail3 \
            "当前 checkout 指向开发仓，不是公开仓" \
            "${CHECKOUT_DIR} 的 origin 是 ${DEV_REPO}（开发仓，PRIVATE）；升级只能对公开仓 ${PUBLIC_REPO} 的 checkout 做" \
            "$(install_hint)"
    else
        # 地址里可能带用户名和令牌，不打印出来。
        SHOWN=$(printf '%s' "$REMOTE" | sed 's#//[^/]*@#//#')
        fail3 \
            "当前 checkout 不是官方仓库" \
            "${CHECKOUT_DIR} 的 origin 不是 ${PUBLIC_REPO}（当前值: ${SHOWN:-<空，没有 origin 或不是 git 仓>}）" \
            "$(install_hint)"
    fi
    exit 1
fi

# [3] 拉取。detached HEAD 与其它失败的修法不同，分开提示。
info "拉取最新版本..."
PULL_OUTPUT=""
PULL_STATUS=0
PULL_OUTPUT=$(git -C "$CHECKOUT_DIR" pull --ff-only 2>&1) || PULL_STATUS=$?
if [[ $PULL_STATUS -ne 0 ]]; then
    echo "$PULL_OUTPUT" >&2
    if [[ "$PULL_OUTPUT" == *"not currently on a branch"* ]]; then
        fail3 \
            "升级拉取失败" \
            "运行 checkout 处于 detached HEAD 状态" \
            "先 git -C \"${CHECKOUT_DIR}\" checkout main，再重跑本脚本"
    else
        fail3 \
            "升级拉取失败" \
            "网络错误，或本地被改过导致非 fast-forward（运行 checkout 只读，改动应发生在开发 checkout）" \
            "检查网络后重试；若本地有改动，先在开发 checkout 中处理，勿在运行 checkout 内修改"
    fi
    exit 1
fi
echo "$PULL_OUTPUT" >&2
pass "拉取完成"

# [4] 安装。
info "运行 setup.sh..."
if ! bash "${CHECKOUT_DIR}/setup.sh"; then
    fail3 \
        "安装脚本执行失败" \
        "setup.sh 非零退出。代码已更新但没装完：${SKEW_NOTE}" \
        "查看上方错误输出，手动排查后重跑 bash \"${CHECKOUT_DIR}/setup.sh\""
    exit 2
fi
pass "setup.sh 完成"

# [5] 显示版本与最近变更。
echo "" >&2
info "当前版本:"
git -C "$CHECKOUT_DIR" describe --tags --always --dirty
info "最近变更:"
git -C "$CHECKOUT_DIR" log --oneline -5

exit 0
