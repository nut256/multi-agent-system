"""提交队列和固定版本验收（docs/submission-review-workflow.md 第 8 节的验收场景）。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp import Client

from agent_hub.board import Board, BoardError
from agent_hub.server import build_server
from agent_hub.submissions import SubmissionStore
from agent_hub.supervisor import recover_review_runs
from agent_hub.workspace import Workspace
from conftest import FakeClock, acp_calls, add_agents
from test_server import data


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("v0\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    clock = FakeClock()
    board = Board(root / ".agent-hub" / "board.db", clock=clock)
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"]), ("w2", "worker", ["backend"]),
                              ("r", "reviewer", []), ("r2", "reviewer", [])):
        board.register_agent(name, role, types)
    ws = Workspace(root)
    store = SubmissionStore(root / ".agent-hub")
    return root, board, ws, store, clock


def new_task(board: Board, title="任务", assignee="w", criteria=("ok",), depends_on=None) -> int:
    gid = board.create_goal(title)["id"]
    tid = board.create_task("boss", gid, title, "backend", "", list(criteria), assignee=assignee,
                            depends_on=depends_on)["id"]
    board.submit_plan(gid, "boss")
    board.approve_plan(gid)
    return tid


def publish(env, tid: int, content: str, worker="w", request_id=None) -> int:
    """按 server.submit_task 的步骤发布一个版本：登记 → 提交并导出快照 → 发布。"""
    root, board, ws, store, clock = env
    clock.advance(1)
    board.start_task(worker, tid)
    path = Path(ws.prepare(tid, owner=worker)["path"])
    (path / "app.py").write_text(content, encoding="utf-8")
    sub = board.begin_submission(worker, tid, f"写入 {content.strip()}", request_id)
    info = ws.commit(tid, worker, f"T{tid} 第 {sub['attempt']} 次提交")
    sha = ws.task_head(tid)
    base = ws.merge_base(sha)
    manifest = store.create_snapshot(ws, board.get_task(tid), sub, sha, base)
    board.publish_submission(worker, sub["id"], sha=sha, base_sha=base, snapshot_path=manifest["snapshot_path"],
                             artifacts=[{"kind": "branch", "value": info["branch"]}, {"kind": "commit", "value": sha}])
    return sub["id"]


def pc(criteria=("ok",), passed=True):
    return [{"criterion": c, "passed": passed, "evidence": "检查过"} for c in criteria]


def review(board: Board, claim: dict, verdict="pass", passed=True, comments="", reviewer="r"):
    crit = claim["submission"]["requirements"]["acceptance_criteria"] if claim["submission"]["requirements"] else ["ok"]
    return board.submit_review_run(reviewer, claim["run_id"], claim["token"], verdict, pc(crit, passed), comments)


# ----------------------------------------------------------------------
# 场景 1：验收 S1 期间 worker 发布 S2，S1 的代码和标准不变
# ----------------------------------------------------------------------

def test_s1_snapshot_and_requirements_stay_fixed_while_s2_is_published(env):
    root, board, ws, store, clock = env
    tid = new_task(board, criteria=("标准 A",))
    s1 = publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    run = store.prepare_run(ws, "r", claim)
    assert (run["work"] / "app.py").read_text() == "v1\n"

    s2 = publish(env, tid, "v2\n")  # 验收进行中，worker 开启新一轮并发布
    t = board.get_task(tid)
    assert t["latest_submission_id"] == s2 and t["status"] == "submitted"
    sub1, sub2 = board.get_submission(s1), board.get_submission(s2)
    assert sub1["status"] == "reviewing" and sub1["superseded_by"] == s2  # 旧版本照常验收
    assert sub2["status"] == "queued"
    assert (Path(sub1["snapshot_path"]) / "app.py").read_text() == "v1\n"  # 快照不随开发目录变化
    assert (run["work"] / "app.py").read_text() == "v1\n"
    assert sub1["requirements"]["acceptance_criteria"] == ["标准 A"]
    assert sub1["sha"] != sub2["sha"] and len(sub1["sha"]) == 40


# ----------------------------------------------------------------------
# 场景 2：等待版本替代、跨任务按入队顺序、两个 reviewer 不领同一条
# ----------------------------------------------------------------------

def test_superseding_fifo_and_exclusive_claims(tmp_path):
    clock = FakeClock()
    board = Board(tmp_path / "b.db", clock=clock)
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"]), ("r", "reviewer", []),
                              ("r2", "reviewer", []), ("r3", "reviewer", [])):
        board.register_agent(name, role, types)
    a = new_task(board, "A")
    b = new_task(board, "B")

    def submit(tid):
        clock.advance(1)
        board.start_task("w", tid)
        return board.get_task(board.submit_task("w", tid, "x")["id"])["latest_submission_id"]

    s1 = submit(a)
    claim1 = board.claim_submission("r")
    assert claim1["submission"]["id"] == s1
    s2 = submit(a)
    s_b = submit(b)
    s3 = submit(a)
    assert board.get_submission(s2)["status"] == "superseded" and board.get_submission(s2)["superseded_by"] == s3
    claim2 = board.claim_submission("r2")
    assert claim2["submission"]["id"] == s_b  # B 比 S3 先入队
    assert board.claim_submission("r2") is None  # 同一个 reviewer 同时只持有一个验收运行
    claim3 = board.claim_submission("r3")
    assert claim3["submission"]["id"] == s3
    board.register_agent("r4", "reviewer")
    assert board.claim_submission("r4") is None  # 没有可领取的了
    assert len({claim1["run_id"], claim2["run_id"], claim3["run_id"]}) == 3


def test_concurrent_claims_never_share_a_submission(tmp_path):
    db = tmp_path / "b.db"
    board = Board(db)
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"])):
        board.register_agent(name, role, types)
    reviewers = [f"r{i}" for i in range(6)]
    for r in reviewers:
        board.register_agent(r, "reviewer")
    for i in range(3):
        tid = new_task(board, f"T{i}")
        board.start_task("w", tid)
        board.submit_task("w", tid, "x")
    results: list = []

    def worker(name):
        results.append(Board(db).claim_submission(name))

    threads = [threading.Thread(target=worker, args=(r,)) for r in reviewers]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    claimed = [c["submission"]["id"] for c in results if c]
    assert len(claimed) == 3 and len(set(claimed)) == 3


# ----------------------------------------------------------------------
# 场景 3 / 8：旧版本结果只留档，意见转给 worker
# ----------------------------------------------------------------------

def test_stale_result_is_archived_and_forwarded(env):
    root, board, ws, store, clock = env
    tid = new_task(board, criteria=("ok",))
    dep = new_task(board, "依赖它的任务", depends_on=None)
    s1 = publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    s2 = publish(env, tid, "v2\n")
    t = review(board, claim, "pass")
    assert board.get_submission(s1)["status"] == "passed"
    assert t["status"] == "submitted" and t["latest_submission_id"] == s2  # 不会完成任务
    msgs = board.inbox("w")["new_messages"]
    note = next(m for m in msgs if "旧版本的验收结果" in m["content"])
    assert f"S{s1}" in note["content"] and board.get_submission(s1)["sha"] in note["content"]
    assert f"S{s2}" in note["content"]

    # 旧版本被打回：不计入打回次数，附上原因
    s3 = publish(env, tid, "v3\n")  # S2 还在排队 → 被 S3 替代
    assert board.get_submission(s2)["status"] == "superseded"
    claim3 = board.claim_submission("r")
    s4 = publish(env, tid, "v4\n")
    t = review(board, claim3, "reject", passed=False, comments="缺少错误处理")
    assert t["reject_count"] == 0 and t["status"] == "submitted"
    note = board.inbox("w")["new_messages"][-1]["content"]
    assert f"S{s3}" in note and "缺少错误处理" in note and "ok（检查过）" in note
    assert board.get_submission(s4)["status"] == "queued"


def test_latest_result_drives_task(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    s1 = publish(env, tid, "v1\n")
    t = review(board, board.claim_submission("r"), "pass")
    assert t["status"] == "done" and board.get_submission(s1)["status"] == "passed"


# ----------------------------------------------------------------------
# 场景 4：合并对象与通过验收的 SHA 一致；发布与合并互斥
# ----------------------------------------------------------------------

def test_merge_uses_the_reviewed_sha_and_rules(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    s1 = publish(env, tid, "v1\n")
    review(board, board.claim_submission("r"), "pass")
    sha1 = board.get_submission(s1)["sha"]

    async def merge(sid):
        async with Client(build_server(board, "boss", "orchestrator", workspace=ws)) as c:
            return await c.call_tool("merge_task", {"task_id": tid, "submission_id": sid})

    # worker 开启新开发轮次时不能合并
    board.start_task("w", tid)
    res = anyio.run(merge, s1)
    assert res.is_error and "开发轮次" in res.content[0].text
    s2 = publish(env, tid, "v2\n")  # 发布新版本：S1 不再是最新，失去合并资格
    review(board, board.claim_submission("r"), "pass")
    res = anyio.run(merge, s1)
    assert res.is_error and "不是" in res.content[0].text and "最新" in res.content[0].text

    # 任务分支在验收后又被移动（模拟），合并的仍是通过验收的 S2
    sha2 = board.get_submission(s2)["sha"]
    wt = ws.path(tid)
    (wt / "app.py").write_text("未验收的改动\n", encoding="utf-8")
    git(wt, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "验收后偷偷改")
    res = anyio.run(merge, s2)
    out = data(res)
    assert out["result"]["merged"] and out["result"]["merged_target"] == sha2
    assert (root / "app.py").read_text() == "v2\n"
    t = board.get_task(tid)
    assert t["merged_submission_id"] == s2 and t["merged_sha"] == git(root, "rev-parse", "HEAD")
    assert git(root, "merge-base", "--is-ancestor", sha2, "HEAD") == ""
    assert sha1 != sha2


def test_publish_waits_for_merge_then_is_refused(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    publish(env, tid, "v1\n")
    review(board, board.claim_submission("r"), "pass")
    b2 = Board(board.path)  # 先打开：Board() 打开时要做迁移、申请写锁
    entered = threading.Event()

    def merging():
        with board.merging_task(tid, board.get_task(tid)["latest_submission_id"]):
            entered.set()
            time.sleep(0.8)
            board.mark_merged("boss", tid, board.get_task(tid)["latest_submission_id"])

    th = threading.Thread(target=merging)
    th.start()
    entered.wait(5)
    with pytest.raises(BoardError):  # 合并先开始：worker 想开新轮次要等合并结束，然后因已合并被拒
        b2.start_task("w", tid)
    th.join(5)
    assert board.get_task(tid)["merged"]


# ----------------------------------------------------------------------
# 场景 5：发布中断、重复请求、reviewer 重启
# ----------------------------------------------------------------------

def test_preparing_is_not_claimable_and_request_id_is_idempotent(tmp_path):
    board = Board(tmp_path / "b.db")
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"]), ("r", "reviewer", [])):
        board.register_agent(name, role, types)
    tid = new_task(board)
    board.start_task("w", tid)
    sub = board.begin_submission("w", tid, "x", request_id="req-1")
    assert sub["status"] == "preparing" and board.claim_submission("r") is None  # 半成品不会被领取
    with pytest.raises(BoardError, match="还在准备中"):
        board.begin_submission("w", tid, "x", request_id="req-1")  # 未发布的不冒充已提交
    board.publish_submission("w", sub["id"])
    board.publish_submission("w", sub["id"])  # 重复发布不报错也不重复
    assert len(board.get_task(tid)["submissions"]) == 1
    again = board.begin_submission("w", tid, "x", request_id="req-1")  # 发布后（开发轮次已关闭）重试：返回原提交
    assert again["existing"] and again["id"] == sub["id"]
    board.register_agent("w2", "worker", ["backend"])
    with pytest.raises(BoardError, match="已被 S"):
        board.begin_submission("w2", tid, "x", request_id="req-1")
    board.start_task("w", tid)
    s2 = board.begin_submission("w", tid, "y", request_id="req-2")
    board.fail_submission(s2["id"], "git 出错")
    assert board.get_submission(s2["id"])["status"] == "failed" and board.claim_submission("r")["submission"]["id"] == sub["id"]
    with pytest.raises(BoardError, match="发布未成功"):
        board.begin_submission("w", tid, "y", request_id="req-2")  # 失败的提交重试时明确报错
    assert board.begin_submission("w", tid, "y", request_id="req-3")["status"] == "preparing"  # 换新 request_id 可以重新提交


def test_startup_recovery_ignores_own_pid_but_blocks_live_process(tmp_path):
    board = Board(tmp_path / "b.db")
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"]), ("r", "reviewer", [])):
        board.register_agent(name, role, types)
    tid = new_task(board)
    board.start_task("w", tid)
    sid = board.get_task(board.submit_task("w", tid, "x")["id"])["latest_submission_id"]
    claim = board.claim_submission("r")  # owner_pid 记为当前进程：模拟容器重启后 pid 被复用
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        board.set_run_process(claim["run_id"], child.pid)
        with pytest.raises(BoardError, match="仍有关联进程存活"):
            recover_review_runs(board, tmp_path, ["r"])  # 别的存活进程：拒绝启动，不撤销领取
        assert board.get_run(claim["run_id"])["status"] == "running"
    finally:
        child.kill()
        child.wait()
    assert recover_review_runs(board, tmp_path, ["r"]) == [claim["run_id"]]  # 只剩自己的 pid：正常恢复
    assert board.get_submission(sid)["status"] == "queued"


def test_reviewer_restart_requeues_and_late_result_is_rejected(tmp_path):
    board = Board(tmp_path / "b.db")
    for name, role, types in (("boss", "orchestrator", []), ("w", "worker", ["backend"]), ("r", "reviewer", [])):
        board.register_agent(name, role, types)
    tid = new_task(board)
    board.start_task("w", tid)
    board.submit_task("w", tid, "x")
    old = board.claim_submission("r")
    board.abandon_run(old["run_id"], "进程崩溃")
    assert board.get_task(tid)["status"] == "submitted"
    new = board.claim_submission("r")
    assert new["submission"]["id"] == old["submission"]["id"] and new["run_id"] != old["run_id"]
    with pytest.raises(BoardError, match="已经结束"):
        review(board, old)  # 旧进程迟到的结果
    with pytest.raises(BoardError, match="凭证"):
        board.submit_review_run("r", new["run_id"], "伪造", "pass", pc())
    assert review(board, new)["status"] == "done"


# ----------------------------------------------------------------------
# 场景 7：旧数据库
# ----------------------------------------------------------------------

def test_legacy_database_upgrade(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE goals (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL, title TEXT NOT NULL,
        type TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', acceptance_criteria TEXT NOT NULL DEFAULT '[]',
        assignee TEXT, depends_on TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, reject_count INTEGER NOT NULL DEFAULT 0,
        max_rejects INTEGER NOT NULL, escalation_reason TEXT, reviewer TEXT, merged INTEGER NOT NULL DEFAULT 0,
        created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE submissions (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
        summary TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL);
    """)
    now = "2026-01-01T00:00:00+00:00"
    con.execute("INSERT INTO goals VALUES (1,'g','','active','h',?,?)", (now, now))
    con.execute("INSERT INTO tasks (id, goal_id, title, type, acceptance_criteria, assignee, status, max_rejects, created_by, "
                "created_at, updated_at) VALUES (1,1,'完成的','backend','[\"ok\"]','w','done',3,'h',?,?)", (now, now))
    con.execute("INSERT INTO tasks (id, goal_id, title, type, acceptance_criteria, assignee, status, max_rejects, reviewer, "
                "created_by, created_at, updated_at) VALUES (2,1,'验收中的','backend','[\"ok\"]','w','reviewing',3,'r','h',?,?)",
                (now, now))
    con.execute("INSERT INTO tasks (id, goal_id, title, type, acceptance_criteria, assignee, status, max_rejects, "
                "created_by, created_at, updated_at) VALUES (3,1,'执行中的','backend','[\"ok\"]','w','in_progress',3,'h',?,?)",
                (now, now))
    con.execute("INSERT INTO submissions VALUES (1,1,1,'旧','w',?)", (now,))
    con.execute("INSERT INTO submissions VALUES (2,2,1,'旧','w',?)", (now,))
    con.commit()
    con.close()

    board = Board(db)
    board.register_agent("r", "reviewer")
    s1, s2 = board.get_submission(1), board.get_submission(2)
    assert s1["status"] == "legacy" and s1["sha"] is None and s1["snapshot_path"] is None  # 不冒充已有快照
    assert s2["status"] == "queued" and board.get_task(2)["status"] == "submitted"  # 升级时在验收的放回队列
    claim = board.claim_submission("r")
    assert claim["submission"]["id"] == 2
    assert board.get_task(1)["latest_submission_id"] == 1
    # 升级时执行中的任务：原执行人能继续开发和提交（issue #11）
    board.register_agent("w", "worker", ["backend"])
    assert board.get_task(3)["dev_open"] is True
    assert board.start_task("w", 3)["status"] == "in_progress"
    board.require_executing("w", 3)
    assert board.begin_submission("w", 3, "继续完成")["status"] == "preparing"
    Board(db).close()  # 再次打开（迁移可重复）


# ----------------------------------------------------------------------
# 场景 9：快照上限
# ----------------------------------------------------------------------

def test_snapshot_cap_keeps_protected_and_regenerates(env):
    root, board, ws, store, clock = env
    store.cap = 3
    tids = [new_task(board, f"T{i}") for i in range(5)]
    sids = []
    for tid in tids:
        sid = publish(env, tid, f"{tid}\n")
        sids.append(sid)
        claim = board.claim_submission("r")
        review(board, claim, "reject", passed=False, comments="改")  # 打回后不受保护
    sid_q = publish(env, tids[0], "queued\n")  # 排队中：受保护
    result = store.prune(board)
    existing = [r["id"] for r in board.snapshot_records() if Path(r["snapshot_path"]).is_dir()]
    assert len(existing) == 3 and sid_q in existing
    assert set(result["deleted"]) == set(sids[:3])  # 删的是最旧、不受保护的
    # 被删的版本可以按 SHA 重新生成
    old = board.get_submission(sids[0])
    regen = store.ensure_snapshot(ws, old)
    assert (regen / "app.py").read_text() == f"{tids[0]}\n"
    assert git(root, "rev-parse", f"refs/agent-hub-submission-{sids[0]}") == old["sha"]


def test_snapshot_cap_warns_once_when_protected_exceed(env):
    root, board, ws, store, clock = env
    store.cap = 1
    a, b = new_task(board, "A"), new_task(board, "B")
    publish(env, a, "a\n")
    publish(env, b, "b\n")  # 两个都在排队：受保护，超过上限 1
    store.prune(board)
    store.prune(board)
    warnings = [m for m in board.human_messages(include_read=True) if "超过上限" in m["content"]]
    assert len(warnings) == 1
    assert all(Path(r["snapshot_path"]).is_dir() for r in board.snapshot_records())


# ----------------------------------------------------------------------
# 场景 10 / 11 / 12 / 13：守护进程先领取再启动、副本、快照无 .git、多个 reviewer
# ----------------------------------------------------------------------

@pytest.fixture
def sup_env(env, monkeypatch, tmp_path):
    from agent_hub.cli import main as cli_main

    root, board, ws, store, clock = env
    monkeypatch.chdir(root)
    monkeypatch.setenv("AGENT_HUB_CLAUDE", sys.executable)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    cli_main(["init"])
    # 在沙箱里运行（假的 srt 只记录配置，不做隔离）：验证按每次验收运行生成的沙箱配置
    monkeypatch.setenv("AGENT_HUB_SRT", json.dumps([sys.executable, str(Path(__file__).with_name("fake_srt.py"))]))
    monkeypatch.setenv("FAKE_SRT_LOG", str(tmp_path / "srt.jsonl"))
    add_agents(root, (("boss", "orchestrator", ""), ("w", "worker", "backend"), ("r", "reviewer", ""),
                      ("r2", "reviewer", "")), sandbox=True)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(calls))
    return env, None, calls


def make_sup(sup_env, names, **cfg):
    from agent_hub.supervisor import Supervisor, SupervisorConfig

    (root, board, ws, store, clock), _, _ = sup_env
    return Supervisor(root / ".agent-hub", names, SupervisorConfig(**cfg))


def wait_procs(sup):
    for s in sup.slots.values():
        if s.proc is not None:
            s.proc.wait(30)


def _no_call_diagnosis(sup, slot) -> str:
    """假 agent 没有留下记录时：这一轮的退出码、运行状态和日志末尾（#43 评审）。"""
    proc = slot.proc
    rt = sup.board.list_runtime().get(slot.name, {})
    tail = sup._log_tail(slot, 2000) if slot.log_path else "（没有日志）"
    return (f"假 ACP agent 没有留下记录：退出码 {proc.returncode if proc else None}，"
            f"状态 {rt.get('state')}（{rt.get('detail')}），日志末尾：\n{tail}")


@pytest.mark.skipif(os.name == "nt", reason="原生 Windows 上不在沙箱里运行 agent（平台检查拒绝），"
                    "沙箱启动器只用于 Linux、macOS、WSL2")
def test_supervisor_claims_before_launch_with_exact_paths(sup_env, monkeypatch):
    (root, board, ws, store, clock), wrapper, calls = sup_env
    monkeypatch.setenv("FAKE_ACP_MCP_CALL", "get_review_assignment")
    tid = new_task(board)
    sid = publish(sup_env[0], tid, "v1\n")
    sup = make_sup(sup_env, ["r"])
    sup.tick(0)
    slot = sup.slots["r"]
    run = slot.run
    assert run is not None and board.get_submission(sid)["status"] == "reviewing"
    run_dir = Path(run["run_dir"])
    settings_file = root / ".agent-hub" / "sandbox" / f"r-R{run['run_id']}.json"
    fs = json.loads(settings_file.read_text(encoding="utf-8"))["filesystem"]
    assert fs["allowWrite"][0] == str(run_dir) and not any(p.startswith(str(root / ".worktrees" / "agents")) for p in fs["allowWrite"])
    assert not any("*" in p for p in fs["allowWrite"] + fs["denyWrite"])
    wait_procs(sup)
    records = acp_calls(calls)
    assert records, _no_call_diagnosis(sup, slot)
    call = records[-1]
    assert call["cwd"] == str(run_dir) and call["process_cwd"] == str(run_dir)
    assert f'"run_id": {run["run_id"]}' in call["mcp_call"]  # 经转发口拿到的就是绑定的这次运行
    sup.tick(1)  # 假 agent 没提交结果就结束：撤销领取，退回队列
    assert board.get_submission(sid)["status"] == "queued"
    assert board.get_run(run["run_id"])["status"] == "abandoned"
    assert not settings_file.exists()  # 本次运行的配置已清理
    assert board.list_runtime()["r"]["failures"] == 1


def test_launch_failure_returns_submission_to_queue(sup_env, monkeypatch):
    (root, board, ws, store, clock), wrapper, calls = sup_env
    tid = new_task(board)
    sid = publish(sup_env[0], tid, "v1\n")
    def fail(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", "agent")

    monkeypatch.setattr("agent_hub.supervisor.subprocess.Popen", fail)
    sup = make_sup(sup_env, ["r"])
    sup.tick(0)
    assert board.get_submission(sid)["status"] == "queued"
    rt = board.list_runtime()["r"]
    assert rt["state"] == "backoff" and "启动失败" in rt["detail"]


def test_reviewer_tools_only_act_on_bound_run(env):
    root, board, ws, store, clock = env
    a, b = new_task(board, "A"), new_task(board, "B")
    publish(env, a, "a\n")
    publish(env, b, "b\n")
    claim_a = board.claim_submission("r")
    claim_b = board.claim_submission("r2")

    async def run():
        async with Client(build_server(board, "r", "reviewer", workspace=ws,
                                       review_run=(claim_a["run_id"], claim_a["token"]))) as c:
            job = data(await c.call_tool("get_review_assignment", {}))
            assert job["submission"]["id"] == claim_a["submission"]["id"]
            assert "diff" in job["git_hints"]
        async with Client(build_server(board, "r", "reviewer", workspace=ws,
                                       review_run=(claim_b["run_id"], claim_b["token"]))) as c:
            res = await c.call_tool("submit_review", {"verdict": "pass", "per_criterion": pc()})
            assert res.is_error and "凭证" in res.content[0].text  # r 不能代表 r2 的运行提交

    anyio.run(run)
    assert board.get_submission(claim_b["submission"]["id"])["status"] == "reviewing"


def test_tests_run_in_a_copy_and_snapshot_has_no_git(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    sid = publish(env, tid, "v1\n")
    sub = board.get_submission(sid)
    snap = Path(sub["snapshot_path"])
    assert not (snap / ".git").exists()
    claim = board.claim_submission("r")
    run1 = store.prepare_run(ws, "r", claim)
    (run1["work"] / "__pycache__").mkdir()
    (run1["work"] / "app.py").write_text("测试改了文件\n", encoding="utf-8")
    assert (snap / "app.py").read_text() == "v1\n" and not (snap / "__pycache__").exists()
    board.abandon_run(claim["run_id"], "重试")
    claim2 = board.claim_submission("r")
    run2 = store.prepare_run(ws, "r", claim2)
    assert (run2["work"] / "app.py").read_text() == "v1\n" and not (run2["work"] / "__pycache__").exists()
    diff = git(root, "diff", f"{sub['base_sha']}..{sub['sha']}")  # 在项目根目录用只读 git 查看改动
    assert "+v1" in diff and "-v0" in diff


def test_two_reviewers_take_different_submissions_and_pause_after_failures(sup_env):
    (root, board, ws, store, clock), wrapper, calls = sup_env
    a, b = new_task(board, "A"), new_task(board, "B")
    sa = publish(sup_env[0], a, "a\n")
    sb = publish(sup_env[0], b, "b\n")
    sup = make_sup(sup_env, ["r", "r2"], max_failures=2, backoff_base=10)
    sup.tick(0)
    got = {sup.slots["r"].run["submission"]["id"], sup.slots["r2"].run["submission"]["id"]}
    assert got == {sa, sb}
    first_runs = {sup.slots[n].run["run_id"] for n in ("r", "r2")}
    wait_procs(sup)
    sup.tick(1)  # 都没有结果：退回队列
    assert {board.get_submission(s)["status"] for s in (sa, sb)} == {"queued"}
    sup.tick(20)  # 退避结束，重新领取，换新的运行 ID
    second_runs = {sup.slots[n].run["run_id"] for n in ("r", "r2")}
    assert not first_runs & second_runs
    wait_procs(sup)
    sup.tick(21)
    assert board.list_runtime()["r"]["state"] == "failed"  # 连续 2 次没有结果：暂停
    assert any("连续失败 2 次" in m["content"] for m in board.human_messages(include_read=True))
    assert {board.get_submission(s)["status"] for s in (sa, sb)} == {"queued"}  # 版本留在队列里等人处理


def test_worker_submit_over_mcp_creates_fixed_version(env):
    root, board, ws, store, clock = env
    tid = new_task(board)

    async def run():
        async with Client(build_server(board, "w", "worker", ["backend"], workspace=ws)) as c:
            data(await c.call_tool("start_task", {"task_id": tid}))
            path = Path(data(await c.call_tool("prepare_workspace", {"task_id": tid}))["path"])
            (path / "app.py").write_text("mcp\n", encoding="utf-8")
            t = data(await c.call_tool("submit_task", {"task_id": tid, "summary": "完成", "request_id": "r-1"}))
            retry = data(await c.call_tool("submit_task", {"task_id": tid, "summary": "完成", "request_id": "r-1"}))
            assert retry["latest_submission_id"] == t["latest_submission_id"]  # 发布后重试：返回原结果，不报错
            again = data(await c.call_tool("start_task", {"task_id": tid}))  # 验收前可以开启下一轮
            assert again["status"] == "in_progress" and again["dev_open"]
            return t

    t = anyio.run(run)
    sub = board.get_submission(t["latest_submission_id"])
    assert sub["status"] == "queued" and len(sub["sha"]) == 40 and sub["base_sha"]
    assert (Path(sub["snapshot_path"]) / "app.py").read_text() == "mcp\n"
    manifest = json.loads((store.submission_dir(tid, sub["id"]) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sha"] == sub["sha"] and manifest["requirements"]["acceptance_criteria"] == ["ok"]
    index = json.loads((store.hub / "history" / "workers" / "w" / f"S{sub['id']}.json").read_text(encoding="utf-8"))
    assert index["sha"] == sub["sha"]
    commit_art = [a for a in board.get_task(tid)["artifacts"] if a["kind"] == "commit"]
    assert commit_art[-1]["value"] == sub["sha"]  # 产出里记的是完整 SHA


# ----------------------------------------------------------------------
# 真机验证发现的两个问题：快照可写、reviewer 没有留下原始输出
# ----------------------------------------------------------------------

@pytest.mark.skipif(sys.platform.startswith("win") or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="POSIX 权限；root 不受权限限制")
def test_snapshot_is_read_only_but_work_copy_is_writable(env):
    """generic（无沙箱）agent 不受沙箱限制，快照文件本身必须是只读的；验收副本要能写。"""
    root, board, ws, store, clock = env
    tid = new_task(board)
    sid = publish(env, tid, "v1\n")
    snap = Path(board.get_submission(sid)["snapshot_path"])
    with pytest.raises(PermissionError):
        (snap / "app.py").write_text("改快照\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        (snap / "new.py").write_text("新文件\n", encoding="utf-8")
    assert not os.stat(snap).st_mode & 0o222 and not os.stat(snap / "app.py").st_mode & 0o222

    run = store.prepare_run(ws, "r", board.claim_submission("r"))
    (run["work"] / "app.py").write_text("测试改了文件\n", encoding="utf-8")
    (run["work"] / ".pytest_cache").mkdir()
    assert (snap / "app.py").read_text() == "v1\n"

    sub = board.get_submission(sid)
    ws.export_snapshot(sub["sha"], snap)  # 覆盖已有的只读快照
    assert (snap / "app.py").read_text() == "v1\n" and not os.stat(snap / "app.py").st_mode & 0o222
    from agent_hub.workspace import remove_tree

    remove_tree(snap)  # 清理（prune）也能删掉只读快照
    assert not snap.exists()
    assert store.ensure_snapshot(ws, sub) == snap and (snap / "app.py").read_text() == "v1\n"


def test_reviewer_must_save_raw_output_before_verdict(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    sid = publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    paths = store.prepare_run(ws, "r", claim)
    board.set_run_dir(claim["run_id"], str(paths["run_dir"]))

    async def run():
        async with Client(build_server(board, "r", "reviewer", workspace=ws,
                                       review_run=(claim["run_id"], claim["token"]))) as c:
            job = data(await c.call_tool("get_review_assignment", {}))
            assert job["output_dir"] == str(paths["output"])
            res = await c.call_tool("submit_review", {"verdict": "pass", "per_criterion": pc()})
            assert res.is_error and "output_dir" in res.content[0].text and "pytest.txt" in res.content[0].text
            (paths["output"] / "empty.txt").write_text("")  # 空文件不算证据
            res = await c.call_tool("submit_review", {"verdict": "reject", "per_criterion": pc(passed=False),
                                                      "comments": "不行"})
            assert res.is_error
            (paths["output"] / "logs").mkdir()
            (paths["output"] / "logs" / "pytest.txt").write_text("1 passed\n", encoding="utf-8")
            done = data(await c.call_tool("submit_review", {"verdict": "pass", "per_criterion": pc()}))
            assert done["task_status"] == "done"

    anyio.run(run)
    assert board.get_submission(sid)["status"] == "passed"
    index = json.loads((root / ".agent-hub" / "history" / "reviewers" / "r" / f"S{sid}" / f"R{claim['run_id']}.json")
                       .read_text(encoding="utf-8"))
    assert index["evidence_files"] == ["logs/pytest.txt"]


def test_criteria_unclear_does_not_need_output_files(env):
    """标准本身无法检查时可能没有可运行的东西，不要求证据文件。"""
    root, board, ws, store, clock = env
    tid = new_task(board)
    publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    paths = store.prepare_run(ws, "r", claim)
    board.set_run_dir(claim["run_id"], str(paths["run_dir"]))

    async def run():
        async with Client(build_server(board, "r", "reviewer", workspace=ws,
                                       review_run=(claim["run_id"], claim["token"]))) as c:
            res = await c.call_tool("submit_review", {"verdict": "criteria_unclear", "per_criterion": pc(passed=False),
                                                      "comments": "“ok”无法检查"})
            assert not res.is_error

    anyio.run(run)


# ----------------------------------------------------------------------
# reviewer 心跳超时：按验收运行回收（#35 F03）
# ----------------------------------------------------------------------

def test_stale_reviewer_run_is_abandoned_so_another_reviewer_can_claim(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    sid = publish(env, tid, "v1\n")
    first = board.claim_submission("r")
    board.touch("r2")
    clock.advance(board.config.heartbeat_timeout_s + 60)
    board.touch("r2")
    board.sweep_stale()  # r 心跳超时；记录的进程是本测试进程自己，按“已不在”处理
    run = board.get_run(first["run_id"])
    assert run["status"] == "abandoned" and "心跳超时" in run["detail"]
    assert board.get_submission(sid)["status"] == "queued" and board.get_task(tid)["status"] == "submitted"
    second = board.claim_submission("r2")
    assert second is not None and second["submission"]["id"] == sid  # 另一个 reviewer 能领取
    with pytest.raises(BoardError):
        board.submit_review_run("r", first["run_id"], first["token"], "pass", pc())  # 旧凭证不能再提交结果


def test_stale_reviewer_with_a_live_process_keeps_its_run(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    sid = publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        board.set_run_process(claim["run_id"], child.pid)  # 进程还在运行
        clock.advance(board.config.heartbeat_timeout_s + 60)
        board.sweep_stale()
        assert board.get_run(claim["run_id"])["status"] == "running"  # 不回收，避免同一个版本被派发两次
        assert board.get_submission(sid)["status"] == "reviewing"
        assert board.claim_submission("r2") is None
        assert any(e["kind"] == "review_kept" for e in board.list_events(limit=20))
    finally:
        child.kill()
        child.wait()


def test_stale_reviewer_run_of_a_superseded_version_is_not_requeued(env):
    root, board, ws, store, clock = env
    tid = new_task(board)
    s1 = publish(env, tid, "v1\n")
    claim = board.claim_submission("r")
    s2 = publish(env, tid, "v2\n")  # 验收期间发布了新版本
    clock.advance(board.config.heartbeat_timeout_s + 60)
    board.sweep_stale()
    assert board.get_run(claim["run_id"])["status"] == "abandoned"
    assert board.get_submission(s1)["status"] == "superseded" and board.get_submission(s2)["status"] == "queued"


def test_review_claim_is_kept_while_its_process_survives_shutdown(sup_env, monkeypatch):
    """关闭时验收进程没能结束：不撤销领取，别的验收者领不到同一个提交；进程退出后重启，提交只重新排队一次（#44 评审）。"""
    import agent_hub.supervisor as supervisor

    (root, board, ws, store, clock), _, _ = sup_env
    tid = new_task(board)
    sid = publish(sup_env[0], tid, "v1\n")
    sup = make_sup(sup_env, ["r", "r2"])
    slot = sup.slots["r"]
    claim = board.claim_submission("r")
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    slot.run, slot.proc = claim, old
    board.set_run_process(claim["run_id"], old.pid)
    monkeypatch.setattr(supervisor, "request_stop", lambda proc: None)
    monkeypatch.setattr(supervisor, "kill_tree", lambda proc: (_ for _ in ()).throw(PermissionError(5, "拒绝访问")))
    real_terminate = supervisor.Supervisor._terminate
    monkeypatch.setattr(supervisor.Supervisor, "_terminate", lambda self, s, grace=0.2: real_terminate(self, s, grace))
    try:
        sup.shutdown()
        assert old.poll() is None
        assert board.get_run(claim["run_id"])["status"] == "running"
        assert board.get_submission(sid)["status"] == "reviewing"
        assert board.claim_submission("r2") is None  # 第二个验收者领不到同一个提交
        rt = board.list_runtime()["r"]
        assert rt["state"] == "failed" and rt["pid"] == old.pid
        with pytest.raises(BoardError, match="仍有关联进程存活"):  # 进程还活着时重启：不回收
            recover_review_runs(board, root / ".agent-hub", ["r", "r2"])

        old.kill()
        old.wait(10)
        assert recover_review_runs(board, root / ".agent-hub", ["r", "r2"]) == [claim["run_id"]]
        assert board.get_submission(sid)["status"] == "queued"
        assert recover_review_runs(board, root / ".agent-hub", ["r", "r2"]) == []  # 只回收一次
        assert board.claim_submission("r2")["submission"]["id"] == sid
    finally:
        if old.poll() is None:
            old.kill()
            old.wait(10)
