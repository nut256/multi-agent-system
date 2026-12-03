from __future__ import annotations

import pytest

from agent_hub.board import Board, BoardConfig, BoardError
from conftest import criteria_results


def make_plan(board: Board) -> tuple[int, int, int]:
    g = board.create_goal("待办清单应用", "前后端")
    be = board.create_task("boss", g["id"], "后端接口", "backend", "实现 /todos", ["pytest 通过", "GET /todos 返回数组"], assignee="be")
    fe = board.create_task("boss", g["id"], "前端页面", "frontend", "列表页", ["页面能显示待办"], depends_on=[be["id"]], assignee="fe")
    return g["id"], be["id"], fe["id"]


def deliver(board: Board, worker: str, tid: int) -> None:
    board.start_task(worker, tid)
    board.submit_task(worker, tid, "完成", [{"kind": "branch", "value": f"task/{tid}"}])


def review(board: Board, tid: int, verdict: str, passed: bool = True, comments: str = "") -> dict:
    t = board.start_review("rev", tid)
    return board.submit_review("rev", tid, verdict, criteria_results(t, passed), comments)


def test_full_flow_with_dependency_rejection_and_acceptance(board):
    gid, be, fe = make_plan(board)
    assert board.get_task(be)["status"] == "draft"

    board.submit_plan(gid, "boss")
    assert board.get_goal(gid)["status"] == "plan_review"
    board.approve_plan(gid)
    assert board.get_goal(gid)["status"] == "active"
    assert board.get_task(be)["status"] == "assigned"
    assert board.get_task(fe)["status"] == "blocked"

    with pytest.raises(BoardError, match="依赖"):
        board.start_task("fe", fe)

    deliver(board, "be", be)
    t = review(board, be, "reject", passed=False, comments="缺少测试")
    assert t["status"] == "rejected" and t["reject_count"] == 1
    assert "be" in [x["assignee"] for x in board.inbox("be")["my_tasks"]]

    deliver(board, "be", be)
    t = review(board, be, "pass")
    assert t["status"] == "done"
    assert [r["attempt"] for r in t["reviews"]] == [1, 2]
    assert board.get_task(fe)["status"] == "blocked"  # 有代码分支：验收通过但未合并，仍然阻塞
    board.mark_merged("boss", be)
    assert board.get_task(fe)["status"] == "assigned"  # 合并后才解除阻塞

    deliver(board, "fe", fe)
    review(board, fe, "pass")
    assert board.get_goal(gid)["status"] == "active"  # 最后一个任务还没合并
    board.mark_merged("boss", fe)
    assert board.get_goal(gid)["status"] == "awaiting_acceptance"
    board.accept_goal(gid)
    assert board.get_goal(gid)["status"] == "accepted"


def test_escalates_after_max_rejects_and_reactivate_resets(board):
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    for i in range(3):
        deliver(board, "be", be)
        t = review(board, be, "reject", passed=False, comments="不对")
    assert t["status"] == "escalated"
    assert t["reject_count"] == 3
    assert "3" in t["escalation_reason"]
    assert [x["id"] for x in board.inbox("boss")["escalated_tasks"]] == [be]

    board.update_task("boss", be, acceptance_criteria=["pytest 通过"])
    t = board.reactivate_task("boss", be)
    assert t["status"] == "assigned" and t["reject_count"] == 0


def test_criteria_unclear_escalates_without_counting(board):
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    deliver(board, "be", be)
    board.start_review("rev", be)
    t = board.submit_review("rev", be, "criteria_unclear", comments="“返回数组”没说明字段")
    assert t["status"] == "escalated"
    assert t["reject_count"] == 0


def test_review_validation(board):
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    deliver(board, "be", be)
    t = board.start_review("rev", be)
    with pytest.raises(BoardError, match="逐条"):
        board.submit_review("rev", be, "pass", criteria_results(t)[:1])
    with pytest.raises(BoardError, match="不能是 pass"):
        board.submit_review("rev", be, "pass", criteria_results(t, passed=False))
    with pytest.raises(BoardError, match="要修改什么"):
        board.submit_review("rev", be, "reject", criteria_results(t, passed=False))
    with pytest.raises(BoardError, match="证据"):
        board.submit_review("rev", be, "pass", [{"criterion": c, "passed": True, "evidence": " "} for c in t["acceptance_criteria"]])


def test_task_validation(board):
    g = board.create_goal("x")
    with pytest.raises(BoardError, match="验收标准"):
        board.create_task("boss", g["id"], "t", "backend", "", [])
    with pytest.raises(BoardError, match="不处理 frontend"):
        board.create_task("boss", g["id"], "t", "frontend", "", ["ok"], assignee="be")
    with pytest.raises(BoardError, match="不是执行 agent"):
        board.create_task("boss", g["id"], "t", "backend", "", ["ok"], assignee="rev")
    with pytest.raises(BoardError, match="不存在"):
        board.create_task("boss", g["id"], "t", "backend", "", ["ok"], depends_on=[99])
    a = board.create_task("boss", g["id"], "a", "backend", "", ["ok"])
    b = board.create_task("boss", g["id"], "b", "backend", "", ["ok"], depends_on=[a["id"]])
    with pytest.raises(BoardError, match="循环"):
        board.update_task("boss", a["id"], depends_on=[b["id"]])


def test_self_review_forbidden(tmp_path, clock):
    b = Board(tmp_path / "b.db", clock=clock)
    b.register_agent("boss", "orchestrator")
    b.register_agent("w", "worker", ["backend"])
    g = b.create_goal("x")
    t = b.create_task("boss", g["id"], "t", "backend", "", ["ok"], assignee="w")
    b.submit_plan(g["id"], "boss")
    b.approve_plan(g["id"])
    deliver(b, "w", t["id"])
    with pytest.raises(BoardError, match="自己"):
        b.start_review("w", t["id"])


def test_type_pool_claim(board):
    g = board.create_goal("x")
    t = board.create_task("boss", g["id"], "t", "backend", "", ["ok"])  # 不指派具体 agent
    board.submit_plan(g["id"], "boss")
    board.approve_plan(g["id"])
    assert [x["id"] for x in board.inbox("be")["my_tasks"]] == [t["id"]]
    assert board.inbox("fe")["my_tasks"] == []
    with pytest.raises(BoardError, match="没有指派给你"):
        board.start_task("fe", t["id"])
    assert board.start_task("be", t["id"])["assignee"] == "be"


def test_only_assignee_can_start_and_submit(board):
    board.register_agent("be2", "worker", ["backend"])
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    with pytest.raises(BoardError, match="没有指派给你"):
        board.start_task("be2", be)
    board.start_task("be", be)
    with pytest.raises(BoardError, match="不是由你执行"):
        board.submit_task("be2", be, "x")


def test_stale_agent_tasks_reclaimed(board, clock):
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    board.start_task("be", be)
    clock.advance(1000)
    board.touch("boss")
    clock.advance(1000)  # be 超过 1800 秒没有心跳
    assert sorted(board.sweep_stale()) == ["be", "fe", "rev"]
    t = board.get_task(be)
    assert t["status"] == "assigned" and t["assignee"] is None
    assert [x["status"] for x in board.list_agents(role="worker")] == ["offline", "offline"]
    assert be in [x["id"] for x in board.inbox("boss")["needs_assignment"]]
    board.touch("be")
    assert board.get_agent("be")["online"]


def test_plan_rejection_and_auto_approval(board, tmp_path, clock):
    gid, _, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.reject_plan(gid, "前端拆细一点")
    assert board.get_goal(gid)["status"] == "open"
    box = board.inbox("boss")
    assert [g["id"] for g in box["goals_needing_plan"]] == [gid]
    assert any("前端拆细一点" in m["content"] for m in box["new_messages"])
    assert board.inbox("boss")["new_messages"] == []  # 已读

    b = Board(tmp_path / "auto.db", BoardConfig(require_plan_approval=False), clock=clock)
    b.register_agent("boss", "orchestrator")
    b.register_agent("w", "worker", ["backend"])
    g = b.create_goal("x")
    t = b.create_task("boss", g["id"], "t", "backend", "", ["ok"])
    b.submit_plan(g["id"], "boss")
    assert b.get_goal(g["id"])["status"] == "active"
    assert b.get_task(t["id"])["status"] == "assigned"


def test_message_routing(board):
    gid, be, _ = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    board.post_message("human", "接口加分页", task_id=be)
    board.post_message("human", "只给前端", recipient="fe")
    assert [m["content"] for m in board.inbox("be")["new_messages"]] == ["接口加分页"]
    assert [m["content"] for m in board.inbox("fe")["new_messages"]] == ["只给前端"]
    assert len(board.inbox("boss")["new_messages"]) == 1  # 主 agent 收到无指定收件人的消息
    assert board.inbox("rev")["new_messages"] == []


def test_done_unmerged_and_reopen(board):
    gid, be, fe = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    deliver(board, "be", be)
    review(board, be, "pass")
    assert [t["id"] for t in board.inbox("boss")["done_unmerged"]] == [be]
    board.mark_merged("boss", be)
    assert board.inbox("boss")["done_unmerged"] == []
    deliver(board, "fe", fe)
    review(board, fe, "pass")
    board.mark_merged("boss", fe)
    board.reopen_goal(gid, "还要加删除功能")
    assert board.get_goal(gid)["status"] == "active"
    assert [g["id"] for g in board.inbox("boss")["goals_needing_plan"]] == [gid]


def test_task_without_code_artifacts_unblocks_on_done(board):
    g = board.create_goal("x")
    a = board.create_task("boss", g["id"], "调研", "backend", "", ["写出结论"], assignee="be")
    b = board.create_task("boss", g["id"], "实现", "backend", "", ["ok"], depends_on=[a["id"]], assignee="be")
    board.submit_plan(g["id"], "boss")
    board.approve_plan(g["id"])
    board.start_task("be", a["id"])
    board.submit_task("be", a["id"], "结论见留言", [{"kind": "text", "value": "用方案 A"}])
    review(board, a["id"], "pass")
    assert board.get_task(b["id"])["status"] == "assigned"  # 没有代码分支，无需合并


def test_type_warnings(board):
    g = board.create_goal("x")
    t = board.create_task("boss", g["id"], "文档", "docs", "", ["ok"])
    assert t["warnings"] and "docs" in t["warnings"][0] and "backend" in t["warnings"][0]
    assert board.create_task("boss", g["id"], "接口", "backend", "", ["ok"])["warnings"] == []
    plan = board.submit_plan(g["id"], "boss")
    assert len(plan["warnings"]) == 1 and plan["warnings"][0].startswith(f"T{t['id']}")
    board.set_agent_types("be", ["backend", "docs"])
    assert board.type_warnings("docs") == []


def test_type_warning_when_all_capable_offline(board, clock):
    clock.advance(2000)
    board.touch("boss")
    board.sweep_stale()
    assert "离线" in board.type_warnings("backend")[0]


def test_set_agent_types_takes_effect_immediately(board):
    g = board.create_goal("x")
    t = board.create_task("boss", g["id"], "文档", "docs", "", ["ok"])
    board.submit_plan(g["id"], "boss")
    board.approve_plan(g["id"])
    assert board.inbox("be")["my_tasks"] == []
    board.set_agent_types("be", ["backend", "docs"])
    box = board.inbox("be")
    assert box["my_types"] == ["backend", "docs"]
    assert [x["id"] for x in box["my_tasks"]] == [t["id"]]
    with pytest.raises(BoardError, match="验收 agent，没有任务类型"):
        board.set_agent_types("rev", ["docs"])
    with pytest.raises(BoardError, match="至少"):
        board.set_agent_types("be", [" "])


def test_human_messages_read_tracking(board):
    board.post_message("boss", "请决定 A 还是 B", recipient="human")
    board.post_message("boss", "给 be 的", recipient="be")
    first = board.human_messages()
    assert [m["content"] for m in first] == ["请决定 A 还是 B"] and first[0]["unread"]
    assert board.human_messages() == []  # 已读
    board.post_message("boss", "第二条", recipient="human")
    assert [m["content"] for m in board.human_messages()] == ["第二条"]
    allm = board.human_messages(include_read=True)
    assert [m["content"] for m in allm] == ["请决定 A 还是 B", "第二条"]
    assert not any(m["unread"] for m in allm)


def test_cancel_dependency_warns(board):
    gid, be, fe = make_plan(board)
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    board.cancel_task("boss", be, "不需要了")
    msgs = board.inbox("boss")["new_messages"]
    assert any(f"T{fe}" in m["content"] for m in msgs)
