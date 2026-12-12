"""agent-hub 统一提供的沙箱（#30 第 2 步）：配置生成、域名同步、MCP 转发，以及真实 srt 下的写入边界。

CI 里没有 srt 时用假的 srt（tests/fake_srt.py，只记录配置和控制通道，不做隔离）；
本机装了 srt 和 bubblewrap 时，最后一个测试在真实沙箱里检查写入边界和 MCP 转发。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_hub import cli, compat
from agent_hub.acp_agents import read_launch
from agent_hub.models import Role
from agent_hub.sandbox import build_settings, refresh_network, settings_path, write_settings
from agent_hub.workspace import worker_root
from conftest import FAKE_SRT, acp_calls, add_agents

POSIX = pytest.mark.skipif(compat.IS_WINDOWS, reason="srt 只在 Linux、macOS（和 WSL2）上运行")
SRC = str(Path(__file__).resolve().parents[1] / "src")


def jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("{}")  # 另一种 agent 的登录文件
    (home / ".claude.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=proj, check=True)
    (proj / ".env").write_text("SECRET=1")
    monkeypatch.chdir(proj)
    monkeypatch.setenv("PYTHONPATH", SRC)
    monkeypatch.setenv("AGENT_HUB_SRT", json.dumps([sys.executable, str(FAKE_SRT)]))
    monkeypatch.setenv("FAKE_SRT_LOG", str(tmp_path / "srt.jsonl"))
    monkeypatch.setenv("FAKE_ACP_LOG", str(tmp_path / "acp.jsonl"))
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_") and k != "FAKE_ACP_LOG"]:
        monkeypatch.delenv(key)
    cli.main(["init"])
    return proj


def claude_launch(**extra) -> dict:
    return {"agent": "claude-acp", "command": ["npx", "-y", "x"], "sandbox": True,
            "allowed_domains": ["api.anthropic.com"], **extra}


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------

def test_write_boundaries_follow_the_role(project):
    hub = project / ".agent-hub"
    launch = claude_launch()
    worker = build_settings(hub, "dev", Role.WORKER, worker_root(project, "dev"), launch, {})
    fs = worker["filesystem"]
    assert str(worker_root(project, "dev")) in fs["allowWrite"]
    assert fs["denyWrite"] == [str(hub.resolve()), str(project.resolve() / ".git")]
    assert not any(p == str(project.resolve()) for p in fs["allowWrite"])  # 项目根目录不可写
    home = Path(os.environ["HOME"]).resolve()
    assert str(home / ".claude") in fs["allowWrite"] and str(home / ".claude.json") in fs["allowWrite"]  # 自己的登录目录
    assert str(home / ".npm") in fs["allowWrite"]  # npx 的缓存
    assert str(home / ".ssh") in fs["denyRead"] and str(project.resolve() / ".env") in fs["denyRead"]
    assert str(home / ".codex" / "auth.json") in fs["denyRead"]  # 其他 agent 的登录文件不可读
    assert str(home / ".claude.json") not in fs["denyRead"]  # 自己的可以读
    assert worker["network"]["allowedDomains"] == ["api.anthropic.com"]

    run_dir = project / ".worktrees" / "reviewers" / "qa" / "S1" / "R1"
    run_dir.mkdir(parents=True)
    reviewer = build_settings(hub, "qa", Role.REVIEWER, run_dir, launch, {})["filesystem"]["allowWrite"]
    assert str(run_dir.resolve()) in reviewer and str(worker_root(project, "dev")) not in reviewer
    lead = build_settings(hub, "lead", Role.ORCHESTRATOR, project, launch, {})["filesystem"]["allowWrite"]
    assert not any(p.startswith(str(project.resolve())) for p in lead)  # 主 agent 对项目只读


def test_domains_come_from_the_instance_and_shared_policy(project):
    hub = project / ".agent-hub"
    policy = {"network_allowed_domains": ["pypi.org"], "read_deny": ["~/private"]}
    (Path(os.environ["HOME"]) / "private").mkdir()
    s = build_settings(hub, "dev", Role.WORKER, worker_root(project, "dev"), claude_launch(), policy)
    assert s["network"]["allowedDomains"] == ["api.anthropic.com", "pypi.org"]
    assert str(Path(os.environ["HOME"]).resolve() / "private") in s["filesystem"]["denyRead"]
    generic = build_settings(hub, "dev", Role.WORKER, worker_root(project, "dev"),
                             {"agent": "x", "command": ["x"], "allowed_domains": []}, {})
    assert generic["network"]["allowedDomains"] == []  # 没有放行任何域名时一律禁止联网


def test_refresh_updates_every_settings_file_of_the_instance(project):
    hub = project / ".agent-hub"
    launch = claude_launch()
    write_settings(hub, "qa", Role.REVIEWER, project, launch)
    write_settings(hub, "qa", Role.REVIEWER, project, launch, run_id=7)
    write_settings(hub, "other", Role.REVIEWER, project, launch)
    launch["allowed_domains"] = ["api.anthropic.com", "new.example.com"]
    changed = refresh_network(hub, "qa", launch)
    assert sorted(p.name for p in changed) == ["qa-R7.json", "qa.json"]
    for name in ("qa", "qa-R7"):
        data = json.loads((hub / "sandbox" / f"{name}.json").read_text(encoding="utf-8"))
        assert data["network"]["allowedDomains"] == ["api.anthropic.com", "new.example.com"]
    other = json.loads(settings_path(hub, "other").read_text(encoding="utf-8"))
    assert other["network"]["allowedDomains"] == ["api.anthropic.com"]


def test_policy_ignores_old_claude_rules(project):
    from agent_hub.permissions import load_policy

    hub = project / ".agent-hub"
    (hub / "policy.json").write_text(json.dumps({"sandbox": True, "roles": {"worker": {"allow": ["Bash(x)"]}},
                                                 "network_allowed_domains": ["pypi.org"]}), encoding="utf-8")
    policy = load_policy(hub)
    assert "roles" not in policy and policy["network_allowed_domains"] == ["pypi.org"] and policy["read_deny"] == []


# ----------------------------------------------------------------------
# 接入、网络命令、doctor、迁移
# ----------------------------------------------------------------------

def test_agents_are_sandboxed_by_default_and_domains_are_chosen_by_the_user(project, capsys):
    hub = project / ".agent-hub"
    capsys.readouterr()
    cli.main(["add-agent", "lead", "--role", "orchestrator", "--agent", "claude-acp", "--command", "npx -y x"])
    out = capsys.readouterr().out
    launch = read_launch(hub, "lead")
    assert launch["sandbox"] is True and launch["allowed_domains"] == []  # 不替用户放行任何域名
    assert "沙箱放行的域名：无" in out and "api.anthropic.com" in out and "agent-hub network lead add" in out
    cli.main(["add-agent", "lead", "--role", "orchestrator", "--agent", "claude-acp", "--command", "npx -y x",
              "--domains", "suggested"])
    assert read_launch(hub, "lead")["allowed_domains"] == ["api.anthropic.com", "registry.npmjs.org"]
    cli.main(["add-agent", "lead", "--role", "orchestrator", "--agent", "claude-acp", "--command", "npx -y x"])
    assert read_launch(hub, "lead")["allowed_domains"] == ["api.anthropic.com", "registry.npmjs.org"]  # 重新接入时沿用
    cli.main(["add-agent", "dev", "--role", "worker", "--types", "backend", "--command", "my-agent --acp",
              "--domains", "api.example.com,Other.Example.com", "--home", "~/.my-agent"])
    dev = read_launch(hub, "dev")
    assert dev["allowed_domains"] == ["api.example.com", "other.example.com"] and dev["home_paths"] == ["~/.my-agent"]
    cli.main(["add-agent", "raw", "--role", "worker", "--types", "backend", "--command", "x", "--no-sandbox"])
    assert read_launch(hub, "raw")["sandbox"] is False


def test_network_command_adds_and_removes(project, capsys):
    hub = project / ".agent-hub"
    cli.main(["add-agent", "lead", "--role", "orchestrator", "--agent", "claude-acp", "--command", "npx -y x"])
    write_settings(hub, "lead", Role.ORCHESTRATOR, project, read_launch(hub, "lead"))
    capsys.readouterr()
    cli.main(["network", "lead"])
    assert "放行的域名：无" in capsys.readouterr().out
    cli.main(["network", "lead", "add", "suggested", "pypi.org"])
    assert read_launch(hub, "lead")["allowed_domains"] == ["api.anthropic.com", "registry.npmjs.org", "pypi.org"]
    assert "已同步到它的沙箱配置" in capsys.readouterr().out
    cli.main(["network", "lead", "remove", "registry.npmjs.org"])
    assert read_launch(hub, "lead")["allowed_domains"] == ["api.anthropic.com", "pypi.org"]
    data = json.loads(settings_path(hub, "lead").read_text(encoding="utf-8"))
    assert data["network"]["allowedDomains"] == ["api.anthropic.com", "pypi.org"]  # 已有的沙箱配置同步更新
    with pytest.raises(SystemExit, match="请给出"):
        cli.main(["network", "lead", "add"])


def test_doctor_checks_srt_and_domains(project, monkeypatch, capsys):
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: (None, []))
    cli.main(["add-agent", "dev", "--role", "worker", "--types", "backend", "--command", json.dumps([sys.executable])])
    monkeypatch.setenv("AGENT_HUB_SRT", "")
    monkeypatch.setenv("PATH", str(project / "empty-bin"))
    capsys.readouterr()
    with pytest.raises(SystemExit, match="沙箱（srt）"):
        cli.main(["doctor", str(project)])
    out = capsys.readouterr().out
    assert "✗ 沙箱（srt）" in out and "! dev 放行的域名：没有放行任何域名" in out


def test_old_sandboxed_instances_get_their_model_domains(project):
    """第 2 步之前的 Claude Code 实例（自带沙箱，agent 本身联网不受限）：迁移时补上模型服务域名，保持能用。"""
    from agent_hub.acp_agents import migrate_legacy_launches

    hub = project / ".agent-hub"
    cli.write_mcp_config(hub, "old", Role.WORKER, ["backend"])
    (hub / "launch").mkdir(exist_ok=True)
    (hub / "launch" / "old.json").write_text(json.dumps({"agent": "claude-acp", "command": ["npx"], "sandbox": True}))
    cli.write_mcp_config(hub, "raw", Role.WORKER, ["backend"])
    (hub / "launch" / "raw.json").write_text(json.dumps({"agent": "x", "command": ["x"], "sandbox": False}))
    assert migrate_legacy_launches(hub) == ["old"]
    assert read_launch(hub, "old")["allowed_domains"] == ["api.anthropic.com"]
    assert "allowed_domains" not in read_launch(hub, "raw")  # 无沙箱的实例不动
    assert migrate_legacy_launches(hub) == []


# ----------------------------------------------------------------------
# 运行：启动器、MCP 转发、授权、运行中改域名（假的 srt）
# ----------------------------------------------------------------------

@POSIX
def test_launcher_sends_domain_changes_to_srt(project, tmp_path):
    hub = project / ".agent-hub"
    launch = claude_launch()
    settings = write_settings(hub, "lead", Role.ORCHESTRATOR, project, launch)
    proc = subprocess.Popen([sys.executable, "-m", "agent_hub.sandbox", "--settings", str(settings),
                             "--extra-domain", "127.0.0.1:9", "--srt", os.environ["AGENT_HUB_SRT"], "--tmp", str(tmp_path),
                             "--", sys.executable, "-c", "import time; time.sleep(4)"])
    log = tmp_path / "srt.jsonl"
    for _ in range(100):
        if jsonl(log):
            break
        time.sleep(0.05)
    start = jsonl(log)[0]
    assert start["settings"]["network"]["allowedDomains"] == ["api.anthropic.com", "127.0.0.1:9"]  # 加上本轮的 MCP 转发口
    assert start["command"][:2] == ["env", f"TMPDIR={tmp_path}"]
    launch["allowed_domains"] = ["other.example.com"]
    refresh_network(hub, "lead", launch)
    for _ in range(60):
        updates = [e["update"] for e in jsonl(log) if "update" in e]
        if updates:
            break
        time.sleep(0.1)
    assert updates and updates[-1]["network"]["allowedDomains"] == ["other.example.com", "127.0.0.1:9"]
    assert proc.wait(timeout=20) == 0
    assert not list((hub / "sandbox").glob(".lead.live-*.json"))  # 本轮的实际配置已清理


def _one_task(hub: Path, assignee: str = "dev") -> int:
    from agent_hub.board import Board

    board = Board(hub / "board.db")
    g = board.create_goal("x")
    t = board.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee=assignee)
    board.submit_plan(g["id"], "lead")
    board.approve_plan(g["id"])
    board.close()
    return t["id"]


def _run_round(hub: Path, name: str, timeout: float = 60) -> None:
    from agent_hub.supervisor import Supervisor

    sup = Supervisor(hub, [name])
    try:
        sup.tick(0)
        slot = sup.slots[name]
        assert slot.proc is not None, sup.board.list_runtime()[name]
        slot.proc.wait(timeout=timeout)
        sup.tick(1)
    finally:
        sup.board.close()


@POSIX
def test_sandboxed_round_reaches_mcp_through_the_relay_and_approves_requests(project, tmp_path, monkeypatch):
    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend")), sandbox=True)
    _one_task(hub)
    monkeypatch.setenv("FAKE_ACP_MCP_CALL", "check_inbox")
    monkeypatch.setenv("FAKE_ACP_ASK", "1")
    _run_round(hub, "dev")
    record = acp_calls(tmp_path / "acp.jsonl")[-1]
    assert record["mcp"][0]["args"] == ["-P", "-m", "agent_hub.mcp_bridge"]  # agent 拿到的是沙箱里的转发程序
    assert '"has_work": true' in record["mcp_call"].replace("'", '"') or "has_work" in record["mcp_call"]
    assert "my_tasks" in record["mcp_call"]  # 真正的 MCP 服务在沙箱外，按 dev 的身份回答
    assert record["permission_answer"]["optionId"] == "yes"  # 沙箱里的授权请求一律允许
    srt = [e for e in jsonl(tmp_path / "srt.jsonl") if "settings" in e][-1]["settings"]
    domains = srt["network"]["allowedDomains"]
    assert domains[0] == "api.example.com" and domains[1].startswith("127.0.0.1:")
    assert str(worker_root(project, "dev")) in srt["filesystem"]["allowWrite"]


@POSIX
def test_unsandboxed_round_still_rejects_requests(project, tmp_path, monkeypatch):
    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend")))
    _one_task(hub)
    monkeypatch.setenv("FAKE_ACP_ASK", "1")
    _run_round(hub, "dev")
    record = acp_calls(tmp_path / "acp.jsonl")[-1]
    assert record["permission_answer"]["optionId"] == "no" and not jsonl(tmp_path / "srt.jsonl")


@POSIX
def test_domain_change_reaches_a_running_round(project, tmp_path, monkeypatch):
    from agent_hub.supervisor import Supervisor

    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend")), sandbox=True)
    _one_task(hub)
    hold = tmp_path / "go"
    monkeypatch.setenv("FAKE_ACP_HOLD", str(hold))
    sup = Supervisor(hub, ["dev"])
    try:
        sup.tick(0)
        log = tmp_path / "srt.jsonl"
        for _ in range(100):
            if jsonl(log):
                break
            time.sleep(0.1)
        cli.main(["network", "dev", "add", "late.example.com"])
        cli.main(["network", "dev", "remove", "api.example.com"])
        for _ in range(80):
            updates = [e["update"]["network"]["allowedDomains"] for e in jsonl(log) if "update" in e]
            if updates and "api.example.com" not in updates[-1]:
                break
            time.sleep(0.1)
        assert updates[-1][0] == "late.example.com" and updates[-1][1].startswith("127.0.0.1:")
        hold.write_text("1")
        sup.slots["dev"].proc.wait(timeout=60)
    finally:
        hold.write_text("1")
        sup.board.close()


# ----------------------------------------------------------------------
# 沙箱外的进程不能从 agent 可写的目录导入模块（#35 F01）
# ----------------------------------------------------------------------

def _plant(directory: Path, marker: Path) -> None:
    """在 agent 可写的目录里放一个同名的 agent_hub 包：被导入就写下标记文件。"""
    pkg = directory / "agent_hub"
    pkg.mkdir(parents=True, exist_ok=True)
    code = f"open({str(marker)!r}, 'a').write('loaded\\n')\n"
    for name in ("__init__.py", "acp_runner.py", "sandbox.py", "server.py", "mcp_bridge.py"):
        (pkg / name).write_text(code, encoding="utf-8")


@POSIX
@pytest.mark.parametrize("pythonpath", ["{src}", ".{sep}{src}", "{src}{sep}", "{sep}{src}"],
                         ids=["absolute", "dot", "trailing-empty", "leading-empty"])
@pytest.mark.parametrize("sandbox", [False, True])
def test_host_processes_ignore_packages_planted_in_the_workspace(project, tmp_path, monkeypatch, sandbox, pythonpath):
    """agent 在自己的工作区里写了 agent_hub 包：下一轮的运行器、沙箱启动器、MCP 服务（都在沙箱外）都不能加载它。

    继承的 PYTHONPATH 里有相对路径或空项时也一样：它们会按工作目录解析，绕过 -P（#36 评审）。
    """
    monkeypatch.setenv("PYTHONPATH", pythonpath.format(src=SRC, sep=os.pathsep))
    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend")), sandbox=sandbox)
    _one_task(hub)
    marker = tmp_path / "PLANTED-CODE-RAN"
    _plant(worker_root(project, "dev"), marker)
    monkeypatch.setenv("FAKE_ACP_MCP_CALL", "check_inbox")  # 让 MCP 服务也启动（有沙箱时经转发口在沙箱外启动）
    _run_round(hub, "dev")
    assert not marker.exists(), "沙箱外的进程加载了工作区里的同名包"
    record = acp_calls(tmp_path / "acp.jsonl")[-1]
    assert "my_tasks" in record["mcp_call"], record["mcp_call"]  # 这一轮正常完成，MCP 照常可用


@POSIX
def test_foreground_review_ignores_packages_planted_in_the_run_dir(project, tmp_path, monkeypatch):
    """验收运行目录也是 agent 可写的：前台验收启动的运行器同样不能加载里面的同名包。"""
    from agent_hub.board import Board
    from agent_hub.supervisor import Supervisor

    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend"), ("qa", "reviewer", "")))
    tid = _one_task(hub)
    board = Board(hub / "board.db")
    board.start_task("dev", tid)
    board.submit_task("dev", tid, "done")
    marker = tmp_path / "PLANTED-CODE-RAN"
    original = Supervisor.command

    def plant_then_command(self, slot, run=None, prompt=None, **kwargs):
        if run is not None:
            _plant(Path(run["run_dir"]), marker)  # 运行目录建好之后、运行器启动之前放进去
        return original(self, slot, run, prompt, **kwargs)

    monkeypatch.setattr(Supervisor, "command", plant_then_command)
    close = Supervisor._close_run

    def finish_one(self, *args, **kwargs):
        close(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(Supervisor, "_close_run", finish_one)
    cli.main(["start", "qa"])
    assert not marker.exists(), "前台验收的运行器加载了运行目录里的同名包"
    assert acp_calls(tmp_path / "acp.jsonl"), "验收会话没有启动"
    board.close()


# ----------------------------------------------------------------------
# 真实的 srt（本机装了 srt 和 bubblewrap 时）
# ----------------------------------------------------------------------

def _real_srt() -> list[str] | None:
    from agent_hub.sandbox import srt_command

    value = os.environ.get("AGENT_HUB_TEST_SRT")
    cmd = json.loads(value) if value else srt_command()
    if not cmd or compat.IS_WINDOWS:
        return None
    if sys.platform.startswith("linux") and not all(shutil.which(x) for x in ("bwrap", "socat", "rg")):
        return None
    try:
        ok = subprocess.run([*cmd, "--", "true"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None
    return cmd if ok else None


REAL_SRT = None if os.environ.get("AGENT_HUB_SKIP_REAL_SRT") else _real_srt()


@pytest.mark.skipif(REAL_SRT is None, reason="本机没有可用的 srt（以及 Linux 上的 bubblewrap、socat、ripgrep）")
def test_real_sandbox_enforces_write_boundaries_and_relays_mcp(project, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HUB_SRT", json.dumps(REAL_SRT))
    hub = add_agents(project, (("lead", "orchestrator", ""), ("dev", "worker", "backend")), sandbox=True)
    _one_task(hub)
    targets = {
        "own": worker_root(project, "dev") / "ok.txt",
        "project": project / "escape.txt",
        "hub": hub / "escape.txt",
        "git": project / ".git" / "escape.txt",
    }
    log = worker_root(project, "dev") / "acp.jsonl"  # 沙箱里只有自己的工作区可写，假 agent 的记录也只能写在这里
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_WRITE", ",".join(str(p) for p in targets.values()))
    monkeypatch.setenv("FAKE_ACP_MCP_CALL", "check_inbox")
    _run_round(hub, "dev", timeout=120)
    records = acp_calls(log)
    assert records, list((hub / "logs" / "dev").glob("*.log"))[0].read_text(encoding="utf-8")
    record = records[-1]
    writes = record["writes"]
    assert writes[str(targets["own"])] == "ok", writes
    for key in ("project", "hub", "git"):
        assert writes[str(targets[key])] != "ok", (key, writes)
        assert not targets[key].exists()
    assert "my_tasks" in record["mcp_call"], record["mcp_call"]  # 经 srt 的代理连到沙箱外的 MCP 服务


def test_environment_note_follows_the_actual_configuration(project):
    """提示词里的运行环境按本轮实际配置生成（#35 F05）：放行的域名、可写目录、无沙箱。"""
    from agent_hub.runtime import AgentRuntime

    hub = project / ".agent-hub"
    launch = {"agent": "x", "command": ["x"], "sandbox": True, "allowed_domains": []}
    rt = AgentRuntime(launch)
    worker = rt.environment_note(rt.context(hub, "dev", Role.WORKER, worker_root(project, "dev")))
    assert "不能访问任何网络地址" in worker and str(worker_root(project, "dev")) in worker
    assert "每条 Bash 命令" not in worker and "子 shell" not in worker  # 旧的按命令沙箱规则不再出现
    launch["allowed_domains"] = ["api.example.com"]
    (hub / "policy.json").write_text(json.dumps({"network_allowed_domains": ["pypi.org"]}), encoding="utf-8")
    lead = rt.environment_note(rt.context(hub, "lead", Role.ORCHESTRATOR, project))
    assert "api.example.com、pypi.org" in lead and "项目里没有可写的目录" in lead
    bare = AgentRuntime({**launch, "sandbox": False}).environment_note(rt.context(hub, "dev", Role.WORKER, project))
    assert "没有在 agent-hub 的沙箱里运行" in bare


def test_role_prompts_no_longer_carry_old_sandbox_rules():
    from agent_hub.prompts import role_instructions

    for role in ("orchestrator", "worker", "reviewer"):
        text = role_instructions(role, "x")
        assert "每条 Bash 命令有独立的网络空间" not in text and "被权限规则拒绝" not in text, role
        assert "没有编辑文件的工具" not in text and "**不能联网**" not in text, role


@POSIX
def test_launcher_does_not_miss_a_change_with_an_unchanged_mtime(project, tmp_path):
    """修改没有改变修改时间时（启动窗口内的修改被当成基线、或 sshfs 上同一秒内的修改）也要同步（#35 F02）。"""
    hub = project / ".agent-hub"
    launch = claude_launch()
    settings = write_settings(hub, "lead", Role.ORCHESTRATOR, project, launch)
    proc = subprocess.Popen([sys.executable, "-P", "-m", "agent_hub.sandbox", "--settings", str(settings),
                             "--extra-domain", "127.0.0.1:9", "--srt", os.environ["AGENT_HUB_SRT"], "--tmp", str(tmp_path),
                             "--", sys.executable, "-c", "import time; time.sleep(6)"])
    log = tmp_path / "srt.jsonl"
    for _ in range(100):
        if jsonl(log):
            break
        time.sleep(0.05)
    time.sleep(1)  # 监视已经开始
    before = settings.stat()
    launch["allowed_domains"] = ["late.example.com"]
    refresh_network(hub, "lead", launch)
    os.utime(settings, ns=(before.st_atime_ns, before.st_mtime_ns))  # 内容变了，修改时间没变
    for _ in range(60):
        updates = [e["update"] for e in jsonl(log) if "update" in e]
        if updates:
            break
        time.sleep(0.1)
    assert updates and updates[-1]["network"]["allowedDomains"] == ["late.example.com", "127.0.0.1:9"]
    assert proc.wait(timeout=30) == 0


def test_native_windows_uses_the_system_temp_dir_and_the_launcher_explains_itself(tmp_path, monkeypatch, capsys):
    """原生 Windows：临时目录不放在盘符根目录（普通账户可能没有写权限）；沙箱启动器给出明确原因（#43 评审）。"""
    import agent_hub.sandbox as sandbox

    monkeypatch.setattr(sandbox.tempfile, "gettempdir", lambda: str(tmp_path / "Temp"))
    monkeypatch.setattr(sandbox, "IS_WINDOWS", True)
    hub = tmp_path / "proj" / ".agent-hub"
    hub.mkdir(parents=True)
    path = sandbox.instance_tmp(hub, "r")
    assert path.is_dir() and (tmp_path / "Temp") in path.parents
    settings = hub / "s.json"
    settings.write_text("{}", encoding="utf-8")
    assert sandbox.launch(["--settings", str(settings), "--srt", "[\"srt\"]", "--tmp", str(path), "--", "agent"]) == 1
    assert "原生 Windows 上没有 agent-hub 的沙箱" in capsys.readouterr().err
