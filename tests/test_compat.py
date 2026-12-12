"""跨平台的进程处理和 WSL 检测（issue #13）。这个文件在 Linux 和 Windows 上都要能运行（Windows CI 会跑它）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_hub import compat
from conftest import add_agents
from agent_hub.compat import (kill_tree, new_group_kwargs, on_windows_drive, pid_alive, platform_problems, resolve_command,
                              wsl_version)

WSL2 = "Linux version 5.15.153.1-microsoft-standard-WSL2 (root@x) (gcc) #1 SMP"
WSL1 = "Linux version 4.4.0-22621-Microsoft (Microsoft@Microsoft.com) (gcc version 5.4.0 (GCC) ) #2506-Microsoft"
LINUX = "Linux version 6.12.118+deb13-cloud-amd64 (debian-kernel@lists.debian.org)"


def proc_file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "version"
    p.write_text(text)
    return p


def test_wsl_version_detection(tmp_path):
    assert wsl_version(proc_file(tmp_path, WSL2), env={}) == 2
    assert wsl_version(proc_file(tmp_path, WSL1), env={}) == 1
    assert wsl_version(proc_file(tmp_path, WSL1), env={"WSL_INTEROP": "/run/WSL/1_interop"}) == 2
    assert wsl_version(proc_file(tmp_path, LINUX), env={}) is None
    assert wsl_version(tmp_path / "没有这个文件", env={}) is None


@pytest.mark.skipif(compat.IS_WINDOWS, reason="WSL 路径只在 Linux 下有意义")
def test_windows_drive_paths():
    assert on_windows_drive(Path("/mnt/c/Users/me/code"))
    assert on_windows_drive(Path("/mnt/d"))
    assert not on_windows_drive(Path("/home/me/code"))
    assert not on_windows_drive(Path("/mnt/wsl/shared"))


def test_platform_problems(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    problem, _ = platform_problems(tmp_path)
    assert problem and "原生 Windows" in problem and "WSL2" in problem
    monkeypatch.setattr(compat, "IS_WINDOWS", False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    problem, _ = platform_problems(tmp_path, proc_file(tmp_path, WSL1))
    assert problem and "WSL1" in problem and "--set-version" in problem
    assert platform_problems(tmp_path, proc_file(tmp_path, LINUX)) == (None, [])
    assert platform_problems(tmp_path, proc_file(tmp_path, WSL2)) == (None, [])
    if not sys.platform.startswith("win"):
        problem, warnings = platform_problems(Path("/mnt/c/Users/me/proj"), proc_file(tmp_path, WSL2))
        assert problem is None and "Windows 盘" in warnings[0]


def test_pid_alive_does_not_harm_and_detects_exit():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert pid_alive(child.pid)
        assert pid_alive(child.pid)  # Windows 上 os.kill(pid, 0) 会结束进程；这里检查两次，进程必须仍然存活
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()
    assert not pid_alive(child.pid)
    assert not pid_alive(0) and not pid_alive(-1)


def test_kill_tree_ends_child_and_grandchild(tmp_path):
    marker = tmp_path / "grandchild.pid"
    code = (f"import subprocess, sys, time; "
            f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open(r'{marker}', 'w').write(str(g.pid)); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code], **new_group_kwargs())
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.1)
    grandchild = int(marker.read_text())
    assert pid_alive(grandchild)
    problem = kill_tree(child)
    assert problem is None, problem  # Windows 上 taskkill 失败时带出它的退出码和输出（#42）
    child.wait(timeout=10)
    for _ in range(50):
        if not pid_alive(grandchild):
            break
        time.sleep(0.1)
    assert not pid_alive(grandchild)  # 整棵进程树都结束了


@pytest.mark.parametrize("taskkill", ["fails", "missing"])
def test_kill_tree_falls_back_and_reports_when_taskkill_does_not_end_the_child(monkeypatch, taskkill):
    """taskkill 没能结束直接子进程（#42）：退回只结束它本身，调用方的 wait() 不会一直等；返回 taskkill 的结果。"""
    import agent_hub.compat as compat

    def fake_run(cmd, **kw):
        assert cmd[:4] == ["taskkill", "/T", "/F", "/PID"]
        if taskkill == "missing":
            raise FileNotFoundError(2, "找不到文件", "taskkill")
        return subprocess.CompletedProcess(cmd, 1, "", "错误: 无法终止 PID 的进程。原因: 拒绝访问。")

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run", fake_run)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        problem = compat._kill_tree_windows(child, wait=0.5)
        assert child.wait(timeout=10) is not None  # 已经结束，不会一直等
        assert problem and f"已改为只结束进程 {child.pid} 本身" in problem
        assert ("退出码 1" in problem and "拒绝访问" in problem) if taskkill == "fails" else "没有完成" in problem
    finally:
        if child.poll() is None:
            child.kill()


def test_kill_tree_reports_nothing_when_the_child_already_ended(monkeypatch):
    import agent_hub.compat as compat

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, "", "错误: 没有找到进程。"))
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    assert compat._kill_tree_windows(child, wait=0.5) is None  # 进程已经退出时 taskkill 找不到它是正常的



def test_supervisor_logs_and_reports_a_failed_tree_kill(tmp_path, monkeypatch):
    """守护进程结束一轮时进程树没能结束干净（#42）：记进本轮日志，并通知人检查遗留进程。"""
    import agent_hub.supervisor as supervisor
    from agent_hub.cli import main as cli_main

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    sup = supervisor.Supervisor(hub)
    slot = next(iter(sup.slots.values()))
    slot.log_path = tmp_path / "round.log"
    slot.log_path.write_bytes(b"")
    slot.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.setattr(supervisor, "request_stop", lambda proc: None)  # 不响应停止请求，宽限期过后清理进程树

    def failing_kill_tree(proc):
        proc.kill()
        return "taskkill 退出码 1：拒绝访问；进程仍在运行，已改为只结束它本身"

    monkeypatch.setattr(supervisor, "kill_tree", failing_kill_tree)
    sup._terminate(slot, grace=0.2)
    assert slot.proc.poll() is not None
    assert "结束进程树失败：taskkill 退出码 1" in slot.log_path.read_text(encoding="utf-8")
    assert any("遗留的 agent 进程" in m["content"] for m in sup.board.human_messages(include_read=True))
    sup.board.close()


def test_resolve_command_uses_full_path(monkeypatch):
    import os

    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    name = Path(sys.executable).name
    resolved = resolve_command([name, "-V"])
    assert Path(resolved[0]).is_absolute() and resolved[1:] == ["-V"]
    assert resolve_command(["没有这个命令", "x"]) == ["没有这个命令", "x"]
    assert resolve_command([]) == []


def test_stop_file_stops_supervisor(tmp_path, monkeypatch):
    """agent-hub down 写停止请求文件：不依赖 POSIX 信号，Windows 上也能让守护进程正常收尾。"""
    from agent_hub.board import Board
    from agent_hub.cli import main as cli_main
    from agent_hub.supervisor import PIDFILE, STOPFILE, Supervisor, SupervisorConfig

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    sup = Supervisor(hub, None, SupervisorConfig(poll_interval=0.1))
    (hub / STOPFILE).write_text("old")  # 上一次留下的停止请求不算数
    th = threading.Thread(target=sup.run_forever, daemon=True)
    th.start()
    for _ in range(100):
        if (hub / PIDFILE).exists() and not (hub / STOPFILE).exists():
            break
        time.sleep(0.05)
    assert th.is_alive()
    (hub / STOPFILE).write_text("1")
    th.join(10)
    assert not th.is_alive() and not (hub / PIDFILE).exists() and not (hub / STOPFILE).exists()
    assert Board(hub / "board.db").list_runtime()["worker"]["state"] == "stopped"


def test_up_and_start_refuse_without_sandbox(tmp_path, monkeypatch):
    """需要沙箱的实例在没有沙箱的平台上拒绝运行。"""
    import agent_hub.cli as cli

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    add_agents(tmp_path, agent="claude-acp", sandbox=True)  # 在沙箱里运行的实例
    monkeypatch.setattr(cli, "platform_problems",
                        lambda project, **kw: (None, []) if kw.get("require_sandbox") is False else ("原生 Windows 上没有沙箱", []))
    import agent_hub.sandbox as sandbox

    real_tmp = sandbox.instance_tmp

    def denied_tmp(hub, name, create=True):  # 受限账户：建不了临时目录（#42）
        if create:
            raise PermissionError("拒绝访问")
        return real_tmp(hub, name, create=False)

    monkeypatch.setattr(sandbox, "instance_tmp", denied_tmp)
    with pytest.raises(SystemExit, match="没有沙箱"):
        cli.main(["up"])
    with pytest.raises(SystemExit, match="没有沙箱"):  # 先给平台提示，不会先因为建临时目录报权限错误
        cli.main(["start", "worker"])
    cli.main(["start", "worker", "--print"])  # 只打印命令不受影响，也不写沙箱文件
    assert not sandbox.settings_path(tmp_path / ".agent-hub", "worker").exists()


def test_doctor_reports_environment(tmp_path, capsys, monkeypatch):
    import agent_hub.cli as cli

    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: ("WSL1 没有沙箱", []))
    capsys.readouterr()
    with pytest.raises(SystemExit, match="需要处理"):
        cli.main(["doctor", str(tmp_path)])
    out = capsys.readouterr().out
    assert "✗ 平台" in out and "WSL1 没有沙箱" in out


def fake_bin(tmp_path: Path, monkeypatch, **commands: str) -> None:
    """PATH 里只放这些假命令（默认全套齐全；值为 None 的不放）。"""
    bodies = {"node": "echo 22.4.0", "npx": "exit 0", "claude": "exit 0", "git": "exit 0", "bwrap": "exit 0",
              "socat": "exit 0", **commands}
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in bodies.items():
        if body is None:
            continue
        exe = bin_dir / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))


NO_CLAUDE = {"claude": None, "npx": None, "node": None, "bwrap": None, "socat": None}
CLAUDE_ADAPTER = "npx -y @agentclientprotocol/claude-agent-acp@0.114.0"


@pytest.mark.skipif(compat.IS_WINDOWS, reason="假的命令用 shell 脚本实现")
def test_doctor_before_any_agent_is_connected(tmp_path, monkeypatch, capsys):
    """安装脚本在家目录里运行 doctor：没有接入任何 agent，不检查任何具体 agent，也不要求沙箱依赖。"""
    import agent_hub.cli as cli

    fake_bin(tmp_path, monkeypatch, **NO_CLAUDE)
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: (None, []))
    cli.main(["doctor", str(tmp_path / "home"), "--check"])
    out = capsys.readouterr().out
    assert "还没有接入 agent" in out and "agents scan --check" in out and "环境检查通过" in out
    assert "Claude" not in out and "Node.js" not in out and "bubblewrap" not in out


@pytest.mark.skipif(compat.IS_WINDOWS, reason="假的命令用 shell 脚本实现")
def test_doctor_checks_what_each_connected_agent_needs(tmp_path, monkeypatch, capsys):
    """只检查项目里实际接入的 agent：通用 agent 只看启动命令和登录；需要额外条件的由适配器声明。"""
    import agent_hub.cli as cli

    proj = tmp_path / "proj"
    cli.main(["init", str(proj)])
    add_agents(proj, agents=(("lead", "orchestrator", ""), ("dev", "worker", "backend")))
    for name in ("lead", "dev"):  # 换成一个本机命令（例如真机验证里的 DeepSeek Harness）
        path = proj / ".agent-hub" / "launch" / f"{name}.json"
        launch = json.loads(path.read_text(encoding="utf-8"))
        launch.update(agent="dsh", name="DSH", command=["dsh", "--profile", "acp"])
        path.write_text(json.dumps(launch), encoding="utf-8")
    fake_bin(tmp_path, monkeypatch, dsh="exit 0", **NO_CLAUDE)
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: (None, []))
    probed = []
    monkeypatch.setattr("agent_hub.auth.login_status",
                        lambda rt, ctx, **k: probed.append((rt.agent_command(), rt.agent_env(ctx), rt.session_meta(ctx)))
                        or {"state": "authenticated", "accounts": [], "methods": []})
    capsys.readouterr()
    cli.main(["doctor", str(proj), "--check"])
    out = capsys.readouterr().out
    assert "✓ lead 启动命令" in out and "✓ dev 登录：已登录" in out and "环境检查通过" in out
    assert "Claude" not in out and "bubblewrap" not in out  # 不要求任何其他 agent 的东西
    assert len(probed) == 2 and all(args[0][0] == "dsh" and args[2] == {} for args in probed)

    # 接入一个需要 Claude Code 的实例：只有它的条件被检查
    monkeypatch.setenv("AGENT_HUB_CLAUDE", "claude")
    cli.main(["--db", str(proj / ".agent-hub" / "board.db"), "add-agent", "qa", "--role", "reviewer",
              "--agent", "claude-acp", "--command", CLAUDE_ADAPTER])
    capsys.readouterr()
    with pytest.raises(SystemExit, match="qa 启动命令"):
        cli.main(["doctor", str(proj)])
    out = capsys.readouterr().out
    assert "✗ qa Claude Code：没有找到 claude" in out and "✗ bubblewrap" in out  # 它需要的沙箱依赖也要检查


@pytest.mark.skipif(compat.IS_WINDOWS, reason="假的 node 命令用 shell 脚本实现")
@pytest.mark.parametrize("version, ok", [("18.19.1", False), ("22.4.0", True), ("24.1.0", True)])
def test_doctor_checks_node_version(tmp_path, monkeypatch, capsys, version, ok):
    """Claude Code 的 ACP 适配器要求 Node.js 22 以上（#25），由它的适配器声明；版本不够时不去确认登录。"""
    import agent_hub.cli as cli

    proj = tmp_path / "proj"
    cli.main(["init", str(proj)])
    cli.main(["--db", str(proj / ".agent-hub" / "board.db"), "add-agent", "lead", "--role", "orchestrator",
              "--agent", "claude-acp", "--command", CLAUDE_ADAPTER, "--no-sandbox"])  # 只看 Node 版本这一项
    fake_bin(tmp_path, monkeypatch, node=f"echo {version}")
    monkeypatch.setattr(cli, "platform_problems", lambda project, **kw: (None, []))
    probed = []
    monkeypatch.setattr("agent_hub.auth.login_status",
                        lambda rt, ctx, **k: probed.append((rt.agent_command(), rt.agent_env(ctx), rt.session_meta(ctx)))
                        or {"state": "authenticated", "accounts": [], "methods": []})
    if ok:
        cli.main(["doctor", str(proj), "--check"])
    else:
        with pytest.raises(SystemExit, match="Node.js 版本"):
            cli.main(["doctor", str(proj), "--check"])
    out = capsys.readouterr().out
    assert f"{'✓' if ok else '✗'} lead Node.js 版本：{version}" in out
    assert bool(probed) == ok  # 版本不够时不启动适配器


def test_safe_python_env_drops_relative_and_empty_pythonpath_entries(tmp_path):
    """-P 不管 PYTHONPATH：相对路径和空项会按子进程的工作目录解析，必须清理掉（#36 评审）。"""
    from agent_hub.compat import safe_python_env

    sep = os.pathsep
    trusted = str(tmp_path / "trusted")
    workdir = tmp_path / "agent-writable"
    inside = str(workdir / "lib")
    env = safe_python_env({"PYTHONPATH": sep.join(["", ".", "sub", trusted, inside, ""]), "OTHER": "1"}, workdir)
    assert env["PYTHONPATH"] == trusted and env["PYTHONSAFEPATH"] == "1" and env["OTHER"] == "1"
    assert "PYTHONPATH" not in safe_python_env({"PYTHONPATH": "."}, workdir)
    assert "PYTHONPATH" not in safe_python_env({"PYTHONPATH": sep}, workdir)
    assert "PYTHONPATH" not in safe_python_env({}, workdir)


def test_safe_python_env_really_keeps_the_workdir_out_of_sys_path(tmp_path):
    from agent_hub.compat import SAFE_PYTHON, safe_python_env

    (tmp_path / "planted_mod.py").write_text("print('PLANTED')\n", encoding="utf-8")
    for value in (".", os.pathsep + str(tmp_path / "x"), str(tmp_path / "x") + os.pathsep):
        env = safe_python_env({**os.environ, "PYTHONPATH": value}, tmp_path)
        r = subprocess.run([sys.executable, *SAFE_PYTHON, "-c", "import planted_mod"], cwd=tmp_path, env=env,
                           capture_output=True, text=True)
        assert "PLANTED" not in r.stdout and r.returncode != 0, (value, r.stdout)


def test_kill_tree_still_reports_when_taskkill_failed_and_the_child_then_exits(monkeypatch):
    """调用时子进程还在运行、taskkill 失败，随后它自己退出：整棵树是否结束无法确认，仍要报告（#44 评审）。"""
    import agent_hub.compat as compat

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, "", "ERROR: The user name or password is incorrect."))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
    problem = compat._kill_tree_windows(child, wait=10)
    assert child.poll() is not None
    assert problem and "无法确认" in problem and "user name or password" in problem


def test_kill_tree_does_not_raise_when_the_fallback_kill_fails(monkeypatch):
    """备用的 TerminateProcess 也失败：不抛异常，带上两次的错误和仍在运行的 pid（#44 评审）。"""
    import agent_hub.compat as compat

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "拒绝访问"))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    real_kill = child.kill
    try:
        child.kill = lambda: (_ for _ in ()).throw(PermissionError(5, "拒绝访问"))
        problem = compat._kill_tree_windows(child, wait=0.3)
        assert problem and "拒绝访问" in problem and f"进程 {child.pid} 仍在运行" in problem
    finally:
        real_kill()
        child.wait(10)


def test_shutdown_keeps_cleaning_other_agents_when_one_cannot_be_ended(tmp_path, monkeypatch):
    """一个实例的进程结束不了：继续清理其他实例；结束不了的在黑板上留下 pid 和失败状态（#44 评审）。"""
    import agent_hub.supervisor as supervisor
    from agent_hub.cli import main as cli_main

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    sup = supervisor.Supervisor(hub)
    stuck, other = list(sup.slots.values())[:2]
    procs = {s.name: subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) for s in (stuck, other)}
    stuck.proc, other.proc = procs[stuck.name], procs[other.name]
    monkeypatch.setattr(supervisor, "request_stop", lambda proc: None)

    def kill_tree(proc):
        if proc is procs[stuck.name]:
            raise PermissionError(5, "拒绝访问")
        proc.kill()
        return None

    monkeypatch.setattr(supervisor, "kill_tree", kill_tree)
    monkeypatch.setattr(supervisor.Supervisor, "_terminate",
                        lambda self, slot, grace=0.2, _t=supervisor.Supervisor._terminate: _t(self, slot, grace))
    try:
        sup.shutdown()
        rt = sup.board.list_runtime()
        assert rt[other.name]["state"] == "stopped" and procs[other.name].poll() is not None
        assert rt[stuck.name]["state"] == "failed" and rt[stuck.name]["pid"] == procs[stuck.name].pid
        assert "拒绝访问" in rt[stuck.name]["detail"]
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.kill()
                p.wait(10)
        sup.board.close()


def test_down_reports_a_timeout_instead_of_claiming_it_stopped(tmp_path, monkeypatch, capsys):
    """守护进程在等待时间内没有退出：不能说“已停止”，报告 pid 并以非零状态退出（#44 评审）。"""
    import agent_hub.supervisor as supervisor
    from agent_hub.cli import main as cli_main

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = tmp_path / ".agent-hub"
    real_stop_running = supervisor.stop_running
    ignore_term = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    stubborn = subprocess.Popen([sys.executable, "-c", ignore_term])
    try:
        time.sleep(0.3)  # 等它装好信号处理
        (hub / supervisor.PIDFILE).write_text(str(stubborn.pid))
        assert supervisor.stop_running(hub, timeout=0.2) == (stubborn.pid, False)
        monkeypatch.setattr(supervisor, "stop_running", lambda hub_dir: (stubborn.pid, False))
        with pytest.raises(SystemExit, match=f"pid {stubborn.pid}.*没有退出"):
            cli_main(["down"])
    finally:
        stubborn.kill()
        stubborn.wait(10)

    quick = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    stopfile = hub / supervisor.STOPFILE

    def daemon_side():
        # 模拟守护进程：收到发给这个 pid 的停止请求后才退出（前半段可能留下旧的停止文件，按内容判断；#44 评审）
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if stopfile.exists() and stopfile.read_text() == str(quick.pid):
                break
            time.sleep(0.05)
        if quick.poll() is None:
            quick.kill()
        quick.wait()  # 及时回收，避免僵尸进程被当成还活着

    helper = threading.Thread(target=daemon_side, daemon=True)
    helper.start()
    try:
        (hub / supervisor.PIDFILE).write_text(str(quick.pid))
        assert real_stop_running(hub, timeout=10) == (quick.pid, True)
    finally:
        if quick.poll() is None:
            quick.kill()
        helper.join(10)
    monkeypatch.setattr(supervisor, "stop_running", lambda hub_dir: (quick.pid, True))
    capsys.readouterr()
    cli_main(["down"])
    assert f"已停止守护进程（pid {quick.pid}）" in capsys.readouterr().out


def test_kill_tree_reports_not_found_when_the_child_was_running_at_the_call(monkeypatch):
    """调用时子进程还在运行，taskkill 查找时它恰好先退出、返回 128：后代进程是否结束无法确认，仍要报告（#44 评审）。"""
    import agent_hub.compat as compat

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])

    def run_after_exit(cmd, **kw):
        child.wait(10)
        return subprocess.CompletedProcess(cmd, 128, "", "错误: 没有找到进程。")

    monkeypatch.setattr(compat, "IS_WINDOWS", True)
    monkeypatch.setattr(compat.subprocess, "run", run_after_exit)
    problem = compat._kill_tree_windows(child, wait=5)
    assert problem and "无法确认" in problem and "128" in problem
