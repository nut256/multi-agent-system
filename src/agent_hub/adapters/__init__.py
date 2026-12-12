"""agent 适配器：核心代码只通过这里的统一接口和 agent 打交道（issue #30 第 1 步）。

每个实例的启动配置（.agent-hub/launch/<名字>.json）都写明它是哪种 agent（`agent` 字段，ACP 清单里的 ID）。
大多数 agent 只需要通用适配器：按启动配置里的命令以 ACP 运行，没有额外配置。
某种 agent 需要额外的步骤（自己的配置文件、会话扩展字段、额度信息的位置等）时，
在这里登记一个适配器子类；核心代码里不出现针对具体 agent 的分支。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..models import Role

if TYPE_CHECKING:
    from ..acp_agents import Candidate


@dataclass(frozen=True)
class RunContext:
    """一轮运行的上下文。probe=True 表示只握手探测（不发任务），此时没有角色和运行目录。
    preview=True 表示只生成命令给人看（agent-hub start --print），不创建任何目录或文件（#42）。"""

    hub: Path
    name: str
    role: Role | None
    cwd: Path
    run_id: int | None = None
    probe: bool = False
    preview: bool = False


@dataclass(frozen=True)
class Requirement:
    """运行这个 agent 需要满足的条件（doctor 和启动前检查用）。"""

    what: str
    ok: bool
    detail: str


class Adapter:
    """通用适配器：按启动配置里的命令以 ACP 运行，不需要任何额外配置。"""

    #: 能否在 agent-hub 的沙箱（srt）里运行；不能的 agent 只能经用户明确同意后无沙箱运行
    sandbox_supported = True
    #: 必须处在的 ACP 权限模式；agent 没有声明权限模式时不发送任务
    require_mode: str | None = None
    #: usage_update 的 _meta 里额度信息的键（ACP 没有统一的额度字段）
    rate_limit_meta_key: str | None = None

    def resolve(self, entry: dict[str, Any], c: "Candidate", which: Callable[[str], str | None]) -> bool:
        """扫描时决定启动方式；返回 True 表示已经处理，不再走通用规则。"""
        return False

    def requirements(self, launch: dict[str, Any], which: Callable[[str], str | None] | None = None) -> list[Requirement]:
        """除了启动命令本身，运行这个 agent 还需要什么。"""
        return []

    def home_paths(self, launch: dict[str, Any]) -> list[str]:
        """agent 自己的配置和登录目录：在沙箱里可写。默认取本机扫描用的 agent 资料（acp_agents.KNOWN）。"""
        from ..acp_agents import KNOWN

        return list(KNOWN.get(str(launch.get("agent", "")), {}).get("home", []))

    def suggested_domains(self, launch: dict[str, Any]) -> list[str]:
        """建议放行的模型服务域名，只作为选项给用户；默认取 agent 资料（acp_agents.KNOWN）。"""
        from ..acp_agents import KNOWN

        return list(KNOWN.get(str(launch.get("agent", "")), {}).get("domains", []))

    def prepare(self, ctx: RunContext) -> None:
        """每轮启动前生成 agent 自己需要的配置文件。"""

    def cleanup_run(self, hub: Path, name: str, run_id: int) -> None:
        """一次验收运行结束后清理按运行生成的文件。"""

    def forget(self, hub: Path, name: str) -> None:
        """实例改用其他 agent 或被移除时，清理这个适配器生成过的文件。"""

    def env(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, str]:
        return {}

    def session_meta(self, ctx: RunContext, launch: dict[str, Any]) -> dict[str, Any]:
        return {}

    def quota_domain(self, launch: dict[str, Any]) -> str:
        """额度属于哪个服务：账号标识按“额度域 + 账号”生成。同一个邮箱在不同厂商是不同的额度（#39 评审）；
        同一个服务、同一个账号的多个实例共用。默认取 agent 的 ID；同一个服务有多种接入方式时，适配器返回同一个名字。"""
        return str(launch.get("agent") or "unknown")

    def parse_quota(self, raw: dict[str, Any] | None) -> list[dict[str, Any]]:
        """把 agent 报告的额度信息整理成窗口列表 [{name, utilization, resets_at, status}]。

        公共格式（agent-hub/rateLimit）：可以带 windows（列表，或 {名字: {...}}），每个窗口有 utilization（0–1）、
        resetsAt（Unix 秒）、status；没有 windows 时，整条信息算一个窗口。不认识的格式返回空列表（额度未知）。
        """
        if not isinstance(raw, dict):
            return []
        windows = raw.get("windows")
        if isinstance(windows, dict):
            items = [(name, w) for name, w in windows.items() if isinstance(w, dict)]
        elif isinstance(windows, list):
            items = [(w.get("name") or f"window{i + 1}", w) for i, w in enumerate(windows) if isinstance(w, dict)]
        else:
            items = [(raw.get("rateLimitType") or raw.get("name") or "limit", raw)]
        return [_window(name, w) for name, w in items]

    def limit_from_text(self, text: str, now: datetime | None = None) -> float | None:
        """只有输出文字里才有额度信息的 agent，按文字识别距离重置的秒数；默认不识别。"""
        return None


def _window(name: str, w: dict[str, Any]) -> dict[str, Any]:
    utilization = w.get("utilization")
    resets = w.get("resetsAt", w.get("resets_at"))
    return {"name": str(name), "utilization": float(utilization) if isinstance(utilization, (int, float)) else None,
            "resets_at": resets if isinstance(resets, (int, float)) else None, "status": w.get("status")}


GENERIC = Adapter()
_ADAPTERS: dict[str, Adapter] = {}


def register(agent_id: str, adapter: Adapter) -> None:
    _ADAPTERS[agent_id] = adapter


def adapter_for(launch: dict[str, Any]) -> Adapter:
    return _ADAPTERS.get(str(launch.get("agent", "")), GENERIC)


def adapter_for_id(agent_id: str) -> Adapter:
    return _ADAPTERS.get(agent_id, GENERIC)


from . import claude as _claude  # noqa: E402,F401 — 登记各 agent 的适配器
