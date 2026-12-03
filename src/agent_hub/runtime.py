"""按启动配置选择适配器；共享调度不需要知道 agent 的工具和权限配置格式。"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from .acp_agents import uses_claude
from .models import Role
from .permissions import (load_policy, run_settings_path, settings_path, start_command,
                          write_agent_settings, write_run_settings)


class AgentRuntime:
    def __init__(self, launch: dict[str, Any] | None, config: Any) -> None:
        self.launch = launch
        self.config = config

    @property
    def claude(self) -> bool:
        return uses_claude(self.launch)

    @property
    def acp(self) -> bool:
        return not self.claude or self.config.launcher == "acp"

    def needs_sandbox(self, hub: Path) -> bool:
        return self.claude and bool(load_policy(hub).get("sandbox", True))

    def prepare(self, hub: Path, name: str, role: Role) -> Path | None:
        return write_agent_settings(hub, name, role) if self.claude else None

    def prepare_review(self, hub: Path, name: str, run_id: int, cwd: Path) -> Path | None:
        return write_run_settings(hub, name, run_id, cwd) if self.claude else None

    def agent_command(self) -> list[str]:
        if not self.claude:
            return list(self.launch["command"])
        return list(self.config.acp_agent) if self.acp else [self.config.claude_cmd]

    def spec(self, mcp: dict[str, Any], prompt: str, cwd: Path, settings: Path | None = None) -> dict[str, Any]:
        if self.claude:
            executable = shutil.which(self.config.claude_cmd) or self.config.claude_cmd
            agent = {"command": self.agent_command(), "env": {"CLAUDE_CODE_EXECUTABLE": executable}}
            meta = {"claudeCode": {"options": {
                "settings": str(settings), "allowDangerouslySkipPermissions": False,
                "extraArgs": {"strict-mcp-config": None},
            }}}
        else:
            agent = {"command": self.agent_command(), "env": self.launch.get("env", {})}
            meta = self.launch.get("session_meta", {})
        result = {"agent": agent, "cwd": str(cwd), "prompt": prompt,
                  "mcp": {"name": "agent-hub", "command": mcp["command"], "args": mcp["args"],
                          "env": mcp.get("env", {})}, "session_meta": meta}
        if self.claude:
            result.update(require_mode="default", rate_limit_meta_key="_claude/rateLimit")
        elif self.launch.get("require_mode"):
            result["require_mode"] = self.launch["require_mode"]
        if not self.claude and self.launch.get("rate_limit_meta_key"):
            result["rate_limit_meta_key"] = self.launch["rate_limit_meta_key"]
        return result

    def command(self, hub: Path, name: str, mcp: dict[str, Any], prompt: str, cwd: Path,
                run_id: int | None = None, interactive: bool = False) -> list[str]:
        settings = settings_path(hub, name) if run_id is None else run_settings_path(hub, name, run_id)
        if interactive and self.claude:
            cmd = start_command(hub, name, prompt)
            cmd[0] = self.config.claude_cmd
            cmd[cmd.index("--settings") + 1] = str(settings)
            cmd[cmd.index("--mcp-config") + 1] = json.dumps({"mcpServers": {"agent-hub": mcp}}, ensure_ascii=False)
            return cmd
        if not self.acp:
            return [self.config.claude_cmd, "-p", prompt, "--settings", str(settings),
                    "--permission-mode", "dontAsk", "--mcp-config",
                    json.dumps({"mcpServers": {"agent-hub": mcp}}, ensure_ascii=False),
                    "--strict-mcp-config", "--output-format", "text"]
        spec = self.spec(mcp, prompt, cwd, settings)
        return [sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec, ensure_ascii=False)]

    def check_command(self, *, interactive: bool = False) -> str | None:
        if self.claude and shutil.which(self.config.claude_cmd) is None:
            return f"找不到 Claude Code（{self.config.claude_cmd}）"
        command = [self.config.claude_cmd] if interactive and self.claude else self.agent_command()
        if not command or shutil.which(command[0]) is None:
            return f"找不到 agent 的启动命令 {command[0] if command else '（空）'}"
        return None
