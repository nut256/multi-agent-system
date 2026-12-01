"""git 代办：工作区、提交、同步、合并、冲突退回。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import anyio
import pytest
from mcp import Client

from agent_hub.board import Board, BoardError
from agent_hub.server import build_server
from agent_hub.workspace import Workspace, WorkspaceError
from test_server import data


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return root


def test_prepare_commit_merge(repo):
    ws = Workspace(repo)
    info = ws.prepare(1)
    assert info["created"] and info["branch"] == "task-1" and Path(info["path"]).is_dir()
    assert ws.prepare(1)["created"] is False  # 再次调用返回同一个工作区
    assert "/.worktrees/" in (repo / ".git" / "info" / "exclude").read_text()

    wt = Path(info["path"])
    (wt / "feature.py").write_text("x = 1\n", encoding="utf-8")
    res = ws.commit(1, "worker", "加功能")
    assert res["committed"] and res["files"] == ["feature.py"] and res["uncommitted"] == []
    assert git(wt, "log", "-1", "--format=%an <%ae> %s") == "worker <worker@agent-hub.local> 加功能"
    assert ws.commit(1, "worker", "空提交")["committed"] is False

    merged = ws.merge(1, "加功能", "boss")
    assert merged["merged"] and merged["main"] == "main"
    assert (repo / "feature.py").exists()
    assert "合并任务 #1：加功能" in git(repo, "log", "-1", "--format=%s")
    assert not wt.exists() and "task-1" not in git(repo, "branch")  # 已清理


def test_merge_conflict_is_aborted_and_sync_leaves_markers(repo):
    ws = Workspace(repo)
    wt = Path(ws.prepare(2)["path"])
    (wt / "app.py").write_text("print('task')\n", encoding="utf-8")
    ws.commit(2, "worker", "改 app")
    (repo / "app.py").write_text("print('main')\n", encoding="utf-8")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "main 也改了")

    res = ws.merge(2, "改 app", "boss")
    assert res == {"merged": False, "conflicts": ["app.py"], "branch": "task-2", "main": "main"}
    assert git(repo, "status", "--porcelain") == ""  # 合并已撤销，主分支干净

    synced = ws.sync(2, "worker")
    assert synced["conflicts"] == ["app.py"] and "<<<<<<<" in (wt / "app.py").read_text()
    with pytest.raises(WorkspaceError, match="冲突"):
        ws.commit(2, "worker", "还没解决")
    (wt / "app.py").write_text("print('resolved')\n", encoding="utf-8")
    assert ws.commit(2, "worker", "解决冲突")["committed"]
    assert ws.merge(2, "改 app", "boss")["merged"]
    assert (repo / "app.py").read_text() == "print('resolved')\n"


def test_merge_refuses_dirty_root(repo):
    ws = Workspace(repo)
    ws.prepare(3)
    (repo / "app.py").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="未提交的改动"):
        ws.merge(3, "x", "boss")


def test_not_a_repo(tmp_path):
    ws = Workspace(tmp_path)
    assert not ws.is_repo()
    with pytest.raises(WorkspaceError, match="不是 git 仓库"):
        ws.prepare(1)


def test_end_to_end_over_mcp_with_conflict(repo):
    board = Board(repo / ".agent-hub" / "board.db")
    ws = Workspace(repo)
    boss = build_server(board, "boss", "orchestrator", workspace=ws)
    worker = build_server(board, "w", "worker", ["backend"], workspace=ws)
    rev = build_server(board, "r", "reviewer", workspace=ws)
    gid = board.create_goal("功能")["id"]
    tid = board.create_task("boss", gid, "改 app", "backend", "", ["ok"], assignee="w")["id"]
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)

    async def review_pass(cr):  # 守护进程先领取，再启动绑定这次运行的 reviewer 会话
        claim = board.claim_submission("r")
        async with Client(build_server(board, "r", "reviewer", workspace=ws,
                                       review_run=(claim["run_id"], claim["token"]))) as crr:
            data(await crr.call_tool("submit_review", {"verdict": "pass",
                 "per_criterion": [{"criterion": "ok", "passed": True, "evidence": "看过"}]}))

    def latest() -> int:
        return board.get_task(tid)["latest_submission_id"]

    async def run():
        async with Client(boss) as cb, Client(worker) as cw, Client(rev) as cr:
            denied = await cw.call_tool("prepare_workspace", {"task_id": tid})
            assert denied.is_error and "start_task" in denied.content[0].text  # 必须先开始任务

            data(await cw.call_tool("start_task", {"task_id": tid}))
            info = data(await cw.call_tool("prepare_workspace", {"task_id": tid}))
            Path(info["path"], "app.py").write_text("print('task')\n", encoding="utf-8")
            t = data(await cw.call_tool("submit_task", {"task_id": tid, "summary": "改好了"}))  # 自动提交
            kinds = {a["kind"]: a["value"] for a in t["artifacts"]}
            assert kinds["branch"] == f"task-{tid}" and kinds["worktree"] == info["path"] and kinds["commit"]

            await review_pass(cr)
            # 主分支同时被改动，制造冲突
            (repo / "app.py").write_text("print('main')\n", encoding="utf-8")
            git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "main 改动")
            res = data(await cb.call_tool("merge_task", {"task_id": tid, "submission_id": latest()}))
            assert res["result"]["merged"] is False and res["task"]["status"] == "rejected"
            assert res["task"]["reject_count"] == 0  # 冲突不算打回
            box = data(await cw.call_tool("check_inbox", {}))
            assert any("合并冲突" in m["content"] for m in box["new_messages"])

            data(await cw.call_tool("start_task", {"task_id": tid}))
            synced = data(await cw.call_tool("sync_workspace", {"task_id": tid}))
            assert synced["conflicts"] == ["app.py"]
            bad = await cw.call_tool("submit_task", {"task_id": tid, "summary": "未解决"})
            assert bad.is_error and "冲突" in bad.content[0].text
            Path(info["path"], "app.py").write_text("print('merged')\n", encoding="utf-8")
            data(await cw.call_tool("submit_task", {"task_id": tid, "summary": "解决了冲突"}))

            await review_pass(cr)
            res = data(await cb.call_tool("merge_task", {"task_id": tid, "submission_id": latest()}))
            assert res["result"]["merged"] and res["task"]["merged"]
            again = await cb.call_tool("merge_task", {"task_id": tid, "submission_id": latest()})
            assert again.is_error and "已经合并" in again.content[0].text

    anyio.run(run)
    assert (repo / "app.py").read_text() == "print('merged')\n"
    assert board.get_goal(gid)["status"] == "awaiting_acceptance"


def test_return_for_rework_rules(tmp_path):
    board = Board(tmp_path / "b.db")
    board.register_agent("boss", "orchestrator")
    board.register_agent("w", "worker", ["backend"])
    board.register_agent("r", "reviewer")
    gid = board.create_goal("x")["id"]
    tid = board.create_task("boss", gid, "t", "backend", "", ["ok"], assignee="w")["id"]
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    with pytest.raises(BoardError, match="不能退回处理冲突"):
        board.return_for_rework("boss", tid, "x")
    with pytest.raises(BoardError, match="start_task"):
        board.require_executing("w", tid)


def test_mark_merged_verifies_git_before_unlocking_dependencies(repo):
    board = Board(repo / ".agent-hub" / "board.db")
    try:
        boss = build_server(board, "boss", "orchestrator", workspace=Workspace(repo))
        board.register_agent("w", "worker", ["backend"])
        board.register_agent("r", "reviewer")
        gid = board.create_goal("手动合并")["id"]
        tid = board.create_task("boss", gid, "功能", "backend", "", ["ok"], assignee="w")["id"]
        dependent = board.create_task("boss", gid, "后续", "backend", "", ["ok"], depends_on=[tid])["id"]
        board.submit_plan(gid, "boss")
        board.approve_plan(gid)
        git(repo, "checkout", "-qb", f"task-{tid}")
        (repo / "feature.py").write_text("x = 1\n", encoding="utf-8")
        git(repo, "add", "feature.py")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feature")
        commit = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        board.start_task("w", tid)
        board.submit_task("w", tid, "完成", [{"kind": "commit", "value": commit}])
        board.start_review("r", tid)
        board.submit_review("r", tid, "pass", [{"criterion": "ok", "passed": True, "evidence": "已检查"}])

        async def run():
            async with Client(boss) as client:
                denied = await client.call_tool("mark_merged", {"task_id": tid})
                assert denied.is_error and "不能标记" in denied.content[0].text
                assert not board.get_task(tid)["merged"]
                assert board.get_task(dependent)["status"] == "blocked"

                git(repo, "merge", "--ff-only", f"task-{tid}")
                git(repo, "branch", "-d", f"task-{tid}")
                marked = data(await client.call_tool("mark_merged", {"task_id": tid}))
                assert marked["merged"]
                assert board.get_task(dependent)["status"] == "assigned"

        anyio.run(run)
    finally:
        board.close()
