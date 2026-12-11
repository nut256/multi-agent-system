"""按固定版本合并（#35 F06）：数据库只在短事务里登记和收尾，Git 合并在事务外执行。

以前合并全程持有数据库写锁，保证了合并和取消、发布互斥，但无关任务的写入也要等，慢的合并会超过写锁等待时间。
现在：

1. 短事务登记一条进行中的合并操作（merge_ops），核对版本可以合并；同一个仓库同一时间只有一个合并在进行。
2. 在事务外执行 Git 合并。期间这个任务的取消、修改、重开开发轮次等操作会被拒绝（Board._merge_guard），
   其他任务的写入照常进行。
3. 短事务核对操作仍在进行，写入结果，再解锁依赖。

进程在中间中断时，进行中的操作留在数据库里：下一次合并之前、守护进程启动时，按 Git 的实际状态恢复——
已经进入主分支的补记为已合并，没有进入的记为失败（任务仍是“待合并”，可以重试），合并做了一半的先撤销。
"""

from __future__ import annotations

import os
import time
from typing import Any

from .board import Board, MergeBusy
from .compat import pid_alive
from .workspace import Workspace, WorkspaceError

WAIT_FOR_OTHER_MERGE_S = 60.0


def merge_submission(board: Board, ws: Workspace, actor: str, task_id: int, submission_id: int,
                     wait: float = WAIT_FOR_OTHER_MERGE_S) -> dict[str, Any]:
    """合并一个通过验收的固定版本。返回 {"result": Git 结果, "task": 任务}。"""
    deadline = time.monotonic() + wait
    while True:
        recover(board, ws)
        try:
            started = board.begin_merge(actor, task_id, submission_id)
            break
        except MergeBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)
    op_id, task = started["op_id"], started["task"]
    sha = task["submission"]["sha"]
    try:
        result = ws.merge(task_id, task["title"], actor, sha=sha)
    except (WorkspaceError, OSError) as e:
        board.finish_merge(op_id, "failed", detail=str(e))
        raise
    except BaseException:
        board.finish_merge(op_id, "failed", detail="合并时出错")
        raise
    if result["merged"]:
        return {"result": result, "task": board.finish_merge(op_id, "merged", merge_sha=result["merge_sha"])}
    reason = (f"把 S{submission_id}（{sha or result['branch']}）合并进 {result['main']} 时这些文件有冲突："
              f"{', '.join(result['conflicts'])}。请 start_task 开启新的开发轮次，调用 sync_workspace 把 "
              f"{result['main']} 同步进任务分支，解决冲突后重新提交验收")
    return {"result": result, "task": board.finish_merge(op_id, "conflict", detail=reason)}


def recover(board: Board, ws: Workspace | None) -> list[dict[str, Any]]:
    """收尾中断的合并操作：执行它的进程已经不在时，按 Git 的实际状态补记结果。返回处理过的操作。"""
    done = []
    for op in board.running_merge_ops():
        result = recover_op(board, ws, op)
        if result is not None:
            done.append(result)
    return done


def recover_op(board: Board, ws: Workspace | None, op: dict[str, Any]) -> dict[str, Any] | None:
    """收尾一条中断的合并操作（op 是之前读到的快照）。

    先原子地领取恢复权，领取成功之后才检查和修改 Git：两个恢复者拿到同一份快照时，只有一个能领取，
    另一个直接跳过；领取期间操作仍是“进行中”，新合并登记不进来，不会把新合并的 MERGE_HEAD 当成残留撤销。
    """
    pid = op.get("owner_pid")
    if pid == os.getpid():
        return None  # 本进程自己的操作由 merge_submission 收尾
    if pid and pid_alive(pid):
        return None  # 还在合并
    if not board.claim_merge_recovery(op["id"], pid):
        return None  # 快照已过期：别人先领取或已经收尾
    outcome, merge_sha, detail = "failed", None, "执行合并的进程已经不在，合并没有完成"
    if ws is not None and ws.is_repo():
        try:
            if ws.merge_in_progress():
                ws.abort_merge()  # 合并做了一半：撤销，任务保持“待合并”
                detail = "执行合并的进程已经不在，留下的半个合并已撤销"
            elif op["sha"] and ws.is_merged(op["sha"]):
                outcome, merge_sha = "merged", ws.merge_commit_for(op["sha"])
                detail = "执行合并的进程已经不在，合并已经进入主分支，补记为已合并"
                try:
                    ws.remove(op["task_id"])
                except (WorkspaceError, OSError):
                    pass
        except (WorkspaceError, OSError) as e:
            detail = f"执行合并的进程已经不在，检查 Git 状态失败：{e}"
    board.finish_merge(op["id"], outcome, merge_sha=merge_sha, detail=detail, actor="system")
    return {**op, "status": outcome}
