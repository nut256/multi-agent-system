"""守护进程：按需拉起、不重复拉起、续跑、失败退避、暂停、超时、心跳。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from agent_hub.board import Board, BoardError
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig, stop_running

FAKE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    wrapper = tmp_path / "claude-fake"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(calls))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    return tmp_path / ".agent-hub", wrapper, calls


def make(hub, names=None, **cfg) -> Supervisor:
    hub_dir, wrapper, _ = hub
    return Supervisor(hub_dir, names, SupervisorConfig(launcher="claude", claude_cmd=str(wrapper), **cfg))


def calls_for(calls: Path, name: str) -> int:
    """假 claude 被以某个 agent 的身份调用了几次。"""
    if not calls.exists():
        return 0
    count = 0
    for line in calls.read_text().splitlines():
        args = json.loads(line)["args"]
        mcp = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["agent-hub"]["args"]
        count += mcp[mcp.index("--name") + 1] == name
    return count


def wait_done(sup: Supervisor, name: str, now: float, timeout: float = 10) -> None:
    slot = sup.slots[name]
    end = time.monotonic() + timeout
    while slot.proc is not None and slot.proc.poll() is None and time.monotonic() < end:
        time.sleep(0.05)
    sup.tick(now)


def test_command_uses_cycle_mode_and_security_settings(hub):
    sup = make(hub)
    cmd = sup.command(sup.slots["worker"])
    assert cmd[1:3] == ["-p", cmd[2]] and "check_inbox" in cmd[2]
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--settings") + 1].endswith("claude/worker.json")
    mcp = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]["agent-hub"]["args"]
    assert mcp[-2:] == ["--mode", "cycle"]
    assert "--strict-mcp-config" in cmd


def test_launch_only_on_new_work(hub):
    hub_dir, _, calls = hub
    sup = make(hub, ["orchestrator"])
    sup.tick(0)
    assert sup.slots["orchestrator"].proc is None  # 没有待办，不拉起
    board = Board(hub_dir / "board.db")
    board.create_goal("新目标")
    sup.tick(1)
    assert sup.slots["orchestrator"].proc is not None
    assert board.list_runtime()["orchestrator"]["state"] == "running"
    wait_done(sup, "orchestrator", 2)
    assert calls_for(calls, "orchestrator") == 1
    assert board.list_runtime()["orchestrator"]["state"] == "idle"

    sup.tick(3)  # 目标还在待拆分，但这一轮已经看过了：不再拉起
    assert sup.slots["orchestrator"].proc is None
    board.post_message("human", "补充一点需求", recipient="orchestrator")
    sup.tick(4)  # 有新留言：再拉起
    assert sup.slots["orchestrator"].proc is not None
    wait_done(sup, "orchestrator", 5)
    assert calls_for(calls, "orchestrator") == 2


def test_failure_backoff_and_pause(hub, monkeypatch):
    hub_dir, _, calls = hub
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "3")
    sup = make(hub, ["orchestrator"], backoff_base=10, max_failures=2)
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    sup.tick(0)
    wait_done(sup, "orchestrator", 1)
    rt = board.list_runtime()["orchestrator"]
    assert rt["state"] == "backoff" and rt["failures"] == 1 and rt["last_exit_code"] == 3
    sup.tick(5)  # 还在退避期
    assert sup.slots["orchestrator"].proc is None
    sup.tick(12)  # 退避结束，重试
    assert sup.slots["orchestrator"].proc is not None
    wait_done(sup, "orchestrator", 13)
    rt = board.list_runtime()["orchestrator"]
    assert rt["state"] == "failed" and sup.slots["orchestrator"].paused
    assert any("连续失败 2 次" in m["content"] for m in board.human_messages())
    sup.tick(1000)
    assert sup.slots["orchestrator"].proc is None  # 暂停后不再拉起
    assert calls_for(calls, "orchestrator") == 2


def test_usage_limit_waits_for_reset_without_counting_failures(hub, monkeypatch):
    hub_dir, _, calls = hub
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    monkeypatch.setenv("FAKE_CLAUDE_OUTPUT", "You've hit your 5-hour limit · resets 2:30am (Asia/Tokyo)")
    sup = make(hub, ["orchestrator"], max_failures=2)
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    for i in range(3):  # 远超 max_failures 次，也不会被暂停
        slot = sup.slots["orchestrator"]
        slot.next_allowed = 0
        sup.tick(i * 100)
        wait_done(sup, "orchestrator", i * 100 + 1)
        rt = board.list_runtime()["orchestrator"]
        assert rt["state"] == "rate_limited" and rt["failures"] == 0 and not slot.paused
        assert slot.next_allowed > i * 100 + 60  # 要等到重置时间之后
    notes = [m for m in board.human_messages() if "用量上限" in m["content"]]
    assert len(notes) == 1  # 只通知一次
    assert calls_for(calls, "orchestrator") == 3


def test_usage_limit_delay_parsing():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from agent_hub.supervisor import LIMIT_FALLBACK_S, usage_limit_delay

    tokyo = ZoneInfo("Asia/Tokyo")
    msg = "You've hit your 5-hour limit · resets 2:30am (Asia/Tokyo)"
    assert usage_limit_delay(msg, datetime(2026, 12, 1, 0, 30, tzinfo=tokyo)) == 2 * 3600 + 60
    assert usage_limit_delay(msg, datetime(2026, 12, 1, 3, 0, tzinfo=tokyo)) == (23 * 60 + 30) * 60 + 60  # 已过，算明天
    assert usage_limit_delay("hit your weekly limit · resets 11pm (UTC)",
                             datetime(2026, 12, 1, 22, 0, tzinfo=ZoneInfo("UTC"))) == 3600 + 60
    assert usage_limit_delay("You've hit your limit") == LIMIT_FALLBACK_S
    assert usage_limit_delay("Traceback: something broke") is None


def test_timeout_kills_run(hub, monkeypatch):
    hub_dir, _, _ = hub
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "30")
    sup = make(hub, ["orchestrator"], run_timeout=5)
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    sup.tick(0)
    proc = sup.slots["orchestrator"].proc
    sup.tick(3)
    assert proc.poll() is None
    sup.tick(10)
    assert proc.poll() is not None
    rt = board.list_runtime()["orchestrator"]
    assert rt["state"] == "backoff" and "超过 5 秒" in rt["detail"]


def test_resume_unfinished_then_notify(hub):
    hub_dir, _, calls = hub
    sup = make(hub, ["worker"], max_resume=2)
    board = Board(hub_dir / "board.db")
    g = board.create_goal("x")
    t = board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")
    board.approve_plan(g["id"])
    board.start_task("worker", t["id"])  # 做到一半
    for i in range(4):
        sup.tick(i * 10)
        wait_done(sup, "worker", i * 10 + 1)
    # 第 1 轮因为新待办，第 2、3 轮续跑，之后不再拉起并通知人
    assert calls_for(calls, "worker") == 3
    assert any("连续 3 轮都没做完" in m["content"] for m in board.human_messages())


def test_worker_submits_then_reviewer_wakes(hub, monkeypatch):
    hub_dir, _, calls = hub
    sup = make(hub, ["worker", "reviewer"])
    board = Board(hub_dir / "board.db")
    g = board.create_goal("x")
    board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")
    board.approve_plan(g["id"])
    monkeypatch.setenv("FAKE_CLAUDE_ACTION", "submit_first")
    sup.tick(0)
    assert sup.slots["reviewer"].proc is None and sup.slots["worker"].proc is not None
    wait_done(sup, "worker", 1)
    monkeypatch.delenv("FAKE_CLAUDE_ACTION")
    sup.tick(2)  # 任务已提交：reviewer 有新待办
    assert sup.slots["reviewer"].proc is not None
    wait_done(sup, "reviewer", 3)
    assert calls_for(calls, "reviewer") == 1


def test_keeps_agents_online_and_unknown_agent(hub):
    hub_dir, _, _ = hub
    sup = make(hub)
    sup.tick(0)
    board = Board(hub_dir / "board.db")
    assert {a["name"] for a in board.list_agents() if a["online"]} == {"orchestrator", "worker", "reviewer"}
    assert all(r["supervised"] for r in board.list_runtime().values())
    with pytest.raises(BoardError, match="没有名为 ghost"):
        make(hub, ["ghost"])


def test_refuses_second_supervisor(hub):
    hub_dir, _, _ = hub
    (hub_dir / "supervisor.pid").write_text("1")  # pid 1 一定存活，模拟已有守护进程
    with pytest.raises(BoardError, match="已经有守护进程"):
        make(hub).run_forever()
    (hub_dir / "supervisor.pid").unlink()


def test_run_forever_writes_pidfile_and_stops_cleanly(hub):
    import threading

    hub_dir, _, _ = hub
    sup = make(hub, poll_interval=0.1)
    th = threading.Thread(target=sup.run_forever, daemon=True)  # 断言失败时也不会卡住 pytest
    th.start()
    pidfile = hub_dir / "supervisor.pid"
    try:
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        assert pidfile.read_text() == str(os.getpid())
    finally:
        sup.stop()
        th.join(5)
    assert not pidfile.exists()
    assert Board(hub_dir / "board.db").list_runtime()["worker"]["state"] == "stopped"
    assert stop_running(hub_dir) is None  # 没有在运行的守护进程
