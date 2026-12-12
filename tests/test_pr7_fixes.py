"""PR #7 的 6 项修复逐项验证。"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp import Client

from agent_hub.board import Board, BoardError
from agent_hub.models import Role
from agent_hub.sandbox import build_settings
from agent_hub.server import build_server
from agent_hub.workspace import Workspace, WorkspaceError, worker_root
from conftest import acp_calls, add_agents
from test_server import data


def git(cwd: Path, *args: str) -> str:
    # 显式按 UTF-8 解码：Windows 默认用 CP1252，中文提交标题会解码错（#43 评审）
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("v1\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return root


def setup_board(path: Path) -> Board:
    b = Board(path)
    b.register_agent("boss", "orchestrator")
    b.register_agent("w", "worker", ["backend"])
    b.register_agent("w2", "worker", ["backend"])
    b.register_agent("r", "reviewer")
    return b


def approved_task(b: Board, assignee: str = "w", criteria=("ok",)) -> tuple[int, int]:
    gid = b.create_goal("目标")["id"]
    tid = b.create_task("boss", gid, "任务", "backend", "", list(criteria), assignee=assignee)["id"]
    b.submit_plan(gid, "boss")
    b.approve_plan(gid)
    return gid, tid


def pc(criteria, passed=True):
    return [{"criterion": c, "passed": passed, "evidence": "检查过"} for c in criteria]


def deliver_and_pass(b: Board, tid: int, artifacts=None, worker: str = "w") -> None:
    b.start_task(worker, tid)
    b.submit_task(worker, tid, "完成", artifacts or [{"kind": "branch", "value": f"task-{tid}"}])
    t = b.start_review("r", tid)
    b.submit_review("r", tid, "pass", pc(t["acceptance_criteria"]))


# ======================================================================
# 1. 取消目标后不再合并
# ======================================================================

def test_cancelled_goal_not_in_merge_queue(tmp_path):
    b = setup_board(tmp_path / "b.db")
    gid, tid = approved_task(b)
    deliver_and_pass(b, tid)
    assert [t["id"] for t in b.inbox("boss")["done_unmerged"]] == [tid]
    b.cancel_goal(gid)
    assert b.inbox("boss")["done_unmerged"] == []
    assert not any(k.startswith("merge:") for k in b.peek_work("boss")["keys"])  # 守护进程也不会为此拉起主 agent
    with pytest.raises(BoardError, match="已取消"):
        b.mark_merged("boss", tid)


def test_merge_task_refuses_cancelled_goal_without_touching_git(repo):
    b = setup_board(repo / ".agent-hub" / "b.db")
    ws = Workspace(repo)
    gid, tid = approved_task(b)
    b.start_task("w", tid)
    Path(ws.prepare(tid, owner="w")["path"], "f.txt").write_text("x\n", encoding="utf-8")
    ws.commit(tid, "w", "改动")
    b.submit_task("w", tid, "完成", [{"kind": "branch", "value": f"task-{tid}"}])
    t = b.start_review("r", tid)
    b.submit_review("r", tid, "pass", pc(t["acceptance_criteria"]))
    b.cancel_goal(gid)
    head_before = git(repo, "rev-parse", "HEAD")

    async def run():
        async with Client(build_server(b, "boss", "orchestrator", workspace=ws)) as c:
            res = await c.call_tool("merge_task", {"task_id": tid, "submission_id": b.get_task(tid)["latest_submission_id"]})
            assert res.is_error and "已取消" in res.content[0].text

    anyio.run(run)
    assert git(repo, "rev-parse", "HEAD") == head_before  # 没有合并
    assert not (repo / "f.txt").exists()


def test_merge_holds_lock_so_cancel_waits(tmp_path):
    """合并期间持有写锁：取消要等合并完成后才生效，已合并的代码不回滚。"""
    db = tmp_path / "b.db"
    b1 = setup_board(db)
    gid, tid = approved_task(b1)
    deliver_and_pass(b1, tid)
    b2 = Board(db)  # 先打开：Board() 打开时会执行迁移、申请写锁，放在合并开始之后会被一起挡住
    entered = threading.Event()

    def merge():
        with b1.merging_task(tid):
            entered.set()
            time.sleep(1.0)  # 模拟 git merge 耗时
            b1.mark_merged("boss", tid)

    th = threading.Thread(target=merge)
    th.start()
    entered.wait(5)
    start = time.monotonic()
    b2.cancel_goal(gid)
    waited = time.monotonic() - start
    th.join(5)
    assert waited >= 0.7, f"取消没有等待合并完成（只等了 {waited:.2f}s）"
    t = b2.get_task(tid)
    assert t["merged"] and t["status"] == "done"
    assert b2.get_goal(gid)["status"] == "cancelled"


def test_failed_merge_check_rolls_back_inner_changes(tmp_path):
    """merging_task 内部出错时，嵌套事务里的改动要回滚。"""
    b = setup_board(tmp_path / "b.db")
    _, tid = approved_task(b)
    deliver_and_pass(b, tid)
    with pytest.raises(RuntimeError):
        with b.merging_task(tid):
            b.mark_merged("boss", tid)
            raise RuntimeError("git 出错")
    assert b.get_task(tid)["merged"] is False


# ======================================================================
# 2. 验收结果必须逐条对应原文
# ======================================================================

@pytest.mark.parametrize("bad", [
    ["标准 B", "标准 A"],          # 顺序颠倒
    ["标准 A", "标准 X"],          # 替换
    ["标准 A", "标准 A"],          # 重复
])
def test_review_must_match_criteria_text_and_order(tmp_path, bad):
    b = setup_board(tmp_path / "b.db")
    _, tid = approved_task(b, criteria=("标准 A", "标准 B"))
    b.start_task("w", tid)
    b.submit_task("w", tid, "完成")
    b.start_review("r", tid)
    with pytest.raises(BoardError, match="按原顺序逐条对应"):
        b.submit_review("r", tid, "pass", pc(bad))
    assert b.submit_review("r", tid, "pass", pc(["标准 A", "标准 B"]))["status"] == "done"


# ======================================================================
# 3. 子进程启动失败
# ======================================================================

def test_launch_oserror_is_a_per_agent_failure(tmp_path, monkeypatch):
    from agent_hub.cli import main as cli_main
    from agent_hub.supervisor import Supervisor, SupervisorConfig

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    sup = Supervisor(hub, ["orchestrator", "worker"], SupervisorConfig(max_failures=2, backoff_base=10))
    real_popen = subprocess.Popen

    def fake_popen(cmd, *a, **kw):
        if '"orchestrator"' in cmd[-1]:  # ACP 运行器的 spec 里带着实例名
            raise FileNotFoundError(2, "No such file or directory", "agent")
        return real_popen(cmd, *a, **kw)

    monkeypatch.setattr("agent_hub.supervisor.subprocess.Popen", fake_popen)
    b = Board(hub / "board.db")
    gid = b.create_goal("x")["id"]
    tid = b.create_task("orchestrator", gid, "t", "backend", "", ["ok"], assignee="worker")["id"]
    b.submit_plan(gid, "orchestrator")
    b.approve_plan(gid)                                  # 给 worker 的待办
    b.create_goal("给主 agent 的新目标")

    sup.tick(0)  # 不应抛异常
    rt = b.list_runtime()
    assert rt["orchestrator"]["state"] == "backoff" and "启动失败" in rt["orchestrator"]["detail"]
    assert rt["orchestrator"]["failures"] == 1
    assert sup.slots["worker"].proc is not None          # 其他 agent 照常被拉起
    log = Path(rt["orchestrator"]["last_log"]).read_text(encoding="utf-8")
    assert "启动失败" in log
    sup.tick(20)
    assert b.list_runtime()["orchestrator"]["state"] == "failed"
    assert any("连续失败 2 次" in m["content"] for m in b.human_messages())
    assert sup.slots["worker"].run_count == 1 and not sup.slots["worker"].paused  # worker 不受影响


# ======================================================================
# 4. 人工设置的 worker 类型不被启动配置覆盖
# ======================================================================

def test_reconnect_keeps_types_set_by_human(tmp_path):
    b = setup_board(tmp_path / "b.db")
    b.set_agent_types("w", ["backend", "docs"])
    b.register_agent("w", "worker", ["backend"], "启动配置里的旧类型")
    assert b.get_agent("w")["types"] == ["backend", "docs"]
    with pytest.raises(BoardError, match="已登记为 worker"):
        b.register_agent("w", "reviewer")


def test_supervisor_uses_current_types_from_board(tmp_path, monkeypatch):
    from agent_hub.cli import main as cli_main
    from agent_hub.supervisor import Supervisor, SupervisorConfig

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    sup = Supervisor(hub, ["worker"], SupervisorConfig())
    Board(hub / "board.db").set_agent_types("worker", ["backend", "frontend", "docs"])
    cmd = sup.command(sup.slots["worker"])
    args = json.loads(cmd[cmd.index("--spec") + 1])["mcp"]["args"]
    assert args[args.index("--types") + 1] == "backend,frontend,docs"


# ======================================================================
# 5. 提交轮次独立递增，产出和验收按 submission_id 关联
# ======================================================================

def test_attempts_keep_increasing_after_reactivate(tmp_path):
    b = setup_board(tmp_path / "b.db")
    _, tid = approved_task(b)
    for _ in range(3):  # 3 次打回 → 升级
        b.start_task("w", tid)
        b.submit_task("w", tid, "完成", [{"kind": "commit", "value": "c"}])
        b.start_review("r", tid)
        b.submit_review("r", tid, "reject", pc(["ok"], passed=False), "不行")
    b.reactivate_task("boss", tid, reset_rejects=True)  # 打回次数清零
    b.start_task("w", tid)
    b.submit_task("w", tid, "第 4 次", [{"kind": "commit", "value": "c4"}])
    t = b.get_task(tid)
    assert [s["attempt"] for s in t["submissions"]] == [1, 2, 3, 4]  # 修复前第 4 次会再次记为第 1 次
    assert t["reject_count"] == 0
    ids = [s["id"] for s in t["submissions"]]
    assert [a["submission_id"] for a in t["artifacts"]] == ids
    assert [r["submission_id"] for r in t["reviews"]] == ids[:3]
    b.start_review("r", tid)
    t = b.submit_review("r", tid, "pass", pc(["ok"]))
    assert t["reviews"][-1]["submission_id"] == ids[3] and t["reviews"][-1]["attempt"] == 4


def test_migration_links_only_unambiguous_legacy_rows(tmp_path):
    db = tmp_path / "old.db"
    Board(db).close()  # 先建表
    con = sqlite3.connect(db)
    # 模拟旧版：去掉 submission_id 列
    for table in ("artifacts", "reviews"):
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1] != "submission_id"]
        con.executescript(
            f"CREATE TABLE {table}_old AS SELECT {', '.join(cols)} FROM {table}; DROP TABLE {table}; "
            f"ALTER TABLE {table}_old RENAME TO {table};"
        )
    now = "2026-01-01T00:00:00+00:00"
    con.execute("INSERT INTO goals (id, title, status, created_by, created_at, updated_at) VALUES (1,'g','active','h',?,?)", (now, now))
    con.execute("INSERT INTO tasks (id, goal_id, title, type, status, max_rejects, created_by, created_at, updated_at) "
                "VALUES (1,1,'t','backend','done',3,'h',?,?)", (now, now))
    # 第 1 轮有两次提交（旧版 reactivate 清零后轮次重复）→ 有歧义；第 2 轮只有一次 → 可唯一定位
    for attempt in (1, 1, 2):
        con.execute("INSERT INTO submissions (task_id, attempt, summary, created_by, created_at) VALUES (1,?,'s','w',?)", (attempt, now))
    for attempt in (1, 2):
        con.execute("INSERT INTO artifacts (task_id, attempt, kind, value, description, created_by, created_at) VALUES (1,?,'commit','c','','w',?)", (attempt, now))
        con.execute("INSERT INTO reviews (task_id, attempt, reviewer, verdict, per_criterion, comments, created_at) VALUES (1,?,'r','pass','[]','',?)", (attempt, now))
    con.commit()
    con.close()

    t = Board(db).get_task(1)
    sub2 = [s["id"] for s in t["submissions"] if s["attempt"] == 2][0]
    assert [(a["attempt"], a["submission_id"]) for a in t["artifacts"]] == [(1, None), (2, sub2)]
    assert [(r["attempt"], r["submission_id"]) for r in t["reviews"]] == [(1, None), (2, sub2)]
    Board(db).close()  # 再次打开不报错（迁移可重复执行）


def test_cli_shows_unlinked_legacy_records(tmp_path, capsys):
    from agent_hub.cli import print_task_detail

    b = setup_board(tmp_path / "b.db")
    _, tid = approved_task(b)
    deliver_and_pass(b, tid)
    b.conn.execute("UPDATE artifacts SET submission_id=NULL WHERE task_id=?", (tid,))
    print_task_detail(b.get_task(tid))
    out = capsys.readouterr().out
    assert "未关联的历史记录" in out and f"task-{tid}" in out.split("未关联的历史记录")[1]


# ======================================================================
# 6. worker 隔离
# ======================================================================

GENERIC = {"agent": "x", "command": ["x"], "allowed_domains": []}


def test_worker_settings_are_scoped_to_own_dir(tmp_path):
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    own = worker_root(tmp_path, "w")
    fs = build_settings(hub, "w", Role.WORKER, own, GENERIC, {})["filesystem"]
    assert str(own) in fs["allowWrite"] and not any("agents/w2" in p for p in fs["allowWrite"])
    assert str(tmp_path.resolve() / ".git") in fs["denyWrite"] and str(hub.resolve()) in fs["denyWrite"]
    for role in (Role.ORCHESTRATOR, Role.REVIEWER):  # 其他角色在项目里都不可写（reviewer 只写本次运行的目录）
        allow = build_settings(hub, "x", role, tmp_path, GENERIC, {})["filesystem"]["allowWrite"]
        assert not any(p.startswith(str(tmp_path.resolve())) for p in allow), allow


def test_worker_root_rejects_bad_names_and_symlinks(tmp_path):
    for bad in ("../x", "a/b", "..", ".", "名字 有空格"):
        with pytest.raises(WorkspaceError):
            worker_root(tmp_path, bad)
    (tmp_path / ".worktrees").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / ".worktrees" / "agents").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(WorkspaceError, match="符号链接"):
        worker_root(tmp_path, "w")


def test_prepare_uses_owner_dir_and_migrates(repo):
    ws = Workspace(repo)
    # 旧版布局：.worktrees/task-1
    git(repo, "worktree", "add", "-q", "-b", "task-1", str(repo / ".worktrees" / "task-1"))
    info = ws.prepare(1, owner="w")
    assert info["moved_from"].endswith(".worktrees/task-1")
    assert Path(info["path"]) == worker_root(repo, "w") / "task-1" and Path(info["path"]).is_dir()
    assert ws.path(1) == worker_root(repo, "w") / "task-1"  # 按 git 登记的分支找到实际路径
    # 改派给 w2：工作区迁到 w2 的目录，未提交的改动随之迁移
    (Path(info["path"]) / "wip.txt").write_text("进行中\n", encoding="utf-8")
    moved = ws.prepare(1, owner="w2")
    assert Path(moved["path"]) == worker_root(repo, "w2") / "task-1"
    assert (Path(moved["path"]) / "wip.txt").exists()
    assert not (worker_root(repo, "w") / "task-1").exists()
    # 新任务直接建在 owner 目录
    assert Path(ws.prepare(2, owner="w")["path"]) == worker_root(repo, "w") / "task-2"
    # 合并后清理仍然找得到迁移后的工作区
    ws.commit(1, "w2", "提交")
    assert ws.merge(1, "任务", "boss")["merged"]
    assert not (worker_root(repo, "w2") / "task-1").exists()


def test_reassigned_task_workspace_moves_via_mcp(repo):
    b = setup_board(repo / ".agent-hub" / "b.db")
    ws = Workspace(repo)
    gid, tid = approved_task(b, assignee="w")

    async def run():
        async with Client(build_server(b, "w", "worker", ["backend"], workspace=ws)) as cw, \
                   Client(build_server(b, "w2", "worker", ["backend"], workspace=ws)) as cw2:
            data(await cw.call_tool("start_task", {"task_id": tid}))
            p1 = data(await cw.call_tool("prepare_workspace", {"task_id": tid}))["path"]
            assert "/agents/w/" in p1
            # 模拟 w 掉线：任务收回后改派给 w2
            b.conn.execute("UPDATE tasks SET status='assigned', assignee='w2' WHERE id=?", (tid,))
            data(await cw2.call_tool("start_task", {"task_id": tid}))
            p2 = data(await cw2.call_tool("prepare_workspace", {"task_id": tid}))["path"]
            assert "/agents/w2/" in p2 and not Path(p1).exists()
            Path(p2, "x.txt").write_text("x\n", encoding="utf-8")
            t = data(await cw2.call_tool("submit_task", {"task_id": tid, "summary": "完成"}))
            assert {a["kind"]: a["value"] for a in t["artifacts"]}["worktree"] == p2

    anyio.run(run)


def test_supervisor_launches_worker_from_own_dir(tmp_path, monkeypatch):
    from agent_hub.cli import main as cli_main
    from agent_hub.supervisor import Supervisor, SupervisorConfig

    monkeypatch.chdir(tmp_path)
    cli_main(["init"])
    hub = add_agents(tmp_path)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(calls))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    sup = Supervisor(hub, ["worker", "orchestrator"], SupervisorConfig())
    b = Board(hub / "board.db")
    gid = b.create_goal("x")["id"]
    b.create_task("orchestrator", gid, "t", "backend", "", ["ok"], assignee="worker")
    b.submit_plan(gid, "orchestrator")
    b.approve_plan(gid)
    sup.tick(0)
    for s in sup.slots.values():
        if s.proc:
            s.proc.wait(30)
    records = acp_calls(calls)
    assert str(worker_root(tmp_path, "worker")) in [r["process_cwd"] for r in records]  # 进程和会话都从自己的目录开始
    assert str(worker_root(tmp_path, "worker")) in [r["cwd"] for r in records]


# ======================================================================
# 本次修复：沙箱启动失败、.git 指针保护
# ======================================================================

def test_no_globs_reach_the_sandbox_write_paths(tmp_path):
    """Linux 上 srt 的写入路径只接受确切路径，通配符会被跳过（不生效）。"""
    hub = tmp_path / ".agent-hub"
    hub.mkdir()
    for role, name in ((Role.WORKER, "w"), (Role.ORCHESTRATOR, "o"), (Role.REVIEWER, "r")):
        fs = build_settings(hub, name, role, tmp_path, GENERIC, {})["filesystem"]
        assert not any("*" in p for p in fs["allowWrite"] + fs["denyWrite"]), fs


def test_tampered_gitfile_is_restored_before_git_runs(repo):
    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    gitfile = wt / ".git"
    original = gitfile.read_text(encoding="utf-8")
    admin = _pointer(gitfile)
    assert "repaired_gitfiles" not in ws.info(1)  # 正常情况下不会误报

    # worker 把指针改成指向另一个仓库
    other = repo.parent / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    _put(gitfile, f"gitdir: {other / '.git'}\n")  # Windows 上 .git 是隐藏文件，不能按 "w" 重建（#43 评审）
    (wt / "f.txt").write_text("x\n", encoding="utf-8")
    res = ws.commit(1, "w", "提交")
    assert res["committed"] and res["repaired_gitfiles"] == [str(gitfile)]
    assert _same(_pointer(gitfile), admin)  # 只有一行、指回原来的管理目录（分隔符可能和 Git 原文不同）
    assert git(repo, "log", "-1", "--format=%s", "task-1") == "提交"  # 提交落在本仓库的任务分支上
    assert subprocess.run(["git", "log"], cwd=other, capture_output=True).returncode != 0  # 另一个仓库没有任何提交

    # 追加垃圾内容（实测中 worker 能做到的改动）
    _put(gitfile, original + "hack\n")
    assert ws.info(1)["repaired_gitfiles"] and _same(_pointer(gitfile), admin)



def _put(path: Path, content: str) -> None:
    """在原文件上改写并截断：Windows 上 Git 建的 .git 是隐藏文件，按 "w" 打开会被拒绝（#43 评审）。"""
    with open(path, "r+", encoding="utf-8", newline="") as f:
        f.write(content)
        f.truncate()


def _pointer(gitfile: Path) -> Path:
    lines = gitfile.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and lines[0].startswith("gitdir: "), lines  # 只有一行，没有残留内容
    target = Path(lines[0][len("gitdir: "):])
    return target if target.is_absolute() else gitfile.parent / target


def _same(a: Path, b: Path) -> bool:
    import os

    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def test_gitfile_with_another_spelling_of_the_same_path_is_left_alone(repo, monkeypatch):
    """Git for Windows 写正斜杠、Python 用反斜杠：同一个目录的不同写法不算被改，不去改写（#42）。"""
    import os

    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    gitfile = wt / ".git"
    admin = _pointer(gitfile)
    writes = []
    monkeypatch.setattr(Path, "write_text", lambda self, *a, **kw: writes.append(self))
    for content in (f"gitdir: {admin}{os.sep}.{os.sep}\n",          # 多余的 ./ 和结尾分隔符
                    f"gitdir: {admin.as_posix()}\n",                 # 正斜杠（Git for Windows 的写法）
                    f"gitdir: {admin}\r\n",                          # Windows 换行
                    f"gitdir: {os.path.relpath(admin, wt)}\n"):       # 相对路径（worktree.useRelativePaths）
        _put(gitfile, content)
        assert "repaired_gitfiles" not in ws.info(1), content
        assert gitfile.read_bytes() == content.encode("utf-8")  # 原样保留
    assert writes == []


def test_gitfile_pointing_elsewhere_is_rewritten_in_place(repo):
    """改写时不重新创建文件（Windows 上 .git 是隐藏文件，按 "w" 打开会被拒绝）。"""
    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    gitfile = wt / ".git"
    admin = _pointer(gitfile)
    _put(gitfile, "gitdir: " + "/elsewhere/" * 20 + "\n")  # 比原来长：改写后要截断
    file_id = gitfile.stat().st_ino
    assert ws.info(1)["repaired_gitfiles"] == [str(gitfile)]
    # Git 原文和恢复后的分隔符可能不同（Windows 上正斜杠 / 反斜杠），只比较指向的目录
    assert _same(_pointer(gitfile), admin) and gitfile.stat().st_ino == file_id


def test_relative_paths_in_both_pointer_files_are_accepted(repo):
    """worktree.useRelativePaths 下 Git 把两个方向的指针都写成相对路径（#43 评审）。这里直接写成相对路径，只核对指针检查。"""
    import os

    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    gitfile = wt / ".git"
    admin = _pointer(gitfile).resolve()
    _put(gitfile, f"gitdir: {Path(os.path.relpath(admin, wt)).as_posix()}\n")
    _put(admin / "gitdir", f"{Path(os.path.relpath(gitfile, admin)).as_posix()}\n")
    # 直接调用指针核对：git worktree list 要 Git 2.48 以上才认相对路径，完整流程见下一个测试
    ws._guard_worktree(wt)  # 认出是本仓库登记的工作区，不报“不是本仓库登记的 worktree”
    assert ws._repaired == []  # 也不改写


def _git_version() -> tuple[int, ...]:
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    return tuple(int(x) for x in re.findall(r"\d+", out)[:2])


@pytest.mark.skipif(_git_version() < (2, 48), reason="worktree.useRelativePaths 需要 Git 2.48 以上")
def test_worktree_created_with_git_relative_paths_works(repo):
    """真实的 Git 配置：开启 worktree.useRelativePaths 后创建工作区、查看、提交（#43 评审）。"""
    git(repo, "config", "worktree.useRelativePaths", "true")
    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    assert not Path((wt / ".git").read_text(encoding="utf-8").split(": ", 1)[1].strip()).is_absolute()
    assert "repaired_gitfiles" not in ws.info(1)
    (wt / "f.txt").write_text("x\n", encoding="utf-8")
    assert ws.commit(1, "w", "相对路径")["committed"]


def test_gitfile_replaced_by_dir_or_symlink_is_refused(repo):
    ws = Workspace(repo)
    wt = Path(ws.prepare(1, owner="w")["path"])
    (wt / ".git").unlink()
    (wt / ".git").mkdir()  # 在工作区里伪造一个嵌套仓库
    with pytest.raises(WorkspaceError, match="目录"):
        ws.commit(1, "w", "x")
    (wt / ".git").rmdir()
    (wt / ".git").symlink_to(repo / ".git")
    with pytest.raises(WorkspaceError, match="符号链接"):
        ws.info(1)


def test_git_refuses_unregistered_directory(repo):
    ws = Workspace(repo)
    fake = repo / ".worktrees" / "agents" / "w" / "task-9"
    fake.mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="不是本仓库登记的 worktree"):
        ws._git("status", cwd=fake)
