"""运行一个实例：按启动配置和适配器生成 ACP 运行命令。守护进程、前台 start、doctor 共用这一条路径。

所有 agent 都通过 ACP 运行（agent_hub.acp_runner 作为客户端）；agent 之间的差异只来自启动配置和适配器。
沙箱对所有 agent 一样（sandbox.py）：启动配置里 sandbox 为 true 的实例在 srt 里运行。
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
        """启动配置要求在沙箱里运行（接入时没有用 --allow-unsandboxed）。"""
        return bool(self.launch.get("sandbox", True))

    def uses_sandbox(self, hub: Path) -> bool:
        """这一轮是否真的在沙箱里运行：启动配置要求，且 policy.json 没有关闭沙箱。"""
        from .permissions import load_policy

        return self.sandboxed and bool(load_policy(hub).get("sandbox", True))

    def needs_platform_sandbox(self, hub: Path) -> bool:
        """需要只在 Linux、macOS、WSL2 上才有的沙箱（决定原生 Windows、WSL1 上能否运行）。"""
        return self.uses_sandbox(hub)

    def context(self, hub: Path, name: str, role: Role | None, cwd: Path, run_id: int | None = None,
                probe: bool = False, preview: bool = False) -> RunContext:
        return RunContext(hub.resolve(), name, role, cwd, run_id, probe, preview)

    def prepare(self, ctx: RunContext) -> None:
        """每轮启动前：适配器自己的准备，以及本轮的沙箱配置。"""
        self.adapter.prepare(ctx)
        if not ctx.probe and self.uses_sandbox(ctx.hub):
            from .sandbox import write_settings

            write_settings(ctx.hub, ctx.name, ctx.role, ctx.cwd, self.launch, ctx.run_id)

    def secret_scope(self) -> str:
        """钥匙串里 API key 的归属：同一种 agent 的实例共用。"""
        return str(self.launch.get("agent") or "custom")

    def secret_env(self) -> list[str]:
        """要从系统钥匙串读出来交给 agent 的环境变量名（agent-hub login --api-key 记下的）。"""
        return list(self.launch.get("secret_env", []))

    def agent_command(self) -> list[str]:
        return list(self.launch["command"])

    def agent_env(self, ctx: RunContext) -> dict[str, str]:
        return {**self.launch.get("env", {}), **self.adapter.env(ctx, self.launch)}

    def session_meta(self, ctx: RunContext) -> dict[str, Any]:
        return {**self.launch.get("session_meta", {}), **self.adapter.session_meta(ctx, self.launch)}

    def spec(self, ctx: RunContext, mcp: dict[str, Any], prompt: str, result_path: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "agent": {"command": self.agent_command(), "env": self.agent_env(ctx)},
            "cwd": str(ctx.cwd),
            "prompt": prompt,
            "mcp": {"name": "agent-hub", "command": mcp["command"], "args": mcp["args"], "env": mcp.get("env", {})},
            "session_meta": self.session_meta(ctx),
        }
        if result_path:
            result["result_path"] = result_path
        result["quota_domain"] = self.adapter.quota_domain(self.launch)
        if self.secret_env():
            result["secret_env"], result["secret_scope"] = self.secret_env(), self.secret_scope()
        require_mode = self.launch.get("require_mode") or self.adapter.require_mode
        if require_mode:
            result["require_mode"] = require_mode
        meta_key = self.launch.get("rate_limit_meta_key") or self.adapter.rate_limit_meta_key
        if meta_key:
            result["rate_limit_meta_key"] = meta_key
        if not ctx.probe and self.uses_sandbox(ctx.hub):
            from .sandbox import instance_tmp, settings_path, srt_command

            result["sandbox"] = {"settings": str(settings_path(ctx.hub, ctx.name, ctx.run_id)),
                                 "srt": srt_command() or ["srt"], "tmp": str(instance_tmp(ctx.hub, ctx.name, create=not ctx.preview))}
        return result

    def environment_note(self, ctx: RunContext) -> str:
        """本轮的运行环境说明，按实际配置生成，附在提示词后面（#35 F05）：角色提示词只写职责，不写死环境规则。"""
        if not self.uses_sandbox(ctx.hub):
            return ("\n\n## 运行环境\n- 这个 agent 没有在 agent-hub 的沙箱里运行。仍然只在你的工作目录里修改文件，"
                    "不要改项目根目录、.git、.agent-hub，也不要访问和任务无关的网络。")
        from .permissions import load_policy
        from .sandbox import build_settings, instance_tmp

        data = build_settings(ctx.hub, ctx.name, ctx.role, ctx.cwd, self.launch, load_policy(ctx.hub),
                              create=not ctx.preview)
        project = str(ctx.hub.parent)
        writable = [p for p in data["filesystem"]["allowWrite"] if p.startswith(project)]
        domains = data["network"]["allowedDomains"]
        lines = ["", "", "## 运行环境（本轮实际配置）", "- 你在 agent-hub 的沙箱里运行，限制对你的所有工具和命令都有效。",
                 f"- 项目里可写：{'、'.join(writable)}" if writable else "- 项目里没有可写的目录（只读）。",
                 f"- 临时文件写到：{instance_tmp(ctx.hub, ctx.name, create=not ctx.preview)}（环境变量 TMPDIR）",
                 "- 不可写：项目的其他位置、.git、.agent-hub 和其他 agent 的目录。",
                 f"- 网络只能访问：{'、'.join(domains)}；其他地址都会被拒绝。" if domains else "- 不能访问任何网络地址。",
                 "- 本机服务（127.0.0.1）可以正常启动和访问。"]
        return "\n".join(lines)

    def command(self, ctx: RunContext, mcp: dict[str, Any], prompt: str, result_path: str | None = None) -> list[str]:
        spec = self.spec(ctx, mcp, prompt + self.environment_note(ctx), result_path)
        from .compat import SAFE_PYTHON

        return [sys.executable, *SAFE_PYTHON, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec, ensure_ascii=False)]

    def requirements(self, which: Callable[[str], str | None] | None = None) -> list[Requirement]:
        which = which or shutil.which  # 调用时再取，方便测试替换
        command = self.agent_command()
        path = which(command[0]) if command else None
        out = [Requirement("启动命令", bool(path), path or f"找不到 {command[0] if command else '（空）'}")]
        return out + self.adapter.requirements(self.launch, which)

    def sandbox_requirements(self, hub: Path, which: Callable[[str], str | None] | None = None) -> list[Requirement]:
        """在沙箱里运行需要的条件：srt 可用，放行了至少一个域名（否则 agent 连不上模型服务）。"""
        if not self.uses_sandbox(hub):
            return []
        from .sandbox import SRT_PACKAGE, srt_command

        srt = srt_command()
        out = [Requirement("沙箱（srt）", bool(srt), " ".join(srt) if srt else
                           f"没有找到 srt。安装：npm install -g {SRT_PACKAGE}（或用 AGENT_HUB_SRT 指定）")]
        domains = self.launch.get("allowed_domains", [])
        out.append(Requirement("放行的域名", bool(domains), "、".join(domains) if domains else
                               "没有放行任何域名，agent 在沙箱里连不上模型服务（agent-hub network <名字> add <域名>）"))
        return out

    def problems(self, hub: Path | None = None, which: Callable[[str], str | None] | None = None) -> list[str]:
        reqs = self.requirements(which) + ([r for r in self.sandbox_requirements(hub, which) if r.what != "放行的域名"]
                                           if hub is not None else [])
        return [f"{r.what}：{r.detail}" for r in reqs if not r.ok]

    def limit_from_text(self, text: str) -> float | None:
        return self.adapter.limit_from_text(text)
