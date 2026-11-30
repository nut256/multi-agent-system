from __future__ import annotations

from datetime import datetime, timedelta, timezone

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
