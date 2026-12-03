#!/usr/bin/env bash
# 在 WSL2 里安装 agent-hub 及其依赖（由 windows/install.ps1 调用，也可以在 WSL 里直接运行）。
# 用法：bash setup-wsl.sh [要安装的 git 引用，默认 main] [--yes]
set -euo pipefail

REF="${1:-main}"
YES="${2:-}"
REPO="https://github.com/nut256/multi-agent-system"
VENV="$HOME/.venvs/agent-hub"

say() { printf '\n==> %s\n' "$*"; }
ask() {  # ask "问题"：默认是
    [ "$YES" = "--yes" ] && return 0
    local answer
    read -r -p "$1 (Y/n) " answer </dev/tty || answer=""
    [[ -z "$answer" || "$answer" =~ ^[Yy] ]]
}

if ! grep -qi microsoft /proc/version 2>/dev/null; then
    echo "提示：当前不是 WSL，这个脚本主要给 WSL2 使用，也可以在普通 Linux 上安装。"
elif ! uname -r | grep -qiE 'microsoft-standard|wsl2'; then
    echo "当前是 WSL1，Claude Code 的沙箱需要 WSL2。请在 Windows 的 PowerShell 里运行：wsl --set-version <发行版> 2"
    exit 1
fi

say "检查系统依赖"
need=()
command -v git >/dev/null || need+=(git)
command -v python3 >/dev/null || need+=(python3)
python3 -c 'import venv, ensurepip' 2>/dev/null || need+=(python3-venv)
command -v bwrap >/dev/null || need+=(bubblewrap)
command -v socat >/dev/null || need+=(socat)
command -v npx >/dev/null || need+=(nodejs npm)
if [ ${#need[@]} -gt 0 ]; then
    echo "需要安装：${need[*]}"
    if command -v apt-get >/dev/null; then
        if ask "现在用 apt 安装吗（需要输入 WSL 用户的密码）？"; then
            sudo apt-get update
            sudo apt-get install -y "${need[@]}"
        else
            echo "请手动安装后重新运行。"; exit 1
        fi
    else
        echo "这个发行版没有 apt，请用它的包管理器安装上面的软件后重新运行。"; exit 1
    fi
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "需要 Python 3.11 以上（当前 $(python3 --version)）。建议使用 Ubuntu 24.04 或更新的发行版。"; exit 1
fi

say "安装 agent-hub（$REF）到 $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q --upgrade "git+$REPO@$REF"
mkdir -p "$HOME/.local/bin"
ln -sf "$VENV/bin/agent-hub" "$HOME/.local/bin/agent-hub"
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) grep -q 'HOME/.local/bin' "$HOME/.profile" 2>/dev/null \
           || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.profile"
       export PATH="$HOME/.local/bin:$PATH" ;;
esac
echo "已安装：$(agent-hub --version)"

if ! command -v claude >/dev/null; then
    say "安装 Claude Code"
    if ask "WSL 里还没有 Claude Code，现在用官方安装脚本安装吗？"; then
        curl -fsSL https://claude.ai/install.sh | bash
        export PATH="$HOME/.local/bin:$PATH"
    else
        echo "请稍后在 WSL 里安装 Claude Code 并登录。"
    fi
fi

say "环境检查"
cd "$HOME"
agent-hub doctor || true
if command -v claude >/dev/null; then
    echo
    echo "如果还没有登录 Claude Code，请在 WSL 里运行 claude，然后执行 /login。"
fi
