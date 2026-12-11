"""合并在数据库事务外执行（#35 F06）：不阻塞无关写入、和相关操作互斥、中断后按 Git 的实际状态恢复。"""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from agent_hub.board import Board, BoardError, MergeBusy
from agent_hub.merging import merge_submission, recover
from agent_hub.workspace import WorkspaceError
from test_submission_queue import env, git, new_task, publish, review  # noqa: F401 — env 是 fixture


def passed_task(env, title: str, content: str) -> tuple[int, int]:
    root, board, ws, store, clock = env
    tid = new_task(board, title)
    sid = publish(env, tid, content)
    review(board, board.claim_submission("r"))
    assert board.get_task(tid)["status"] == "done"
    return tid, sid


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def slow_merge(ws, seconds: float):
    real = ws.merge

    def merge(*args, **kwargs):
        time.sleep(seconds)
        return real(*args, **kwargs)

    return merge


def test_slow_merge_does_not_block_unrelated_writes_but_guards_its_task(env, monkeypatch):
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    monkeypatch.setattr(ws, "merge", slow_merge(ws, 1.5))
    out: dict = {}
    th = threading.Thread(target=lambda: out.update(merge_submission(board, ws, "boss", tid, sid)))
    th.start()
    other = Board(root / ".agent-hub" / "board.db")
    other.conn.execute("PRAGMA busy_timeout = 300")  # 以前这里会等到合并结束，超时报 database is locked
    try:
        for _ in range(50):
            if other.running_merge_ops():
                break
            time.sleep(0.05)
        start = time.monotonic()
        other.create_goal("合并期间新建的目标")  # 无关的写入
        other.post_message("human", "随便说一句")
        assert time.monotonic() - start < 1.0
        goal = other.get_task(tid)["goal_id"]
        with pytest.raises(BoardError, match="正在合并"):
            other.cancel_goal(goal)  # 正在合并的任务：取消被拒绝
        with pytest.raises(BoardError, match="正在合并"):
            other.update_task("boss", tid, description="合并期间修改")
    finally:
        th.join(20)
        other.close()
    assert out["result"]["merged"] and board.get_task(tid)["merged"]
    assert board.running_merge_ops() == []
    board.cancel_goal(board.get_task(tid)["goal_id"])  # 合并结束后可以取消（已合并的代码不回滚）
    assert board.get_task(tid)["merged"]


def test_second_merge_waits_for_the_first(env, monkeypatch):
    root, board, ws, store, clock = env
    a, sa = passed_task(env, "A", "a\n")
    b, sb = passed_task(env, "B", "b\n")
    real = ws.merge
    monkeypatch.setattr(ws, "merge", slow_merge(ws, 1.0))
    th = threading.Thread(target=merge_submission, args=(board, ws, "boss", a, sa))
    th.start()
    for _ in range(50):
        if board.running_merge_ops():
            break
        time.sleep(0.05)
    with pytest.raises(MergeBusy, match="另一个合并正在进行"):
        merge_submission(board, ws, "boss", b, sb, wait=0)
    monkeypatch.setattr(ws, "merge", real)
    result = merge_submission(board, ws, "boss", b, sb, wait=10)  # 等第一个合并完成再合并
    th.join(20)
    assert board.get_task(a)["merged"]  # 第一个先完成
    # 两个任务改的是同一个文件：第二个合并时有冲突，退回执行 agent（重要的是它等到了第一个完成，而不是并行执行）
    assert result["result"]["merged"] is False and result["result"]["conflicts"] == ["app.py"]
    assert board.get_task(b)["status"] == "rejected" and board.running_merge_ops() == []


def test_failed_git_merge_leaves_the_task_ready_to_retry(env, monkeypatch):
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    real = ws.merge

    def broken(*args, **kwargs):
        raise WorkspaceError("磁盘出错")

    monkeypatch.setattr(ws, "merge", broken)
    with pytest.raises(WorkspaceError):
        merge_submission(board, ws, "boss", tid, sid)
    t = board.get_task(tid)
    assert not t["merged"] and t["status"] == "done" and board.running_merge_ops() == []
    monkeypatch.setattr(ws, "merge", real)
    assert merge_submission(board, ws, "boss", tid, sid)["result"]["merged"]  # 可以重试


def _interrupt(board: Board, op_id: int) -> None:
    board.conn.execute("UPDATE merge_ops SET owner_pid=? WHERE id=?", (dead_pid(), op_id))


def test_recover_records_a_merge_that_reached_main(env):
    """Git 合并已经完成、还没写进数据库时进程中断：补记为已合并，依赖照常解锁。"""
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    op = board.begin_merge("boss", tid, sid)
    result = ws.merge(tid, "A", "boss", sha=op["task"]["submission"]["sha"])
    _interrupt(board, op["op_id"])
    done = recover(board, ws)
    assert [d["status"] for d in done] == ["merged"]
    t = board.get_task(tid)
    assert t["merged"] and t["merged_sha"] == result["merge_sha"]
    assert board.running_merge_ops() == []


def test_recover_releases_a_merge_that_never_ran(env):
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    op = board.begin_merge("boss", tid, sid)
    head = git(root, "rev-parse", "HEAD")
    _interrupt(board, op["op_id"])
    assert [d["status"] for d in recover(board, ws)] == ["failed"]
    assert not board.get_task(tid)["merged"] and git(root, "rev-parse", "HEAD") == head
    assert merge_submission(board, ws, "boss", tid, sid)["result"]["merged"]  # 释放后可以重新合并


def test_recover_aborts_a_half_done_merge(env):
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    op = board.begin_merge("boss", tid, sid)
    head = git(root, "rev-parse", "HEAD")
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "--no-commit",
                        op["task"]["submission"]["sha"]], cwd=root, capture_output=True, text=True)  # 合并到一半进程中断
    assert r.returncode == 0, r.stderr
    assert ws.merge_in_progress()
    _interrupt(board, op["op_id"])
    assert [d["status"] for d in recover(board, ws)] == ["failed"]
    assert not ws.merge_in_progress() and git(root, "rev-parse", "HEAD") == head
    assert not board.get_task(tid)["merged"]


def test_recover_leaves_a_merge_whose_process_is_alive(env):
    root, board, ws, store, clock = env
    tid, sid = passed_task(env, "A", "a\n")
    op = board.begin_merge("boss", tid, sid)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        board.conn.execute("UPDATE merge_ops SET owner_pid=? WHERE id=?", (child.pid, op["op_id"]))
        assert recover(board, ws) == [] and len(board.running_merge_ops()) == 1
    finally:
        child.kill()
        child.wait()


def test_concurrent_recoverers_never_abort_a_new_merge(env):
    """两个恢复者拿到同一份过期快照（#37 评审的交错顺序）：

    A 读到中断的 M1 → B 收尾 M1 → M2 登记并合并到一半 → A 继续。A 必须发现快照已过期，不能把 M2 的
    MERGE_HEAD 当成 M1 的残留撤销。
    """
    from agent_hub.merging import recover_op

    root, board, ws, store, clock = env
    a, sa = passed_task(env, "A", "a\n")
    b, sb = passed_task(env, "B", "b\n")
    m1 = board.begin_merge("boss", a, sa)
    _interrupt(board, m1["op_id"])
    snapshot_a = board.running_merge_ops()  # A 读到快照后暂停

    other = Board(root / ".agent-hub" / "board.db")  # B 是另一个进程里的恢复者
    try:
        assert [d["status"] for d in recover(other, ws)] == ["failed"]  # B 收尾 M1
    finally:
        other.close()
    m2 = board.begin_merge("boss", b, sb)  # 新的合并登记成功，开始执行 Git
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "--no-commit",
                        m2["task"]["submission"]["sha"]], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert ws.merge_in_progress()

    for op in snapshot_a:  # A 恢复执行，拿的还是旧快照
        assert recover_op(board, ws, op) is None
    assert ws.merge_in_progress(), "A 撤销了正在进行的新合并"
    assert [op["id"] for op in board.running_merge_ops()] == [m2["op_id"]]


def test_a_claimed_recovery_blocks_new_merges_until_it_finishes(env):
    """领取恢复权之后操作仍是“进行中”：恢复者检查和修改 Git 期间，新合并登记不进来。"""
    root, board, ws, store, clock = env
    a, sa = passed_task(env, "A", "a\n")
    b, sb = passed_task(env, "B", "b\n")
    m1 = board.begin_merge("boss", a, sa)
    _interrupt(board, m1["op_id"])
    stale = board.running_merge_ops()[0]["owner_pid"]
    assert board.claim_merge_recovery(m1["op_id"], stale)
    assert not board.claim_merge_recovery(m1["op_id"], stale)  # 第二个恢复者领取不到
    with pytest.raises(MergeBusy):
        board.begin_merge("boss", b, sb)
    board.finish_merge(m1["op_id"], "failed", detail="恢复完成")
    assert board.begin_merge("boss", b, sb)["op_id"]
