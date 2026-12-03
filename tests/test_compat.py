"""跨平台的进程处理和 WSL 检测（issue #13）。这个文件在 Linux 和 Windows 上都要能运行（Windows CI 会跑它）。"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_hub import compat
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
    kill_tree(child)
    child.wait(timeout=10)
    for _ in range(50):
        if not pid_alive(grandchild):
            break
        time.sleep(0.1)
    assert not pid_alive(grandchild)  # 整棵进程树都结束了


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
    hub = tmp_path / ".agent-hub"
    sup = Supervisor(hub, None, SupervisorConfig(launcher="claude", claude_cmd="claude", poll_interval=0.1))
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
    import agent_hub.cli as cli

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    monkeypatch.setattr(cli, "platform_problems", lambda project: ("原生 Windows 上没有沙箱", []))
    with pytest.raises(SystemExit, match="没有沙箱"):
        cli.main(["up"])
    with pytest.raises(SystemExit, match="没有沙箱"):
        cli.main(["start", "worker"])
    cli.main(["start", "worker", "--print"])  # 只打印命令不受影响


def test_doctor_reports_environment(tmp_path, capsys, monkeypatch):
    import agent_hub.cli as cli

    monkeypatch.setattr(cli, "platform_problems", lambda project: ("WSL1 没有沙箱", []))
    capsys.readouterr()
    with pytest.raises(SystemExit, match="需要处理"):
        cli.main(["doctor", str(tmp_path)])
    out = capsys.readouterr().out
    assert "✗ 平台" in out and "WSL1 没有沙箱" in out


@pytest.mark.skipif(compat.IS_WINDOWS, reason="假的 node 命令用 shell 脚本实现")
@pytest.mark.parametrize("version, ok", [("18.19.1", False), ("22.4.0", True), ("24.1.0", True)])
def test_doctor_checks_node_version(tmp_path, monkeypatch, capsys, version, ok):
    """Claude Code 的 ACP 适配器要求 Node.js 22 以上（#25）；旧版本时也不去确认登录。"""
    import agent_hub.acp_runner as runner
    import agent_hub.cli as cli

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("node", f"echo {version}"), ("npx", "exit 0"), ("claude", "exit 0"), ("git", "exit 0"),
                       ("bwrap", "exit 0"), ("socat", "exit 0")):
        exe = bin_dir / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(cli, "platform_problems", lambda project: (None, []))
    probed = []
    monkeypatch.setattr(runner, "probe", lambda *a, **k: probed.append(a) or "可以使用")
    if ok:
        cli.main(["doctor", str(tmp_path), "--check"])
    else:
        with pytest.raises(SystemExit, match="Node.js 版本"):
            cli.main(["doctor", str(tmp_path), "--check"])
    out = capsys.readouterr().out
    assert f"{'✓' if ok else '✗'} Node.js 版本：{version}" in out
    assert bool(probed) == ok  # 版本不够时不启动适配器
