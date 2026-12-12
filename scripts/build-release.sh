#!/usr/bin/env bash
# 生成发布文件（Linux 和 Windows），放在 dist/ 下：
#   agent_hub-<版本>-py3-none-any.whl、agent_hub-<版本>.tar.gz   Linux（以及 WSL）用 pip 安装
#   agent-hub-windows-v<版本>.zip                                 Windows 安装包（安装时在 WSL2 里装同一版本）
#   SHA256SUMS.txt
# 用法：bash scripts/build-release.sh [python]   （需要 python -m build；从干净的工作区、已打好的 tag 构建）
set -euo pipefail

PY="${1:-python3}"
cd "$(dirname "$0")/.."
ROOT=$(pwd)
VERSION=$("$PY" -c 'import re, pathlib; print(re.search(r"__version__ = \"([^\"]+)\"", pathlib.Path("src/agent_hub/__init__.py").read_text()).group(1))')
TAG="v$VERSION"

if [ -n "$(git status --porcelain)" ]; then
    echo "工作区有未提交的改动，请先提交。"; exit 1
fi
if [ "$(git rev-parse HEAD)" != "$(git rev-parse "$TAG^{commit}" 2>/dev/null || true)" ]; then
    echo "当前提交不是 $TAG。请先在要发布的提交上打 tag：git tag -a $TAG -m \"$TAG\""; exit 1
fi

OUT=dist
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
rm -rf "$OUT" && mkdir -p "$OUT"

# Linux：从 tag 的干净副本构建，不带本地的缓存和产物
git archive --format=tar "$TAG" | tar -x -C "$TMP" --one-top-level=src-tree
"$PY" -P -m build --sdist --wheel --outdir "$OUT" "$TMP/src-tree" >/dev/null

# Windows：windows/ 下的安装和启动脚本，加 VERSION（install.ps1 据此安装同一版本）和使用说明。
# git archive 按 .gitattributes 输出：.ps1/.cmd 为 CRLF，.sh 为 LF。
WIN="$TMP/agent-hub-windows-$TAG"
mkdir -p "$WIN"
git archive --format=tar "$TAG" windows | tar -x -C "$TMP" windows
cp "$TMP"/windows/install.ps1 "$TMP"/windows/AgentHub.Common.ps1 "$TMP"/windows/agent-hub.ps1 \
   "$TMP"/windows/agent-hub.cmd "$TMP"/windows/setup-wsl.sh "$WIN/"
printf '%s' "$TAG" > "$WIN/VERSION"
printf '%s\r\n' \
    "agent-hub $TAG for Windows" \
    "" \
    "agent-hub and its agents run inside WSL2: agents run in agent-hub's sandbox (srt), which is not available on native Windows." \
    "" \
    "Install: right-click install.ps1 and choose 'Run with PowerShell', or run in PowerShell:" \
    "  powershell -ExecutionPolicy Bypass -File install.ps1" \
    "" \
    "It installs WSL2 + Ubuntu if needed, installs agent-hub $TAG inside WSL, and creates desktop shortcuts." \
    "Docs: https://github.com/nut256/multi-agent-system#在-windows-上使用wsl2" > "$WIN/README.txt"
(cd "$TMP" && "$PY" -c 'import shutil, sys; shutil.make_archive(sys.argv[1], "zip", ".", sys.argv[2])' \
    "$ROOT/$OUT/agent-hub-windows-$TAG" "agent-hub-windows-$TAG")

(cd "$OUT" && sha256sum -- * > SHA256SUMS.txt)
echo "已生成（$TAG）："
ls -l "$OUT"
