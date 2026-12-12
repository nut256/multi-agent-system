"""实例的选择、依赖、前台启动和限额格式（跨平台，Windows CI 也会运行）。核心不假定任何默认 agent（#30）。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_hub import cli, compat
from agent_hub.acp_agents import read_launch, split_command
from agent_hub.acp_runner import RunnerClient, _normalize_limit
from agent_hub.board import Board
from agent_hub.models import Role
from agent_hub.runtime import AgentRuntime
from agent_hub.supervisor import Supervisor, usage_limit_delay
from conftest import FAKE_ACP_COMMAND, add_agents

FAKE = Path(__file__).with_name("fake_acp_agent.py")


def ctx(runtime: AgentRuntime, hub: Path, name: str = "worker", role: Role = Role.WORKER, run_id: int | None = None):
    return runtime.context(hub, name, role, hub.parent, run_id)


@pytest.fixture
def generic_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PYTHONPATH", str(FAKE.resolve().parents[1] / "src"))
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", str(tmp_path / "must-not-read.json"))
    cli.main(["init"])
    return add_agents(tmp_path, agent="offline-agent")


def test_init_creates_no_agents_and_offline_agents_need_no_registry(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", str(tmp_path / "must-not-read.json"))
    cli.main(["init"])
    hub = tmp_path / ".agent-hub"
    assert cli.configured_agents(hub) == [] and not (hub / "launch").exists()  # 不预设任何 agent
    assert "还没有接入 agent" in capsys.readouterr().out
    add_agents(tmp_path, agent="offline-agent")  # 自定义命令：不读清单
    for name, _ in cli.configured_agents(hub):
        launch = read_launch(hub, name)
        assert launch["agent"] == "offline-agent" and launch["sandbox"] is False and "profile" not in launch
    cli.main(["policy", "apply"])
    cli.main(["init"])  # 重复初始化保留已接入的 agent
    assert all(read_launch(hub, n)["agent"] == "offline-agent" for n, _ in cli.configured_agents(hub))
    assert not (hub / "claude").exists()  # 没有任何 agent 专属的文件


def test_custom_command_runs_in_the_sandbox_unless_told_otherwise(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    cli.main(["add-agent", "w", "--role", "worker", "--types", "backend", "--command", FAKE_ACP_COMMAND])
    assert read_launch(tmp_path / ".agent-hub", "w")["sandbox"] is True
    cli.main(["add-agent", "w", "--role", "worker", "--types", "backend", "--command", FAKE_ACP_COMMAND, "--no-sandbox"])
    assert read_launch(tmp_path / ".agent-hub", "w")["sandbox"] is False
    with pytest.raises(SystemExit, match="--agent"):  # 没有默认 agent
        cli.main(["add-agent", "w", "--role", "worker", "--types", "backend"])


def test_generic_platform_does_not_require_claude_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    assert compat.platform_problems(tmp_path, require_sandbox=False)[0] is None
    assert compat.platform_problems(tmp_path)[0] is not None
    monkeypatch.setattr(compat, "IS_WINDOWS", False)
    version = tmp_path / "version"
    version.write_text("Linux version Microsoft WSL1")
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    assert compat.platform_problems(tmp_path, version, require_sandbox=False)[0] is None
    assert compat.platform_problems(tmp_path, version)[0] is not None


def test_up_checks_selected_instances_only(generic_project, monkeypatch):
    hub = generic_project
    cli.main(["add-agent", "lead2", "--role", "orchestrator", "--agent", "claude-acp", "--command", FAKE_ACP_COMMAND])
    calls = []
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: calls.append(kw) or (None, []))
    monkeypatch.setattr(Supervisor, "run_forever", lambda self: None)
    cli.main(["up", "worker"])
    assert calls == [{"require_sandbox": False}]  # 未选中的实例（需要沙箱的那个）不参与平台检查
    calls.clear()
    monkeypatch.setenv("AGENT_HUB_CLAUDE", sys.executable)
    monkeypatch.setenv("AGENT_HUB_SRT", json.dumps([sys.executable, str(Path(__file__).with_name("fake_srt.py"))]))
    cli.main(["up", "lead2"])
    assert calls == [{}]  # 需要沙箱：按完整规则检查平台
    assert read_launch(hub, "lead2")["agent"] == "claude-acp"


def test_generic_start_prints_acp_spec_without_claude_metadata(generic_project, capsys):
    capsys.readouterr()
    cli.main(["start", "worker", "--prompt", "custom prompt", "--print"])
    output = capsys.readouterr().out
    assert "agent_hub.acp_runner" in output and "custom prompt" in output
    assert "claudeCode" not in output and "CLAUDE_CODE_EXECUTABLE" not in output


def test_generic_start_executes_foreground_turn(generic_project, monkeypatch):
    log = generic_project.parent / "acp.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: (None, []))
    cli.main(["start", "worker", "--prompt", "foreground test"])
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert record["prompt"].startswith("foreground test") and record["meta"] == {}
    assert "## 运行环境" in record["prompt"] and "没有在 agent-hub 的沙箱里运行" in record["prompt"]  # 按本轮实际配置说明
    assert "--mode" in record["mcp"][0]["args"]
    assert not (generic_project / "claude").exists()


def test_doctor_probes_configured_generic_agents(generic_project, monkeypatch, capsys):

    probed = []
    monkeypatch.setattr("agent_hub.auth.login_status",
                        lambda rt, ctx, **k: probed.append((rt.agent_command(), rt.agent_env(ctx), rt.session_meta(ctx)))
                        or {"state": "authenticated", "accounts": [], "methods": []})
    cli.main(["doctor", str(generic_project.parent), "--check"])
    assert len(probed) == 3
    assert all(args[0] == [sys.executable, str(FAKE)] and args[1] == {} and args[2] == {} for args in probed)
    assert "环境检查通过" in capsys.readouterr().out


def test_doctor_reports_missing_generic_command(generic_project, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda exe: None if exe == "missing-agent" else sys.executable)
    launch = generic_project / "launch" / "worker.json"
    data = json.loads(launch.read_text(encoding="utf-8"))
    data["command"] = ["missing-agent"]
    launch.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit, match="worker 启动命令"):
        cli.main(["doctor", str(generic_project.parent)])


def test_runtime_keeps_vendor_extensions_out_of_generic_spec(generic_project):
    sup = Supervisor(generic_project, ["worker"])
    spec = json.loads(sup.command(sup.slots["worker"])[-1])
    assert spec["session_meta"] == {} and "require_mode" not in spec
    assert "rate_limit_meta_key" not in spec and spec["agent"]["env"] == {}
    launch = read_launch(generic_project, "worker")
    launch.update(session_meta={"vendor": {"feature": True}}, require_mode="safe", rate_limit_meta_key="vendor/limit")
    runtime = AgentRuntime(launch)
    spec = runtime.spec(ctx(runtime, generic_project), {"command": "python", "args": []}, "")
    assert spec["session_meta"] == launch["session_meta"]
    assert spec["require_mode"] == "safe" and spec["rate_limit_meta_key"] == "vendor/limit"
    sup.board.close()


def test_generic_review_has_no_claude_settings(generic_project):
    runtime = AgentRuntime(read_launch(generic_project, "reviewer"))
    run_ctx = ctx(runtime, generic_project, "reviewer", Role.REVIEWER, run_id=1)
    runtime.prepare(run_ctx)
    command = runtime.command(run_ctx, {"command": "python", "args": []}, "review")
    spec = json.loads(command[-1])
    assert "claudeCode" not in spec["session_meta"]
    assert not (generic_project / "claude").exists()


def test_public_and_configured_rate_limit_notifications():
    def update(meta):
        return SimpleNamespace(session_update="usage_update", field_meta=meta)

    client = RunnerClient()
    asyncio.run(client.session_update("s", update({"_claude/rateLimit": {"status": "rejected"}})))
    assert client.rate_limit is None
    asyncio.run(client.session_update("s", update({"agent-hub/rateLimit": {"status": "rejected", "resetsAt": 123}})))
    assert client.rate_limit["resetsAt"] == 123
    client = RunnerClient("vendor/limit")
    asyncio.run(client.session_update("s", update({"vendor/limit": {"status": "rejected", "resets_at": 456}})))
    assert client.rate_limit["resetsAt"] == 456


def test_generic_does_not_parse_claude_prose_as_a_limit(monkeypatch):
    from agent_hub.adapters import GENERIC

    assert usage_limit_delay("You've hit your limit", adapter=GENERIC) is None
    assert usage_limit_delay("# agent-hub: usage-limit resets_at=", adapter=GENERIC) == 1800
    monkeypatch.setattr("agent_hub.acp_runner.time.time", lambda: 100)
    assert _normalize_limit({"retry_after": 30})["resetsAt"] == 130


def test_command_arrays_preserve_windows_paths():
    cmd = [r"C:\Program Files\Agent\agent.exe", "--acp"]
    assert split_command(json.dumps(cmd)) == cmd
    for invalid in ("[]", '[1]', ''):
        with pytest.raises(ValueError):
            split_command(invalid)


def test_runner_requires_declared_permission_mode(generic_project, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_MODE", "none")
    runtime = AgentRuntime(read_launch(generic_project, "worker"))
    spec = runtime.spec(ctx(runtime, generic_project), {"command": sys.executable, "args": []}, "must not run")
    spec["require_mode"] = "safe"
    result = subprocess.run([sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec)],
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 1 and "没有声明权限模式" in result.stdout


def test_runner_handles_public_limit_for_generic_agent(generic_project, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_RATE_LIMIT", "2000000000")
    monkeypatch.setenv("FAKE_ACP_LIMIT_KEY", "agent-hub/rateLimit")
    runtime = AgentRuntime(read_launch(generic_project, "worker"))
    command = runtime.command(ctx(runtime, generic_project), {"command": sys.executable, "args": []}, "limit test")
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 1 and "usage-limit resets_at=2000000000" in result.stdout


def test_foreground_generic_review_claims_and_returns_unfinished_submission(generic_project, monkeypatch):
    board = Board(generic_project / "board.db")
    goal = board.create_goal("review test")
    task = board.create_task("orchestrator", goal["id"], "task", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(goal["id"], "orchestrator")
    board.approve_plan(goal["id"])
    board.start_task("worker", task["id"])
    board.submit_task("worker", task["id"], "review me")
    log = generic_project.parent / "review.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    close = Supervisor._close_run

    def finish_one(self, *args, **kwargs):
        close(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(Supervisor, "_close_run", finish_one)
    cli.main(["start", "reviewer"])  # main 正常处理 Ctrl-C，领取仍必须回收
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    args = record["mcp"][0]["args"]
    assert args[args.index("--mode") + 1] == "review" and "--run-token" in args
    assert record["meta"] == {} and "claudeCode" not in record
    assert board.running_review_runs("reviewer") == []
    assert board.list_queue()[0]["status"] == "queued"
    assert not (generic_project / "claude").exists()
    board.close()


def test_doctor_accepts_absolute_generic_launcher_without_bare_npx(generic_project, monkeypatch):
    executable = str(generic_project.parent / "tools" / "npx.cmd")
    for name, _ in cli.configured_agents(generic_project):
        path = generic_project / "launch" / f"{name}.json"
        launch = json.loads(path.read_text(encoding="utf-8"))
        launch["command"] = [executable, "agent-package"]
        path.write_text(json.dumps(launch), encoding="utf-8")
    monkeypatch.setattr(cli.shutil, "which", lambda exe: exe if exe in ("git", executable) else None)
    cli.main(["doctor", str(generic_project.parent)])


def test_legacy_project_gets_explicit_launch_configs(tmp_path, monkeypatch, capsys):
    """旧项目没有启动配置的实例（当时默认是 Claude Code）：第一次运行命令时补写明确的配置，之后只按配置运行。"""
    from agent_hub.adapters.claude import CLAUDE_ACP_PACKAGE

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    hub = tmp_path / ".agent-hub"
    cli.write_mcp_config(hub, "old-worker", Role.WORKER, ["backend"])  # 旧版本只写 MCP 配置
    Board(hub / "board.db").register_agent("old-worker", "worker", ["backend"])
    capsys.readouterr()
    cli.main(["agents"])
    captured = capsys.readouterr()
    assert "补写启动配置" in captured.err and "old-worker" in captured.err
    launch = read_launch(hub, "old-worker")
    assert launch["agent"] == "claude-acp" and launch["command"][-1] == CLAUDE_ACP_PACKAGE
    cli.main(["agents"])
    assert "补写" not in capsys.readouterr().err  # 只补写一次


def test_removed_settings_are_reported(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_HUB_LAUNCHER", "claude")
    monkeypatch.setenv("AGENT_HUB_ACP_AGENT", "/opt/x")
    cli.main(["init"])
    err = capsys.readouterr().err
    assert "AGENT_HUB_LAUNCHER 已不再使用" in err and "AGENT_HUB_ACP_AGENT 已不再使用" in err


@pytest.mark.skipif(compat.IS_WINDOWS, reason="POSIX 信号")
def test_foreground_review_returns_claim_when_terminated(generic_project, monkeypatch):
    """前台验收被 kill / timeout（SIGTERM）结束时，和 Ctrl-C 一样退回领取，不留下“验收中”的版本。"""
    import signal
    import time

    board = Board(generic_project / "board.db")
    goal = board.create_goal("review test")
    task = board.create_task("orchestrator", goal["id"], "task", "backend", "", ["ok"], assignee="worker")
    board.submit_plan(goal["id"], "orchestrator")
    board.approve_plan(goal["id"])
    board.start_task("worker", task["id"])
    board.submit_task("worker", task["id"], "review me")
    monkeypatch.setenv("FAKE_ACP_SLEEP", "60")
    proc = subprocess.Popen([sys.executable, "-c", "from agent_hub.cli import main; main(['start', 'reviewer'])"],
                            cwd=generic_project.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if board.running_review_runs("reviewer"):
                break
            time.sleep(0.05)
        assert board.running_review_runs("reviewer")
        time.sleep(1)  # 等会话进入 prompt
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert board.running_review_runs("reviewer") == [] and board.list_queue()[0]["status"] == "queued"
    board.close()


def test_foreground_cancel_does_not_hang_when_the_process_cannot_be_ended(generic_project, monkeypatch, capsys):
    """前台运行按 Ctrl-C 后进程结束不了（例如 Windows 上 taskkill 失败）：等待有上限，报告 pid，不卡住（#44 评审）。"""
    import agent_hub.compat as compat

    class StuckProc:
        pid, returncode = 4242, None

        def __init__(self, *a, **kw):
            self.waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt
            raise subprocess.TimeoutExpired("agent", timeout)

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", StuckProc)
    monkeypatch.setattr(compat, "request_stop", lambda proc: None)
    monkeypatch.setattr(compat, "kill_tree", lambda proc: "taskkill 退出码 1：拒绝访问")
    cli.main(["start", "worker"])  # main 处理 Ctrl-C；不会一直等下去
    err = capsys.readouterr().err
    assert "拒绝访问" in err and "进程 4242 仍在运行" in err
