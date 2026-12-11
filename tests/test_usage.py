"""用量（#30 第 3 步）：记录每一轮的用量和费用、按 agent / 任务 / 账号汇总、额度用完时等待（同账号的实例一起等）。

数据都来自 agent 经 ACP 报告的内容（这里用假的 ACP agent 模拟）；agent 没有报告的项保持为空，不估算。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_hub.adapters import GENERIC
from agent_hub.adapters.claude import ClaudeAdapter
from agent_hub.board import Board
from agent_hub.cli import main as cli_main
from agent_hub.supervisor import Supervisor, SupervisorConfig
from conftest import add_agents


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    for key in [k for k in os.environ if k.startswith("FAKE_ACP_")]:
        monkeypatch.delenv(key)
    cli_main(["init"])
    return add_agents(tmp_path, (("lead", "orchestrator", ""), ("dev", "worker", "backend"), ("dev2", "worker", "backend")))


def one_task(hub: Path, assignee: str = "dev") -> int:
    b = Board(hub / "board.db")
    g = b.create_goal("x")
    t = b.create_task("lead", g["id"], "t", "backend", "", ["ok"], assignee=assignee)
    b.submit_plan(g["id"], "lead")
    b.approve_plan(g["id"])
    b.close()
    return t["id"]


def run_round(hub: Path, name: str, now: float = 0) -> Supervisor:
    sup = Supervisor(hub, [name], SupervisorConfig(max_resume=0))
    sup.tick(now)
    slot = sup.slots[name]
    if slot.proc is not None:
        slot.proc.wait(timeout=60)
        sup.tick(now + 1)
    return sup


def test_a_round_records_tokens_cost_model_and_task(hub, monkeypatch, capsys):
    tid = one_task(hub)
    monkeypatch.setenv("FAKE_ACP_USAGE", "120,30,500,2000")
    monkeypatch.setenv("FAKE_ACP_COST", "0.25")
    sup = run_round(hub, "dev")
    rec = sup.board.usage_records(agent="dev")[0]
    assert (rec["input_tokens"], rec["output_tokens"], rec["cache_read_tokens"], rec["cache_write_tokens"]) == (120, 30, 500, 2000)
    assert rec["total_tokens"] == 2650 and rec["cost_amount"] == 0.25 and rec["cost_currency"] == "USD"
    assert rec["model"] == "fake-model-1" and (rec["context_used"], rec["context_size"]) == (1200, 200000)
    assert rec["task_id"] == tid and rec["kind"] == "cycle" and rec["stop_reason"] == "end_turn" and rec["exit_code"] == 0
    assert not list((hub / "logs" / "dev").glob("*.result.json"))  # 记进黑板后结果文件删除
    sup.board.close()

    capsys.readouterr()
    cli_main(["usage"])
    out = capsys.readouterr().out
    assert "dev" in out and "合计 2.6k" in out and "0.25 USD" in out
    cli_main(["usage", "--by", "task"])
    assert f"T{tid}" in capsys.readouterr().out
    cli_main(["usage", "--runs"])
    assert "end_turn" in capsys.readouterr().out


def test_missing_usage_is_unknown_not_zero(hub, capsys):
    one_task(hub)
    sup = run_round(hub, "dev")  # 假 agent 什么都不报告
    rec = sup.board.usage_records(agent="dev")[0]
    assert rec["total_tokens"] is None and rec["cost_amount"] is None
    sup.board.close()
    capsys.readouterr()
    cli_main(["usage"])
    out = capsys.readouterr().out
    assert "1 轮没有报告用量" in out and "费用 未报告" in out and "额度：还没有 agent 报告过额度信息" in out


def test_account_is_kept_without_the_email(hub, monkeypatch):
    one_task(hub)
    monkeypatch.setenv("FAKE_ACP_ACCOUNT", "someone@example.com")
    monkeypatch.setenv("FAKE_ACP_USAGE", "1,1")
    sup = run_round(hub, "dev")
    rec = sup.board.usage_records(agent="dev")[0]
    quota = sup.board.quota_for_agent("dev")
    assert rec["account_key"] and "someone" not in rec["account_key"]
    assert quota["label"] == "Fake Pro" and quota["agents"] == ["dev"]
    dump = json.dumps([rec, quota], ensure_ascii=False)
    assert "someone@example.com" not in dump  # 黑板里不存邮箱
    sup.board.close()


def test_exhausted_quota_makes_every_instance_of_that_account_wait(hub, monkeypatch, capsys):
    """同一个账号的实例共用额度：一个实例报告额度用完，另一个也不启动，等到重置时间。"""
    one_task(hub, "dev")
    one_task(hub, "dev2")
    monkeypatch.setenv("FAKE_ACP_ACCOUNT", "shared@example.com")
    run_round(hub, "dev2").board.close()  # dev2 先跑一轮：知道它属于这个账号
    reset = int(time.time()) + 3600
    monkeypatch.setenv("FAKE_ACP_QUOTA", json.dumps({"windows": {
        "five_hour": {"utilization": 1.0, "resetsAt": reset, "status": "rejected"},
        "seven_day": {"utilization": 0.4, "resetsAt": reset + 86400, "status": "allowed"}}}))
    run_round(hub, "dev").board.close()  # dev 报告：5 小时窗口已用完
    board = Board(hub / "board.db")
    quota = board.quota_for_agent("dev")
    assert quota["agents"] == ["dev", "dev2"] and quota["blocked_until"] == reset
    assert [w["name"] for w in quota["windows"]] == ["five_hour", "seven_day"]

    board.post_message("human", "再看看", recipient="dev2")  # dev2 有新的待办
    sup = Supervisor(hub, ["dev2"])
    sup.tick(100)
    assert sup.slots["dev2"].proc is None  # 额度用完：不启动
    rt = sup.board.list_runtime()["dev2"]
    assert rt["state"] == "rate_limited" and "共用账号" in rt["detail"] and "dev" in rt["detail"]
    assert sup.slots["dev2"].next_allowed > 100 + 3500
    assert any("额度已用完" in m["content"] for m in sup.board.human_messages())

    capsys.readouterr()
    cli_main(["usage", "--by", "account"])
    out = capsys.readouterr().out
    assert "Fake Pro" in out and "five_hour：100%" in out and "已用完" in out

    board.conn.execute("UPDATE quotas SET blocked_until=?", (time.time() - 10,))  # 已经重置
    sup.slots["dev2"].next_allowed = 0
    sup.tick(200)
    assert sup.slots["dev2"].proc is not None  # 重置后照常启动
    sup.slots["dev2"].proc.wait(timeout=60)
    sup.board.close()
    board.close()


def test_quota_windows_are_parsed_per_agent():
    claude = ClaudeAdapter().parse_quota({"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.58, "resetsAt": 1796996400, "status": "allowed"}}})
    assert claude == [{"name": "five_hour", "utilization": 0.58, "resets_at": 1796996400, "status": "allowed"}]
    listed = GENERIC.parse_quota({"windows": [{"name": "daily", "utilization": 0.2, "resetsAt": 5}]})
    assert listed == [{"name": "daily", "utilization": 0.2, "resets_at": 5, "status": None}]
    single = GENERIC.parse_quota({"status": "rejected", "resetsAt": 9})
    assert single == [{"name": "limit", "utilization": None, "resets_at": 9, "status": "rejected"}]
    assert GENERIC.parse_quota(None) == [] and GENERIC.parse_quota("x") == []  # 额度未知


def test_usage_is_on_the_dashboard(hub, monkeypatch):
    from agent_hub.web import Dashboard

    one_task(hub)
    monkeypatch.setenv("FAKE_ACP_USAGE", "10,5")
    monkeypatch.setenv("FAKE_ACP_QUOTA", json.dumps({"windows": [{"name": "daily", "utilization": 0.3, "resetsAt": 1}]}))
    run_round(hub, "dev").board.close()
    board = Board(hub / "board.db")
    d = Dashboard(board)
    overview = d.overview()
    assert overview["usage"]["by_agent"]["dev"]["total_tokens"] == 15
    assert overview["usage"]["quotas"][0]["windows"][0]["name"] == "daily"
    detail = d.usage({})
    assert detail["recent"][0]["agent"] == "dev" and detail["by_task"][0]["key"] is not None
    board.close()


# ----------------------------------------------------------------------
# #39 评审的三个问题
# ----------------------------------------------------------------------

def test_account_only_report_keeps_an_exhausted_quota(hub, monkeypatch):
    """A 已报告共享账号额度用完；之前就在运行的 B 稍后结束，只报告了账号、没有额度：不能清掉 A 写下的等待。"""
    one_task(hub, "dev")
    reset = int(time.time()) + 3600
    monkeypatch.setenv("FAKE_ACP_ACCOUNT", "shared@example.com")
    monkeypatch.setenv("FAKE_ACP_QUOTA", json.dumps({"windows": {"five_hour": {"utilization": 1.0, "resetsAt": reset,
                                                                            "status": "rejected"}}}))
    run_round(hub, "dev").board.close()
    board = Board(hub / "board.db")
    source = board.quota_for_agent("dev")["source"]
    assert board.quota(source)["blocked_until"] == reset

    sup = Supervisor(hub, ["dev2"])  # B 这一轮的结果：只有账号
    slot = sup.slots["dev2"]
    slot.result_path = hub / "b.result.json"
    slot.result_path.write_text(json.dumps({"version": 1, "exit_code": 0, "account": {"key": source, "label": "Fake Pro"}}))
    sup._record_usage(slot, None)
    quota = board.quota(source)
    assert quota["blocked_until"] == reset and quota["windows"][0]["status"] == "rejected"  # 限制还在
    assert quota["agents"] == ["dev", "dev2"]  # 归属照常更新
    sup.board.close()
    board.close()


def test_same_email_at_different_vendors_does_not_share_a_quota():
    from agent_hub.acp_runner import _account

    def params(email, account_id=None):
        account = {"plan": "Pro", "email": email}
        if account_id:
            account["id"] = account_id
        return {"authStatus": {"kind": "account", "account": account}}

    a = _account(params("me@example.com", "acct-1"), "anthropic")
    b = _account(params("me@example.com", "acct-2"), "openai")
    assert a["key"] != b["key"]  # 跨厂商同邮箱：不共享
    assert _account(params("me@example.com"), "anthropic")["key"] != _account(params("me@example.com"), "openai")["key"]
    assert _account(params("me@example.com", "acct-1"), "anthropic") == a  # 同厂商同账号：仍然共享
    assert "me@example.com" not in json.dumps(a)


def test_quota_domain_comes_from_the_adapter():
    from agent_hub.runtime import AgentRuntime

    claude = AgentRuntime({"agent": "claude-acp", "command": ["npx"]})
    other = AgentRuntime({"agent": "codex-acp", "command": ["codex"]})
    assert claude.adapter.quota_domain(claude.launch) == "anthropic"
    assert other.adapter.quota_domain(other.launch) == "codex-acp"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 信号")
def test_foreground_run_records_usage_after_being_cancelled(hub, monkeypatch):
    """前台运行被中断：运行器取消收尾时写出的用量也要入库，只记一次（#39 评审）。"""
    import signal
    import subprocess
    import sys

    one_task(hub)
    monkeypatch.setenv("FAKE_ACP_COST", "0.3")  # 在开始等待之前报告费用
    monkeypatch.setenv("FAKE_ACP_SLEEP", "60")
    proc = subprocess.Popen([sys.executable, "-c", "from agent_hub.cli import main; main(['start', 'dev'])"],
                            cwd=hub.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(4)  # 等会话进入 prompt
        proc.send_signal(signal.SIGTERM)  # 和 Ctrl-C 一样处理
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    board = Board(hub / "board.db")
    records = board.usage_records(agent="dev")
    assert len(records) == 1 and records[0]["cost_amount"] == 0.3 and records[0]["stop_reason"] in (None, "cancelled")
    assert not list((hub / "logs" / "dev").glob("*.result.json"))
    board.close()
