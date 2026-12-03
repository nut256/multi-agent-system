"""Agent 选择、依赖、前台启动和限额格式的跨平台回归。"""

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
from agent_hub.runtime import AgentRuntime
from agent_hub.supervisor import Supervisor, SupervisorConfig, usage_limit_delay

FAKE = Path(__file__).with_name("fake_acp_agent.py")


@pytest.fixture
def generic_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PYTHONPATH", str(FAKE.resolve().parents[1] / "src"))
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", str(tmp_path / "must-not-read.json"))
    monkeypatch.delenv("AGENT_HUB_ACP_AGENT", raising=False)
    command = json.dumps([sys.executable, str(FAKE)])
    cli.main(["init", "--agent", "offline-agent", "--command", command, "--allow-unsandboxed"])
    return tmp_path / ".agent-hub"


def test_offline_init_selects_all_roles_without_claude_settings(generic_project):
    hub = generic_project
    for name, role in cli.configured_agents(hub):
        launch = read_launch(hub, name)
        assert launch["agent"] == "offline-agent" and launch["profile"] == "generic"
        assert not (hub / "claude" / f"{name}.json").exists()
    assert not (hub / "claude").exists()
    cli.main(["policy", "apply"])
    assert not (hub / "claude").exists()
    cli.main(["init"])
    assert all(read_launch(hub, n)["agent"] == "offline-agent" for n, _ in cli.configured_agents(hub))
    assert not (hub / "claude").exists()


def test_custom_command_requires_explicit_consent_before_writing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="allow-unsandboxed"):
        cli.main(["init", "--command", json.dumps([sys.executable, str(FAKE)])])
    assert not (tmp_path / ".agent-hub").exists()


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
    cli.main(["add-agent", "legacy", "--role", "orchestrator"])
    calls = []
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: calls.append(kw) or (None, []))
    monkeypatch.setattr(Supervisor, "run_forever", lambda self: None)
    cli.main(["up", "worker"])
    assert calls == [{"require_sandbox": False}]
    # 未选中的 Claude 实例不会要求 Claude、npx 或沙箱。
    assert read_launch(hub, "legacy") is None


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
    assert record["prompt"] == "foreground test" and record["meta"] == {}
    assert "--mode" in record["mcp"][0]["args"]
    assert not (generic_project / "claude").exists()


def test_doctor_probes_configured_generic_agents(generic_project, monkeypatch, capsys):
    import agent_hub.acp_runner as runner

    probed = []
    monkeypatch.setattr(runner, "probe", lambda *args, **kw: probed.append(args) or "可以使用")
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
    runtime = AgentRuntime(launch, SupervisorConfig())
    spec = runtime.spec({"command": "python", "args": []}, "", generic_project.parent)
    assert spec["session_meta"] == launch["session_meta"]
    assert spec["require_mode"] == "safe" and spec["rate_limit_meta_key"] == "vendor/limit"
    sup.board.close()


def test_generic_review_has_no_claude_settings(generic_project):
    runtime = AgentRuntime(read_launch(generic_project, "reviewer"), SupervisorConfig())
    assert runtime.prepare_review(generic_project, "reviewer", 1, generic_project.parent) is None
    command = runtime.command(generic_project, "reviewer", {"command": "python", "args": []},
                              "review", generic_project.parent, run_id=1)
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
    assert usage_limit_delay("You've hit your limit", legacy_claude=False) is None
    assert usage_limit_delay("# agent-hub: usage-limit resets_at=", legacy_claude=False) == 1800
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
    runtime = AgentRuntime(read_launch(generic_project, "worker"), SupervisorConfig())
    spec = runtime.spec({"command": sys.executable, "args": []}, "must not run", generic_project.parent)
    spec["require_mode"] = "safe"
    result = subprocess.run([sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec)],
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 1 and "没有声明权限模式" in result.stdout


def test_runner_handles_public_limit_for_generic_agent(generic_project, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_RATE_LIMIT", "2000000000")
    monkeypatch.setenv("FAKE_ACP_LIMIT_KEY", "agent-hub/rateLimit")
    runtime = AgentRuntime(read_launch(generic_project, "worker"), SupervisorConfig())
    command = runtime.command(generic_project, "worker", {"command": sys.executable, "args": []},
                              "limit test", generic_project.parent)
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
