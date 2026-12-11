"""Claude Code 的适配器：经官方 ACP 适配器 claude-agent-acp 运行。

和其他 agent 的差异都在这里：
- 适配器版本由 agent-hub 锁定（升级前要在演示项目里实测）；需要本机已安装的 claude 命令和 Node.js 22 以上。
- 不使用 Claude Code 自带的沙箱和权限规则：它和其他 agent 一样运行在 agent-hub 的沙箱里（见 sandbox.py）。
  自己的配置和登录目录（~/.claude、~/.claude.json）、建议放行的域名记在 agent 资料里（acp_agents.KNOWN）。
- 会话固定在 default 权限模式；额度信息在 usage_update 的 `_claude/rateLimit` 里，
  老版本只在输出文字里给出（“You've hit your ... limit · resets 2:30am”）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import Adapter, Requirement, RunContext, register

if TYPE_CHECKING:
    from ..acp_agents import Candidate

CLAUDE_ID = "claude-acp"
CLAUDE_ACP_VERSION = "0.114.0"
CLAUDE_ACP_PACKAGE = f"@agentclientprotocol/claude-agent-acp@{CLAUDE_ACP_VERSION}"
ADAPTER_COMMAND = ["npx", "-y", CLAUDE_ACP_PACKAGE]
NODE_MAJOR = 22

LIMIT_RE = re.compile(r"hit your [^\n]*?limit", re.IGNORECASE)
RESET_RE = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:\(([^)]+)\))?", re.IGNORECASE)
LIMIT_FALLBACK_S = 1800


def claude_executable() -> str:
    return os.environ.get("AGENT_HUB_CLAUDE", "claude")


def node_major(which: Callable[[str], str | None] | None = None) -> tuple[int | None, str]:
    node = (which or shutil.which)("node")
    if not node:
        return None, "没有找到 node"
    try:
        out = subprocess.run([node, "-p", "process.versions.node"], check=True, capture_output=True,
                             text=True, timeout=10).stdout.strip()
        return int(out.split(".", 1)[0]), out
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return None, f"无法检查：{e}"


def legacy_launch() -> dict[str, Any]:
    """旧项目里没有启动配置的实例都是 Claude Code：迁移时补写这份配置。"""
    return {"agent": CLAUDE_ID, "name": "Claude Code", "version": CLAUDE_ACP_VERSION, "command": list(ADAPTER_COMMAND),
            "env": {}, "sandbox": True, "via": f"npx {CLAUDE_ACP_PACKAGE}（旧项目迁移）"}  # 放行域名在迁移时补上


class ClaudeAdapter(Adapter):
    require_mode = "default"
    rate_limit_meta_key = "_claude/rateLimit"

    def resolve(self, entry: dict[str, Any], c: "Candidate", which: Callable[[str], str | None]) -> bool:
        if not c.installed:
            c.problem = "需要先安装 Claude Code（claude 命令）"
        elif not which("npx"):
            c.problem = "需要 Node.js（npx）来运行 Claude Code 的 ACP 适配器"
        else:
            c.command = list(ADAPTER_COMMAND)
            c.via = f"npx {CLAUDE_ACP_PACKAGE}（agent-hub 锁定版本）"
        return True

    def requirements(self, launch: dict[str, Any], which: Callable[[str], str | None] | None = None) -> list[Requirement]:
        which = which or shutil.which
        exe = claude_executable()
        path = which(exe)
        out = [Requirement("Claude Code", bool(path), path or f"没有找到 {exe}（AGENT_HUB_CLAUDE 可以指定路径）")]
        if any(CLAUDE_ACP_PACKAGE.rsplit("@", 1)[0] in arg for arg in launch.get("command", [])):
            major, version = node_major(which)
            out.append(Requirement("Node.js 版本", major is not None and major >= NODE_MAJOR,
                                   f"{version}（Claude Code 的 ACP 适配器需要 {NODE_MAJOR} 以上）"))
        return out

    def env(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, str]:
        exe = claude_executable()
        return {"CLAUDE_CODE_EXECUTABLE": shutil.which(exe) or exe}

    def session_meta(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, Any]:
        # 不交给 Claude Code 任何 settings：它自带的沙箱和权限规则不再使用，写入和网络由 agent-hub 的沙箱限制；
        # 需要授权的操作由运行器回答（沙箱里一律允许）。只用 agent-hub 注入的 MCP 服务。
        return {"claudeCode": {"options": {"allowDangerouslySkipPermissions": False,
                                           "extraArgs": {"strict-mcp-config": None}}}}

    def quota_domain(self, launch: dict[str, Any]) -> str:
        return "anthropic"  # Claude Code 的额度按 Anthropic 账号计算

    def parse_quota(self, raw: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Claude 的额度在 _claude/rateLimit 里：unifiedWindows 按窗口（five_hour、seven_day 等）给出占用和重置时间。"""
        from . import _window

        if isinstance(raw, dict) and isinstance(raw.get("unifiedWindows"), dict):
            return [_window(name, w) for name, w in raw["unifiedWindows"].items() if isinstance(w, dict)]
        return super().parse_quota(raw)

    def limit_from_text(self, text: str, now: datetime | None = None) -> float | None:
        if not LIMIT_RE.search(text):
            return None
        m = RESET_RE.search(text)
        if not m:
            return LIMIT_FALLBACK_S
        hour, minute, ampm, tz_name = int(m.group(1)) % 12, int(m.group(2) or 0), m.group(3).lower(), m.group(4)
        if ampm == "pm":
            hour += 12
        try:
            tz = ZoneInfo(tz_name) if tz_name else None
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
        if now is None:
            now = datetime.now().astimezone()
        elif now.tzinfo is None:
            now = now.astimezone()
        if tz is not None:
            now = now.astimezone(tz)  # 按提示里的时区理解“2:30am”
        reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if reset <= now:
            reset += timedelta(days=1)
        return (reset - now).total_seconds() + 60


register(CLAUDE_ID, ClaudeAdapter())
