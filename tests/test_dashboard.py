import os
import time
from unittest.mock import Mock

import pytest

from agent_hub import dashboard as d


@pytest.mark.parametrize("other", [True, False])
def test_reuse_requires_matching_project(tmp_path, monkeypatch, other):
    monkeypatch.setattr(d, "daemon_pid", lambda hub: 33)
    (tmp_path / "dashboard-33.port").write_text("45321")
    conn = Mock()
    response = conn.getresponse.return_value
    response.status = 200
    db = tmp_path / ("other.db" if other else "board.db")
    response.read.return_value = d.json.dumps({"db_path": str(db)}).encode()
    monkeypatch.setattr(d.http.client, "HTTPConnection", lambda *args, **kwargs: conn)
    assert d.probe(tmp_path, 8780) == ((d.ABSENT, None) if other else (d.RUNNING, 45321))
    conn.close.assert_called_once()


def fake_conn(monkeypatch, *, error=None, status=200):
    conn = Mock()
    if error:
        conn.getresponse.side_effect = error
    conn.getresponse.return_value.status = status
    monkeypatch.setattr(d.http.client, "HTTPConnection", lambda *args, **kwargs: conn)
    return conn


@pytest.mark.parametrize("recorded", [True, False])
def test_probe_tells_busy_from_absent(tmp_path, monkeypatch, recorded):
    """#47 评审：超时不算没有看板；没有端口记录时，默认端口上的异常响应可能来自别的服务。"""
    monkeypatch.setattr(d, "daemon_pid", lambda hub: 33)
    if recorded:
        (tmp_path / "dashboard-33.port").write_text("45321")
    port = 45321 if recorded else 8780
    fake_conn(monkeypatch, error=TimeoutError())
    assert d.probe(tmp_path, 8780) == (d.UNKNOWN, port)
    fake_conn(monkeypatch, status=500)
    assert d.probe(tmp_path, 8780) == ((d.UNKNOWN, port) if recorded else (d.ABSENT, port))
    fake_conn(monkeypatch, error=ConnectionRefusedError())
    assert d.probe(tmp_path, 8780) == (d.ABSENT, None)
    monkeypatch.setattr(d, "daemon_pid", lambda hub: None)
    assert d.probe(tmp_path, 8780) == (d.NO_DAEMON, None)


def test_up_web_keeps_busy_dashboard(tmp_path, monkeypatch):
    """看板响应超时：提示稍后重试，不打开新页面、不建议 down、不启动新的守护进程。"""
    import agent_hub.cli as cli
    import agent_hub.supervisor as supervisor

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    hub = tmp_path / ".agent-hub"
    monkeypatch.setattr(d, "daemon_pid", lambda hub: 33)
    (hub / "dashboard-33.port").write_text("45321")
    fake_conn(monkeypatch, error=TimeoutError())
    browser = Mock()
    monkeypatch.setattr(d.webbrowser, "open", browser)
    monkeypatch.setattr(supervisor, "Supervisor", Mock(side_effect=AssertionError("不应启动新的守护进程")))
    with pytest.raises(SystemExit, match="暂时无法确认看板状态") as exit_info:
        cli.main(["up", "--web"])
    assert "down" not in str(exit_info.value.code)
    browser.assert_not_called()


def test_up_web_refuses_running_daemon_without_dashboard(tmp_path, monkeypatch):
    """已有守护进程但没开看板：直接提示，不启动看板、不打开浏览器。"""
    import agent_hub.cli as cli
    import agent_hub.onboarding as onboarding

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    monkeypatch.setattr(d, "daemon_pid", lambda hub: 33)  # 没有端口记录，复用探测失败
    monkeypatch.setattr(d.http.client, "HTTPConnection", Mock(side_effect=OSError("refused")))
    monkeypatch.setattr(onboarding, "daemon_pid", lambda hub: 33)
    browser = Mock()
    monkeypatch.setattr(d.webbrowser, "open", browser)
    with pytest.raises(SystemExit, match="pid 33.*没有开看板"):
        cli.main(["up", "--web", "--port", "0"])
    browser.assert_not_called()


def test_up_web_starts_dashboard_and_opens_browser(tmp_path, monkeypatch, capsys):
    """新启动看板（没有已在运行的守护进程）：打印地址、打开浏览器、记录端口，退出时删除记录（安装回归测试发现）。"""
    import agent_hub.cli as cli
    from agent_hub.supervisor import Supervisor

    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    hub = tmp_path / ".agent-hub"
    seen = {}

    def run_forever(self):  # 守护进程运行期间：端口已记录，重复启动能按记录找到这个看板
        seen["port"] = int((hub / f"dashboard-{os.getpid()}.port").read_text())
        with monkeypatch.context() as m:
            m.setattr(d, "daemon_pid", lambda hub: os.getpid())
            assert d.probe(hub, 0) == (d.RUNNING, seen["port"])
        deadline = time.monotonic() + 3  # 浏览器在后台线程里打开
        while not browser.called and time.monotonic() < deadline:
            time.sleep(0.05)

    monkeypatch.setattr(Supervisor, "run_forever", run_forever)
    monkeypatch.setenv("DISPLAY", ":1")
    browser = Mock(return_value=True)
    monkeypatch.setattr(d.webbrowser, "open", browser)
    cli.main(["up", "--web", "--port", "0"])
    url = f"http://127.0.0.1:{seen['port']}/"
    assert f"看板：{url}" in capsys.readouterr().out
    browser.assert_called_once_with(url)
    assert not (hub / f"dashboard-{os.getpid()}.port").exists()


def test_browser_can_be_disabled_and_failure_keeps_url(monkeypatch, capsys):
    monkeypatch.setenv("DISPLAY", ":1")
    browser = Mock(side_effect=OSError("no browser"))
    monkeypatch.setattr(d.webbrowser, "open", browser)
    d.show_dashboard(32123, True)
    browser.assert_not_called()
    d.show_dashboard(32123, False, wait=True)
    browser.assert_called_once_with("http://127.0.0.1:32123/")
    assert "请手动访问 http://127.0.0.1:32123/" in capsys.readouterr().out
