"""各角色的工作说明，作为 MCP 服务的 instructions 发给接入的 agent。"""

from __future__ import annotations

from importlib.resources import files

from ..models import Role

# 两种运行方式的工作循环写法：
# loop：人手动启动的长期会话，用 wait_for_work 一直等待；
# cycle：守护进程按需拉起的单轮会话，处理完当前待办就结束。
MODES = {
    "loop": {
        "wait_step": "调用 `wait_for_work`。它会在有事要处理时返回，或超时返回空结果。超时就再调用一次。",
        "loop_back": "回到第 1 步。",
    },
    "cycle": {
        "wait_step": "调用 `check_inbox` 查看待办（你是被守护进程按需拉起的，本轮只处理当前的待办）。"
                      "`has_work` 为 false 时直接结束本轮，**不要调用 `wait_for_work`，也不要等待**。",
        "loop_back": "回到第 1 步，直到 `check_inbox` 返回 `has_work` 为 false，然后结束本轮。"
                     "**不要留下做到一半的任务**：开始了的任务要在本轮提交（或说明原因后留言）。",
    },
}
MODES["review"] = MODES["cycle"]  # reviewer 绑定一次验收运行；它的说明不使用这两个占位符


def role_instructions(role: Role | str, name: str, types: list[str] | None = None, mode: str = "loop") -> str:
    text = files(__package__).joinpath(f"{Role(role).value}.md").read_text(encoding="utf-8")
    values = {"name": name, "types": ", ".join(types or []) or "（未声明）", **MODES[mode]}
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text
