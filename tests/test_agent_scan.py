"""本机扫描和接入其他 ACP agent（issue #14 第 2 步）。不联网：清单、命令和家目录都是假的。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from agent_hub import acp_agents
from agent_hub.acp_agents import find, load_registry, read_launch, scan
from agent_hub.adapters.claude import CLAUDE_ACP_PACKAGE
from agent_hub.acp_runner import probe
from agent_hub.board import Board
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig

FAKE_ACP = Path(__file__).with_name("fake_acp_agent.py")
SRC = str(Path(__file__).resolve().parents[1] / "src")

REGISTRY = {"version": "1.0.0", "agents": [
    {"id": "claude-acp", "name": "Claude Agent", "version": "9.9.9",
     "distribution": {"npx": {"package": "@agentclientprotocol/claude-agent-acp@9.9.9"}}},
    {"id": "gemini", "name": "Gemini CLI", "version": "1.0.0",
     "distribution": {"npx": {"package": "@google/gemini-cli@1.0.0", "args": ["--acp"]}}},
    {"id": "fake-bin", "name": "Fake Binary Agent", "version": "0.1.0",
     "distribution": {"binary": {acp_agents.platform_key(): {"archive": "https://example.invalid/x.tgz",
                                                             "cmd": "./dist/fake-acp", "args": ["--acp"],
                                                             "env": {"FAKE_FLAG": "1"}}}}},
    {"id": "goose", "name": "goose", "version": "1.0.0",
     "distribution": {"binary": {acp_agents.platform_key(): {"archive": "https://example.invalid/g.tgz", "cmd": "./goose"}}}},
    {"id": "uv-agent", "name": "UV Agent", "version": "0.1.0", "distribution": {"uvx": {"package": "uv-agent==0.1.0"}}},
    {"id": "npx-agent", "name": "Npx Agent", "version": "0.2.0",
     "distribution": {"npx": {"package": "npx-agent@0.2.0", "args": ["acp"]}}},
    {"id": "opencode-v2", "name": "OpenCode (legacy ID)", "version": "1", "distribution": {"npx": {"package": "x"}}},
]}


def make_exe(bin_dir: Path, name: str, body: str = "exit 0") -> Path:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """一台假的机器：PATH 上有 claude、npx、gemini、fake-acp；家目录里有 Claude 和 Gemini 的登录文件。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "home"
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "oauth_creds.json").write_text("{}")
    (home / ".claude.json").write_text("{}")
    for name in ("claude", "npx", "gemini"):
        make_exe(bin_dir, name)
    make_exe(bin_dir, "fake-acp", f'exec {sys.executable} {FAKE_ACP} "$@"')
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps(REGISTRY))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", str(reg))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("PYTHONPATH", SRC)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_")]:
        monkeypatch.delenv(key)
    return tmp_path, bin_dir


def test_scan_lists_local_agents_with_launch_commands(machine):
    _, bin_dir = machine
    found = {c.id: c for c in scan(load_registry())}
    assert list(found) == ["claude-acp", "fake-bin", "gemini"]  # 只列本机发现的，按名称排序，不偏向任何 agent
    claude = found["claude-acp"]
    assert claude.status() == "已安装，有登录信息" and claude.sandboxed
    assert claude.command == ["npx", "-y", CLAUDE_ACP_PACKAGE]  # 用 agent-hub 锁定的版本，不跟清单的 9.9.9
    gemini = found["gemini"]  # 原生 ACP agent，本机装了：直接用本机命令加清单里的参数
    assert gemini.command == [str(bin_dir / "gemini"), "--acp"] and gemini.auth_hint.endswith("oauth_creds.json")
    assert gemini.sandboxed  # 所有 agent 都能在 agent-hub 的沙箱里运行
    fake = found["fake-bin"]  # 二进制分发：按命令名在 PATH 上找到
    assert fake.command == [str(bin_dir / "fake-acp"), "--acp"] and fake.env == {"FAKE_FLAG": "1"}
    assert fake.status() == "已安装"


def test_scan_check_uses_cached_adapter_offline(machine, capsys):
    """#48 评审 P2：本机已有同版本适配器时，看板和命令行的“检查能否启动”都用本地入口，不再调用 npx。"""
    from agent_hub import adapter_install
    from agent_hub.onboarding import scan_candidates

    tmp_path, bin_dir = machine
    called = tmp_path / "npx-called"
    make_exe(bin_dir, "npx", f'touch {called}; exit 1')  # 离线：npx 一调用就失败并留下记号
    name, version = CLAUDE_ACP_PACKAGE.rsplit("@", 1)
    modules = adapter_install._root() / adapter_install._key(CLAUDE_ACP_PACKAGE) / "node_modules"
    (modules / name).mkdir(parents=True)
    (modules / name / "package.json").write_text(json.dumps(
        {"name": name, "version": version, "bin": {"claude-agent-acp": "dist/index.js"}}))
    (modules / ".bin").mkdir()
    entry = make_exe(modules / ".bin", "claude-agent-acp", f'exec {sys.executable} {FAKE_ACP} "$@"')

    claude = next(a for a in scan_candidates(check=True)["agents"] if a["id"] == "claude-acp")
    assert claude["via"] == f"本机 ACP 适配器 {CLAUDE_ACP_PACKAGE}" and claude["check"] == "可以使用"
    capsys.readouterr()
    cli_main(["agents", "scan", "--check"])
    assert f"本机 ACP 适配器 {CLAUDE_ACP_PACKAGE}" in capsys.readouterr().out
    assert not called.exists() and entry.exists()


def test_scan_all_explains_what_cannot_start(machine):
    found = {c.id: c for c in scan(load_registry(), include_all=True)}
    assert "opencode-v2" not in found  # 清单里重复的旧 ID 不显示
    assert found["goose"].problem.startswith("需要先自行安装 goose") and not found["goose"].runnable
    assert found["uv-agent"].problem == "需要 uv（uvx）"
    npx_agent = found["npx-agent"]  # 本机没装、清单里有 npx 包：用锁定版本的包
    assert npx_agent.command == ["npx", "-y", "npx-agent@0.2.0", "acp"] and npx_agent.status() == "未安装"


def test_claude_requires_installed_cli_and_npx(machine):
    import shutil

    _, bin_dir = machine

    def only_fake_bin(name):  # 只在假的 bin 目录里找，不受这台机器 /usr/bin 的影响
        return shutil.which(name, path=str(bin_dir))

    (bin_dir / "npx").unlink()
    c = find(load_registry(), "claude-acp", which=only_fake_bin)
    assert not c.runnable and "Node.js" in c.problem
    (bin_dir / "claude").unlink()
    c = find(load_registry(), "claude-acp", which=only_fake_bin)
    assert not c.runnable and "Claude Code" in c.problem


def test_registry_cache_and_offline_fallback(machine, monkeypatch):
    tmp_path, _ = machine
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", "http://127.0.0.1:9/registry.json")  # 连不上
    r = load_registry(timeout=2)
    assert r.agents == [] and "联网获取失败" in r.note  # 没有内置的默认 agent
    cache = acp_agents.cache_path()
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps(REGISTRY))
    r = load_registry(timeout=2)
    assert r.source.startswith("缓存") and len(r.agents) == len(REGISTRY["agents"]) and not r.note  # 缓存还新：不联网
    old = time.time() - 3 * 24 * 3600
    os.utime(cache, (old, old))
    r = load_registry(timeout=2)
    assert r.source.startswith("缓存") and "联网获取失败，使用缓存" in r.note  # 缓存过期又连不上：仍用缓存


@pytest.fixture
def project(machine, monkeypatch):
    # 这里只测清单解析和角色登记，安装与握手由 test_adapter_install 覆盖。
    monkeypatch.setattr("agent_hub.adapter_install.prepare", lambda *args: None)
    tmp_path, bin_dir = machine
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    cli_main(["init"])
    return proj / ".agent-hub", bin_dir


def test_add_agent_is_sandboxed_unless_told_otherwise(project, capsys):
    hub, bin_dir = project
    cli_main(["add-agent", "g1", "--role", "worker", "--types", "backend", "--agent", "gemini"])
    launch = read_launch(hub, "g1")
    assert launch["agent"] == "gemini" and launch["command"] == [str(bin_dir / "gemini"), "--acp"]
    assert launch["sandbox"] is True and launch["allowed_domains"] == []  # 域名由用户选
    out = capsys.readouterr().out
    assert "沙箱放行的域名：无" in out and "generativelanguage.googleapis.com" in out  # 给出建议，不自动放行
    cli_main(["add-agent", "g1", "--role", "worker", "--types", "backend", "--agent", "gemini", "--no-sandbox"])
    assert read_launch(hub, "g1")["sandbox"] is False
    assert "无沙箱运行" in capsys.readouterr().out
    Board(hub / "board.db").register_agent("g1", "worker", ["backend"])  # agents 列出黑板上登记过的 agent
    capsys.readouterr()
    cli_main(["agents"])
    assert "Gemini CLI（无沙箱）" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="--agent"):  # 没有默认的 agent：必须指定
        cli_main(["add-agent", "g1", "--role", "worker", "--types", "backend"])
    cli_main(["add-agent", "g1", "--role", "worker", "--types", "backend", "--agent", "claude-acp"])  # 改用 Claude Code
    assert read_launch(hub, "g1")["agent"] == "claude-acp" and read_launch(hub, "g1")["sandbox"] is True


def test_add_agent_rejects_unknown_or_unrunnable(project):
    with pytest.raises(SystemExit, match="清单里没有 nope"):
        cli_main(["add-agent", "x", "--role", "worker", "--types", "backend", "--agent", "nope"])
    with pytest.raises(SystemExit, match="现在无法启动：需要先自行安装 goose"):
        cli_main(["add-agent", "x", "--role", "worker", "--types", "backend", "--agent", "goose", "--allow-unsandboxed"])


def test_start_supports_non_claude_agents(project, capsys):
    cli_main(["add-agent", "g1", "--role", "worker", "--types", "backend", "--agent", "gemini", "--allow-unsandboxed"])
    capsys.readouterr()
    cli_main(["start", "g1", "--print"])
    out = capsys.readouterr().out
    assert "agent_hub.acp_runner" in out and "gemini" in out
    assert "claudeCode" not in out and "CLAUDE_CODE_EXECUTABLE" not in out


def test_scan_command_reports_connected_and_check(project, capsys, monkeypatch):
    cli_main(["add-agent", "fb", "--role", "worker", "--types", "backend", "--agent", "fake-bin", "--allow-unsandboxed"])
    capsys.readouterr()
    cli_main(["agents", "scan"])
    out = capsys.readouterr().out
    assert "已接入：fb" in out and "已接入：orchestrator" not in out and "--check" in out  # 新项目不自带任何 agent
    # --check 只探测 fake-bin 这种能真正启动的；claude/gemini 在这台假机器上是空脚本，探测会失败但不影响其他结果
    cli_main(["agents", "scan", "--check"])
    out = capsys.readouterr().out
    fake_block = out[out.index("fake-bin"):]
    assert "检查结果：可以使用" in fake_block.split("\n\n")[0]


def test_probe_reports_ready_and_missing_login(machine, monkeypatch):
    _, bin_dir = machine
    cmd = [str(bin_dir / "fake-acp")]
    assert probe(cmd, timeout=30) == "可以使用"
    monkeypatch.setenv("FAKE_ACP_AUTH", "1")
    assert probe(cmd, timeout=30) == "未登录"
    assert probe([str(bin_dir / "没有这个命令")], timeout=30).startswith("找不到命令")


def test_supervisor_runs_non_claude_agent_with_its_own_command(project, monkeypatch):
    hub, bin_dir = project
    cli_main(["add-agent", "fb", "--role", "worker", "--types", "backend", "--agent", "fake-bin", "--allow-unsandboxed"])
    log = hub.parent / "acp.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    cli_main(["add-agent", "lead", "--role", "orchestrator", "--agent", "claude-acp"])
    sup = Supervisor(hub, ["fb", "lead"], SupervisorConfig())
    assert sup.unsandboxed() == ["fb"]
    spec = json.loads(sup.command(sup.slots["fb"])[-1])
    assert spec["agent"]["command"] == [str(bin_dir / "fake-acp"), "--acp"] and spec["agent"]["env"] == {"FAKE_FLAG": "1"}
    assert spec["session_meta"] == {} and "require_mode" not in spec  # 不套用其他 agent 的配置
    lead = json.loads(sup.command(sup.slots["lead"])[-1])
    assert lead["agent"]["command"][-1] == CLAUDE_ACP_PACKAGE and "claudeCode" in lead["session_meta"]

    board = Board(hub / "board.db")
    g = board.create_goal("x")
    t = board.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee="fb")
    board.submit_plan(g["id"], "lead")
    board.approve_plan(g["id"])
    monkeypatch.setenv("FAKE_ACP_ACTION", "submit_first")
    sup.tick(0)
    sup.slots["fb"].proc.wait(timeout=30)
    sup.tick(1)
    assert board.get_task(t["id"])["status"] == "submitted"  # 非 Claude Code 的 agent 也能完成一轮并提交
    rec = json.loads(log.read_text().splitlines()[-1])
    assert rec["cwd"].endswith(".worktrees/agents/fb") and rec["mcp"][0]["name"] == "agent-hub"
    assert board.list_runtime()["fb"]["state"] == "idle"


def test_check_never_probes_agents_not_found_locally(project, capsys, monkeypatch):
    """--all --check 不会去下载并运行本机没装的 npx 包。"""
    import agent_hub.acp_runner as runner

    probed: list[list[str]] = []
    monkeypatch.setattr(runner, "probe", lambda cmd, *a, **k: probed.append(cmd) or "可以使用")
    cli_main(["agents", "scan", "--all", "--check"])
    assert probed and all(cmd[0] != "npx" or cmd[-1].startswith("@agentclientprotocol/claude") for cmd in probed)
    assert not any("npx-agent@0.2.0" in cmd for cmd in probed)
    assert "本机没装的不会被下载和运行" in capsys.readouterr().out


def test_registry_cache_is_kept_per_source(machine, monkeypatch):
    """换了清单地址又连不上时，不能借用另一个地址的缓存。"""
    a, b = "http://127.0.0.1:9/a.json", "http://127.0.0.1:9/b.json"
    cache_a = acp_agents.cache_path(a)
    assert cache_a != acp_agents.cache_path(b)
    cache_a.parent.mkdir(parents=True, exist_ok=True)
    cache_a.write_text(json.dumps({"version": "1.0.0", "agents": [
        {"id": "only-in-a", "name": "A", "version": "1", "distribution": {}}]}))
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", a)
    assert [x["id"] for x in load_registry(timeout=2).agents] == ["only-in-a"]
    monkeypatch.setenv("AGENT_HUB_ACP_REGISTRY", b)
    r = load_registry(timeout=2)
    assert r.agents == []


def test_timeout_sends_cancel_before_killing(project, monkeypatch):
    """超时时先让运行器发送 session/cancel，agent 收到时仍然存活。"""
    hub, _ = project
    cli_main(["add-agent", "fb", "--role", "orchestrator", "--agent", "fake-bin", "--allow-unsandboxed"])
    log = hub.parent / "acp.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_SLEEP", "30")
    Board(hub / "board.db").create_goal("x")
    sup = Supervisor(hub, ["fb"], SupervisorConfig(run_timeout=5))
    sup.tick(0)
    time.sleep(2)  # 等会话建立、进入 prompt
    sup.tick(10)
    assert sup.slots["fb"].proc is None
    assert json.loads(log.read_text().splitlines()[-1]).get("cancel_received") is True
