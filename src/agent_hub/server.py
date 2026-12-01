"""MCP 服务：每个接入的 agent 启动一个本进程（stdio），按角色只暴露该角色的工具。

启动示例：
    python -m agent_hub.server --db .agent-hub/board.db --name worker-1 --role worker --types backend,frontend
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import inspect
import os
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pathlib import Path

from .board import Board, BoardConfig, BoardError
from .models import ArtifactIn, CriterionResult, Role, Verdict
from .prompts import role_instructions
from .workspace import Workspace, WorkspaceError

POLL_INTERVAL_S = 3.0
MAX_WAIT_S = 300


def _guard(fn: Callable[..., Any]) -> Callable[..., Any]:
    """把规则错误转成工具错误，让 agent 看到原因并自行修正。"""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except BoardError as e:
                raise ToolError(str(e)) from e

        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except BoardError as e:
            raise ToolError(str(e)) from e

    return wrapper


def build_server(
    board: Board,
    name: str,
    role: Role | str,
    types: list[str] | None = None,
    description: str = "",
    workspace: Workspace | None = None,
    mode: str = "loop",
) -> MCPServer:
    role = Role(role)
    agent = board.register_agent(name, role, types, description)
    mcp = MCPServer(name="agent-hub", instructions=role_instructions(role, name, agent["types"], mode))

    def ws() -> Workspace:
        if workspace is None or not workspace.is_repo():
            raise WorkspaceError("项目目录不是 git 仓库，工作区功能不可用")
        return workspace

    def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        guarded = _guard(fn)
        mcp.tool()(guarded)
        return guarded

    # ---------------------------------------------------------------- 所有角色

    @tool
    def whoami() -> dict[str, Any]:
        """查看自己在黑板上的身份（名字、角色、任务类型）。"""
        board.touch(name)
        return board.get_agent(name)

    @tool
    async def wait_for_work(timeout_seconds: int = 120) -> dict[str, Any]:
        """等待需要你处理的事项。有事时立即返回（has_work=true），否则等到超时返回（has_work=false），超时后请再次调用。

        Args:
            timeout_seconds: 最长等待秒数，最大 300。
        """
        deadline = asyncio.get_running_loop().time() + max(0, min(timeout_seconds, MAX_WAIT_S))
        while True:
            box = board.inbox(name)
            if box["has_work"] or asyncio.get_running_loop().time() >= deadline:
                return box
            await asyncio.sleep(POLL_INTERVAL_S)

    @tool
    def check_inbox() -> dict[str, Any]:
        """立即查看需要你处理的事项，不等待。"""
        return board.inbox(name)

    @tool
    def get_task(task_id: int) -> dict[str, Any]:
        """查看任务详情：要求、验收标准、依赖、提交记录、产出、验收记录、留言。"""
        board.touch(name)
        return board.get_task(task_id)

    @tool
    def get_goal(goal_id: int) -> dict[str, Any]:
        """查看目标详情及其下所有任务。"""
        board.touch(name)
        return board.get_goal(goal_id)

    @tool
    def post_message(content: str, task_id: int | None = None, goal_id: int | None = None, recipient: str | None = None) -> dict[str, Any]:
        """在黑板上留言。

        Args:
            content: 留言内容。
            task_id: 挂在哪个任务下（可选）。
            goal_id: 挂在哪个目标下（可选，给了 task_id 时可省略）。
            recipient: 指定收件人（agent 名字，或 "human" 表示人）；不填则发给与该任务相关的人。
        """
        board.touch(name)
        return board.post_message(name, content, task_id=task_id, goal_id=goal_id, recipient=recipient)

    # ---------------------------------------------------------------- 主 agent

    if role == Role.ORCHESTRATOR:

        @tool
        def list_goals(status: str | None = None) -> dict[str, Any]:
            """列出目标。status 可选：open / plan_review / active / awaiting_acceptance / accepted / cancelled。"""
            return {"goals": board.list_goals(status)}

        @tool
        def list_agents(role: str | None = None, type: str | None = None) -> dict[str, Any]:
            """列出已接入的 agent 及其能力和状态（idle / busy / offline），用于决定指派给谁。"""
            return {"agents": board.list_agents(role, type)}

        @tool
        def list_tasks(goal_id: int | None = None, status: str | None = None, assignee: str | None = None, type: str | None = None) -> dict[str, Any]:
            """按条件列出任务。"""
            return {"tasks": board.list_tasks(goal_id, status, assignee, type)}

        @tool
        def create_task(
            goal_id: int,
            title: str,
            type: str,
            description: str,
            acceptance_criteria: list[str],
            depends_on: list[int] | None = None,
            assignee: str | None = None,
            max_rejects: int | None = None,
        ) -> dict[str, Any]:
            """在目标下创建一个草稿任务。所有任务创建完后调用 submit_plan。

            Args:
                goal_id: 所属目标。
                title: 简短标题。
                type: 任务类型，需和执行 agent 声明的类型一致，如 backend / frontend / test / docs。
                description: 详细要求：背景、要做什么、涉及文件、接口约定、注意事项。
                acceptance_criteria: 验收标准列表，每条都必须可检查。
                depends_on: 依赖的任务号列表（只能依赖已创建的任务）。
                assignee: 指派给哪个执行 agent；不填则进入该类型的任务池，由同类型 agent 领取。
                max_rejects: 打回上限，默认 3。
            """
            return board.create_task(name, goal_id, title, type, description, acceptance_criteria, depends_on, assignee, max_rejects)

        @tool
        def update_task(
            task_id: int,
            title: str | None = None,
            type: str | None = None,
            description: str | None = None,
            acceptance_criteria: list[str] | None = None,
            depends_on: list[int] | None = None,
            max_rejects: int | None = None,
        ) -> dict[str, Any]:
            """修改任务（执行中、待验收、已完成的任务不能改）。只传需要修改的字段。"""
            return board.update_task(name, task_id, title, type, description, acceptance_criteria, depends_on, max_rejects)

        @tool
        def assign_task(task_id: int, assignee: str | None = None) -> dict[str, Any]:
            """指派或改派任务。assignee 不填表示放回该类型的任务池。"""
            return board.assign_task(name, task_id, assignee)

        @tool
        def submit_plan(goal_id: int) -> dict[str, Any]:
            """目标拆分完成，提交审批。人批准后草稿任务进入执行队列。"""
            return board.submit_plan(goal_id, name)

        @tool
        def reactivate_task(task_id: int, reset_rejects: bool = True) -> dict[str, Any]:
            """处理完升级的任务（已修改要求或改派）后，把它放回执行队列。"""
            return board.reactivate_task(name, task_id, reset_rejects)

        @tool
        def cancel_task(task_id: int, reason: str) -> dict[str, Any]:
            """取消任务。"""
            return board.cancel_task(name, task_id, reason)

        @tool
        def merge_task(task_id: int) -> dict[str, Any]:
            """把验收通过的任务分支合并进主分支，并清理它的工作区。

            合并成功后任务标记为已合并，依赖它的任务随之解锁。
            有冲突时会自动撤销合并，把任务退回给执行 agent 处理冲突（不计入打回次数）。
            """
            with board.merging_task(task_id) as t:
                result = ws().merge(task_id, t["title"], name)
                if result["merged"]:
                    return {"result": result, "task": board.mark_merged(name, task_id)}
                reason = (f"把 {result['branch']} 合并进 {result['main']} 时这些文件有冲突：{', '.join(result['conflicts'])}。"
                          f"请调用 sync_workspace 把 {result['main']} 同步进任务分支，解决冲突后重新提交验收")
                return {"result": result, "task": board.return_for_rework(name, task_id, reason)}

        @tool
        def mark_merged(task_id: int) -> dict[str, Any]:
            """校验 Git 后标记已由人手动合并的任务。正常情况请用 merge_task。"""
            with board.merging_task(task_id):
                t = board.get_task(task_id)
                commit = next((a["value"] for a in reversed(t["artifacts"]) if a["kind"] == "commit"), None)
                ws().verify_merged(task_id, commit)
                return board.mark_merged(name, task_id)

    # ---------------------------------------------------------------- 执行 agent

    elif role == Role.WORKER:

        @tool
        def start_task(task_id: int) -> dict[str, Any]:
            """开始执行任务（状态 assigned 或 rejected 的任务）。"""
            return board.start_task(name, task_id)

        @tool
        def prepare_workspace(task_id: int) -> dict[str, Any]:
            """为正在执行的任务准备工作区（独立的 git worktree 和分支 task-<任务号>），返回目录路径。

            只能在这个目录里改文件。被打回后再次调用会返回同一个工作区。
            """
            board.require_executing(name, task_id)
            return ws().prepare(task_id, owner=name)

        @tool
        def commit_work(task_id: int, message: str) -> dict[str, Any]:
            """把工作区里的所有改动提交到任务分支（你不能自己运行 git commit，沙箱里 .git 是只读的）。"""
            board.require_executing(name, task_id)
            ws().prepare(task_id, owner=name)
            return ws().commit(task_id, name, message)

        @tool
        def sync_workspace(task_id: int) -> dict[str, Any]:
            """把主分支的最新代码合并进任务分支。

            有冲突时返回 conflicts 列表，文件里会留下冲突标记：编辑这些文件解决冲突后调用 commit_work。
            """
            board.require_executing(name, task_id)
            ws().prepare(task_id, owner=name)
            return ws().sync(task_id, name)

        @tool
        def submit_task(task_id: int, summary: str, artifacts: list[ArtifactIn] | None = None) -> dict[str, Any]:
            """提交任务等待验收。工作区里未提交的改动会先自动提交，分支、工作区路径和提交号会自动记入产出。

            Args:
                task_id: 任务号。
                summary: 做了什么、怎么验证的、验收时该怎么检查。
                artifacts: 额外的产出，如关键文件、运行命令。
            """
            board.require_executing(name, task_id)
            extra: list[Any] = list(artifacts or [])
            if workspace is not None and workspace.is_repo() and workspace.info(task_id)["exists"]:
                workspace.prepare(task_id, owner=name)
                attempt = board.next_attempt(task_id)
                info = workspace.commit(task_id, name, f"T{task_id} 第 {attempt} 次提交")
                if info["conflicts"]:
                    raise BoardError(f"还有未解决的冲突：{', '.join(info['conflicts'])}")
                extra = [
                    ArtifactIn(kind="branch", value=info["branch"]),
                    ArtifactIn(kind="worktree", value=info["path"]),
                    ArtifactIn(kind="commit", value=info["head"]),
                    *extra,
                ]
            return board.submit_task(name, task_id, summary, extra)

    # ---------------------------------------------------------------- 验收 agent

    elif role == Role.REVIEWER:

        @tool
        def start_review(task_id: int) -> dict[str, Any]:
            """开始验收一个待验收（submitted）的任务。"""
            return board.start_review(name, task_id)

        @tool
        def submit_review(task_id: int, verdict: Verdict, per_criterion: list[CriterionResult] | None = None, comments: str = "") -> dict[str, Any]:
            """提交验收结果。

            Args:
                task_id: 任务号。
                verdict: pass（全部通过）/ reject（打回）/ criteria_unclear（验收标准无法检查，退回主 agent）。
                per_criterion: 逐条结果，按验收标准原顺序，每条写明检查方式和证据。criteria_unclear 时可省略。
                comments: reject 时写要改什么；criteria_unclear 时写哪条标准有问题。
            """
            return board.submit_review(name, task_id, verdict, per_criterion, comments)

    return mcp


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="agent-hub-mcp", description="agent-hub 的 MCP 服务（stdio）")
    p.add_argument("--db", default=os.environ.get("AGENT_HUB_DB", ".agent-hub/board.db"), help="黑板数据库路径")
    p.add_argument("--name", default=os.environ.get("AGENT_NAME"), required="AGENT_NAME" not in os.environ)
    p.add_argument("--role", default=os.environ.get("AGENT_ROLE"), choices=[r.value for r in Role], required="AGENT_ROLE" not in os.environ)
    p.add_argument("--types", default=os.environ.get("AGENT_TYPES", ""), help="任务类型，逗号分隔（执行 agent 必填）")
    p.add_argument("--description", default=os.environ.get("AGENT_DESCRIPTION", ""))
    p.add_argument("--repo", default=os.environ.get("AGENT_HUB_REPO"),
                   help="项目 git 仓库根目录（默认是黑板所在 .agent-hub 目录的上一级）")
    p.add_argument("--mode", choices=["loop", "cycle"], default="loop",
                   help="loop：长期会话，用 wait_for_work 等待；cycle：守护进程拉起的单轮会话")
    args = p.parse_args(argv)

    board = Board(args.db, BoardConfig.from_env())
    types = [t for t in args.types.split(",") if t.strip()]
    repo = Path(args.repo) if args.repo else Path(args.db).resolve().parent.parent
    build_server(board, args.name, args.role, types, args.description, Workspace(repo), args.mode).run("stdio")


if __name__ == "__main__":
    main()
