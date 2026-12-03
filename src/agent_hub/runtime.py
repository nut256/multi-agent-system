"""运行一个实例：按启动配置和适配器生成 ACP 运行命令。守护进程、前台 start、doctor 共用这一条路径。

所有 agent 都通过 ACP 运行（agent_hub.acp_runner 作为客户端）；agent 之间的差异只来自启动配置和适配器。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

from .adapters import Adapter, Requirement, RunContext, adapter_for
from .models import Role


class AgentRuntime:
    def __init__(self, launch: dict[str, Any]) -> None:
        self.launch = launch
        self.adapter: Adapter = adapter_for(launch)

    @property
    def sandboxed(self) -> bool:
        return self.adapter.native_sandbox

    def needs_platform_sandbox(self, hub: Path) -> bool:
        return self.adapter.needs_platform_sandbox(hub)

    def context(self, hub: Path, name: str, role: Role | None, cwd: Path, run_id: int | None = None,
                probe: bool = False) -> RunContext:
        return RunContext(hub.resolve(), name, role, cwd, run_id, probe)

    def prepare(self, ctx: RunContext) -> None:
        self.adapter.prepare(ctx)

    def agent_command(self) -> list[str]:
        return list(self.launch["command"])

    def agent_env(self, ctx: RunContext) -> dict[str, str]:
        return {**self.launch.get("env", {}), **self.adapter.env(ctx, self.launch)}

    def session_meta(self, ctx: RunContext) -> dict[str, Any]:
        return {**self.launch.get("session_meta", {}), **self.adapter.session_meta(ctx, self.launch)}

    def spec(self, ctx: RunContext, mcp: dict[str, Any], prompt: str) -> dict[str, Any]:
        result: dict[str, Any] = {
            "agent": {"command": self.agent_command(), "env": self.agent_env(ctx)},
            "cwd": str(ctx.cwd),
            "prompt": prompt,
            "mcp": {"name": "agent-hub", "command": mcp["command"], "args": mcp["args"], "env": mcp.get("env", {})},
            "session_meta": self.session_meta(ctx),
        }
        require_mode = self.launch.get("require_mode") or self.adapter.require_mode
        if require_mode:
            result["require_mode"] = require_mode
        meta_key = self.launch.get("rate_limit_meta_key") or self.adapter.rate_limit_meta_key
        if meta_key:
            result["rate_limit_meta_key"] = meta_key
        return result

    def command(self, ctx: RunContext, mcp: dict[str, Any], prompt: str) -> list[str]:
        spec = self.spec(ctx, mcp, prompt)
        return [sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec, ensure_ascii=False)]

    def requirements(self, which: Callable[[str], str | None] | None = None) -> list[Requirement]:
        which = which or shutil.which  # 调用时再取，方便测试替换
        command = self.agent_command()
        path = which(command[0]) if command else None
        out = [Requirement("启动命令", bool(path), path or f"找不到 {command[0] if command else '（空）'}")]
        return out + self.adapter.requirements(self.launch, which)

    def problems(self, which: Callable[[str], str | None] | None = None) -> list[str]:
        return [f"{r.what}：{r.detail}" for r in self.requirements(which) if not r.ok]

    def limit_from_text(self, text: str) -> float | None:
        return self.adapter.limit_from_text(text)
