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
    assert d.existing_port(tmp_path, 8780) == (None if other else 45321)
    conn.close.assert_called_once()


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


def test_browser_can_be_disabled_and_failure_keeps_url(monkeypatch, capsys):
    monkeypatch.setenv("DISPLAY", ":1")
    browser = Mock(side_effect=OSError("no browser"))
    monkeypatch.setattr(d.webbrowser, "open", browser)
    d.show_dashboard(32123, True)
    browser.assert_not_called()
    d.show_dashboard(32123, False, wait=True)
    browser.assert_called_once_with("http://127.0.0.1:32123/")
    assert "请手动访问 http://127.0.0.1:32123/" in capsys.readouterr().out
