"""登录（#30 第 4 步）：登录状态、agent 自己的登录方式（agent / terminal）、API key 存进系统钥匙串。

都用假的 ACP agent 模拟；钥匙串用内存里的后端。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agent_hub import auth
from agent_hub.board import Board
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig
from conftest import add_agents


@pytest.fixture
def keyring_backend(tmp_path, monkeypatch):
    """文件钥匙串：运行器子进程也读同一份。返回读取全部条目的函数。"""
    import keyring

    from fake_keyring import FileKeyring

    path = tmp_path / "keyring.json"
    monkeypatch.setenv("FAKE_KEYRING_FILE", str(path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "fake_keyring.FileKeyring")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(Path(__file__).resolve().parents[1] / "src"),
                                                      str(Path(__file__).resolve().parent)]))
    previous = keyring.get_keyring()
    keyring.set_keyring(FileKeyring())
    yield lambda: json.loads(path.read_text()) if path.exists() else {}
    keyring.set_keyring(previous)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("FAKE_ACP_AUTH_FILE", str(tmp_path / "logged-in"))
    monkeypatch.setenv("FAKE_ACP_LOG", str(tmp_path / "acp.jsonl"))
    cli_main(["init"])
    return add_agents(tmp_path, (("lead", "orchestrator", ""), ("dev", "worker", "backend")))


def test_status_uses_auth_status_and_hides_the_email(hub, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_ACP_AUTH_STATUS", "1")
    capsys.readouterr()
    cli_main(["login", "dev", "--status"])
    assert "dev：未登录" in capsys.readouterr().out
    Path(os.environ["FAKE_ACP_AUTH_FILE"]).write_text("x")
    cli_main(["login", "--all"])
    out = capsys.readouterr().out
    assert "dev：已登录（Fake Pro）" in out and "lead：已登录" in out and "secret@example.com" not in out


def test_status_without_auth_status_falls_back_to_a_new_session(hub, capsys):
    capsys.readouterr()
    cli_main(["login", "dev", "--status"])
    assert "dev：未登录" in capsys.readouterr().out  # 新建会话返回“需要登录”
    Path(os.environ["FAKE_ACP_AUTH_FILE"]).write_text("x")
    cli_main(["login", "dev", "--status"])
    assert "dev：已登录" in capsys.readouterr().out


def test_agent_type_login_calls_authenticate(hub, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_ACP_AUTH_METHODS", "agent")
    capsys.readouterr()
    cli_main(["login", "dev"])  # 只有一种方式：直接用
    out = capsys.readouterr().out
    assert "交给 dev 处理 浏览器登录" in out and out.strip().endswith("dev：已登录")
    assert Path(os.environ["FAKE_ACP_AUTH_FILE"]).read_text() == "agent-login"


def test_terminal_login_runs_the_agent_with_the_methods_args_and_env(hub, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_ACP_AUTH_METHODS", "terminal,agent")
    capsys.readouterr()
    cli_main(["login", "dev", "--method", "term-login"])
    out = capsys.readouterr().out
    assert "终端登录 的登录命令" in out and "FAKE_LOGIN_VIA=…" in out  # 显示命令时不显示环境变量的值
    assert Path(os.environ["FAKE_ACP_AUTH_FILE"]).read_text() == "terminal"  # 带上了方法的参数和环境变量
    assert "dev：已登录" in out
    with pytest.raises(SystemExit, match="没有登录方式 nope"):
        Path(os.environ["FAKE_ACP_AUTH_FILE"]).unlink()
        cli_main(["login", "dev", "--method", "nope"])


def test_api_key_goes_to_the_keyring_and_reaches_the_agent(hub, keyring_backend, monkeypatch, capsys):
    """API key 存进系统钥匙串；启动配置只记变量名；每一轮由运行器读出来交给 agent，不出现在命令行参数里。"""
    monkeypatch.delenv("FAKE_ACP_AUTH_FILE")
    monkeypatch.setenv("FAKE_ACP_NEED_KEY", "FAKE_API_KEY")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-test-123")
    capsys.readouterr()
    cli_main(["login", "dev", "--api-key", "FAKE_API_KEY"])
    out = capsys.readouterr().out
    assert "已把 FAKE_API_KEY 存进系统钥匙串" in out and "dev：已登录" in out and "sk-test" not in out
    launch = json.loads((hub / "launch" / "dev.json").read_text(encoding="utf-8"))
    assert launch["secret_env"] == ["FAKE_API_KEY"] and "sk-test" not in json.dumps(launch)
    assert keyring_backend()["agent-hub/custom:FAKE_API_KEY"] == "sk-test-123"

    b = Board(hub / "board.db")
    g = b.create_goal("x")
    b.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee="dev")
    b.submit_plan(g["id"], "lead")
    b.approve_plan(g["id"])
    b.close()
    sup = Supervisor(hub, ["dev"], SupervisorConfig(max_resume=0))
    cmd = sup.command(sup.slots["dev"])
    assert "sk-test" not in " ".join(cmd)  # 不经过命令行参数
    sup.tick(0)
    sup.slots["dev"].proc.wait(timeout=60)
    sup.tick(1)
    assert sup.board.list_runtime()["dev"]["state"] in ("idle", "running")  # agent 拿到了 key，正常运行
    log = Path(sup.board.list_runtime()["dev"]["last_log"]).read_text(encoding="utf-8")
    assert "sk-test" not in log
    sup.board.close()

    cli_main(["login", "dev", "--remove-key", "FAKE_API_KEY"])
    assert "agent-hub/custom:FAKE_API_KEY" not in keyring_backend()


def test_missing_key_marks_the_round_as_waiting_for_login(hub, keyring_backend, monkeypatch):
    monkeypatch.delenv("FAKE_ACP_AUTH_FILE")
    launch_path = hub / "launch" / "dev.json"
    launch = json.loads(launch_path.read_text(encoding="utf-8"))
    launch["secret_env"] = ["FAKE_API_KEY"]  # 记了变量名，但钥匙串里没有
    launch_path.write_text(json.dumps(launch), encoding="utf-8")
    b = Board(hub / "board.db")
    g = b.create_goal("x")
    b.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee="dev")
    b.submit_plan(g["id"], "lead")
    b.approve_plan(g["id"])
    b.close()
    sup = Supervisor(hub, ["dev"])
    sup.tick(0)
    sup.slots["dev"].proc.wait(timeout=60)
    sup.tick(1)
    rt = sup.board.list_runtime()["dev"]
    assert rt["state"] == "auth_required" and rt["failures"] == 0
    assert any("agent-hub login dev" in m["content"] for m in sup.board.human_messages())
    sup.board.close()


def test_keyring_unavailable_never_falls_back_to_plain_text(hub, monkeypatch):
    import keyring
    from keyring.backends import fail

    monkeypatch.setattr(keyring, "get_keyring", lambda: fail.Keyring())
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-test-123")
    with pytest.raises(SystemExit, match="没有可用的系统钥匙串"):
        cli_main(["login", "dev", "--api-key", "FAKE_API_KEY"])
    launch = json.loads((hub / "launch" / "dev.json").read_text(encoding="utf-8"))
    assert "secret_env" not in launch
    assert not any("sk-test" in p.read_text(errors="ignore") for p in hub.rglob("*.json"))


def test_doctor_check_reports_login_state(hub, monkeypatch, capsys):
    monkeypatch.setattr("agent_hub.cli.platform_problems", lambda project, **kw: (None, []))
    capsys.readouterr()
    with pytest.raises(SystemExit, match="dev 登录"):
        cli_main(["doctor", str(hub.parent), "--check"])
    assert "✗ dev 登录：未登录，运行 agent-hub login dev" in capsys.readouterr().out


def test_dashboard_login_opens_a_terminal_or_returns_the_command(hub, monkeypatch):
    from agent_hub.web import Dashboard, build_routes

    monkeypatch.setenv("FAKE_ACP_AUTH_METHODS", "terminal")
    board = Board(hub / "board.db")
    routes = build_routes(Dashboard(board))
    get = next(fn for m, p, fn in routes if m == "GET" and "login" in p.pattern)
    post = next(fn for m, p, fn in routes if m == "POST" and "login" in p.pattern)
    status = get({}, "dev")
    assert status["state"] == "unauthenticated" and status["methods"][0]["id"] == "term-login"
    opened = []
    monkeypatch.setattr(auth, "open_terminal", lambda cmd, cwd=None: opened.append((cmd, cwd)) or None)
    result = post({"method_id": "term-login"}, "dev")
    assert result["type"] == "terminal" and result["opened"] is None
    assert result["command"] == "agent-hub login dev --method term-login"
    cmd, cwd = opened[0]
    assert cmd[-4:] == ["login", "dev", "--method", "term-login"] and cwd == str(hub.parent)
    board.close()


def test_new_terminal_window_runs_the_cli_and_never_puts_the_key_in_argv(hub, keyring_backend, monkeypatch):
    """#40 评审：看板打开的登录窗口运行 agent-hub login，由它自己读钥匙串；各平台的 argv 里都没有 key。"""
    from agent_hub.web import Dashboard, build_routes

    auth.store_secret("custom", "FAKE_API_KEY", "sk-secret-456")
    launch_path = hub / "launch" / "dev.json"
    launch = json.loads(launch_path.read_text(encoding="utf-8"))
    launch["secret_env"] = ["FAKE_API_KEY"]
    launch_path.write_text(json.dumps(launch), encoding="utf-8")
    monkeypatch.setenv("FAKE_ACP_AUTH_METHODS", "terminal")
    calls = []

    class FakePopen:
        def __init__(self, args, **kw):
            calls.append((args, kw.get("env")))

    real_open, real_popen = auth.open_terminal, auth.subprocess.Popen

    def open_with_fake_popen(command, cwd=None):  # 只在打开窗口时替换 Popen，探测登录状态仍用真的子进程
        auth.subprocess.Popen = FakePopen
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(auth.shutil, "which", lambda name: f"/usr/bin/{name}")
                return real_open(command, cwd)
        finally:
            auth.subprocess.Popen = real_popen

    monkeypatch.setattr(auth, "open_terminal", open_with_fake_popen)
    board = Board(hub / "board.db")
    post = next(fn for m, p, fn in build_routes(Dashboard(board)) if m == "POST" and "login" in p.pattern)
    for platform, wsl, display in (("linux", None, ":0"), ("linux", 2, None), ("darwin", None, None)):
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr("agent_hub.compat.wsl_version", lambda *a, _v=wsl, **k: _v)
        if display:
            monkeypatch.setenv("DISPLAY", display)
        else:
            monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        assert post({"method_id": "term-login"}, "dev")["opened"]
    board.close()
    assert len(calls) == 3
    for args, env in calls:
        assert not any("sk-secret" in a for a in args) and not any("sk-secret" in v for v in (env or {}).values())
        assert any("agent_hub.cli" in a and "--method term-login" in a for a in args)


def test_authenticated_agent_with_a_missing_key_is_not_reported_as_logged_in(hub, keyring_backend, monkeypatch, capsys):
    """#40 评审：agent 自己有凭据，但配置的 key 不在钥匙串里时，运行器不会启动这一轮；诊断也要显示未登录。"""
    Path(os.environ["FAKE_ACP_AUTH_FILE"]).write_text("x")  # agent 本身已登录
    launch_path = hub / "launch" / "dev.json"
    launch = json.loads(launch_path.read_text(encoding="utf-8"))
    launch["secret_env"] = ["FAKE_API_KEY"]
    launch_path.write_text(json.dumps(launch), encoding="utf-8")
    capsys.readouterr()
    cli_main(["login", "dev", "--status"])
    out = capsys.readouterr().out
    assert "dev：未登录" in out and "FAKE_API_KEY" in out
    monkeypatch.setattr("agent_hub.cli.platform_problems", lambda project, **kw: (None, []))
    with pytest.raises(SystemExit, match="dev 登录"):
        cli_main(["doctor", str(hub.parent), "--check"])


def test_key_saved_while_the_daemon_runs_is_used_on_the_next_round(hub, keyring_backend, monkeypatch):
    """#40 评审：守护进程先启动，之后才第一次保存 key；同一个守护进程的下一轮就能拿到 key。"""
    monkeypatch.delenv("FAKE_ACP_AUTH_FILE")
    monkeypatch.setenv("FAKE_ACP_NEED_KEY", "FAKE_API_KEY")
    b = Board(hub / "board.db")
    g = b.create_goal("x")
    b.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee="dev")
    b.submit_plan(g["id"], "lead")
    b.approve_plan(g["id"])
    b.close()
    sup = Supervisor(hub, ["dev"], SupervisorConfig(max_resume=0))  # 启动时还没有 secret_env
    sup.tick(0)
    sup.slots["dev"].proc.wait(timeout=60)
    sup.tick(1)
    assert sup.board.list_runtime()["dev"]["state"] == "auth_required"

    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-test-789")
    cli_main(["login", "dev", "--api-key", "FAKE_API_KEY"])
    sup.board.post_message("human", "继续", recipient="dev")  # 唤醒 dev
    sup.board.set_runtime("dev", state="idle", detail="")
    for t in range(2, 6):
        sup.tick(t * 1000)
        if sup.slots["dev"].proc is not None:
            break
    assert sup.slots["dev"].proc is not None
    assert "FAKE_API_KEY" in sup.slots["dev"].launch.get("secret_env", [])
    sup.slots["dev"].proc.wait(timeout=60)
    sup.tick(10_000)
    assert sup.board.list_runtime()["dev"]["state"] in ("idle", "running")
    sup.board.close()


def test_open_terminal_returns_none_without_a_desktop(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr("agent_hub.compat.wsl_version", lambda *a, **k: None)
    monkeypatch.setattr(sys, "platform", "linux")
    assert auth.open_terminal(["true"]) is None
