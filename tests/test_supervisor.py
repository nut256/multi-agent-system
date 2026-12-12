"""守护进程：按需拉起、不重复拉起、续跑、失败退避、暂停、超时、心跳。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_hub.board import Board, BoardError
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig, stop_running
from conftest import acp_calls, add_agents, mcp_arg


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub_dir = add_agents(tmp_path)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(calls))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    return hub_dir, None, calls


def make(hub, names=None, **cfg) -> Supervisor:
    return Supervisor(hub[0], names, SupervisorConfig(**cfg))


def calls_for(calls: Path, name: str) -> int:
    """假 ACP agent 以某个 agent 的身份运行了几轮。"""
    return sum(mcp_arg(r, "--name") == name for r in acp_calls(calls) if r.get("mcp"))


def wait_done(sup: Supervisor, name: str, now: float, timeout: float = 10) -> None:
    slot = sup.slots[name]
    end = time.monotonic() + timeout
    while slot.proc is not None and slot.proc.poll() is None and time.monotonic() < end:
        time.sleep(0.05)
    sup.tick(now)


def test_command_runs_the_configured_agent_over_acp_in_cycle_mode(hub):
    sup = make(hub)
    cmd = sup.command(sup.slots["worker"])
    assert cmd[1:4] == ["-P", "-m", "agent_hub.acp_runner"]  # 所有 agent 都经 ACP 运行；不从当前目录导入模块
    spec = json.loads(cmd[cmd.index("--spec") + 1])
    assert spec["agent"]["command"] == sup.slots["worker"].launch["command"]
    assert "check_inbox" in spec["prompt"] and spec["mcp"]["args"][-2:] == ["--mode", "cycle"]
    assert spec["session_meta"] == {} and "require_mode" not in spec  # 通用 agent 没有任何专属配置
    assert spec["cwd"].endswith("agents/worker")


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
    # 正常结束但目标还在待拆分（没有进展）：回收的同时开始续跑，有限续跑 2 轮，然后停下并通知人（#35 F04）
    wait_done(sup, "orchestrator", 2)
    assert calls_for(calls, "orchestrator") == 1
    for now in (3, 4):
        assert sup.slots["orchestrator"].proc is not None  # 续跑中
        wait_done(sup, "orchestrator", now)
    assert sup.slots["orchestrator"].proc is None
    assert board.list_runtime()["orchestrator"]["state"] == "idle"
    sup.tick(40)
    assert sup.slots["orchestrator"].proc is None
    assert calls_for(calls, "orchestrator") == 3
    assert any("G1 连续 3 轮都没有进展" in m["content"] for m in board.human_messages())
    assert "没有进展" in board.list_runtime()["orchestrator"]["detail"]
    board.post_message("human", "补充一点需求", recipient="orchestrator")
    sup.tick(50)  # 有新留言：再拉起
    assert sup.slots["orchestrator"].proc is not None
    wait_done(sup, "orchestrator", 51)
    assert calls_for(calls, "orchestrator") == 4


def test_failure_backoff_and_pause(hub, monkeypatch):
    hub_dir, _, calls = hub
    monkeypatch.setenv("FAKE_ACP_STOP", "refusal")  # 运行器以退出码 3 结束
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
    # agent 用公共键报告额度用完（任何 agent 都可以这样报告）
    monkeypatch.setenv("FAKE_ACP_RATE_LIMIT", str(int(time.time()) + 3600))
    monkeypatch.setenv("FAKE_ACP_LIMIT_KEY", "agent-hub/rateLimit")
    sup = make(hub, ["orchestrator"], max_failures=2)
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    for i in range(3):  # 远超 max_failures 次，也不会被暂停
        slot = sup.slots["orchestrator"]
        slot.next_allowed = 0
        board.conn.execute("UPDATE quotas SET blocked_until=NULL")  # 模拟额度已重置，下一轮才能启动
        sup.tick(i * 100)
        wait_done(sup, "orchestrator", i * 100 + 1)
        rt = board.list_runtime()["orchestrator"]
        assert rt["state"] == "rate_limited" and rt["failures"] == 0 and not slot.paused
        assert slot.next_allowed > i * 100 + 60  # 要等到重置时间之后
    notes = [m for m in board.human_messages() if "用量上限" in m["content"] or "额度已用完" in m["content"]]
    assert len(notes) == 1  # 只通知一次
    assert calls_for(calls, "orchestrator") == 3
    slot.next_allowed = 0  # 退避时间到了，但额度还没重置：仍然不启动（额度记在黑板上，重启守护进程也一样）
    sup.tick(1000)
    assert slot.proc is None and calls_for(calls, "orchestrator") == 3


def test_usage_limit_delay_parsing():
    """结构化标记对所有 agent 有效；输出文字只由声明了的适配器识别。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from agent_hub.adapters import GENERIC
    from agent_hub.adapters.claude import ClaudeAdapter
    from agent_hub.supervisor import LIMIT_FALLBACK_S, usage_limit_delay

    claude = ClaudeAdapter()
    tokyo = ZoneInfo("Asia/Tokyo")
    msg = "You've hit your 5-hour limit · resets 2:30am (Asia/Tokyo)"
    assert usage_limit_delay(msg, datetime(2026, 12, 1, 0, 30, tzinfo=tokyo), adapter=claude) == 2 * 3600 + 60
    assert usage_limit_delay(msg, datetime(2026, 12, 1, 3, 0, tzinfo=tokyo), adapter=claude) == (23 * 60 + 30) * 60 + 60
    assert usage_limit_delay("hit your weekly limit · resets 11pm (UTC)",
                             datetime(2026, 12, 1, 22, 0, tzinfo=ZoneInfo("UTC")), adapter=claude) == 3600 + 60
    assert usage_limit_delay("You've hit your limit", adapter=claude) == LIMIT_FALLBACK_S
    assert usage_limit_delay("Traceback: something broke", adapter=claude) is None
    assert usage_limit_delay(msg, adapter=GENERIC) is None and usage_limit_delay(msg) is None
    now = datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC"))
    assert usage_limit_delay(f"# agent-hub: usage-limit resets_at={int(now.timestamp()) + 600}", now) == 660
    assert usage_limit_delay("# agent-hub: usage-limit resets_at=", adapter=GENERIC) == LIMIT_FALLBACK_S


def test_timeout_kills_run(hub, monkeypatch):
    hub_dir, _, _ = hub
    monkeypatch.setenv("FAKE_ACP_SLEEP", "30")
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



def test_timed_out_process_that_cannot_be_ended_blocks_new_rounds(hub, monkeypatch):
    """超时后旧进程没能结束：保留句柄和 pid，退避期过了也不启动新一轮；旧进程退出后才收尾、照常调度（#44 评审）。"""
    import subprocess
    import sys

    import agent_hub.supervisor as supervisor

    hub_dir, _, _ = hub
    sup = make(hub, ["orchestrator"], run_timeout=5)
    board = Board(hub_dir / "board.db")
    board.create_goal("x")  # 有待办：没被挡住的话就会启动新一轮
    slot = sup.slots["orchestrator"]
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    slot.proc, slot.started_at = old, 0.0
    launches = []
    monkeypatch.setattr(supervisor.Supervisor, "_launch", lambda self, s, *a, **kw: launches.append(s.name))
    monkeypatch.setattr(supervisor, "request_stop", lambda proc: None)

    def stuck_kill_tree(proc):
        raise PermissionError(5, "拒绝访问")

    monkeypatch.setattr(supervisor, "kill_tree", stuck_kill_tree)
    real_terminate = supervisor.Supervisor._terminate
    monkeypatch.setattr(supervisor.Supervisor, "_terminate", lambda self, s, grace=0.2: real_terminate(self, s, grace))
    try:
        sup.tick(10)  # 超时：结束不了
        rt = board.list_runtime()["orchestrator"]
        assert slot.proc is old and old.poll() is None
        assert rt["state"] == "failed" and rt["pid"] == old.pid and "拒绝访问" in rt["detail"]
        sup.tick(1000)  # 早过了任何退避期：旧进程还活着，不启动新一轮
        assert launches == [] and slot.proc is old

        old.kill()
        old.wait(10)
        sup.tick(1001)  # 旧进程退出：按超时收尾
        assert slot.proc is None and slot.stuck is None
        assert board.list_runtime()["orchestrator"]["state"] == "backoff"
        sup.tick(5000)
        assert launches == ["orchestrator"]  # 之后照常调度
    finally:
        if old.poll() is None:
            old.kill()
            old.wait(10)
        board.close()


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
    assert any("T1 连续 3 轮都没有进展" in m["content"] for m in board.human_messages())


def test_worker_submits_then_reviewer_wakes(hub, monkeypatch):
    hub_dir, _, calls = hub
    sup = make(hub, ["worker", "reviewer"])
    board = Board(hub_dir / "board.db")
    g = board.create_goal("x")
    board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")
    board.approve_plan(g["id"])
    monkeypatch.setenv("FAKE_ACP_ACTION", "submit_first")
    sup.tick(0)
    monkeypatch.delenv("FAKE_ACP_ACTION")  # 只有这一轮 worker 带着动作启动
    assert sup.slots["reviewer"].proc is None and sup.slots["worker"].proc is not None
    wait_done(sup, "worker", 1)
    sup.tick(2)  # 任务已提交：reviewer 领取并启动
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


def test_no_agents_means_an_idle_supervisor(tmp_path, monkeypatch):
    """新项目没有接入任何 agent：守护进程不假定默认 agent，空转即可。"""
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    sup = Supervisor(tmp_path / ".agent-hub")
    assert sup.slots == {}
    sup.tick(0)
    sup.board.close()


def test_assigned_task_left_unstarted_is_resumed_then_reported(hub):
    """worker 正常结束却没有开始指派给它的任务：不能当成处理过，有限续跑后通知人（#35 F04）。"""
    hub_dir, _, calls = hub
    sup = make(hub, ["worker"], max_resume=1)
    board = Board(hub_dir / "board.db")
    g = board.create_goal("x")
    board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")
    board.approve_plan(g["id"])
    for i in range(3):
        sup.tick(i * 10)
        wait_done(sup, "worker", i * 10 + 1)
    assert calls_for(calls, "worker") == 2  # 第 1 轮因为新待办，第 2 轮续跑，之后不再拉起
    assert any("T1 连续 2 轮都没有进展" in m["content"] for m in board.human_messages())


def test_waiting_for_a_human_is_not_resumed(hub):
    """主 agent 已经提交拆分、等人审批：不是它能推进的事，不续跑。"""
    hub_dir, _, calls = hub
    sup = make(hub, ["orchestrator"])
    board = Board(hub_dir / "board.db")
    g = board.create_goal("x")
    board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")  # 等人审批
    sup.tick(0)
    for i in range(3):
        sup.tick(10 + i)
        if sup.slots["orchestrator"].proc is not None:
            wait_done(sup, "orchestrator", 10 + i)
    assert calls_for(calls, "orchestrator") <= 1  # 最多因为留言或事件看一次，不会反复拉起


def test_restart_does_not_relaunch_an_instance_whose_old_process_survives(hub, monkeypatch):
    """上一次的进程结束不了，守护进程关闭后重启（连续多次）：保留 pid，这个实例在旧进程退出前不启动新一轮（#44 评审）。"""
    import subprocess
    import sys
    import threading

    import agent_hub.supervisor as supervisor

    hub_dir, _, _ = hub
    board = Board(hub_dir / "board.db")
    board.create_goal("x")  # 主 agent 有待办
    first = make(hub, ["orchestrator"], run_timeout=5)
    slot = first.slots["orchestrator"]
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    slot.proc, slot.started_at = old, 0.0
    launches = []
    monkeypatch.setattr(supervisor.Supervisor, "_launch", lambda self, s, *a, **kw: launches.append(s.name))
    monkeypatch.setattr(supervisor, "request_stop", lambda proc: None)
    monkeypatch.setattr(supervisor, "kill_tree", lambda proc: (_ for _ in ()).throw(PermissionError(5, "拒绝访问")))
    real_terminate = supervisor.Supervisor._terminate
    monkeypatch.setattr(supervisor.Supervisor, "_terminate", lambda self, s, grace=0.2: real_terminate(self, s, grace))
    second = None
    th = None
    try:
        first.tick(10)  # 超时，结束不了
        first.shutdown()
        assert board.list_runtime()["orchestrator"]["pid"] == old.pid
        first.board.close()

        for _ in range(2):  # 旧进程一直活着，连续重启两次（#44 评审：第二次关闭曾清掉 pid）
            second = make(hub, ["orchestrator"], poll_interval=0.05)
            th = threading.Thread(target=second.run_forever, daemon=True)
            th.start()
            time.sleep(0.5)
            rt = board.list_runtime()["orchestrator"]
            assert launches == [] and rt["state"] == "failed" and rt["pid"] == old.pid  # 旧进程还活着：不启动
            second.stop()
            th.join(10)
            rt = board.list_runtime()["orchestrator"]
            assert rt["state"] == "failed" and rt["pid"] == old.pid  # 关闭时保留 pid
            second.board.close()

        second = make(hub, ["orchestrator"], poll_interval=0.05)
        th = threading.Thread(target=second.run_forever, daemon=True)
        th.start()
        old.kill()
        old.wait(10)
        end = time.monotonic() + 10
        while not launches and time.monotonic() < end:
            time.sleep(0.05)
        assert launches == ["orchestrator"]  # 旧进程退出后恢复调度
    finally:
        if second is not None:
            second.stop()
        if th is not None:
            th.join(10)
        if old.poll() is None:
            old.kill()
            old.wait(10)
        board.close()
