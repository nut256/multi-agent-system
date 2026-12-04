from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_hub.board import Board, BoardConfig


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def board(tmp_path, clock) -> Board:
    b = Board(tmp_path / "board.db", BoardConfig(), clock=clock)
    b.register_agent("boss", "orchestrator")
    b.register_agent("rev", "reviewer")
    b.register_agent("be", "worker", ["backend"])
    b.register_agent("fe", "worker", ["frontend"])
    yield b
    b.close()


def criteria_results(task: dict, passed: bool = True) -> list[dict]:
    return [{"criterion": c, "passed": passed, "evidence": "运行检查"} for c in task["acceptance_criteria"]]


FAKE_ACP = Path(__file__).with_name("fake_acp_agent.py")
FAKE_ACP_COMMAND = json.dumps([sys.executable, str(FAKE_ACP)])
TRIO = (("orchestrator", "orchestrator", ""), ("reviewer", "reviewer", ""), ("worker", "worker", "backend,frontend"))


FAKE_SRT = Path(__file__).with_name("fake_srt.py")


def add_agents(project: Path, agents=TRIO, agent: str | None = None, sandbox: bool = False,
               domains: str = "api.example.com") -> Path:
    """在已初始化的项目里接入 agent（默认三个角色各一个），都用假的 ACP agent 运行。

    agent：同时指定 agent 种类（例如 claude-acp，测试它的适配器）；不指定时为自定义命令。
    sandbox：在沙箱里运行（测试里配合 AGENT_HUB_SRT 指向假的 srt）；默认无沙箱，和沙箱无关的测试不依赖 srt。
    返回 .agent-hub 目录。
    """
    from agent_hub.cli import main

    hub = Path(project) / ".agent-hub"
    for name, role, types in agents:
        argv = ["--db", str(hub / "board.db"), "add-agent", name, "--role", role, "--command", FAKE_ACP_COMMAND]
        argv += ["--types", types] if types else []
        argv += ["--agent", agent] if agent else []
        argv += ["--domains", domains] if sandbox else ["--no-sandbox"]
        main(argv)
    return hub


def acp_calls(log: Path) -> list[dict]:
    """假 ACP agent 记下的每次会话。"""
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def mcp_arg(record: dict, flag: str) -> str:
    args = record["mcp"][0]["args"]
    return args[args.index(flag) + 1]
