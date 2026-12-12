"""引导配置和 agent 管理（#30 第 5 步）：看板接口、agent-hub setup、移除实例、守护进程跟随配置增减实例。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_hub import onboarding
from agent_hub.acp_agents import Candidate, read_launch
from agent_hub.board import Board, BoardError
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor
from agent_hub.web import Dashboard, build_routes
from conftest import FAKE_ACP_COMMAND, add_agents


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_")]:
        monkeypatch.delenv(key)
    cli_main(["init"])
    return tmp_path


@pytest.fixture
def api(project):
    board = Board(project / ".agent-hub" / "board.db")
    routes = build_routes(Dashboard(board))

    def call(method: str, path: str, body=None):
        for m, pattern, fn in routes:
            match = pattern.match(path)
            if m == method and match:
                return fn(body if method == "POST" else (body or {}), *match.groups())
        raise AssertionError(f"没有路由 {method} {path}")

    yield call
    board.close()


def add(api, role, name="", types=None, **extra):
    return api("POST", "/api/agents", {"role": role, "name": name, "command": FAKE_ACP_COMMAND, "types": types,
                                       "no_sandbox": True, **extra})


def test_fresh_project_starts_with_the_wizard_and_finishing_marks_it_done(project, api, monkeypatch):
    hub = project / ".agent-hub"
    state = api("GET", "/api/setup")
    assert state["done"] is False and state["instances"] == [] and set(state["missing_roles"]) == {
        "orchestrator", "worker", "reviewer"}
    env = api("GET", "/api/setup/environment")
    assert any(c["what"] == "Python" for c in env["checks"])
    with pytest.raises(onboarding.SetupError, match="还没有接入"):
        api("POST", "/api/setup/finish", {"start_daemon": False})

    assert add(api, "orchestrator")["name"] == "lead"  # 不填名字时按角色自动命名
    assert add(api, "worker", types="backend")["name"] == "dev"
    assert add(api, "worker", types="frontend")["name"] == "dev-2"
    state = api("GET", "/api/setup")
    assert state["done"] is False and state["missing_roles"] == ["reviewer"]  # 引导中途刷新：继续引导
    assert sorted(i["name"] for i in state["instances"]) == ["dev", "dev-2", "lead"]

    started = []
    monkeypatch.setattr(onboarding, "start_daemon", lambda hub: started.append(hub) or 4242)
    result = api("POST", "/api/setup/finish", {})
    assert result["started"] is True and result["daemon"] == 4242 and result["missing_roles"] == ["reviewer"]
    assert started == [hub] and json.loads((hub / "setup.json").read_text())["done_at"]
    assert api("GET", "/api/setup")["done"] is True


def test_finish_reports_a_daemon_that_exits_immediately(project, monkeypatch):
    """守护进程启动后马上退出（例如缺少沙箱依赖）：配置照样保存，错误告诉用户，而不是说“已启动”。"""
    hub = add_agents(project, (("dev", "worker", "backend"),))
    monkeypatch.setattr("agent_hub.compat.SAFE_PYTHON", ["-P", "-c", "import sys; print('缺少 srt'); sys.exit(3)"])
    result = onboarding.finish_setup(hub)
    assert result["started"] is False and "退出码 3" in result["error"] and "缺少 srt" in result["error"]
    assert onboarding.setup_state(hub)["done"] is True


def test_projects_configured_from_the_command_line_skip_the_wizard(project):
    hub = add_agents(project, (("dev", "worker", "backend"),))
    assert onboarding.setup_state(hub)["done"] is True


def test_adding_validates_name_role_types_and_domains(project, api):
    with pytest.raises(onboarding.SetupError, match="名字只能用"):
        add(api, "worker", name="bad name", types="backend")
    with pytest.raises(onboarding.SetupError, match="human"):
        add(api, "worker", name="human", types="backend")
    with pytest.raises(onboarding.SetupError, match="任务类型"):
        add(api, "worker", name="dev")
    with pytest.raises(onboarding.SetupError, match="域名格式不对"):
        add(api, "worker", name="dev", types="backend", no_sandbox=False, domains=["not a domain"])
    with pytest.raises(onboarding.SetupError, match="请指定 agent"):
        api("POST", "/api/agents", {"role": "reviewer"})
    add(api, "worker", name="dev", types="backend, frontend")
    with pytest.raises(onboarding.SetupError, match="不能以 reviewer 重新接入"):
        add(api, "reviewer", name="dev")
    assert not (project / ".agent-hub" / "mcp" / "x.json").exists()


def test_domains_and_api_key_from_the_page(project, api, monkeypatch, tmp_path):
    from fake_keyring import FileKeyring
    import keyring

    keyfile = tmp_path / "keyring.json"
    monkeypatch.setenv("FAKE_KEYRING_FILE", str(keyfile))
    previous = keyring.get_keyring()
    keyring.set_keyring(FileKeyring())
    try:
        add(api, "worker", name="dev", types="backend", no_sandbox=False, domains=["api.example.com"])
        r = api("POST", "/api/agents/dev/network", {"add": ["*.example.org", "API.Example.net"]})
        assert r["allowed"] == ["api.example.com", "*.example.org", "api.example.net"]
        r = api("POST", "/api/agents/dev/network", {"remove": ["api.example.com"]})
        assert r["allowed"] == ["*.example.org", "api.example.net"]
        assert api("POST", "/api/agents/dev/network", {"allowed": []})["allowed"] == []

        r = api("POST", "/api/agents/dev/api-key", {"env": "FAKE_API_KEY", "value": " sk-page-1 "})
        assert r == {"secret_env": ["FAKE_API_KEY"]}  # 不把 key 返回给页面
        hub = project / ".agent-hub"
        assert "sk-page" not in json.dumps(read_launch(hub, "dev"))
        assert json.loads(keyfile.read_text())["agent-hub/custom:FAKE_API_KEY"] == "sk-page-1"
        with pytest.raises(onboarding.SetupError, match="环境变量名"):
            api("POST", "/api/agents/dev/api-key", {"env": "1BAD", "value": "x"})
        assert api("POST", "/api/agents/dev/api-key/remove", {"env": "FAKE_API_KEY"}) == {"removed": True}
        assert read_launch(hub, "dev")["secret_env"] == []
    finally:
        keyring.set_keyring(previous)


def test_removing_an_agent_releases_unstarted_work_and_refuses_work_in_progress(project, api):
    add(api, "orchestrator", name="lead", types="web")
    add(api, "worker", name="dev", types="backend")
    add(api, "worker", name="dev-2", types="backend")
    hub = project / ".agent-hub"
    b = Board(hub / "board.db")
    g = b.create_goal("x", category="web")
    assert b.get_goal(g["id"])["owner"] == "lead"
    t1 = b.create_task("lead", g["id"], "t1", "backend", "", ["ok"], assignee="dev")
    t2 = b.create_task("lead", g["id"], "t2", "backend", "", ["ok"], assignee="dev")
    b.submit_plan(g["id"], "lead")
    b.approve_plan(g["id"])
    b.start_task("dev", t1["id"])
    b.close()
    with pytest.raises(onboarding.SetupError, match=f"T{t1['id']}"):
        api("POST", "/api/agents/dev/remove", {})
    assert (hub / "mcp" / "dev.json").exists()  # 拒绝时配置不动

    b = Board(hub / "board.db")
    b.cancel_task("human", t1["id"])
    b.close()
    r = api("POST", "/api/agents/dev/remove", {})
    assert r["released_tasks"] == [t2["id"]]
    assert not (hub / "mcp" / "dev.json").exists() and not (hub / "launch" / "dev.json").exists()
    b = Board(hub / "board.db")
    assert b.get_task(t2["id"])["assignee"] is None
    with pytest.raises(BoardError):
        b.get_agent("dev")
    b.close()
    assert api("POST", "/api/agents/lead/remove", {})["released_goals"] == [g["id"]]
    b = Board(hub / "board.db")
    assert b.get_goal(g["id"])["owner"] is None
    b.close()
    add(api, "reviewer", name="dev")  # 名字可以重新使用，角色也可以不同


def test_daemon_follows_agents_added_and_removed_while_it_runs(project):
    hub = project / ".agent-hub"
    sup = Supervisor(hub)  # 还没有接入任何 agent
    assert sup.slots == {} and sup.follow_config
    sup.tick(0)
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(1)
    assert list(sup.slots) == ["dev"]
    assert sup.board.list_runtime()["dev"]["state"] == "idle"

    onboarding.add_agent(hub, "broken", "worker", command=["/no/such/agent"], types="backend", no_sandbox=True)
    sup.tick(2)
    rt = sup.board.list_runtime()["broken"]
    assert sup.slots["broken"].paused and rt["state"] == "failed" and "无法启动" in rt["detail"]

    # 黑板上已经移除、配置文件还没删的瞬间，守护进程不能因此停下
    sup.board.remove_agent("broken")
    sup.tick(3)
    assert "broken" not in sup.slots
    onboarding.remove_agent(hub, "dev")
    sup.tick(4)
    assert sup.slots == {}
    sup.board.close()


def test_daemon_started_for_named_agents_does_not_follow_config(project):
    hub = add_agents(project, (("dev", "worker", "backend"),))
    sup = Supervisor(hub, ["dev"])
    onboarding.add_agent(hub, "dev-2", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(0)
    assert list(sup.slots) == ["dev"]
    sup.board.close()


def test_cli_setup_walks_through_the_same_steps(project, monkeypatch, capsys):
    hub = project / ".agent-hub"
    fake = {"id": "fake-agent", "name": "Fake Agent", "status": "已安装", "runnable": True, "sandboxed": True}
    monkeypatch.setattr(onboarding, "scan_candidates", lambda hub=None, **kw: {"agents": [fake]})
    real_candidate = onboarding.candidate_for
    monkeypatch.setattr(onboarding, "candidate_for", lambda agent_id=None, command=None, **kw: real_candidate(
        agent_id, FAKE_ACP_COMMAND, **kw))
    monkeypatch.setattr(onboarding, "start_daemon", lambda hub: 777)
    monkeypatch.setenv("FAKE_ACP_AUTH_FILE", str(project / "logged-in"))
    Path(project / "logged-in").write_text("x")
    answers = iter([
        "",            # 第 2 步：默认添加主 agent
        "1", "", "",   # agent 序号、名字（默认 lead）、分类（通用）
        "",            # 默认添加执行 agent
        "1", "", "",   # 序号、名字（默认 dev）、任务类型（默认 backend）
        "",            # 默认添加验收 agent
        "1", "",       # 序号、名字（默认 qa）
        "",            # 结束添加
        "", "", "", "",  # 第 3 步：三个实例都不放行其他域名（没有建议域名）
        "y",           # 第 5 步：启动守护进程
    ])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    cli_main(["setup", "--yes-tty"])
    out = capsys.readouterr().out
    assert "已接入 lead" in out and "已接入 dev" in out and "已接入 qa" in out
    assert "lead：已登录" in out and "守护进程已在后台启动（pid 777" in out
    assert {n for n, _ in onboarding.configured_agents(hub)} == {"lead", "dev", "qa"}
    assert Board(hub / "board.db").get_agent("dev")["types"] == ["backend"]
    assert (hub / "setup.json").exists()


def test_cli_remove_agent(project, capsys):
    hub = add_agents(project, (("dev", "worker", "backend"),))
    cli_main(["remove-agent", "dev"])
    assert "已移除 dev" in capsys.readouterr().out
    assert not (hub / "mcp" / "dev.json").exists()
    with pytest.raises(SystemExit, match="没有名为 dev"):
        cli_main(["remove-agent", "dev"])


def test_candidate_for_rejects_an_unsandboxable_agent_without_consent(monkeypatch):
    monkeypatch.setattr(Candidate, "sandboxed", property(lambda self: False))
    with pytest.raises(onboarding.SetupError, match="不能在 agent-hub 的沙箱里运行"):
        onboarding.candidate_for("x", FAKE_ACP_COMMAND)
    assert onboarding.candidate_for("x", FAKE_ACP_COMMAND, no_sandbox=True).command


def test_dashboard_assets_include_the_wizard():
    root = Path(__file__).resolve().parents[1] / "src" / "agent_hub" / "webui"
    js = (root / "app.js").read_text(encoding="utf-8")
    assert "openSetup(\"wizard\")" in js and "/api/setup/finish" in js and "/api/agents/${encodeURIComponent(a.name)}/api-key" in js
    assert 'id="setup"' in (root / "index.html").read_text(encoding="utf-8")
    assert ".innerHTML" not in js


# ---------------------------------------------------------------------- #41 评审


def test_paused_agent_resumes_after_reconnecting_with_a_working_command(project):
    hub = project / ".agent-hub"
    sup = Supervisor(hub)
    onboarding.add_agent(hub, "dev", "worker", command=["/no/such/agent"], types="backend", no_sandbox=True)
    sup.tick(0)
    assert sup.slots["dev"].paused and sup.board.list_runtime()["dev"]["state"] == "failed"
    sup.tick(1)
    assert sup.slots["dev"].paused  # 配置没变：保持暂停

    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(2)
    slot = sup.slots["dev"]
    assert not slot.paused and "/no/such/agent" not in slot.launch["command"]
    assert sup.board.list_runtime()["dev"]["state"] in ("idle", "running")
    sup.shutdown()
    sup.board.close()


def test_same_name_recreated_with_another_role_between_ticks_is_managed_by_the_new_role(project):
    hub = project / ".agent-hub"
    sup = Supervisor(hub)
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(0)
    assert sup.slots["dev"].role.value == "worker"

    onboarding.remove_agent(hub, "dev")  # 两次检查之间：删掉，再以同名、不同角色重建
    onboarding.add_agent(hub, "dev", "reviewer", command=FAKE_ACP_COMMAND, no_sandbox=True)
    sup.tick(1)
    slot = sup.slots["dev"]
    args = slot.mcp_config["mcpServers"]["agent-hub"]["args"]
    assert slot.role.value == "reviewer" and args[args.index("--role") + 1] == "reviewer"
    assert sup.agent_cwd(slot) == sup.root  # 不再按执行 agent 的工作区调度
    sup.shutdown()
    sup.board.close()


def test_removed_agent_leaves_its_quota_and_a_new_one_with_the_same_name_can_run(project):
    import time as _time

    hub = project / ".agent-hub"
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    onboarding.add_agent(hub, "dev-2", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    b = Board(hub / "board.db")
    resets = int(_time.time()) + 86400
    b.set_quota("acct-A", "dev", [{"status": "rejected", "resets_at": resets}])
    b.join_quota("acct-A", "dev-2")
    b.close()

    onboarding.remove_agent(hub, "dev")  # 旧账号已用完 → 删除实例 → 同名改用别的供应商重建
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, agent_id="other-vendor", types="backend",
                         no_sandbox=True)
    sup = Supervisor(hub)
    assert sup.board.quota_for_agent("dev") is None
    assert sup._quota_wait(sup.slots["dev"], 0) is False
    quota = sup.board.quota("acct-A")  # 账号本身和共用它的实例不受影响
    assert quota["agents"] == ["dev-2"] and quota["blocked_until"] == resets
    assert sup._quota_wait(sup.slots["dev-2"], 0) is True
    sup.board.close()


def test_concurrent_launch_edits_do_not_lose_each_others_changes(project, tmp_path, monkeypatch):
    import threading
    import time as _time

    import keyring
    from fake_keyring import FileKeyring

    monkeypatch.setenv("FAKE_KEYRING_FILE", str(tmp_path / "keyring.json"))
    previous = keyring.get_keyring()
    keyring.set_keyring(FileKeyring())
    hub = project / ".agent-hub"
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    real = onboarding._launch

    def slow_read(hub_, name):  # 读完后停一下，让并发的请求都在保存前读到旧内容（不加锁时会丢失更新）
        data = real(hub_, name)
        _time.sleep(0.2)
        return data

    monkeypatch.setattr(onboarding, "_launch", slow_read)
    jobs = [lambda: onboarding.set_domains(hub, "dev", add=["a.example.com"]),
            lambda: onboarding.set_domains(hub, "dev", add=["b.example.com"]),
            lambda: onboarding.set_api_key(hub, "dev", "FAKE_API_KEY", "sk-1")]
    errors: list[BaseException] = []

    def run(job):
        try:
            job()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        keyring.set_keyring(previous)
    assert not errors
    launch = read_launch(hub, "dev")
    assert sorted(launch["allowed_domains"]) == ["a.example.com", "b.example.com"]
    assert launch["secret_env"] == ["FAKE_API_KEY"]
    assert not list((hub / "launch").glob("*.tmp"))


def test_same_name_same_role_recreated_within_one_second_replaces_the_slot(project, monkeypatch):
    hub = project / ".agent-hub"
    monkeypatch.setattr(Board, "_now", lambda self: "2026-12-12T00:00:00+00:00")  # 所有操作都在同一秒
    sup = Supervisor(hub)
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(0)
    old = sup.slots["dev"]
    old.failures, old.next_allowed = 3, 10_000.0  # 旧实例正在重试等待

    onboarding.remove_agent(hub, "dev")
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    sup.tick(1)
    new = sup.slots["dev"]
    assert new is not old and new.failures == 0 and new.next_allowed < 10_000.0
    sup.shutdown()
    sup.board.close()


def test_a_slow_remove_does_not_delete_the_config_of_a_concurrent_re_add(project, monkeypatch):
    import threading

    hub = project / ".agent-hub"
    onboarding.add_agent(hub, "dev", "worker", command=FAKE_ACP_COMMAND, types="backend", no_sandbox=True)
    removed, added = threading.Event(), threading.Event()
    real_remove = Board.remove_agent

    def slow_remove(self, name, actor="human"):
        result = real_remove(self, name, actor)
        removed.set()
        added.wait(1)  # 黑板记录删掉后停一下：不加锁时同名接入会在这期间完成
        return result

    monkeypatch.setattr(Board, "remove_agent", slow_remove)
    errors: list[BaseException] = []

    def remove():
        try:
            onboarding.remove_agent(hub, "dev")
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def re_add():
        removed.wait(5)
        try:
            onboarding.add_agent(hub, "dev", "reviewer", command=FAKE_ACP_COMMAND, no_sandbox=True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
        added.set()

    threads = [threading.Thread(target=remove), threading.Thread(target=re_add)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    b = Board(hub / "board.db")
    try:
        assert b.get_agent("dev")["role"] == "reviewer"  # 后完成的接入生效，黑板和配置一致
    finally:
        b.close()
    assert (hub / "mcp" / "dev.json").exists() and read_launch(hub, "dev")
    assert ("dev", onboarding.Role.REVIEWER) in onboarding.configured_agents(hub)
