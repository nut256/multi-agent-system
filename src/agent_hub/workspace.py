"""任务工作区：由 agent-hub 代替 agent 执行 git 写操作。

agent 运行在沙箱里，沙箱会把 .git 设为只读（worktree 的元数据目录
.git/worktrees 无法放开），所以 agent 不能自己 commit 或 merge。MCP 服务运行在沙箱外，
由它负责：为任务建 worktree、提交改动、把主分支同步进任务分支、把任务分支合并回主分支。

这样做的另一个好处是合并由系统完成，“已合并”标记一定是真实的。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .board import BoardError


def set_tree_writable(root: Path, writable: bool) -> None:
    """打开或去掉目录树里所有文件和目录的写权限（符号链接不动）。

    代码快照导出后设为只读：有沙箱的 agent 由沙箱限制写入，无沙箱运行的 agent 没有，
    只读权限至少能防止误写快照（真机验证里快照是 0644/0775，任何 agent 都能改）。
    """
    import os
    import stat

    if not root.is_dir():
        return

    def fix(p: str) -> None:
        if os.path.islink(p):
            return
        mode = stat.S_IMODE(os.stat(p).st_mode)
        os.chmod(p, (mode | stat.S_IWUSR) if writable else (mode & ~0o222))

    if writable:  # 先打开目录（上层先），里面的文件才能改
        for d, dirs, files in os.walk(root):
            fix(d)
            for f in files:
                fix(os.path.join(d, f))
    else:  # 先改文件，最后改目录（下层先）
        for d, dirs, files in os.walk(root, topdown=False):
            for f in files:
                fix(os.path.join(d, f))
            fix(d)


def remove_tree(path: Path) -> None:
    """删除目录树，只读的快照也能删（先恢复写权限）。不存在时什么都不做。"""
    import shutil

    if not path.exists() and not path.is_symlink():
        return
    try:
        set_tree_writable(path, True)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)

WORKTREES_DIR = ".worktrees"
EXCLUDES = ("/.worktrees/", "/.agent-hub/")
CONFLICT_MARKER = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)


class WorkspaceError(BoardError):
    """git 操作失败。信息会原样返回给 agent。"""


def worker_root(root: Path, name: str) -> Path:
    """每个执行 agent 的启动目录和可写目录。"""
    if not re.fullmatch(r"[\w.-]+", name) or name in {".", ".."}:
        raise WorkspaceError("agent 名字只能包含字母、数字、下划线、点和连字符")
    root = root.resolve()
    path = root / WORKTREES_DIR / "agents" / name
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise WorkspaceError("执行 agent 的工作目录不能通过符号链接指向其他位置")
    return path


def _same_path(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    """同一路径的不同写法算相同：Git for Windows 写正斜杠，Python 的 Windows 路径用反斜杠，盘符大小写也可能不同（#42）。
    不解析符号链接，只比较写法。"""
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _points_to(content: str, worktree: Path, admin: Path) -> bool:
    """.git 指针文件是否只有一行 `gitdir: <路径>`，且路径就是登记的管理目录（绝对路径，或相对 worktree 的路径）。"""
    lines = content.splitlines()
    if len(lines) != 1 or not lines[0].startswith("gitdir: "):
        return False
    target = Path(lines[0][len("gitdir: "):].strip())
    return _same_path(target if target.is_absolute() else worktree / target, admin)


def _overwrite(path: Path, content: str) -> None:
    """改写已有文件时不重新创建：Windows 上 worktree 的 .git 是隐藏文件，按 "w" 打开会被拒绝（PermissionError）。"""
    try:
        f = path.open("r+", encoding="utf-8", newline="")
    except FileNotFoundError:
        path.write_text(content, encoding="utf-8", newline="")
        return
    with f:
        f.write(content)
        f.truncate()


class Workspace:
    def __init__(self, root: str | Path, main_branch: str | None = None) -> None:
        self.root = Path(root).resolve()
        self._main_branch = main_branch
        self._repaired: list[str] = []

    # ------------------------------------------------------------------ 基础

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        if cwd is not None and Path(cwd).resolve() != self.root:
            self._guard_worktree(Path(cwd))
        proc = subprocess.run(
            ["git", *args], cwd=cwd or self.root, capture_output=True, text=True, timeout=180,
        )
        if check and proc.returncode != 0:
            raise WorkspaceError(f"git {' '.join(args[:2])} 失败：{(proc.stderr or proc.stdout).strip()}")
        return proc

    def _guard_worktree(self, path: Path) -> None:
        """在 worktree 里执行 git 之前，核对它的 .git 指针文件。

        worker 能写自己的工作区，也就能改 worktree 里的 .git 指针文件（沙箱路径不支持中间带 ** 的
        通配符，无法单独禁止）。agent-hub 在沙箱外执行 git，如果指针被改成指向别处，提交和合并就会
        落到错误的仓库。所以每次都按主仓库里登记的信息核对：内容不对就恢复；被换成目录或符号链接就拒绝。
        """
        path = path.resolve()
        common = Path(self._git("rev-parse", "--git-common-dir").stdout.strip())
        if not common.is_absolute():
            common = self.root / common
        gitfile = path / ".git"

        def registered(gd: Path) -> Path:
            # 只解析父目录：.git 本身可能已被换成符号链接，不能跟着它走。
            # 开启 worktree.useRelativePaths 时 Git 写的是相对管理目录的路径，要从管理目录算起，不能从当前目录（#43 评审）
            p = Path(gd.read_text(encoding="utf-8").strip())
            if not p.is_absolute():
                p = gd.parent / p
            return p.parent.resolve() / p.name

        admin = next(
            (gd.parent.resolve() for gd in (common / "worktrees").glob("*/gitdir") if registered(gd) == gitfile),
            None,
        )
        if admin is None:
            raise WorkspaceError(f"{path} 不是本仓库登记的 worktree，拒绝执行 git 操作")
        if gitfile.is_symlink() or gitfile.is_dir():
            kind = "符号链接" if gitfile.is_symlink() else "目录"
            raise WorkspaceError(f"{gitfile} 被换成了{kind}，拒绝执行 git 操作，请人工检查这个工作区")
        try:
            current = gitfile.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            current = None
        if current is None or not _points_to(current, path, admin):
            _overwrite(gitfile, f"gitdir: {admin}\n")
            self._repaired.append(str(gitfile))

    def is_repo(self) -> bool:
        try:
            return self._git("rev-parse", "--is-inside-work-tree", check=False).stdout.strip() == "true"
        except (OSError, subprocess.SubprocessError):
            return False

    def main_branch(self) -> str:
        if self._main_branch:
            return self._main_branch
        branch = self._git("symbolic-ref", "--short", "HEAD").stdout.strip()
        if branch.startswith(("task-", "task/")):
            raise WorkspaceError(f"项目根目录当前在任务分支 {branch} 上，请切回主分支")
        return branch

    def path(self, task_id: int) -> Path:
        for path, branch in self._registered_worktrees():
            if branch == f"refs/heads/{self.branch(task_id)}":
                return path
        return self.root / WORKTREES_DIR / f"task-{task_id}"

    @staticmethod
    def branch(task_id: int) -> str:
        return f"task-{task_id}"

    def _ensure_excluded(self) -> None:
        """让 git 忽略 .worktrees/ 和 .agent-hub/，不改动项目自己的 .gitignore。"""
        git_dir = Path(self._git("rev-parse", "--git-common-dir").stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.root / git_dir
        exclude = git_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        missing = [e for e in EXCLUDES if e not in lines]
        if missing:
            with exclude.open("a", encoding="utf-8") as f:
                f.write(("\n" if lines and lines[-1] else "") + "\n".join(missing) + "\n")

    def _branch_exists(self, branch: str) -> bool:
        return self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0

    def _is_worktree(self, path: Path) -> bool:
        return any(registered == path.resolve() for registered, _ in self._registered_worktrees())

    def _registered_worktrees(self) -> list[tuple[Path, str | None]]:
        out = self._git("worktree", "list", "--porcelain", "-z").stdout
        result = []
        for record in out.split("\0\0"):
            fields = dict(field.split(" ", 1) for field in record.split("\0") if " " in field)
            if "worktree" in fields:
                result.append((Path(fields["worktree"]).resolve(), fields.get("branch")))
        return result

    def _changed_files(self, path: Path) -> list[str]:
        out = self._git("status", "--porcelain", "--untracked-files=all", cwd=path).stdout
        return [line[3:] for line in out.splitlines() if line.strip()]

    def _head(self, path: Path) -> str:
        return self._git("rev-parse", "--short", "HEAD", cwd=path).stdout.strip()

    # ------------------------------------------------------------------ 固定版本（提交队列）

    def full_sha(self, rev: str, cwd: Path | None = None) -> str:
        return self._git("rev-parse", "--verify", f"{rev}^{{commit}}", cwd=cwd).stdout.strip()

    def _commit_exists(self, sha: str) -> bool:
        return self._git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def task_head(self, task_id: int) -> str:
        """任务工作区当前提交的完整 SHA。"""
        return self.full_sha("HEAD", cwd=self.path(task_id))

    def merge_base(self, sha: str) -> str | None:
        """开发基线：这个提交和主分支的共同祖先。"""
        proc = self._git("merge-base", sha, f"refs/heads/{self.main_branch()}", check=False)
        return proc.stdout.strip() or None

    def keep_ref(self, submission_id: int, sha: str) -> str:
        """保留一个引用，防止提交对象被清理（任务分支删除后仍能按 SHA 找回代码）。

        用不带层级的 refs/agent-hub-submission-<ID>，直接放在已有的 refs/ 目录下：在 sshfs 挂载的磁盘上，
        git 在新建的 refs 子目录里写引用会失败（实测，与早先 task/1 分支建不出来同源）。
        这个名字不会出现在 git branch / git tag 里，默认也不会被推送。
        """
        ref = f"refs/agent-hub-submission-{submission_id}"
        self._git("update-ref", ref, sha)
        return ref

    def export_snapshot(self, sha: str, dest: Path) -> Path:
        """用 git archive 把提交导出到 dest（没有 .git，内容只由 SHA 决定）。

        不使用 worktree：避免 .git/worktrees 登记信息累积，也不引入 .git 指针文件。
        先导出到临时目录再改名，中途失败不会留下半成品。
        """
        import io
        import tarfile

        if not self._commit_exists(sha):
            raise WorkspaceError(f"提交 {sha} 不存在，无法生成快照")
        data = subprocess.run(["git", "archive", "--format=tar", sha], cwd=self.root,
                              capture_output=True, timeout=300)
        if data.returncode != 0:
            raise WorkspaceError(f"git archive 失败：{data.stderr.decode(errors='replace').strip()}")
        tmp = dest.with_name(dest.name + ".tmp")
        remove_tree(tmp)
        tmp.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(data.stdout)) as tar:
            tar.extractall(tmp, filter="data")
        remove_tree(dest)
        try:
            tmp.rename(dest)
        except OSError:  # sshfs 上新建目录里的重命名可能失败（实测）：改为直接导出到目标目录
            remove_tree(tmp)
            dest.mkdir(parents=True)
            with tarfile.open(fileobj=io.BytesIO(data.stdout)) as tar:
                tar.extractall(dest, filter="data")
        set_tree_writable(dest, False)
        return dest

    def _conflicts(self, path: Path) -> list[str]:
        """仍有冲突标记的文件。git 在 add 之前一直把冲突文件算作未合并，所以要看文件内容。"""
        unmerged = [f for f in self._git("diff", "--name-only", "--diff-filter=U", cwd=path).stdout.splitlines() if f]
        out = []
        for f in unmerged:
            try:
                text = (path / f).read_text(encoding="utf-8", errors="replace")
            except OSError:
                out.append(f)  # 被删除等情况，交给人或 agent 处理
                continue
            if CONFLICT_MARKER.search(text):
                out.append(f)
        return out

    def info(self, task_id: int) -> dict[str, Any]:
        path = self.path(task_id)
        exists = path.exists() and self._is_worktree(path)
        out: dict[str, Any] = {"task_id": task_id, "path": str(path), "branch": self.branch(task_id), "exists": exists}
        if exists:
            out["head"] = self._head(path)
            out["uncommitted"] = self._changed_files(path)
            out["conflicts"] = self._conflicts(path)
        if self._repaired:  # 让调用方（和 agent）知道 .git 指针被改过并已恢复
            out["repaired_gitfiles"], self._repaired = self._repaired, []
        return out

    # ------------------------------------------------------------------ 执行 agent 用

    def prepare(self, task_id: int, owner: str | None = None) -> dict[str, Any]:
        """建好任务的 worktree（已存在则直接返回）。新分支从主分支最新提交拉出。"""
        if not self.is_repo():
            raise WorkspaceError(f"{self.root} 不是 git 仓库，无法建立工作区")
        self._ensure_excluded()
        old_path, branch = self.path(task_id), self.branch(task_id)
        path = worker_root(self.root, owner) / f"task-{task_id}" if owner is not None else old_path
        if old_path != path and old_path.exists() and self._is_worktree(old_path):
            if path.exists():
                raise WorkspaceError(f"{path} 已存在，无法迁移任务工作区")
            path.parent.mkdir(parents=True, exist_ok=True)
            self._git("worktree", "move", str(old_path), str(path))
            return {**self.info(task_id), "created": False, "moved_from": str(old_path)}
        if path.exists() and self._is_worktree(path):
            return {**self.info(task_id), "created": False}
        if path.exists():
            raise WorkspaceError(f"{path} 已存在但不是 git worktree，请人工检查后删除")
        self._git("worktree", "prune")
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._branch_exists(branch):
            self._git("worktree", "add", str(path), branch)
        else:
            self._git("worktree", "add", "-b", branch, str(path), self.main_branch())
        return {**self.info(task_id), "created": True}

    def commit(self, task_id: int, author: str, message: str) -> dict[str, Any]:
        path = self.path(task_id)
        if not (path.exists() and self._is_worktree(path)):
            raise WorkspaceError(f"任务 T{task_id} 还没有工作区，请先调用 prepare_workspace")
        if not message.strip():
            raise WorkspaceError("提交说明不能为空")
        if self._conflicts(path):
            raise WorkspaceError(f"还有未解决的冲突：{', '.join(self._conflicts(path))}。请先编辑这些文件去掉冲突标记")
        files = self._changed_files(path)
        merging = self._git("rev-parse", "--verify", "--quiet", "MERGE_HEAD", cwd=path, check=False).returncode == 0
        if not files and not merging:
            return {**self.info(task_id), "committed": False, "files": []}
        self._git("add", "-A", cwd=path)
        email = f"{author}@agent-hub.local"
        self._git("-c", f"user.name={author}", "-c", f"user.email={email}", "commit", "-q", "-m", message, cwd=path)
        return {**self.info(task_id), "committed": True, "files": files}

    def sync(self, task_id: int, author: str) -> dict[str, Any]:
        """把主分支最新代码合并进任务分支。有冲突时保留冲突标记，由 agent 解决后再提交。"""
        path = self.path(task_id)
        if not (path.exists() and self._is_worktree(path)):
            raise WorkspaceError(f"任务 T{task_id} 还没有工作区，请先调用 prepare_workspace")
        if self._changed_files(path):
            raise WorkspaceError("工作区有未提交的改动，请先 commit_work 再同步")
        main = self.main_branch()
        email = f"{author}@agent-hub.local"
        proc = self._git("-c", f"user.name={author}", "-c", f"user.email={email}",
                         "merge", "--no-edit", main, cwd=path, check=False)
        conflicts = self._conflicts(path)
        if proc.returncode != 0 and not conflicts:
            raise WorkspaceError(f"同步 {main} 失败：{(proc.stderr or proc.stdout).strip()}")
        return {**self.info(task_id), "synced_from": main, "conflicts": conflicts}

    # ------------------------------------------------------------------ 主 agent 用

    def verify_merged(self, task_id: int, commit: str | None = None) -> None:
        """确认任务分支（或删除分支后保留的提交号）已经进入主分支。"""
        branch = self.branch(task_id)
        refs = [f"refs/heads/{branch}"] if self._branch_exists(branch) else []
        if commit is not None:
            if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit):
                raise WorkspaceError(f"T{task_id} 的提交号无效，无法验证合并")
            refs.append(f"{commit}^{{commit}}")
        if not refs:
            raise WorkspaceError(f"分支 {branch} 不存在，且任务没有记录提交号，无法验证合并")
        main = self.main_branch()
        for ref in refs:
            proc = self._git("merge-base", "--is-ancestor", ref, f"refs/heads/{main}", check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise WorkspaceError(
                    f"无法确认 T{task_id} 的 {ref} 已合并进 {main}，不能标记为已合并"
                    + (f"：{detail}" if detail else "")
                )

    def merge_in_progress(self) -> bool:
        """项目根目录是否停在一个没做完的合并上（例如执行合并的进程被中断）。"""
        return self._git("rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0

    def abort_merge(self) -> None:
        self._git("merge", "--abort", check=False)

    def is_merged(self, sha: str) -> bool:
        """这个提交是否已经进入主分支。"""
        if not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha) or not self._commit_exists(sha):
            return False
        return self._git("merge-base", "--is-ancestor", sha, f"refs/heads/{self.main_branch()}",
                         check=False).returncode == 0

    def merge_commit_for(self, sha: str) -> str | None:
        """主分支上把这个提交合并进来的那个合并提交（最早的一个）；快进进来的返回 None。"""
        proc = self._git("rev-list", "--merges", "--ancestry-path", "--reverse",
                         f"{sha}..refs/heads/{self.main_branch()}", check=False)
        for line in proc.stdout.splitlines():
            parents = self._git("rev-list", "--parents", "-n", "1", line, check=False).stdout.split()[1:]
            if any(self._git("merge-base", "--is-ancestor", sha, p, check=False).returncode == 0 for p in parents[1:]):
                return line.strip()
        return None

    def merge(self, task_id: int, title: str, actor: str, sha: str | None = None) -> dict[str, Any]:
        """把任务合并进主分支并清理工作区。冲突时撤销合并并返回冲突文件。

        sha 给出时合并这个确切的提交（通过验收的版本），而不是任务分支的当前位置：
        任务分支之后即使移动，也不会改变已批准的合并对象。
        """
        branch = self.branch(task_id)
        if sha is not None:
            if not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha) or not self._commit_exists(sha):
                raise WorkspaceError(f"要合并的提交 {sha} 无效或不存在")
            target = sha
        elif self._branch_exists(branch):
            target = branch
        else:
            raise WorkspaceError(f"分支 {branch} 不存在")
        main = self.main_branch()
        path = self.path(task_id)
        if path.exists() and self._is_worktree(path) and self._changed_files(path):
            raise WorkspaceError(f"T{task_id} 的工作区有验收后未提交的改动：{', '.join(self._changed_files(path))}")
        dirty = [f for f in self._changed_files(self.root) if not f.startswith((".worktrees/", ".agent-hub/"))]
        if dirty:
            raise WorkspaceError(f"项目根目录有未提交的改动，无法合并：{', '.join(dirty[:10])}")
        email = f"{actor}@agent-hub.local"
        proc = self._git("-c", f"user.name={actor}", "-c", f"user.email={email}",
                         "merge", "--no-ff", "-m", f"合并任务 #{task_id}：{title}", target, check=False)
        if proc.returncode != 0:
            conflicts = self._conflicts(self.root)
            self._git("merge", "--abort", check=False)
            if not conflicts:
                raise WorkspaceError(f"合并失败：{(proc.stderr or proc.stdout).strip()}")
            return {"merged": False, "conflicts": conflicts, "branch": branch, "main": main}
        commit = self._head(self.root)
        merge_sha = self.full_sha("HEAD")
        self.remove(task_id)
        return {"merged": True, "commit": commit, "merge_sha": merge_sha, "merged_target": target,
                "branch": branch, "main": main}

    def remove(self, task_id: int) -> None:
        path, branch = self.path(task_id), self.branch(task_id)
        if path.exists() and self._is_worktree(path):
            self._git("worktree", "remove", "--force", str(path))
        self._git("worktree", "prune", check=False)
        if self._branch_exists(branch):
            self._git("branch", "-D", branch, check=False)
