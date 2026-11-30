"""各角色的工作说明，作为 MCP 服务的 instructions 发给接入的 agent。"""

from __future__ import annotations

from importlib.resources import files

from ..models import Role


def role_instructions(role: Role | str, name: str, types: list[str] | None = None) -> str:
    text = files(__package__).joinpath(f"{Role(role).value}.md").read_text(encoding="utf-8")
    return text.replace("{name}", name).replace("{types}", ", ".join(types or []) or "（未声明）")
