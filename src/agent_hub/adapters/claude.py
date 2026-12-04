"""Claude Code 的适配器：经官方 ACP 适配器 claude-agent-acp 运行。

和其他 agent 的差异都在这里：
- 适配器版本由 agent-hub 锁定（升级前要在演示项目里实测）；需要本机已安装的 claude 命令和 Node.js 22 以上。
- 每轮生成 Claude Code 的 settings（权限白名单和它自带的沙箱，见 permissions.py），通过会话的 _meta 交给适配器。
  第 2 步改为 agent-hub 统一提供沙箱后，这部分会去掉。
- 会话固定在 default 权限模式；额度信息在 usage_update 的 `_claude/rateLimit` 里，
  老版本只在输出文字里给出（“You've hit your ... limit · resets 2:30am”）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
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
            "env": {}, "sandbox": True, "via": f"npx {CLAUDE_ACP_PACKAGE}（旧项目迁移）"}


class ClaudeAdapter(Adapter):
    native_sandbox = True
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

    def needs_platform_sandbox(self, hub: Path) -> bool:
        from ..permissions import load_policy

        return bool(load_policy(hub).get("sandbox", True))

    def prepare(self, ctx: RunContext) -> None:
        from ..permissions import write_agent_settings, write_run_settings

        if ctx.probe or ctx.role is None:
            return
        if ctx.run_id is not None:
            write_run_settings(ctx.hub, ctx.name, ctx.run_id, ctx.cwd)
        else:
            write_agent_settings(ctx.hub, ctx.name, ctx.role)

    def cleanup_run(self, hub: Path, name: str, run_id: int) -> None:
        from ..permissions import run_settings_path

        run_settings_path(hub, name, run_id).unlink(missing_ok=True)

    def forget(self, hub: Path, name: str) -> None:
        from ..permissions import settings_path

        settings_path(hub, name).unlink(missing_ok=True)

    def env(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, str]:
        exe = claude_executable()
        return {"CLAUDE_CODE_EXECUTABLE": shutil.which(exe) or exe}

    def session_meta(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, Any]:
        from ..permissions import run_settings_path, settings_path

        options: dict[str, Any] = {"allowDangerouslySkipPermissions": False}
        if not ctx.probe and ctx.role is not None:
            settings = settings_path(ctx.hub, ctx.name) if ctx.run_id is None else \
                run_settings_path(ctx.hub, ctx.name, ctx.run_id)
            options["settings"] = str(settings)
            options["extraArgs"] = {"strict-mcp-config": None}
        return {"claudeCode": {"options": options}}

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
