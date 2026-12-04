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

node_ready() {
    command -v node >/dev/null && command -v npx >/dev/null \
        && node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)'
}

install_node() (
    # 官方 Linux 归档装到用户目录，避免依赖发行版仓库中的旧 Node.js。
    local arch tmp archive node_dir
    case "$(uname -m)" in
        x86_64) arch=x64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) echo "不支持自动安装 Node.js 的架构：$(uname -m)，请自行安装 Node.js 22 以上。"; exit 1 ;;
    esac
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    curl -fsSL https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt -o "$tmp/SHASUMS256.txt"
    archive=$(awk -v arch="$arch" '$2 ~ ("^node-v22\\.[0-9]+\\.[0-9]+-linux-" arch "\\.tar\\.xz$") { print $2; exit }' "$tmp/SHASUMS256.txt")
    if [ -z "$archive" ]; then
        echo "官方清单里没有找到当前架构的 Node.js 22 归档。"; exit 1
    fi
    curl -fsSL "https://nodejs.org/dist/latest-v22.x/$archive" -o "$tmp/$archive"
    awk -v file="$archive" '$2 == file { print }' "$tmp/SHASUMS256.txt" > "$tmp/node.sha256"
    (cd "$tmp" && sha256sum -c node.sha256)
    mkdir -p "$HOME/.local/share/agent-hub" "$HOME/.local/bin"
    tar -xJf "$tmp/$archive" -C "$HOME/.local/share/agent-hub"
    node_dir="$HOME/.local/share/agent-hub/${archive%.tar.xz}"
    for exe in node npm npx; do
        ln -sf "$node_dir/bin/$exe" "$HOME/.local/bin/$exe"
    done
)

if ! grep -qi microsoft /proc/version 2>/dev/null; then
    echo "提示：当前不是 WSL，这个脚本主要给 WSL2 使用，也可以在普通 Linux 上安装。"
elif ! uname -r | grep -qiE 'microsoft-standard|wsl2'; then
    echo "当前是 WSL1，agent 的沙箱需要 WSL2。请在 Windows 的 PowerShell 里运行：wsl --set-version <发行版> 2"
    exit 1
fi

mkdir -p "$HOME/.local/bin"
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) grep -q 'HOME/.local/bin' "$HOME/.profile" 2>/dev/null \
           || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.profile"
       export PATH="$HOME/.local/bin:$PATH" ;;
esac

say "检查系统依赖"
need=()
command -v git >/dev/null || need+=(git)
command -v python3 >/dev/null || need+=(python3)
python3 -c 'import venv, ensurepip' 2>/dev/null || need+=(python3-venv)
# agent 的沙箱（srt）在 Linux 上需要 bubblewrap、socat、ripgrep
command -v bwrap >/dev/null || need+=(bubblewrap)
command -v socat >/dev/null || need+=(socat)
command -v rg >/dev/null || need+=(ripgrep)
if ! node_ready; then
    command -v curl >/dev/null || need+=(curl)
    command -v tar >/dev/null || need+=(tar)
    command -v xz >/dev/null || need+=(xz-utils)
fi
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

say "检查 Node.js（agent 的沙箱 srt 和以 npx 方式启动的 agent 需要 22 以上）"
if ! node_ready; then
    echo "当前 Node.js：$(node --version 2>/dev/null || echo 未安装)，npx：$(command -v npx || echo 未安装)"
    if ask "现在从 nodejs.org 下载并校验 Node.js 22，安装到用户目录吗？"; then
        install_node
        export PATH="$HOME/.local/bin:$PATH"
        hash -r
        if ! node_ready; then
            echo "Node.js 或 npx 仍不满足要求，安装未完成。"; exit 1
        fi
    else
        echo "跳过 Node.js。没有 Node.js 就装不了沙箱（srt），agent 只能无沙箱运行。"
    fi
fi

SRT_PACKAGE="@anthropic-ai/sandbox-runtime@0.0.83"
if node_ready && ! command -v srt >/dev/null; then
    say "安装 agent 的沙箱（srt）"
    if ask "现在用 npm 把 $SRT_PACKAGE 安装到用户目录吗？"; then
        npm install -g --prefix "$HOME/.local" "$SRT_PACKAGE"
        hash -r
    else
        echo "请稍后自行安装：npm install -g $SRT_PACKAGE"
    fi
fi

say "安装 agent-hub（$REF）到 $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q --upgrade "git+$REPO@$REF"
ln -sf "$VENV/bin/agent-hub" "$HOME/.local/bin/agent-hub"
echo "已安装：$(agent-hub --version)"

say "环境检查"
cd "$HOME"
agent-hub doctor || true
echo
echo "agent-hub 不预装任何 agent。在 WSL 里安装并登录你要用的 agent 后，到项目目录运行："
echo "  agent-hub agents scan --check   # 查看本机可接入的 agent 和登录状态"
echo "  agent-hub add-agent <名字> --role <角色> --agent <ID>"
