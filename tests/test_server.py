"""通过真实的 MCP 客户端（进程内）调用服务，验证按角色暴露工具和完整流程。"""

from __future__ import annotations

import json

import anyio
from mcp import Client

from agent_hub.board import Board
from agent_hub.server import build_server


def data(result) -> dict:
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


async def tool_names(server) -> set[str]:
    async with Client(server) as c:
        return {t.name for t in (await c.list_tools()).tools}


def test_tools_are_scoped_by_role(tmp_path):
    board = Board(tmp_path / "b.db")

    async def run():
        common = {"whoami", "wait_for_work", "check_inbox", "get_task", "get_goal", "post_message"}
        orch = await tool_names(build_server(board, "boss", "orchestrator"))
        worker = await tool_names(build_server(board, "w", "worker", ["backend"]))
        rev = await tool_names(build_server(board, "r", "reviewer"))
        assert common <= orch and common <= worker and common <= rev
        assert {"create_task", "submit_plan", "assign_task", "reactivate_task", "merge_task", "mark_merged"} <= orch
        assert worker - common == {"start_task", "prepare_workspace", "commit_work", "sync_workspace", "submit_task"}
        assert rev - common == {"get_review_assignment", "submit_review"}  # 不能自己挑选要验收的版本

    anyio.run(run)


def test_role_instructions_are_sent(tmp_path):
    board = Board(tmp_path / "b.db")

    async def run():
        async with Client(build_server(board, "be-1", "worker", ["backend", "test"])) as c:
            assert "执行 agent" in c.instructions
            assert "be-1" in c.instructions and "backend, test" in c.instructions

    anyio.run(run)


def test_end_to_end_over_mcp(tmp_path):
    board = Board(tmp_path / "b.db")
    boss = build_server(board, "boss", "orchestrator")
    worker = build_server(board, "w", "worker", ["backend"])
    rev = build_server(board, "r", "reviewer")
    gid = board.create_goal("待办应用")["id"]

    async def run():
        async with Client(boss) as cb, Client(worker) as cw, Client(rev) as cr:
            box = data(await cb.call_tool("wait_for_work", {"timeout_seconds": 0}))
            assert box["has_work"] and box["goals_needing_plan"][0]["id"] == gid

            bad = await cb.call_tool("create_task", {
                "goal_id": gid, "title": "x", "type": "backend", "description": "", "acceptance_criteria": []})
            assert bad.is_error and "验收标准" in bad.content[0].text

            t = data(await cb.call_tool("create_task", {
                "goal_id": gid, "title": "后端", "type": "backend", "description": "实现接口",
                "acceptance_criteria": ["pytest 通过"], "assignee": "w"}))
            data(await cb.call_tool("submit_plan", {"goal_id": gid}))
            board.approve_plan(gid)  # 人审批

            box = data(await cw.call_tool("wait_for_work", {"timeout_seconds": 0}))
            assert box["my_tasks"][0]["id"] == t["id"]
            data(await cw.call_tool("start_task", {"task_id": t["id"]}))
            data(await cw.call_tool("submit_task", {
                "task_id": t["id"], "summary": "完成",
                "artifacts": [{"kind": "branch", "value": "task/1"}]}))

            box = data(await cr.call_tool("wait_for_work", {"timeout_seconds": 0}))
            assert box["review_queue"][0]["task_id"] == t["id"] and box["review_queue"][0]["status"] == "queued"
            unbound = await cr.call_tool("get_review_assignment", {})
            assert unbound.is_error and "没有绑定" in unbound.content[0].text
            # 守护进程先领取，再启动绑定这次运行的 reviewer 会话
            claim = board.claim_submission("r")
            async with Client(build_server(board, "r", "reviewer", review_run=(claim["run_id"], claim["token"]))) as crr:
                job = data(await crr.call_tool("get_review_assignment", {}))
                assert job["submission"]["requirements"]["acceptance_criteria"] == ["pytest 通过"] and job["is_latest"]
                done = data(await crr.call_tool("submit_review", {
                    "verdict": "pass",
                    "per_criterion": [{"criterion": "pytest 通过", "passed": True, "evidence": "运行 pytest，3 passed"}]}))
                assert done["task_status"] == "done" and done["submission"]["status"] == "passed"

            box = data(await cb.call_tool("check_inbox", {}))
            assert box["done_unmerged"][0]["id"] == t["id"]

            empty = data(await cw.call_tool("wait_for_work", {"timeout_seconds": 0}))
            assert empty["has_work"] is False

            assert board.get_goal(gid)["status"] == "active"  # 未合并前不进入待交付
            # PR #6 起 mark_merged 要先在 git 里核对；这个测试没有 git 仓库，所以必须拒绝，任务保持未合并
            refused = await cb.call_tool("mark_merged", {"task_id": t["id"]})
            assert refused.is_error and "git 仓库" in refused.content[0].text
            assert board.get_task(t["id"])["merged"] is False

    anyio.run(run)
    assert board.get_goal(gid)["status"] == "active"  # 合并流程见 test_workspace.py 的端到端测试
