"""多个主 agent 按分类分管目标（issue #15）：分派、范围、负责人核对、转交和改派。"""

from __future__ import annotations

import json
import sqlite3

import anyio
import pytest
from mcp import Client

from agent_hub.board import Board, BoardConfig, BoardError
from agent_hub.cli import main as cli_main
from agent_hub.server import build_server
from conftest import FAKE_ACP_COMMAND, add_agents, criteria_results

AGENT = ["--command", FAKE_ACP_COMMAND, "--allow-unsandboxed"]
from test_server import data


@pytest.fixture
def board(tmp_path, clock):
    """fe-lead 分管 frontend，be-lead 分管 backend，boss 是通用主 agent。"""
    b = Board(tmp_path / "board.db", BoardConfig(require_plan_approval=False), clock=clock)
    b.register_agent("boss", "orchestrator")
    b.register_agent("fe-lead", "orchestrator", ["frontend"])
    b.register_agent("be-lead", "orchestrator", ["backend"])
    b.register_agent("rev", "reviewer")
    b.register_agent("be", "worker", ["backend"])
    yield b
    b.close()


def plan_ids(board: Board, name: str) -> list[int]:
    return [g["id"] for g in board.inbox(name)["goals_needing_plan"]]


def test_routes_by_category_with_generalist_fallback(board):
    fe = board.create_goal("搜索页", category="frontend")
    be = board.create_goal("搜索接口", category="backend")
    plain = board.create_goal("整理需求")
    other = board.create_goal("写文案", category="copywriting")  # 没人分管：交给通用主 agent
    assert (fe["owner"], be["owner"], plain["owner"], other["owner"]) == ("fe-lead", "be-lead", "boss", "boss")
    assert fe["category"] == "frontend" and plain["category"] is None
    assert board.human_messages() == []  # 有通用主 agent 兜底时不需要提醒人


def test_same_category_goes_to_least_busy_and_prefers_online(board, clock):
    board.register_agent("fe-2", "orchestrator", ["frontend"])
    owners = [board.create_goal(f"页面 {i}", category="frontend")["owner"] for i in range(4)]
    assert owners == ["fe-2", "fe-lead", "fe-2", "fe-lead"]  # 一样多时按名字，之后交替
    board.conn.execute("UPDATE agents SET online=0 WHERE name='fe-2'")
    assert board.create_goal("页面 5", category="frontend")["owner"] == "fe-lead"  # 在线的优先


def test_without_generalist_goes_to_least_busy_and_tells_human(tmp_path, clock):
    b = Board(tmp_path / "b.db", clock=clock)
    b.register_agent("fe-lead", "orchestrator", ["frontend"])
    b.register_agent("be-lead", "orchestrator", ["backend"])
    b.create_goal("前端", category="frontend")
    g = b.create_goal("写文案", category="copywriting")
    assert g["owner"] == "be-lead"  # 手上目标最少
    note = b.human_messages()[-1]["content"]
    assert "copywriting 没有分管的主 agent" in note and "be-lead" in note


def test_no_orchestrator_leaves_goal_unassigned(tmp_path, clock):
    b = Board(tmp_path / "b.db", clock=clock)
    assert b.create_goal("x")["owner"] is None


def test_inbox_and_messages_are_scoped_to_the_owner(board):
    fe = board.create_goal("搜索页", category="frontend")
    be = board.create_goal("搜索接口", category="backend")
    assert plan_ids(board, "fe-lead") == [fe["id"]] and plan_ids(board, "be-lead") == [be["id"]]
    assert plan_ids(board, "boss") == []
    assert board.inbox("fe-lead")["my_categories"] == ["frontend"]
    board.post_message("human", "按钮放右上角", goal_id=fe["id"])
    board.post_message("human", "大家注意代码规范")  # 不属于任何目标：所有主 agent 都看得到
    fe_msgs = [m["content"] for m in board.inbox("fe-lead")["new_messages"]]
    be_msgs = [m["content"] for m in board.inbox("be-lead")["new_messages"]]
    assert fe_msgs == ["按钮放右上角", "大家注意代码规范"] and be_msgs == ["大家注意代码规范"]
    # 守护进程只为负责人拉起
    assert any(k.startswith(f"plan:{fe['id']}:") for k in board.peek_work("fe-lead")["keys"])
    assert not any(k.startswith(f"plan:{fe['id']}:") for k in board.peek_work("be-lead")["keys"])


def test_only_the_owner_can_change_a_goal_and_its_tasks(board):
    g = board.create_goal("搜索接口", category="backend")
    with pytest.raises(BoardError, match="由 be-lead 负责"):
        board.create_task("fe-lead", g["id"], "接口", "backend", "", ["ok"])
    t = board.create_task("be-lead", g["id"], "接口", "backend", "", ["ok"], assignee="be")
    for call in (lambda: board.update_task("boss", t["id"], title="改"),
                 lambda: board.assign_task("boss", t["id"], None),
                 lambda: board.submit_plan(g["id"], "fe-lead"),
                 lambda: board.cancel_task("fe-lead", t["id"], "不要了")):
        with pytest.raises(BoardError, match="由 be-lead 负责"):
            call()
    board.submit_plan(g["id"], "be-lead")
    board.cancel_task("human", t["id"], "人可以直接处理")  # 人不受限制
    assert board.get_task(t["id"])["status"] == "cancelled"


def test_escalations_and_merges_go_to_the_owner(board):
    g = board.create_goal("搜索接口", category="backend")
    t = board.create_task("be-lead", g["id"], "接口", "backend", "", ["ok"], assignee="be", max_rejects=1)
    board.submit_plan(g["id"], "be-lead")
    board.start_task("be", t["id"])
    board.submit_task("be", t["id"], "完成", [{"kind": "branch", "value": "task/1"}])
    claim = board.start_review("rev", t["id"])
    board.submit_review("rev", t["id"], "reject", criteria_results(claim, False), "不行")
    assert [x["id"] for x in board.inbox("be-lead")["escalated_tasks"]] == [t["id"]]
    assert board.inbox("boss")["escalated_tasks"] == [] and board.inbox("fe-lead")["escalated_tasks"] == []
    with pytest.raises(BoardError, match="由 be-lead 负责"):
        board.reactivate_task("boss", t["id"])
    board.reactivate_task("be-lead", t["id"])
    board.start_task("be", t["id"])
    board.submit_task("be", t["id"], "改好了", [{"kind": "branch", "value": "task/1"}])
    claim = board.start_review("rev", t["id"])
    board.submit_review("rev", t["id"], "pass", criteria_results(claim))
    assert [x["id"] for x in board.inbox("be-lead")["done_unmerged"]] == [t["id"]]
    assert board.inbox("boss")["done_unmerged"] == []
    with pytest.raises(BoardError, match="由 be-lead 负责"):
        board.mark_merged("fe-lead", t["id"])
    assert board.mark_merged("be-lead", t["id"])["merged"]


def test_unowned_goals_are_claimed_by_the_generalist(tmp_path, clock):
    b = Board(tmp_path / "b.db", clock=clock)
    g = b.create_goal("升级前的目标")  # 还没有任何主 agent：没有负责人
    b.register_agent("boss", "orchestrator")
    b.register_agent("fe-lead", "orchestrator", ["frontend"])
    assert plan_ids(b, "boss") == [g["id"]] and plan_ids(b, "fe-lead") == []
    with pytest.raises(BoardError, match="不归你分管"):
        b.create_task("fe-lead", g["id"], "t", "backend", "", ["ok"])
    b.create_task("boss", g["id"], "t", "backend", "", ["ok"])
    assert b.get_goal(g["id"])["owner"] == "boss"  # 第一次处理时认领


def test_transfer_and_reassign(board):
    g = board.create_goal("搜索页")  # 交给了通用的 boss
    with pytest.raises(BoardError, match="说明原因"):
        board.reassign_goal(g["id"], "boss", owner="fe-lead")
    with pytest.raises(BoardError, match="不是你负责的目标"):
        board.reassign_goal(g["id"], "be-lead", owner="fe-lead", reason="抢")
    moved = board.reassign_goal(g["id"], "boss", owner="fe-lead", reason="这是前端页面")
    assert moved["owner"] == "fe-lead"
    assert [m["content"] for m in board.inbox("fe-lead")["new_messages"]] == ["[目标转交给你] G1「搜索页」：这是前端页面"]
    assert plan_ids(board, "fe-lead") == [g["id"]] and plan_ids(board, "boss") == []
    # 人改分类后按规则重新分派
    assert board.reassign_goal(g["id"], category="backend")["owner"] == "be-lead"
    assert board.get_goal(g["id"])["category"] == "backend"
    with pytest.raises(BoardError, match="不是主 agent"):
        board.reassign_goal(g["id"], owner="be")
    board.cancel_goal(g["id"])
    with pytest.raises(BoardError, match="已经取消"):
        board.reassign_goal(g["id"], owner="boss")


def test_orchestrator_categories_can_be_changed(board):
    board.set_agent_types("fe-lead", ["frontend", "docs"])
    assert board.create_goal("文档", category="docs")["owner"] == "fe-lead"
    board.set_agent_types("fe-lead", [])  # 改成通用主 agent
    assert board.get_agent("fe-lead")["types"] == []
    with pytest.raises(BoardError, match="至少要有一种"):
        board.set_agent_types("be", [])


def test_old_database_gets_goal_columns(tmp_path):
    db = tmp_path / "old.db"
    Board(db).close()
    con = sqlite3.connect(db)  # 模拟升级前：goals 表没有 category / owner
    con.executescript("""
        ALTER TABLE goals RENAME TO goals_new;
        CREATE TABLE goals (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        DROP TABLE goals_new;
        INSERT INTO goals (title, status, created_by, created_at, updated_at) VALUES ('旧目标', 'open', 'human', 't', 't');
    """)
    con.commit()
    con.close()
    b = Board(db)
    g = b.get_goal(1)
    assert g["category"] is None and g["owner"] is None
    b.register_agent("boss", "orchestrator")
    assert plan_ids(b, "boss") == [1]


def test_mcp_tools_for_categories(board):
    g = board.create_goal("搜索页")

    async def run():
        async with Client(build_server(board, "boss", "orchestrator")) as c:
            mine = data(await c.call_tool("list_goals", {"mine_only": True}))["goals"]
            assert [x["id"] for x in mine] == [g["id"]] and mine[0]["owner"] == "boss"
            moved = data(await c.call_tool("transfer_goal", {"goal_id": g["id"], "to": "fe-lead", "reason": "前端页面"}))
            assert moved["owner"] == "fe-lead"
            assert data(await c.call_tool("list_goals", {"mine_only": True}))["goals"] == []
            res = await c.call_tool("create_task", {"goal_id": g["id"], "title": "t", "type": "backend",
                                                    "description": "", "acceptance_criteria": ["ok"]})
            assert res.is_error and "由 fe-lead 负责" in res.content[0].text

    anyio.run(run)


def test_cli_category_assign_and_offline_registration(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    add_agents(tmp_path)
    cli_main(["add-agent", "fe-lead", "--role", "orchestrator", "--types", "frontend", *AGENT])
    b = Board(tmp_path / ".agent-hub" / "board.db")
    lead = b.get_agent("fe-lead")
    assert lead["types"] == ["frontend"] and lead["online"] is False  # 只登记配置，还没启动
    capsys.readouterr()
    cli_main(["goal", "new", "搜索页", "-c", "frontend"])
    assert "由 fe-lead 负责拆分" in capsys.readouterr().out
    cli_main(["goal", "new", "整理需求"])
    assert "由 orchestrator 负责拆分" in capsys.readouterr().out  # 通用主 agent
    cli_main(["goal", "assign", "2", "--to", "fe-lead", "-m", "也是前端"])
    assert "G2 现在由 fe-lead 负责" in capsys.readouterr().out
    cli_main(["goal", "list", "--owner", "fe-lead"])
    out = capsys.readouterr().out
    assert "搜索页" in out and "整理需求" in out and "[frontend / fe-lead]" in out
    cli_main(["set-types", "fe-lead", "-"])
    assert "通用（不分管特定分类）" in capsys.readouterr().out


def test_web_create_with_category_and_assign(tmp_path):
    import http.client
    import threading

    from agent_hub.web import make_server

    b = Board(tmp_path / "b.db")
    b.register_agent("boss", "orchestrator")
    b.register_agent("fe-lead", "orchestrator", ["frontend"])
    server = make_server(b, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def post(path, body):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", path, body=json.dumps(body).encode(),
                     headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-Agent-Hub": "1"})
        res = conn.getresponse()
        payload = json.loads(res.read())
        conn.close()
        return res.status, payload

    try:
        status, g = post("/api/goals", {"title": "搜索页", "category": "frontend"})
        assert status == 200 and g["owner"] == "fe-lead"
        status, g = post(f"/api/goals/{g['id']}/assign", {"owner": "boss", "message": "先由通用的看看"})
        assert status == 200 and g["owner"] == "boss"
        assert post("/api/goals", {"title": "x", "category": 3})[0] == 400
    finally:
        server.shutdown()
        server.server_close()


def test_add_agent_role_conflict_keeps_existing_config(tmp_path, monkeypatch):
    """同名但角色不同：先校验再写文件，原有配置不被覆盖（#22）。"""
    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    files = [hub / "mcp" / "worker.json", hub / "launch" / "worker.json"]
    before = [f.read_text() for f in files]
    with pytest.raises(SystemExit, match="已登记为 worker"):
        cli_main(["add-agent", "worker", "--role", "orchestrator", "--agent", "other", *AGENT])
    assert [f.read_text() for f in files] == before
    assert Board(hub / "board.db").get_agent("worker")["role"] == "worker"


def test_add_agent_rolls_back_registration_when_writing_fails(tmp_path, monkeypatch):
    import agent_hub.cli as cli

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])

    def fail(*args, **kwargs):
        raise OSError("磁盘已满")

    monkeypatch.setattr(cli, "write_launch", fail)
    with pytest.raises(OSError):
        cli_main(["add-agent", "new-lead", "--role", "orchestrator", "--types", "frontend", *AGENT])
    with pytest.raises(BoardError, match="new-lead"):
        Board(tmp_path / ".agent-hub" / "board.db").get_agent("new-lead")  # 登记已撤销
