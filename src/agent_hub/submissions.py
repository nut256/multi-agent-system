"""提交的固定版本、验收运行目录和历史索引（docs/submission-review-workflow.md 第 5 节）。

目录：
    .agent-hub/submissions/T<任务>/S<提交>/manifest.json   固定的提交清单
    .agent-hub/submissions/T<任务>/S<提交>/code/           git archive 导出的只读快照（没有 .git）
    .agent-hub/history/workers/<worker>/S<提交>.json        worker 的逐次提交索引
    .agent-hub/history/reviewers/<reviewer>/S<提交>/R<运行>.json  reviewer 的逐次验收索引
    .worktrees/reviewers/<reviewer>/S<提交>/R<运行>/        一次验收运行的目录（会话的启动目录和唯一可写目录）
        work/    快照的副本，测试在这里运行
        output/  验收证据和输出

.agent-hub/ 对有沙箱的 agent 不可写，所以快照、清单和索引对 agent 只读；快照文件本身也去掉了写权限，
没有沙箱的 generic agent 也不会误写。
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .board import HUMAN, Board
from .workspace import WORKTREES_DIR, Workspace, WorkspaceError, remove_tree, set_tree_writable, worker_root

SNAPSHOT_CAP = 50


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    """先写临时文件再替换；替换失败时直接写入。

    在 sshfs 挂载的磁盘上，刚新建的目录里重命名文件会失败（Operation not permitted，实测），
    清单和索引都在新建的目录里，所以需要退回到直接写入。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:
        path.write_text(text, encoding="utf-8")
        tmp.unlink(missing_ok=True)
    return path


class SubmissionStore:
    def __init__(self, hub_dir: Path, cap: int = SNAPSHOT_CAP) -> None:
        self.hub = Path(hub_dir).resolve()
        self.root = self.hub.parent
        self.cap = cap

    # ------------------------------------------------------------------ 路径

    def submission_dir(self, task_id: int, submission_id: int) -> Path:
        return self.hub / "submissions" / f"T{task_id}" / f"S{submission_id}"

    def code_dir(self, task_id: int, submission_id: int) -> Path:
        return self.submission_dir(task_id, submission_id) / "code"

    def run_dir(self, reviewer: str, submission_id: int, run_id: int) -> Path:
        worker_root(self.root, reviewer)  # 复用名字校验（只允许字母、数字、下划线、点、连字符）
        return self.root / WORKTREES_DIR / "reviewers" / reviewer / f"S{submission_id}" / f"R{run_id}"

    # ------------------------------------------------------------------ 发布

    def create_snapshot(self, ws: Workspace, task: dict[str, Any], submission: dict[str, Any],
                        sha: str, base_sha: str | None) -> dict[str, Any]:
        """导出快照、写清单和 worker 索引、保留 Git 引用。返回清单内容。"""
        sid, tid = submission["id"], task["id"]
        code = ws.export_snapshot(sha, self.code_dir(tid, sid))
        ref = ws.keep_ref(sid, sha)
        manifest = {
            "submission_id": sid,
            "task_id": tid,
            "task_title": task["title"],
            "attempt": submission["attempt"],
            "worker": submission["created_by"],
            "summary": submission["summary"],
            "sha": sha,
            "base_sha": base_sha,
            "git_ref": ref,
            "git_dir": str(ws.root / ".git"),
            "req_version": submission["req_version"],
            "requirements": submission["requirements"],
            "snapshot_path": str(code),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        manifest_path = _write_json(self.submission_dir(tid, sid) / "manifest.json", manifest)
        _write_json(self.hub / "history" / "workers" / submission["created_by"] / f"S{sid}.json", {
            "submission_id": sid, "task_id": tid, "attempt": submission["attempt"], "sha": sha,
            "base_sha": base_sha, "manifest": str(manifest_path), "summary": submission["summary"],
            "created_at": manifest["created_at"],
        })
        return manifest

    def ensure_snapshot(self, ws: Workspace | None, submission: dict[str, Any]) -> Path | None:
        """快照被清理过时按 SHA 重新导出。没有 SHA（旧提交或没有 Git 仓库）时返回 None。"""
        if not submission.get("sha"):
            return None
        code = self.code_dir(submission["task_id"], submission["id"])
        if code.is_dir():
            return code
        if ws is None or not ws.is_repo():
            raise WorkspaceError(f"S{submission['id']} 的快照不存在，且无法从 Git 重新生成")
        return ws.export_snapshot(submission["sha"], code)

    def prune(self, board: Board) -> dict[str, Any]:
        """快照最多保留 cap 份：删除最旧且不受保护的快照目录（清单、索引、Git 引用保留）。

        受保护的快照本身超过上限时不删除，给人留言（只在数量增加时提醒，避免重复）。
        """
        records = [r for r in board.snapshot_records() if Path(r["snapshot_path"]).is_dir()]
        excess = len(records) - self.cap
        deleted: list[int] = []
        for r in records:
            if excess <= 0:
                break
            if r["protected"]:
                continue
            remove_tree(Path(r["snapshot_path"]))
            deleted.append(r["id"])
            excess -= 1
        protected = sum(1 for r in records if r["protected"])
        warned = int(board.meta_get("snapshot_cap_warned") or 0)
        if protected > self.cap and protected > warned:
            board.post_message(
                "supervisor",
                f"受保护的代码快照（排队、验收中、已通过未合并）有 {protected} 份，超过上限 {self.cap}，"
                "没有删除它们。请检查是否有大量版本堆积在队列里，或调高上限。",
                recipient=HUMAN,
            )
            board.meta_set("snapshot_cap_warned", str(protected))
        elif protected <= self.cap and warned:
            board.meta_set("snapshot_cap_warned", "0")
        return {"deleted": deleted, "kept": len(records) - len(deleted), "protected": protected}

    # ------------------------------------------------------------------ 验收运行

    def prepare_run(self, ws: Workspace | None, reviewer: str, claim: dict[str, Any]) -> dict[str, Path]:
        """建好一次验收运行的目录，把快照复制到 work/。必须在启动 reviewer 会话之前调用。"""
        sub = claim["submission"]
        run = self.run_dir(reviewer, sub["id"], claim["run_id"])
        remove_tree(run)
        work, output = run / "work", run / "output"
        output.mkdir(parents=True)
        code = self.ensure_snapshot(ws, sub)
        if code is not None:
            shutil.copytree(code, work, symlinks=True)
            set_tree_writable(work, True)  # 快照是只读的，复制出来的副本要能运行测试、写缓存
        else:
            work.mkdir()
        return {"run_dir": run, "work": work, "output": output, "snapshot": code or Path()}

    @staticmethod
    def evidence_files(run_dir: str | Path | None) -> list[str]:
        """本次验收运行 output/ 里的非空文件（相对路径，排好序）。"""
        if not run_dir:
            return []
        output = Path(run_dir) / "output"
        if not output.is_dir():
            return []
        return sorted(p.relative_to(output).as_posix() for p in output.rglob("*")
                      if p.is_file() and p.stat().st_size > 0)

    def write_review_index(self, reviewer: str, submission: dict[str, Any], run: dict[str, Any],
                           review: dict[str, Any] | None) -> Path:
        return _write_json(
            self.hub / "history" / "reviewers" / reviewer / f"S{submission['id']}" / f"R{run['id']}.json",
            {
                "run_id": run["id"], "submission_id": submission["id"], "task_id": submission["task_id"],
                "sha": submission.get("sha"), "reviewer": reviewer, "status": run["status"],
                "verdict": run.get("verdict"), "run_dir": run.get("run_dir"),
                "evidence_dir": str(Path(run["run_dir"]) / "output") if run.get("run_dir") else None,
                "evidence_files": self.evidence_files(run.get("run_dir")),
                "manifest": str(self.submission_dir(submission["task_id"], submission["id"]) / "manifest.json"),
                "review": review, "started_at": run["started_at"], "finished_at": run.get("finished_at"),
            },
        )
