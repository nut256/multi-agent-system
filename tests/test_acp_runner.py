"""ACP 运行器的协议行为，以及守护进程通过 ACP 托管带适配器的 agent（这里用 Claude Code 的适配器）。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_hub.board import Board
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig, usage_limit_delay
from conftest import FAKE_ACP_COMMAND, add_agents

FAKE = Path(__file__).with_name("fake_acp_agent.py")
SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture
def acp_env(tmp_path, monkeypatch):
    log = tmp_path / "acp.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("PYTHONPATH", SRC)
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_") and k != "FAKE_ACP_LOG"]:
        monkeypatch.delenv(key)
    return tmp_path, log


def records(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def spec(tmp_path: Path, **extra) -> dict:
    return {
        "agent": {"command": [sys.executable, str(FAKE)], "env": {"CLAUDE_CODE_EXECUTABLE": "/opt/claude"}},
        "cwd": str(tmp_path),
        "prompt": "处理一轮",
        "mcp": {"name": "agent-hub", "command": sys.executable, "args": ["-m", "agent_hub.server", "--db", "x.db"]},
        "session_meta": {"claudeCode": {"options": {"settings": "/s.json", "allowDangerouslySkipPermissions": False}}},
        "require_mode": "default",
        "rate_limit_meta_key": "_claude/rateLimit",  # 由适配器提供；运行器本身不认识任何 agent
        **extra,
    }


def run_runner(s: dict, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(s)],
                          capture_output=True, text=True, timeout=timeout)


# ----------------------------------------------------------------------
# 运行器
# ----------------------------------------------------------------------


def test_agent_does_not_inherit_pythonsafepath(acp_env):
    """守护进程用 safe_python_env 启动运行器（带 PYTHONSAFEPATH=1）；这个变量不能传给 agent，
    否则 agent 在项目里跑的 python -m pytest 找不到当前目录下的模块（v0.3.0 真机验证发现）。"""
    from agent_hub.compat import safe_python_env

    tmp_path, log = acp_env
    r = subprocess.run([sys.executable, "-P", "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec(tmp_path))],
                       capture_output=True, text=True, timeout=30, env=safe_python_env())
    assert r.returncode == 0, r.stdout + r.stderr
    assert records(log)[-1]["env_safepath"] is None
    # 启动配置里明确设置的保留
    s = spec(tmp_path)
    s["agent"]["env"]["PYTHONSAFEPATH"] = "1"
    r = subprocess.run([sys.executable, "-P", "-m", "agent_hub.acp_runner", "--spec", json.dumps(s)],
                       capture_output=True, text=True, timeout=30, env=safe_python_env())
    assert r.returncode == 0, r.stdout + r.stderr
    assert records(log)[-1]["env_safepath"] == "1"


@pytest.mark.skipif(sys.platform == "win32", reason="原生 Windows 上没有沙箱启动器")
def test_sandboxed_agent_does_not_inherit_pythonsafepath(acp_env):
    """在沙箱里运行时也一样：运行器为沙箱启动器清理环境后，PYTHONSAFEPATH 不能经启动器和 srt 传给 agent。"""
    from agent_hub.compat import safe_python_env

    tmp_path, log = acp_env
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"network": {"allowedDomains": [], "deniedDomains": []},
                                    "filesystem": {"denyRead": [], "allowWrite": [], "denyWrite": []}}), encoding="utf-8")
    fake_srt = [sys.executable, str(Path(__file__).with_name("fake_srt.py"))]
    # 未设置、显式空串、显式 "1"：沙箱路径和无沙箱路径要一致（#45 评审：空串曾在沙箱路径上变成 "1"）
    for configured, expected in ((None, None), ("", ""), ("1", "1")):
        for sandbox in (None, {"settings": str(settings), "srt": fake_srt, "tmp": str(tmp_path)}):
            s = spec(tmp_path, **({"sandbox": sandbox} if sandbox else {}))
            if configured is not None:
                s["agent"]["env"]["PYTHONSAFEPATH"] = configured
            r = subprocess.run([sys.executable, "-P", "-m", "agent_hub.acp_runner", "--spec", json.dumps(s)],
                               capture_output=True, text=True, timeout=60, env=safe_python_env())
            assert r.returncode == 0, r.stdout + r.stderr
            assert records(log)[-1]["env_safepath"] == expected, (configured, bool(sandbox))


def test_runner_passes_session_setup_and_logs_the_turn(acp_env):
    tmp_path, log = acp_env
    r = run_runner(spec(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "假 ACP agent 完成了这一轮" in r.stdout and "本轮结束（end_turn）" in r.stdout
    rec = records(log)[-1]
    assert rec["cwd"] == str(tmp_path) and rec["process_cwd"] == str(tmp_path)
    assert rec["mcp"][0]["name"] == "agent-hub" and rec["mcp"][0]["args"][-1] == "x.db"
    assert rec["meta"]["claudeCode"]["options"] == {"settings": "/s.json", "allowDangerouslySkipPermissions": False}
    assert rec["env_claude"] == "/opt/claude"
    caps = rec["client_capabilities"]  # 不提供终端和文件能力：agent 用自己的工具，Bash 留在它自己的沙箱里
    assert caps["terminal"] is False
    assert caps["fs"]["readTextFile"] is False and caps["fs"]["writeTextFile"] is False
    assert "set_mode" not in rec


def test_runner_forces_required_permission_mode(acp_env, monkeypatch):
    tmp_path, log = acp_env
    monkeypatch.setenv("FAKE_ACP_MODE", "auto")
    r = run_runner(spec(tmp_path))
    assert r.returncode == 0 and records(log)[-1]["set_mode"] == "default"
    assert "权限模式 auto → default" in r.stdout


def test_runner_rejects_every_permission_request(acp_env, monkeypatch):
    tmp_path, log = acp_env
    monkeypatch.setenv("FAKE_ACP_ASK", "1")
    r = run_runner(spec(tmp_path))
    assert r.returncode == 0
    answer = records(log)[-1]["permission_answer"]
    assert answer["outcome"] == "selected" and answer["optionId"] == "no"  # 选“拒绝”，不是“允许”
    assert "[拒绝授权] rm -rf /" in r.stdout


@pytest.mark.parametrize("stop, code", [("refusal", 3), ("max_tokens", 3), ("max_turn_requests", 3)])
def test_runner_maps_abnormal_stop_reasons_to_failure(acp_env, monkeypatch, stop, code):
    tmp_path, _ = acp_env
    monkeypatch.setenv("FAKE_ACP_STOP", stop)
    r = run_runner(spec(tmp_path))
    assert r.returncode == code and f"本轮结束（{stop}" in r.stdout


@pytest.mark.parametrize("env", ["FAKE_ACP_AUTH", "FAKE_ACP_AUTH_MIDTURN"])
def test_runner_reports_missing_login(acp_env, monkeypatch, env):
    """新建会话时未登录，或本轮进行中登录失效，都标记为“需要登录”。"""
    tmp_path, _ = acp_env
    monkeypatch.setenv(env, "1")
    r = run_runner(spec(tmp_path))
    assert r.returncode == 2 and "未登录" in r.stdout and "# agent-hub: auth-required" in r.stdout


def test_runner_reads_usage_limit_from_structured_error(acp_env, monkeypatch):
    """额度在首条用量通知之前用完时，适配器以错误结束本轮，限额信息在错误的 data 里（#18）。"""
    tmp_path, _ = acp_env
    resets = int(time.time()) + 3600
    monkeypatch.setenv("FAKE_ACP_LIMIT_ERROR", str(resets))
    r = run_runner(spec(tmp_path))
    assert r.returncode == 1 and f"usage-limit resets_at={resets}" in r.stdout
    assert 3600 <= usage_limit_delay(r.stdout) <= 3600 + 61
    monkeypatch.setenv("FAKE_ACP_LIMIT_ERROR", "")  # 没有重置时间：按默认时间等待
    r = run_runner(spec(tmp_path))
    assert r.returncode == 1 and "usage-limit resets_at=" in r.stdout
    assert usage_limit_delay(r.stdout) == 1800


def test_runner_other_structured_errors_still_fail(acp_env, monkeypatch):
    tmp_path, _ = acp_env
    monkeypatch.setenv("FAKE_ACP_OTHER_ERROR", "1")
    r = run_runner(spec(tmp_path))
    assert r.returncode == 1 and "ACP 运行失败" in r.stdout
    assert "usage-limit" not in r.stdout and usage_limit_delay(r.stdout) is None


def test_runner_marks_usage_limit_for_supervisor(acp_env, monkeypatch):
    tmp_path, _ = acp_env
    resets = int(time.time()) + 3600
    monkeypatch.setenv("FAKE_ACP_RATE_LIMIT", str(resets))
    r = run_runner(spec(tmp_path))
    assert r.returncode == 1 and f"usage-limit resets_at={resets}" in r.stdout
    delay = usage_limit_delay(r.stdout)
    assert delay is not None and 3600 <= delay <= 3600 + 61


def test_runner_cancels_turn_on_sigterm(acp_env, monkeypatch):
    tmp_path, log = acp_env
    monkeypatch.setenv("FAKE_ACP_SLEEP", "30")
    proc = subprocess.Popen([sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec(tmp_path))],
                            stdout=subprocess.PIPE, text=True)
    time.sleep(2)  # 等会话建立、进入 prompt
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=15)
    assert proc.returncode == 130 and "取消本轮" in out
    assert records(log)[-1]["cancel_received"] is True


def test_runner_fails_cleanly_when_agent_crashes_or_is_missing(acp_env, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_ACP_CRASH", "1")
    r = run_runner(spec(tmp_path))
    assert r.returncode == 1 and "ACP 运行失败" in r.stdout
    r = run_runner(spec(tmp_path, agent={"command": [str(tmp_path / "没有这个命令")], "env": {}}))
    assert r.returncode == 1 and "找不到 ACP agent 的启动命令" in r.stdout


# ----------------------------------------------------------------------
# 守护进程
# ----------------------------------------------------------------------

@pytest.fixture
def hub(acp_env, monkeypatch):
    """三个实例都声明为 Claude Code（--agent claude-acp），启动命令换成假的 ACP agent：测试适配器的那部分配置。"""
    tmp_path, log = acp_env
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_HUB_CLAUDE", "/opt/claude")
    cli_main(["init"])
    return add_agents(tmp_path, agent="claude-acp"), log


def make(hub, names=None, **cfg) -> Supervisor:
    hub_dir, _ = hub
    return Supervisor(hub_dir, names, SupervisorConfig(**cfg))


def wait_done(sup: Supervisor, name: str, now: float, timeout: float = 20) -> None:
    slot = sup.slots[name]
    end = time.monotonic() + timeout
    while slot.proc is not None and slot.proc.poll() is None and time.monotonic() < end:
        time.sleep(0.05)
    sup.tick(now)


def new_task(board: Board) -> int:
    g = board.create_goal("x")
    t = board.create_task("orchestrator", g["id"], "t", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(g["id"], "orchestrator")
    board.approve_plan(g["id"])
    return t["id"]


def test_launch_config_is_written_as_given(hub):
    """实例的启动命令就是接入时给的命令，守护进程没有全局的默认 agent 或默认命令。"""
    hub_dir, _ = hub
    launch = json.loads((hub_dir / "launch" / "worker.json").read_text(encoding="utf-8"))
    assert launch["agent"] == "claude-acp" and launch["command"] == json.loads(FAKE_ACP_COMMAND)
    assert launch["sandbox"] is False and launch["allowed_domains"] == []  # 这里用 --no-sandbox 接入，测适配器本身


def test_acp_command_carries_security_settings(hub):
    hub_dir, _ = hub
    sup = make(hub)
    cmd = sup.command(sup.slots["worker"])
    assert cmd[1:4] == ["-P", "-m", "agent_hub.acp_runner"]
    s = json.loads(cmd[cmd.index("--spec") + 1])
    assert s["cwd"].endswith(".worktrees/agents/worker") and "check_inbox" in s["prompt"]
    assert s["mcp"]["args"][-2:] == ["--mode", "cycle"]
    opts = s["session_meta"]["claudeCode"]["options"]
    assert "settings" not in opts  # 不再生成 Claude Code 自己的 settings（沙箱由 agent-hub 统一提供）
    assert opts["allowDangerouslySkipPermissions"] is False and "strict-mcp-config" in opts["extraArgs"]
    assert s["require_mode"] == "default" and s["rate_limit_meta_key"] == "_claude/rateLimit"
    assert s["agent"]["env"]["CLAUDE_CODE_EXECUTABLE"] == "/opt/claude"
    orch = json.loads(sup.command(sup.slots["orchestrator"])[-1])
    assert orch["cwd"] == str(hub_dir.parent.resolve())


def test_supervisor_runs_worker_then_reviewer_over_acp(hub, monkeypatch):
    hub_dir, log = hub
    sup = make(hub, ["worker", "reviewer"])
    board = Board(hub_dir / "board.db")
    new_task(board)
    monkeypatch.setenv("FAKE_ACP_ACTION", "submit_first")
    sup.tick(0)
    sup.slots["worker"].proc.wait(timeout=20)
    monkeypatch.delenv("FAKE_ACP_ACTION")  # 只让 worker 提交；reviewer 在下一次 tick 才启动
    sup.tick(1)  # 回收 worker；版本已发布：守护进程先领取，再通过 ACP 启动 reviewer
    assert board.list_runtime()["worker"]["state"] == "idle"
    run = sup.slots["reviewer"].run
    assert run is not None
    wait_done(sup, "reviewer", 3)
    rev = [r for r in records(log) if r["mcp"][0]["args"][r["mcp"][0]["args"].index("--name") + 1] == "reviewer"][-1]
    args = rev["mcp"][0]["args"]
    assert args[args.index("--mode") + 1] == "review" and args[args.index("--run-id") + 1] == str(run["run_id"])
    assert rev["cwd"] == run["run_dir"]  # 会话在本次验收运行的目录里
    # 没有提交验收结果就结束：撤销领取，版本退回队列
    assert board.get_run(run["run_id"])["status"] == "abandoned"
    assert board.get_submission(run["submission"]["id"])["status"] == "queued"
    log_text = Path(board.list_runtime()["worker"]["last_log"]).read_text()
    assert "假 ACP agent 完成了这一轮" in log_text  # agent 的过程写进日志，agent-hub logs 照常可用


def test_supervisor_acp_timeout_and_usage_limit(hub, monkeypatch):
    hub_dir, _ = hub
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    monkeypatch.setenv("FAKE_ACP_SLEEP", "30")
    sup = make(hub, ["orchestrator"], run_timeout=5)
    sup.tick(0)
    proc = sup.slots["orchestrator"].proc
    time.sleep(1.5)
    sup.tick(10)  # 超时：先只通知运行器，由它发送 session/cancel，之后再清理整组进程（#17）
    assert proc.poll() is not None
    rt = board.list_runtime()["orchestrator"]
    assert rt["state"] == "backoff" and "超过 5 秒" in rt["detail"]
    assert records(hub[1])[-1].get("cancel_received") is True  # agent 收到取消请求时仍然存活

    monkeypatch.delenv("FAKE_ACP_SLEEP")
    monkeypatch.setenv("FAKE_ACP_RATE_LIMIT", str(int(time.time()) + 7200))
    slot = sup.slots["orchestrator"]
    slot.next_allowed = 0
    board.post_message("human", "再看看", recipient="orchestrator")
    sup.tick(100)
    wait_done(sup, "orchestrator", 101)
    rt = board.list_runtime()["orchestrator"]
    assert rt["state"] == "rate_limited" and rt["failures"] == 1  # 用量上限不计入失败次数（沿用超时那次的 1）
    assert slot.next_allowed > 101 + 7000


def test_supervisor_waits_for_login_without_counting_failures(hub, monkeypatch):
    hub_dir, _ = hub
    board = Board(hub_dir / "board.db")
    board.create_goal("x")
    monkeypatch.setenv("FAKE_ACP_AUTH_MIDTURN", "1")
    sup = make(hub, ["orchestrator"], max_failures=2)
    slot = sup.slots["orchestrator"]
    for i in range(3):  # 远超 max_failures 次，也不会被暂停
        slot.next_allowed = 0
        board.post_message("human", f"第 {i} 次", recipient="orchestrator")
        sup.tick(i * 1000)
        wait_done(sup, "orchestrator", i * 1000 + 1)
        rt = board.list_runtime()["orchestrator"]
        assert rt["state"] == "auth_required" and rt["failures"] == 0 and not slot.paused
        assert slot.next_allowed == i * 1000 + 1 + 300  # 每 5 分钟重试
    notes = [m for m in board.human_messages() if "未登录或登录已失效" in m["content"]]
    assert len(notes) == 1  # 只通知一次

    monkeypatch.delenv("FAKE_ACP_AUTH_MIDTURN")  # 登录后：自动继续
    sup.tick(5000)
    wait_done(sup, "orchestrator", 5001)
    # 登录后这一轮正常完成；目标还在待拆分，所以会接着续跑（#35 F04），但不再是“等待登录”
    assert board.list_runtime()["orchestrator"]["state"] in ("idle", "running") and not slot.auth_notified
    assert slot.failures == 0
