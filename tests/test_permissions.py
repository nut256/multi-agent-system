"""Claude Code 适配器使用的安全配置（settings 文件）。issue #30 第 2 步换成统一沙箱后会改写。"""

from __future__ import annotations

import json

from agent_hub.cli import main as cli_main
from agent_hub.permissions import abs_rule, build_settings, load_policy
from conftest import FAKE_ACP_COMMAND, add_agents


def rules(settings):
    p = settings["permissions"]
    return p["allow"], p["deny"]


def test_common_settings(tmp_path):
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    s = build_settings("worker", tmp_path, hub, load_policy(hub), name="w")
    allow, deny = rules(s)
    assert s["permissions"]["defaultMode"] == "dontAsk"
    assert s["permissions"]["disableBypassPermissionsMode"] == "disable"
    assert "mcp__agent-hub" in allow and "Read" in allow
    assert {"WebFetch", "WebSearch", "Bash(git push *)", "Read(~/.ssh/**)", f"Read({abs_rule(tmp_path / '.env')})"} <= set(deny)
    assert f"Edit({abs_rule(hub)}/**)" in deny
    sb = s["sandbox"]
    assert sb["enabled"] and sb["failIfUnavailable"] and sb["allowUnsandboxedCommands"] is False
    assert sb["filesystem"]["denyWrite"] == [str(hub.resolve()), str(tmp_path.resolve() / ".git")]
    assert sb["filesystem"]["allowWrite"] == [str(tmp_path.resolve() / ".worktrees" / "agents" / "w")]
    assert sb["network"]["allowedDomains"] == []


def test_no_wildcard_read_rules_inside_project(tmp_path):
    """带通配符的项目内 Read 规则会让沙箱用 tmpfs 盖住整个项目目录（实测）。"""
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    for role in ("orchestrator", "worker", "reviewer"):
        for rule in build_settings(role, tmp_path, hub, load_policy(hub))["permissions"]["deny"]:
            if rule.startswith("Read(") and not rule.startswith("Read(~/"):
                assert "*" not in rule, rule


def test_role_differences(tmp_path):
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    policy = load_policy(hub)
    worker_allow, worker_deny = rules(build_settings("worker", tmp_path, hub, policy, name="w"))
    assert f"Edit({abs_rule(tmp_path / '.worktrees' / 'agents' / 'w')}/**)" in worker_allow
    assert "Edit" not in worker_deny
    # 不带名字的 worker 拿不到编辑权限
    assert "Edit" in rules(build_settings("worker", tmp_path, hub, policy))[1]
    for role in ("orchestrator", "reviewer"):
        allow, deny = rules(build_settings(role, tmp_path, hub, policy))
        assert {"Edit", "Write", "NotebookEdit"} <= set(deny)
        assert not any(r.startswith("Edit(") for r in allow)


def test_abs_rule_uses_double_slash(tmp_path):
    assert abs_rule(tmp_path).startswith("//") and not abs_rule(tmp_path).startswith("///")


def test_policy_customization(tmp_path):
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    load_policy(hub)  # 写出默认策略
    policy_file = hub / "policy.json"
    data = json.loads(policy_file.read_text(encoding="utf-8"))
    data["network_allowed_domains"] = ["pypi.org"]
    data["roles"]["worker"]["allow"] = ["Bash(npm test *)"]
    data["roles"]["reviewer"]["deny"] = ["Bash(rm *)"]
    policy_file.write_text(json.dumps(data), encoding="utf-8")
    policy = load_policy(hub)
    assert policy["roles"]["orchestrator"] == {"allow": [], "deny": []}  # 缺失的用默认值补齐
    w = build_settings("worker", tmp_path, hub, policy)
    assert "Bash(npm test *)" in w["permissions"]["allow"]
    assert w["sandbox"]["network"]["allowedDomains"] == ["pypi.org"]
    assert "Bash(rm *)" in build_settings("reviewer", tmp_path, hub, policy)["permissions"]["deny"]

    data["sandbox"] = False
    policy_file.write_text(json.dumps(data), encoding="utf-8")
    assert "sandbox" not in build_settings("worker", tmp_path, hub, load_policy(hub))


def test_policy_apply_only_touches_agents_whose_adapter_uses_it(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = tmp_path / ".agent-hub"
    assert not (hub / "claude").exists()  # init 不接入任何 agent，也不生成任何 agent 专属配置
    add_agents(tmp_path, agent="claude-acp")  # 三个 Claude Code 实例（启动命令换成假 agent）
    add_agents(tmp_path, agents=(("other", "worker", "backend"),))  # 一个通用 agent
    policy = json.loads((hub / "policy.json").read_text(encoding="utf-8"))
    policy["roles"]["worker"]["allow"] = ["Bash(make *)"]
    (hub / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    capsys.readouterr()
    cli_main(["policy", "apply"])
    assert "3 个 agent" in capsys.readouterr().out
    worker = json.loads((hub / "claude" / "worker.json").read_text(encoding="utf-8"))
    assert "Bash(make *)" in worker["permissions"]["allow"]
    assert not (hub / "claude" / "other.json").exists()

    # 实例改用其他 agent 时，清理原来的 agent 专属配置
    cli_main(["add-agent", "worker", "--role", "worker", "--types", "backend", "--command", FAKE_ACP_COMMAND,
              "--allow-unsandboxed"])
    assert not (hub / "claude" / "worker.json").exists()
