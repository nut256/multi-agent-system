"""本机可接入的 ACP agent：读取 ACP 官方 agent 清单、检测本机状态、决定启动方式（issue #14 第 2 步）。

- 候选清单：ACP 官方清单 registry.json，缓存在 ~/.cache/agent-hub/；联网失败时用缓存，
  连缓存也没有时至少认得 Claude Code。
- 检测（参考 vibe-kanban）：命令是否在 PATH 上、是否有登录或配置文件。这些只是线索，
  最终是否已登录以 ACP 握手为准（agent-hub agents scan --check）。
- 启动方式：Claude Code 沿用 agent-hub 锁定版本的适配器和沙箱配置；原生支持 ACP 的 agent
  优先用本机已安装的命令，没装时用清单里锁定版本的 npx / uvx 包；只有二进制下载的 agent
  需要用户先自己安装（agent-hub 不替用户下载执行文件）。
- 每个 agent 的启动方式记在 .agent-hub/launch/<名字>.json；没有这个文件的 agent 用默认的 Claude Code。
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REGISTRY_URL = "https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json"
CLAUDE_ID = "claude-acp"
# Claude Code 的 ACP 适配器：agent-hub 测过的锁定版本（可能比清单里的最新版本旧，升级前要实测）
CLAUDE_ACP_VERSION = "0.114.0"
CLAUDE_ACP_PACKAGE = f"@agentclientprotocol/claude-agent-acp@{CLAUDE_ACP_VERSION}"
LAUNCH_DIR = "launch"
PROFILE_CLAUDE = "claude"  # agent-hub 生成的 Claude Code 沙箱和权限配置会交给它
PROFILE_GENERIC = "generic"  # 没有 agent-hub 能配置的沙箱

# 常见 agent 的本机线索：命令名、登录或配置文件；native=True 表示清单里的 npx 包就是 agent 本身，
# 本机装了同名命令时可以直接用它加上清单里的参数启动（适配器类条目不能这样做）
KNOWN: dict[str, dict[str, Any]] = {
    CLAUDE_ID: {"exe": ["claude"], "auth": ["~/.claude/.credentials.json", "~/.claude.json"], "native": False},
    "codex-acp": {"exe": ["codex"], "auth": ["$CODEX_HOME/auth.json", "~/.codex/auth.json"], "native": False},
    "gemini": {"exe": ["gemini"], "auth": ["~/.gemini/oauth_creds.json", "~/.gemini/settings.json"], "native": True},
    "qwen-code": {"exe": ["qwen"], "auth": ["~/.qwen/oauth_creds.json", "~/.qwen/settings.json"], "native": True},
    "github-copilot-cli": {"exe": ["copilot"], "auth": ["~/.copilot"], "native": True},
    "cline": {"exe": ["cline"], "auth": ["~/.cline"], "native": True},
    "auggie": {"exe": ["auggie"], "auth": ["~/.augment"], "native": True},
    "kimi-code": {"exe": ["kimi"], "auth": ["~/.kimi"], "native": True},
    "kilo": {"exe": ["kilo"], "auth": [], "native": True},
    "factory-droid": {"exe": ["droid"], "auth": ["~/.factory"], "native": True},
    "opencode": {"exe": ["opencode"], "auth": ["~/.local/share/opencode/auth.json"], "native": True},
    "goose": {"exe": ["goose"], "auth": ["~/.config/goose"], "native": True},
    "cursor": {"exe": ["cursor-agent"], "auth": ["~/.cursor"], "native": True},
    "kiro": {"exe": ["kiro-cli"], "auth": [], "native": True},
    "amp-acp": {"exe": ["amp"], "auth": ["~/.config/amp"], "native": False},
}
HIDDEN = {"opencode-v2"}  # 清单里重复的旧 ID

# 联网失败且没有缓存时的最小清单
FALLBACK = {"version": "1.0.0", "agents": [{
    "id": CLAUDE_ID, "name": "Claude Agent", "version": CLAUDE_ACP_VERSION,
    "description": "ACP wrapper for Anthropic's Claude",
    "distribution": {"npx": {"package": CLAUDE_ACP_PACKAGE}},
}]}


def platform_key() -> str:
    import platform

    system = {"Linux": "linux", "Darwin": "darwin", "Windows": "windows"}.get(platform.system(), platform.system().lower())
    machine = platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine, machine)
    return f"{system}-{arch}"


def cache_path(source: str | None = None) -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    source = source if source is not None else os.environ.get("AGENT_HUB_ACP_REGISTRY", REGISTRY_URL)
    # 按完整来源地址隔离缓存，切换地址及离线回退时都不能借用其他来源的清单。
    # 旧的 acp-registry.json 没有来源信息，无法安全归属，因此不复用。
    key = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return Path(base) / "agent-hub" / f"acp-registry-{key}.json"


@dataclass
class Registry:
    agents: list[dict[str, Any]]
    source: str  # “联网获取” / “缓存（时间）” / “内置”
    note: str = ""


def load_registry(refresh: bool = False, max_age: float = 24 * 3600, timeout: float = 15) -> Registry:
    """读取 ACP agent 清单。AGENT_HUB_ACP_REGISTRY 可以指定另一个地址或本地文件（测试和离线环境用）。"""
    src = os.environ.get("AGENT_HUB_ACP_REGISTRY", REGISTRY_URL)
    if not src.startswith(("http://", "https://")):
        data = json.loads(Path(src).read_text(encoding="utf-8"))
        return Registry(data["agents"], f"本地文件 {src}")
    cache = cache_path(src)
    cached = None
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
    fresh = cached is not None and time.time() - cache.stat().st_mtime < max_age
    if cached is not None and fresh and not refresh:
        return Registry(cached["agents"], f"缓存（{_mtime(cache)}）")
    try:
        req = urllib.request.Request(src, headers={"User-Agent": "agent-hub"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — 固定的 https 地址或用户指定的地址
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data.get("agents"), list):
            raise ValueError("清单格式不对：缺少 agents")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return Registry(data["agents"], "联网获取")
    except (OSError, ValueError) as e:
        if cached is not None:
            return Registry(cached["agents"], f"缓存（{_mtime(cache)}）", f"联网获取失败，使用缓存：{e}")
        return Registry(FALLBACK["agents"], "内置", f"联网获取失败，也没有缓存，只列出 Claude Code：{e}")


def _mtime(p: Path) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))


def _expand(path: str) -> Path | None:
    if path.startswith("$CODEX_HOME"):
        home = os.environ.get("CODEX_HOME")
        if not home:
            return None
        path = home + path[len("$CODEX_HOME"):]
    return Path(os.path.expanduser(path))


@dataclass
class Candidate:
    id: str
    name: str
    version: str
    description: str = ""
    installed: str | None = None  # 本机找到的命令路径
    auth_hint: str | None = None  # 找到的登录或配置文件
    command: list[str] = field(default_factory=list)  # 启动命令；空表示现在无法启动
    env: dict[str, str] = field(default_factory=dict)
    via: str = ""  # 启动方式说明
    problem: str = ""  # 无法启动的原因
    profile: str = PROFILE_GENERIC
    check: str = ""  # --check 的结果

    @property
    def found(self) -> bool:
        return bool(self.installed or self.auth_hint)

    @property
    def runnable(self) -> bool:
        return bool(self.command)

    @property
    def sandboxed(self) -> bool:
        return self.profile == PROFILE_CLAUDE

    def status(self) -> str:
        if self.installed and self.auth_hint:
            return "已安装，有登录信息"
        if self.installed:
            return "已安装"
        if self.auth_hint:
            return "有配置，未找到命令"
        return "未安装"


def _binary_exe(dist: dict[str, Any]) -> tuple[str, list[str], dict[str, str]] | None:
    """二进制分发：取当前平台条目里的命令名（去掉目录），本机已安装同名命令时可直接使用。"""
    binary = dist.get("binary") or {}
    entry = binary.get(platform_key()) or next(iter(binary.values()), None)
    if not entry or not entry.get("cmd"):
        return None
    return Path(entry["cmd"]).name, list(entry.get("args", [])), dict(entry.get("env", {}))


def detect(entry: dict[str, Any], which=shutil.which) -> Candidate:
    """根据清单条目和本机环境，得出状态和启动方式。"""
    aid = entry["id"]
    dist = entry.get("distribution") or {}
    known = KNOWN.get(aid, {})
    c = Candidate(aid, entry.get("name", aid), str(entry.get("version", "")), entry.get("description", ""))
    exes = list(known.get("exe", []))
    binary = _binary_exe(dist)
    if binary and binary[0] not in exes:
        exes.append(binary[0])
    for exe in exes:
        path = which(exe)
        if path:
            c.installed = path
            break
    for hint in known.get("auth", []):
        p = _expand(hint)
        if p is not None and p.exists():
            c.auth_hint = str(p)
            break

    if aid == CLAUDE_ID:
        c.profile = PROFILE_CLAUDE
        if not c.installed:
            c.problem = "需要先安装并登录 Claude Code（claude 命令）"
        elif not which("npx"):
            c.problem = "需要 Node.js（npx）来运行 Claude Code 的 ACP 适配器"
        else:
            c.command = ["npx", "-y", CLAUDE_ACP_PACKAGE]
            c.via = f"npx {CLAUDE_ACP_PACKAGE}（agent-hub 锁定版本）"
        return c

    npx, uvx = dist.get("npx"), dist.get("uvx")
    installed_name = Path(c.installed).name if c.installed else None
    if c.installed and binary and installed_name == binary[0]:
        c.command, c.env = [c.installed, *binary[1]], binary[2]
        c.via = "本机命令 " + " ".join(c.command)
    elif c.installed and known.get("native") and (npx or uvx):
        d = npx or uvx
        c.command, c.env = [c.installed, *d.get("args", [])], dict(d.get("env", {}))
        c.via = "本机命令 " + " ".join(c.command)
    elif npx and which("npx"):
        c.command, c.env = ["npx", "-y", npx["package"], *npx.get("args", [])], dict(npx.get("env", {}))
        c.via = " ".join(["npx", npx["package"], *npx.get("args", [])])
    elif uvx and which("uvx"):
        c.command, c.env = ["uvx", uvx["package"], *uvx.get("args", [])], dict(uvx.get("env", {}))
        c.via = " ".join(["uvx", uvx["package"], *uvx.get("args", [])])
    elif binary:
        c.problem = f"需要先自行安装 {c.name}（命令 {binary[0]}）；agent-hub 不替你下载执行文件"
    elif npx:
        c.problem = "需要 Node.js（npx）"
    elif uvx:
        c.problem = "需要 uv（uvx）"
    else:
        c.problem = "清单里没有可用的启动方式"
    return c


def scan(registry: Registry, include_all: bool = False, which=shutil.which) -> list[Candidate]:
    out = [detect(e, which) for e in registry.agents if e.get("id") not in HIDDEN]
    if not include_all:
        out = [c for c in out if c.found]
    out.sort(key=lambda c: (not c.installed, c.name.lower()))
    return out


def find(registry: Registry, agent_id: str, which=shutil.which) -> Candidate:
    for e in registry.agents:
        if e.get("id") == agent_id:
            return detect(e, which)
    raise KeyError(agent_id)


# ---------------------------------------------------------------------- 每个 agent 的启动方式

def launch_path(hub_dir: Path, name: str) -> Path:
    return hub_dir / LAUNCH_DIR / f"{name}.json"


def write_launch(hub_dir: Path, name: str, c: Candidate) -> Path:
    path = launch_path(hub_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"agent": c.id, "name": c.name, "version": c.version, "command": c.command, "env": c.env,
            "profile": c.profile, "sandbox": c.sandboxed, "via": c.via}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_launch(hub_dir: Path, name: str) -> dict[str, Any] | None:
    """读取 agent 的启动方式；没有文件时返回 None（使用默认的 Claude Code）。"""
    path = launch_path(hub_dir, name)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def remove_launch(hub_dir: Path, name: str) -> None:
    launch_path(hub_dir, name).unlink(missing_ok=True)


def uses_claude(launch: dict[str, Any] | None) -> bool:
    return launch is None or launch.get("profile") == PROFILE_CLAUDE


def describe(launch: dict[str, Any] | None) -> str:
    if launch is None:
        return "Claude Code"
    return f"{launch.get('name', launch.get('agent'))}{'' if launch.get('sandbox') else '（无沙箱）'}"


def split_command(value: str) -> list[str]:
    """支持 shell 引号或 JSON 数组；Windows 绝对路径可用 JSON 避免反斜杠歧义。"""
    command = json.loads(value) if value.lstrip().startswith("[") else shlex.split(value)
    if not isinstance(command, list) or not command or any(not isinstance(x, str) or not x for x in command):
        raise ValueError("启动命令必须是非空的字符串数组")
    return command
