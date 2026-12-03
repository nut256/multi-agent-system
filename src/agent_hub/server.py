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
from .submissions import SubmissionStore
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
    review_run: tuple[int, str] | None = None,
    store: SubmissionStore | None = None,
) -> MCPServer:
    role = Role(role)
    agent = board.register_agent(name, role, types, description)
    if role == Role.REVIEWER and review_run is not None:
        mode = "review"
    mcp = MCPServer(name="agent-hub", instructions=role_instructions(role, name, agent["types"], mode))
    store = store or SubmissionStore(Path(board.path).resolve().parent)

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
        def list_goals(status: str | None = None, mine_only: bool = False) -> dict[str, Any]:
            """列出目标（含分类 category 和负责的主 agent owner）。

            status 可选：open / plan_review / active / awaiting_acceptance / accepted / cancelled。
            mine_only=True 只列出由你负责的目标。
            """
            return {"goals": board.list_goals(status, owner=name if mine_only else None)}

        @tool
        def transfer_goal(goal_id: int, to: str, reason: str) -> dict[str, Any]:
            """把你负责的目标转交给另一个主 agent（用 list_agents(role="orchestrator") 查看各主 agent 分管的分类）。

            目标明显不属于你分管的分类时使用。reason 写清楚为什么转交、已经做了什么，接手的主 agent 会收到留言。
            """
            return board.reassign_goal(goal_id, name, owner=to, reason=reason)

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
        def merge_task(task_id: int, submission_id: int) -> dict[str, Any]:
            """把通过验收的版本合并进主分支，并清理任务的工作区。

            submission_id 必须是该任务最新的、已通过验收的版本（见 done_unmerged 或 get_task 里的 latest_submission_id）。
            合并的是这个版本确切的提交 SHA。合并成功后任务标记为已合并，依赖它的任务随之解锁。
            有冲突时自动撤销合并，把任务退回执行 agent 处理冲突（不计入打回次数）。
            """
            with board.merging_task(task_id, submission_id, name) as t:
                sha = t["submission"]["sha"]
                result = ws().merge(task_id, t["title"], name, sha=sha)
                if result["merged"]:
                    return {"result": result,
                            "task": board.mark_merged(name, task_id, submission_id, result["merge_sha"])}
                reason = (f"把 S{submission_id}（{sha or result['branch']}）合并进 {result['main']} 时这些文件有冲突："
                          f"{', '.join(result['conflicts'])}。请 start_task 开启新的开发轮次，调用 sync_workspace 把 "
                          f"{result['main']} 同步进任务分支，解决冲突后重新提交验收")
                return {"result": result, "task": board.return_for_rework(name, task_id, reason)}

        @tool
        def mark_merged(task_id: int) -> dict[str, Any]:
            """校验 Git 后标记已由人手动合并的任务。正常情况请用 merge_task。"""
            with board.merging_task(task_id, actor=name):
                t = board.get_task(task_id)
                latest = next((s for s in t["submissions"] if s["id"] == t["latest_submission_id"]), None)
                commit = (latest or {}).get("sha") or next(
                    (a["value"] for a in reversed(t["artifacts"]) if a["kind"] == "commit"), None)
                ws().verify_merged(task_id, commit)
                return board.mark_merged(name, task_id)

    # ---------------------------------------------------------------- 执行 agent

    elif role == Role.WORKER:

        @tool
        def start_task(task_id: int) -> dict[str, Any]:
            """开启一个开发轮次。可用于 assigned / rejected 的任务；上一个版本还在排队或验收时也可以开始下一轮。"""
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
        def submit_task(task_id: int, summary: str, artifacts: list[ArtifactIn] | None = None,
                        request_id: str | None = None) -> dict[str, Any]:
            """发布一个固定版本等待验收，并结束本轮开发。

            工作区里未提交的改动会先自动提交；agent-hub 为这个提交保存完整 SHA 和只读快照，reviewer 验收的是这份快照。
            发布后你可以继续 start_task 开启下一轮开发，新版本会排在队列里，正在验收的旧版本不受影响。

            Args:
                task_id: 任务号。
                summary: 做了什么、怎么验证的、验收时该怎么检查。
                artifacts: 额外的产出，如关键文件、运行命令。
                request_id: 可选。重试同一次提交时传相同的值，避免重复发布。
            """
            # 权限检查由 begin_submission 完成（在改动工作区之前）；同一 request_id 已发布时它直接返回，
            # 所以这里不能先调用 require_executing——发布后开发轮次已关闭，重试会被误拒。
            extra: list[Any] = list(artifacts or [])
            if not (workspace is not None and workspace.is_repo() and workspace.info(task_id)["exists"]):
                return board.submit_task(name, task_id, summary, extra, request_id)  # 没有代码工作区：不需要快照
            sub = board.begin_submission(name, task_id, summary, request_id)
            if sub["existing"]:
                return board.get_task(task_id)
            try:
                workspace.prepare(task_id, owner=name)
                info = workspace.commit(task_id, name, f"T{task_id} 第 {sub['attempt']} 次提交")
                if info["conflicts"]:
                    raise BoardError(f"还有未解决的冲突：{', '.join(info['conflicts'])}")
                sha = workspace.task_head(task_id)
                base = workspace.merge_base(sha)
                manifest = store.create_snapshot(workspace, board.get_task(task_id), sub, sha, base)
            except Exception as e:
                board.fail_submission(sub["id"], str(e))
                raise
            task = board.publish_submission(
                name, sub["id"], sha=sha, base_sha=base, snapshot_path=manifest["snapshot_path"],
                artifacts=[ArtifactIn(kind="branch", value=info["branch"]),
                           ArtifactIn(kind="worktree", value=info["path"]),
                           ArtifactIn(kind="commit", value=sha), *extra],
            )
            store.prune(board)
            return task

    # ---------------------------------------------------------------- 验收 agent

    elif role == Role.REVIEWER:

        def bound_run() -> tuple[int, str]:
            if review_run is None:
                raise BoardError("这个验收会话没有绑定验收运行。验收由守护进程领取后启动，请用 agent-hub up 或 agent-hub start reviewer")
            return review_run

        @tool
        def get_review_assignment() -> dict[str, Any]:
            """查看本次要验收的版本：要求和验收标准（按发布时的版本）、提交说明、SHA、快照副本和输出目录。"""
            run_id, token = bound_run()
            run = board.check_run(run_id, token, name)
            sub = board.get_submission(run["submission_id"])
            task = board.get_task(sub["task_id"])
            run_dir = Path(run["run_dir"]) if run["run_dir"] else None
            hint = None
            if sub["sha"]:
                base = sub["base_sha"] or f"{sub['sha']}^"
                hint = {"diff": f"git -C {store.root} diff {base}..{sub['sha']}",
                        "show": f"git -C {store.root} show --stat {sub['sha']}"}
            return {
                "run_id": run_id,
                "submission": sub,
                "task": {k: task[k] for k in ("id", "goal_id", "title", "type", "assignee", "req_version", "latest_submission_id")},
                "is_latest": task["latest_submission_id"] == sub["id"],
                "superseded_by": sub["superseded_by"],
                "artifacts": [a for a in task["artifacts"] if a["submission_id"] == sub["id"]],
                "earlier_reviews": [r for r in task["reviews"] if r["submission_id"] != sub["id"]],
                "work_dir": str(run_dir / "work") if run_dir else None,
                "output_dir": str(run_dir / "output") if run_dir else None,
                "snapshot_path": sub["snapshot_path"],
                "git_hints": hint,
                "messages": task["messages"],
            }

        @tool
        def submit_review(verdict: Verdict, per_criterion: list[CriterionResult] | None = None, comments: str = "") -> dict[str, Any]:
            """提交本次验收的结果（只对绑定的这个版本生效）。

            Args:
                verdict: pass（全部通过）/ reject（打回）/ criteria_unclear（验收标准无法检查，退回主 agent）。
                per_criterion: 逐条结果，按验收标准原顺序（get_review_assignment 里的 requirements），每条写明检查方式和证据。
                comments: reject 时写要改什么；criteria_unclear 时写哪条标准有问题。
            """
            run_id, token = bound_run()
            run = board.check_run(run_id, token, name)
            if verdict != "criteria_unclear" and run["run_dir"] and not store.evidence_files(run["run_dir"]):
                # 真机验证里 reviewer 只在 per_criterion 写了文字，output/ 是空的，事后没有原始输出可以核对
                raise BoardError(
                    f"output_dir（{Path(run['run_dir']) / 'output'}）里还没有证据文件。请把实际运行的命令输出原样保存进去，"
                    "例如 `cd <work_dir> && python3 -m pytest > <output_dir>/pytest.txt 2>&1`，"
                    "在 per_criterion 的 evidence 里写上对应的文件名，然后再提交结果")
            task = board.submit_review_run(name, run_id, token, verdict, per_criterion, comments)
            sub = board.get_submission(run["submission_id"])
            review = next((r for r in reversed(task["reviews"]) if r["run_id"] == run_id), None)
            store.write_review_index(name, sub, board.get_run(run_id), review)
            return {"submission": sub, "task_status": task["status"], "review": review}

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
    p.add_argument("--mode", choices=["loop", "cycle", "review"], default="loop",
                   help="loop：长期会话；cycle：守护进程拉起的单轮会话；review：绑定一次验收运行的 reviewer 会话")
    p.add_argument("--run-id", type=int, help="reviewer 绑定的验收运行 ID（由守护进程领取后传入）")
    p.add_argument("--run-token", default=os.environ.get("AGENT_HUB_RUN_TOKEN"), help="验收运行的领取凭证")
    args = p.parse_args(argv)

    board = Board(args.db, BoardConfig.from_env())
    types = [t for t in args.types.split(",") if t.strip()]
    repo = Path(args.repo) if args.repo else Path(args.db).resolve().parent.parent
    review_run = (args.run_id, args.run_token or "") if args.run_id is not None else None
    build_server(board, args.name, args.role, types, args.description, Workspace(repo), args.mode,
                 review_run=review_run).run("stdio")


if __name__ == "__main__":
    main()
