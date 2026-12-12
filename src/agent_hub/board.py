"""共享黑板：SQLite 存储 + 任务流转规则。

所有 agent（各自的 MCP 服务进程）和人用的命令行工具都读写同一个 SQLite 文件。
规则（状态流转、打回上限、依赖、掉线处理）都在这一层实现，MCP 层只负责按角色暴露。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .compat import pid_alive
from .models import (
    ACTIVE_SUBMISSION_STATUSES,
    TERMINAL_TASK_STATUSES,
    ArtifactIn,
    CriterionResult,
    GoalStatus,
    Role,
    SubmissionStatus,
    TaskStatus,
    Verdict,
)

HUMAN = "human"


class BoardError(Exception):
    """违反规则或参数错误。信息会原样返回给调用方（agent 或人）。"""


class MergeBusy(BoardError):
    """另一个合并正在进行（同一个仓库一次只合并一个）。"""

    def __init__(self, op: dict) -> None:
        self.op = op
        super().__init__(f"另一个合并正在进行（M{op['id']}：T{op['task_id']}，{op['actor']}），稍后再试")


@dataclass
class BoardConfig:
    require_plan_approval: bool = True
    require_delivery_approval: bool = True
    heartbeat_timeout_s: int = 1800
    default_max_rejects: int = 3

    @classmethod
    def from_env(cls) -> "BoardConfig":
        def flag(name: str, default: bool) -> bool:
            v = os.environ.get(name)
            return default if v is None else v.strip().lower() not in {"0", "false", "no", "off"}

        return cls(
            require_plan_approval=flag("AGENT_HUB_REQUIRE_PLAN_APPROVAL", True),
            require_delivery_approval=flag("AGENT_HUB_REQUIRE_DELIVERY_APPROVAL", True),
            heartbeat_timeout_s=int(os.environ.get("AGENT_HUB_HEARTBEAT_TIMEOUT", "1800")),
            default_max_rejects=int(os.environ.get("AGENT_HUB_MAX_REJECTS", "3")),
        )


SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name        TEXT PRIMARY KEY,
    role        TEXT NOT NULL,
    types       TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    online      INTEGER NOT NULL DEFAULT 1,
    last_seen   TEXT NOT NULL,
    last_msg_seen INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    instance_id TEXT
);
CREATE TABLE IF NOT EXISTS goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id     INTEGER NOT NULL REFERENCES goals(id),
    title       TEXT NOT NULL,
    type        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    acceptance_criteria TEXT NOT NULL DEFAULT '[]',
    assignee    TEXT,
    depends_on  TEXT NOT NULL DEFAULT '[]',
    status      TEXT NOT NULL,
    reject_count INTEGER NOT NULL DEFAULT 0,
    max_rejects INTEGER NOT NULL,
    escalation_reason TEXT,
    reviewer    TEXT,
    merged      INTEGER NOT NULL DEFAULT 0,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    attempt     INTEGER NOT NULL,
    submission_id INTEGER REFERENCES submissions(id),
    kind        TEXT NOT NULL,
    value       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    attempt     INTEGER NOT NULL,
    summary     TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    attempt     INTEGER NOT NULL,
    submission_id INTEGER REFERENCES submissions(id),
    reviewer    TEXT NOT NULL,
    verdict     TEXT NOT NULL,
    per_criterion TEXT NOT NULL DEFAULT '[]',
    comments    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id     INTEGER,
    task_id     INTEGER,
    author      TEXT NOT NULL,
    recipient   TEXT,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id     INTEGER,
    task_id     INTEGER,
    actor       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runtime (
    name        TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    pid         INTEGER,
    run_count   INTEGER NOT NULL DEFAULT 0,
    failures    INTEGER NOT NULL DEFAULT 0,
    last_exit_code INTEGER,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_log    TEXT,
    detail      TEXT NOT NULL DEFAULT '',
    heartbeat   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id INTEGER NOT NULL REFERENCES submissions(id),
    task_id     INTEGER NOT NULL REFERENCES tasks(id),
    reviewer    TEXT NOT NULL,
    token       TEXT NOT NULL,
    status      TEXT NOT NULL,
    run_dir     TEXT,
    verdict     TEXT,
    detail      TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
-- 合并操作（#35 F06）：Git 合并在数据库事务外执行，这张表记下正在进行的合并，
-- 让相关操作（取消、发布、重开开发轮次等）在合并期间被拒绝，并在中断后按 Git 的实际状态恢复。
CREATE TABLE IF NOT EXISTS merge_ops (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       INTEGER NOT NULL REFERENCES tasks(id),
    submission_id INTEGER,
    sha           TEXT,
    actor         TEXT NOT NULL,
    status        TEXT NOT NULL,          -- running / merged / conflict / failed
    merge_sha     TEXT,
    detail        TEXT NOT NULL DEFAULT '',
    owner_pid     INTEGER,
    started_at    TEXT NOT NULL,
    finished_at   TEXT
);
-- 同一个仓库同一时间只有一个合并在进行
CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_ops_running ON merge_ops(status) WHERE status='running';
-- 用量（#30 第 3 步）：每一轮一条，数据来自 agent 经 ACP 报告的用量；agent 没有报告的项为空（不是 0）
CREATE TABLE IF NOT EXISTS usage_records (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    agent              TEXT NOT NULL,
    kind               TEXT NOT NULL,      -- cycle（处理待办）/ review（一次验收）
    task_id            INTEGER,            -- 这一轮只涉及一个任务时记下（多个任务时为空）
    review_run_id      INTEGER,
    started_at         TEXT,
    finished_at        TEXT NOT NULL,
    exit_code          INTEGER,
    stop_reason        TEXT,
    input_tokens       INTEGER,
    output_tokens      INTEGER,
    thought_tokens     INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    total_tokens       INTEGER,
    cost_amount        REAL,
    cost_currency      TEXT,
    context_used       INTEGER,
    context_size       INTEGER,
    model              TEXT,
    account_key        TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_agent ON usage_records(agent);
CREATE INDEX IF NOT EXISTS idx_usage_task ON usage_records(task_id);
-- 额度来源：同一个账号的实例共用一条（source 是不可逆的账号标识；不知道账号时是 agent:<名字>）
CREATE TABLE IF NOT EXISTS quotas (
    source        TEXT PRIMARY KEY,
    label         TEXT NOT NULL DEFAULT '',
    agents        TEXT NOT NULL DEFAULT '[]',
    windows       TEXT NOT NULL DEFAULT '[]',  -- [{name, utilization, resets_at, status}]
    blocked_until REAL,                        -- 有窗口已用完时，最晚的重置时间（Unix 秒）
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_goal ON tasks(goal_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""

# 主 agent 可以修改任务定义的状态（执行中、待验收、已完成的任务不能改）
_EDITABLE_STATUSES = {
    TaskStatus.DRAFT,
    TaskStatus.BLOCKED,
    TaskStatus.ASSIGNED,
    TaskStatus.REJECTED,
    TaskStatus.ESCALATED,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Board:
    def __init__(
        self,
        path: str | os.PathLike[str],
        config: BoardConfig | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.config = config or BoardConfig()
        self.clock = clock
        self._savepoint_id = 0
        self._migrate_submissions()
        self._migrate_queue()
        self._migrate_agents()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ 基础设施

    def _now(self) -> str:
        return self.clock().isoformat(timespec="seconds")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """写事务。BEGIN IMMEDIATE 保证多个进程同时领取任务时不会冲突。"""
        if self.conn.in_transaction:
            self._savepoint_id += 1
            savepoint = f"board_{self._savepoint_id}"
            self.conn.execute(f"SAVEPOINT {savepoint}")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute(f"ROLLBACK TO {savepoint}")
                raise
            finally:
                self.conn.execute(f"RELEASE {savepoint}")
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _migrate_submissions(self) -> None:
        """旧记录只有轮次；仅在轮次能唯一定位提交时补关联，保留有歧义的历史。"""
        with self._tx():
            for table in ("artifacts", "reviews"):
                columns = {r["name"] for r in self._q(f"PRAGMA table_info({table})")}
                if "submission_id" not in columns:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN submission_id INTEGER REFERENCES submissions(id)")
                self.conn.execute(
                    f"""UPDATE {table} SET submission_id=(
                        SELECT MIN(s.id) FROM submissions s
                        WHERE s.task_id={table}.task_id AND s.attempt={table}.attempt
                    ) WHERE submission_id IS NULL AND 1=(
                        SELECT COUNT(*) FROM submissions s
                        WHERE s.task_id={table}.task_id AND s.attempt={table}.attempt
                    )"""
                )

    # 提交队列（docs/submission-review-workflow.md）新增的列：旧数据库打开时自动补上
    _QUEUE_COLUMNS = {
        "submissions": {
            "status": "TEXT",
            "sha": "TEXT",
            "base_sha": "TEXT",
            "req_version": "INTEGER",
            "requirements": "TEXT",
            "snapshot_path": "TEXT",
            "superseded_by": "INTEGER",
            "published_at": "TEXT",
            "request_id": "TEXT",
            "reviewer": "TEXT",
        },
        "reviews": {"run_id": "INTEGER"},
        "review_runs": {"owner_pid": "INTEGER", "process_pid": "INTEGER"},
        # 多个主 agent 按分类分管目标（issue #15）：owner 为空表示还没有负责人，由通用主 agent 处理
        "goals": {"category": "TEXT", "owner": "TEXT"},
        "tasks": {
            "req_version": "INTEGER NOT NULL DEFAULT 1",
            "dev_open": "INTEGER NOT NULL DEFAULT 0",
            "latest_submission_id": "INTEGER",
            "merged_submission_id": "INTEGER",
            "merged_sha": "TEXT",
        },
    }

    def _migrate_agents(self) -> None:
        """每次登记一个实例时分配唯一的 instance_id（#41 评审）：同名实例被删掉重建时，即使在同一秒内、角色不变，
        守护进程也能认出是新实例。旧记录补上一个。"""
        with self._tx():
            if "instance_id" not in {r["name"] for r in self._q("PRAGMA table_info(agents)")}:
                self.conn.execute("ALTER TABLE agents ADD COLUMN instance_id TEXT")
            for r in self._q("SELECT name FROM agents WHERE instance_id IS NULL"):
                self.conn.execute("UPDATE agents SET instance_id=? WHERE name=?", (secrets.token_hex(8), r["name"]))

    def _migrate_queue(self) -> None:
        """补上提交队列需要的列。升级前的提交标为 legacy（没有固定快照，不冒充新版本）；
        升级时还在等待验收的旧提交放回队列，让 reviewer 按旧方式（看产出记录）验收。"""
        with self._tx():
            for table, cols in self._QUEUE_COLUMNS.items():
                have = {r["name"] for r in self._q(f"PRAGMA table_info({table})")}
                for col, decl in cols.items():
                    if col not in have:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                        if (table, col) == ("tasks", "dev_open"):
                            # 升级前执行中的任务仍在开发：恢复开放的开发轮次，让原执行人能继续（issue #11）
                            self.conn.execute("UPDATE tasks SET dev_open=1 WHERE status=?", (TaskStatus.IN_PROGRESS,))
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_submissions_request ON submissions(task_id, request_id) "
                "WHERE request_id IS NOT NULL"
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status)")
            self.conn.execute("UPDATE submissions SET status=? WHERE status IS NULL", (SubmissionStatus.LEGACY,))
            self.conn.execute(
                "UPDATE tasks SET latest_submission_id=(SELECT MAX(id) FROM submissions s WHERE s.task_id=tasks.id) "
                "WHERE latest_submission_id IS NULL"
            )
            for t in self._q("SELECT id, latest_submission_id FROM tasks WHERE status IN (?,?) AND latest_submission_id IS NOT NULL",
                             TaskStatus.SUBMITTED, TaskStatus.REVIEWING):
                s = self._q1("SELECT status, published_at, created_at FROM submissions WHERE id=?", t["latest_submission_id"])
                if s and s["status"] == SubmissionStatus.LEGACY:
                    self.conn.execute("UPDATE submissions SET status=?, published_at=COALESCE(published_at, created_at) WHERE id=?",
                                      (SubmissionStatus.QUEUED, t["latest_submission_id"]))
                    self.conn.execute("UPDATE tasks SET status=?, reviewer=NULL WHERE id=?", (TaskStatus.SUBMITTED, t["id"]))

    def next_attempt(self, task_id: int) -> int:
        return self._q1("SELECT COALESCE(MAX(attempt), 0)+1 FROM submissions WHERE task_id=?", task_id)[0]

    @contextmanager
    def merging_task(self, task_id: int, submission_id: int | None = None, actor: str | None = None) -> Iterator[dict[str, Any]]:
        """合并与取消、新提交的发布共用数据库写锁，避免检查之后状态才改变。

        submission_id 给出时，核对它是可以合并的那个版本：属于该任务、已通过验收、仍是最新发布版本、
        要求版本仍匹配，且 worker 没有开放的开发轮次（docs/submission-review-workflow.md 第 6 节）。
        """
        with self._tx():
            self._merge_guard(task_id, "合并")
            yield self._check_mergeable(task_id, submission_id, actor)

    def _check_mergeable(self, task_id: int, submission_id: int | None, actor: str | None) -> dict[str, Any]:
        """在已打开的事务里核对任务和版本可以合并；返回任务（带 submission）。"""
        t = self._task_row(task_id)
        if self._goal_row(t["goal_id"])["status"] == GoalStatus.CANCELLED:
            raise BoardError(f"G{t['goal_id']} 已取消，不能合并 T{task_id}")
        if actor is not None:
            self._check_goal_owner(t["goal_id"], actor)
        if t["merged"]:
            raise BoardError(f"T{task_id} 已经合并过了")
        if t["dev_open"]:
            raise BoardError(f"T{task_id} 的执行 agent 正在进行新的开发轮次，等它发布新版本并通过验收后再合并")
        self._require_status(t, {TaskStatus.DONE}, "合并")
        task = self._task_dict(t)
        if submission_id is not None:
            s = self._submission_row(submission_id)
            if s["task_id"] != task_id:
                raise BoardError(f"S{submission_id} 不属于 T{task_id}")
            if s["status"] != SubmissionStatus.PASSED:
                raise BoardError(f"S{submission_id} 当前状态为 {s['status']}，只有通过验收的版本才能合并")
            if t["latest_submission_id"] != submission_id:
                raise BoardError(f"S{submission_id} 不是 T{task_id} 的最新版本（最新：S{t['latest_submission_id']}），不能合并")
            if s["req_version"] is not None and s["req_version"] != t["req_version"]:
                raise BoardError(f"S{submission_id} 是按旧要求（第 {s['req_version']} 版）验收的，任务要求已更新，不能合并")
            task["submission"] = self._submission_dict(s)
        return task

    # ------------------------------------------------------------------ 合并操作（#35 F06）

    def _running_merge(self, task_id: int | None = None) -> sqlite3.Row | None:
        if task_id is None:
            return self._q1("SELECT * FROM merge_ops WHERE status='running'")
        return self._q1("SELECT * FROM merge_ops WHERE status='running' AND task_id=?", task_id)

    def _merge_guard(self, task_id: int, what: str) -> None:
        """合并进行中，任务的取消、发布、重开开发轮次、修改等操作一律拒绝（合并在数据库事务外执行）。"""
        op = self._running_merge(task_id)
        if op is not None:
            raise BoardError(f"T{task_id} 正在合并（M{op['id']}，{op['actor']}），合并结束后再{what}")

    def begin_merge(self, actor: str, task_id: int, submission_id: int) -> dict[str, Any]:
        """合并的第一步（短事务）：核对可以合并，登记一条进行中的合并操作。之后由调用方在事务外执行 Git。"""
        with self._tx():
            task = self._check_mergeable(task_id, submission_id, actor)
            other = self._running_merge()
            if other is not None:
                raise MergeBusy(dict(other))
            cur = self.conn.execute(
                "INSERT INTO merge_ops (task_id, submission_id, sha, actor, status, owner_pid, started_at) "
                "VALUES (?,?,?,?, 'running', ?, ?)",
                (task_id, submission_id, task["submission"]["sha"], actor, os.getpid(), self._now()))
            self._log(actor, "merge_started", f"M{cur.lastrowid}：S{submission_id}", goal_id=task["goal_id"], task_id=task_id)
            return {"op_id": cur.lastrowid, "task": task}

    def finish_merge(self, op_id: int, outcome: str, merge_sha: str | None = None, detail: str = "",
                     actor: str | None = None) -> dict[str, Any]:
        """合并的最后一步（短事务）：核对操作仍在进行，记录结果。

        merged：标记已合并（之后才解锁依赖）；conflict：退回执行 agent 处理冲突；failed：任务保持“待合并”，可以重试。
        """
        with self._tx():
            op = self._q1("SELECT * FROM merge_ops WHERE id=?", op_id)
            if op is None or op["status"] != "running":
                raise BoardError(f"M{op_id} 不是进行中的合并操作")
            self.conn.execute("UPDATE merge_ops SET status=?, merge_sha=?, detail=?, finished_at=? WHERE id=?",
                              (outcome, merge_sha, detail, self._now(), op_id))
            who = actor or op["actor"]
            # 登记时已经核对过负责人；收尾时目标可能已被改派，或由系统恢复，不再按负责人拒绝
            if outcome == "merged":
                task = self.mark_merged(who, op["task_id"], op["submission_id"], merge_sha, check_owner=False)
            elif outcome == "conflict":
                task = self.return_for_rework(who, op["task_id"], detail, check_owner=False)
            else:
                t = self._task_row(op["task_id"])
                self._log(who, "merge_failed", f"M{op_id}：{detail}", goal_id=t["goal_id"], task_id=op["task_id"])
                task = self.get_task(op["task_id"])
            return task

    # ------------------------------------------------------------------ 用量和额度（#30 第 3 步）

    def record_usage(self, agent: str, kind: str, result: dict[str, Any], *, task_id: int | None = None,
                     review_run_id: int | None = None, started_at: str | None = None) -> dict[str, Any]:
        """记录一轮的用量（运行器的结构化结果）。agent 没有报告的项保持为空。"""
        usage = result.get("usage") or {}
        cost = result.get("cost") or {}
        context = result.get("context") or {}
        account = result.get("account") or {}
        values = {
            "agent": agent, "kind": kind, "task_id": task_id, "review_run_id": review_run_id,
            "started_at": started_at, "finished_at": result.get("finished_at") or self._now(),
            "exit_code": result.get("exit_code"), "stop_reason": result.get("stop_reason"),
            "input_tokens": usage.get("inputTokens"), "output_tokens": usage.get("outputTokens"),
            "thought_tokens": usage.get("thoughtTokens"), "cache_read_tokens": usage.get("cachedReadTokens"),
            "cache_write_tokens": usage.get("cachedWriteTokens"), "total_tokens": usage.get("totalTokens"),
            "cost_amount": cost.get("amount"), "cost_currency": cost.get("currency"),
            "context_used": context.get("used"), "context_size": context.get("size"),
            "model": result.get("model"), "account_key": account.get("key"),
        }
        with self._tx():
            cur = self.conn.execute(
                f"INSERT INTO usage_records ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()))
            return dict(self._q1("SELECT * FROM usage_records WHERE id=?", cur.lastrowid))

    def usage_records(self, agent: str | None = None, task_id: int | None = None, since: str | None = None,
                      limit: int = 200) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM usage_records WHERE 1=1", []
        for col, op, val in (("agent", "=", agent), ("task_id", "=", task_id), ("finished_at", ">=", since)):
            if val is not None:
                sql += f" AND {col} {op} ?"
                params.append(val)
        return [dict(r) for r in self._q(sql + " ORDER BY id DESC LIMIT ?", *params, limit)]

    def usage_summary(self, by: str = "agent", since: str | None = None) -> list[dict[str, Any]]:
        """按 agent / 任务 / 账号汇总。tokens 和费用只汇总 agent 报告了的轮次；reported 是报告了用量的轮次数。"""
        col = {"agent": "agent", "task": "task_id", "account": "account_key"}[by]
        where = "WHERE finished_at >= ?" if since else ""
        rows = self._q(
            f"""SELECT {col} AS key, COUNT(*) AS runs, COUNT(total_tokens) AS reported,
                       SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                       SUM(thought_tokens) AS thought_tokens, SUM(cache_read_tokens) AS cache_read_tokens,
                       SUM(cache_write_tokens) AS cache_write_tokens, SUM(total_tokens) AS total_tokens,
                       SUM(CASE WHEN exit_code != 0 THEN 1 ELSE 0 END) AS failed, MAX(finished_at) AS last_at
                FROM usage_records {where} GROUP BY {col} ORDER BY total_tokens DESC""", *([since] if since else []))
        out = []
        for r in rows:
            d = dict(r)
            costs = self._q(f"SELECT cost_currency AS currency, SUM(cost_amount) AS amount FROM usage_records "
                            f"WHERE {col} IS ? AND cost_amount IS NOT NULL {'AND finished_at >= ?' if since else ''} "
                            f"GROUP BY cost_currency", r["key"], *([since] if since else []))
            d["costs"] = [dict(c) for c in costs]
            d["cost_reported"] = self._q1(f"SELECT COUNT(cost_amount) FROM usage_records WHERE {col} IS ? "
                                          f"{'AND finished_at >= ?' if since else ''}", r["key"], *([since] if since else []))[0]
            out.append(d)
        return out

    def set_quota(self, source: str, agent: str, windows: list[dict[str, Any]], label: str = "") -> dict[str, Any]:
        """更新一个额度来源（账号）的窗口。有窗口已用完（状态不是 allowed）时记下最晚的重置时间。"""
        blocked = [w.get("resets_at") or 0 for w in windows if w.get("status") not in (None, "allowed", "allowed_warning")]
        blocked_until = max(blocked) if blocked else None
        with self._tx():
            row = self._q1("SELECT agents, label FROM quotas WHERE source=?", source)
            agents = sorted(set(json.loads(row["agents"]) if row else []) | {agent})
            self.conn.execute(
                "INSERT INTO quotas (source, label, agents, windows, blocked_until, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET label=excluded.label, agents=excluded.agents, windows=excluded.windows, "
                "blocked_until=excluded.blocked_until, updated_at=excluded.updated_at",
                (source, label or (row["label"] if row else ""), json.dumps(agents), json.dumps(windows, ensure_ascii=False),
                 blocked_until, self._now()))
            self._leave_other_quotas(source, agent)
        return self.quota(source)

    def join_quota(self, source: str, agent: str, label: str = "") -> dict[str, Any]:
        """只更新实例所属的额度来源（这一轮报告了账号、没有报告额度）：已有的窗口和等待不变（#39 评审）。

        没有报告额度表示未知，不能清掉别的实例报告过、仍然有效的限制。
        """
        with self._tx():
            row = self._q1("SELECT agents, label FROM quotas WHERE source=?", source)
            agents = sorted(set(json.loads(row["agents"]) if row else []) | {agent})
            if row is None:
                self.conn.execute("INSERT INTO quotas (source, label, agents, windows, blocked_until, updated_at) "
                                  "VALUES (?,?,?, '[]', NULL, ?)", (source, label, json.dumps(agents), self._now()))
            else:
                self.conn.execute("UPDATE quotas SET agents=?, label=? WHERE source=?",
                                  (json.dumps(agents), label or row["label"], source))
            self._leave_other_quotas(source, agent)
        return self.quota(source)

    def _leave_other_quotas(self, source: str, agent: str) -> None:
        """同一个实例换了账号时，从旧的额度来源里去掉。"""
        for other in self._q("SELECT source, agents FROM quotas WHERE source != ?", source):
            names = json.loads(other["agents"])
            if agent in names:
                self.conn.execute("UPDATE quotas SET agents=? WHERE source=?",
                                  (json.dumps([n for n in names if n != agent]), other["source"]))

    def quota(self, source: str) -> dict[str, Any] | None:
        r = self._q1("SELECT * FROM quotas WHERE source=?", source)
        if r is None:
            return None
        return {**dict(r), "agents": json.loads(r["agents"]), "windows": json.loads(r["windows"])}

    def quota_for_agent(self, agent: str) -> dict[str, Any] | None:
        """这个实例所属的额度来源（同账号的实例共用）。不知道时返回 None。"""
        for r in self._q("SELECT source, agents FROM quotas ORDER BY updated_at DESC"):
            if agent in json.loads(r["agents"]):
                return self.quota(r["source"])
        return None

    def list_quotas(self) -> list[dict[str, Any]]:
        return [self.quota(r["source"]) for r in self._q("SELECT source FROM quotas ORDER BY source")]

    def running_merge_ops(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM merge_ops WHERE status='running'")]

    def claim_merge_recovery(self, op_id: int, stale_pid: int | None) -> bool:
        """原子地领取一条中断的合并操作的恢复权：只有它仍在进行、且仍属于那个已经不在的进程时才成功。

        领取后操作仍是“进行中”（属于恢复者），新的合并登记不进来，恢复者检查和修改 Git 时不会和新合并交错；
        快照已经过期（别人先收尾或先领取了）时返回 False，调用方不能再碰 Git（#37 评审）。
        """
        with self._tx():
            cur = self.conn.execute(
                "UPDATE merge_ops SET owner_pid=?, detail='恢复中' WHERE id=? AND status='running' AND owner_pid IS ?",
                (os.getpid(), op_id, stale_pid))
            return cur.rowcount == 1

    def _q(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def _q1(self, sql: str, *params: Any) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def _log(self, actor: str, kind: str, detail: str = "", goal_id: int | None = None, task_id: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events (goal_id, task_id, actor, kind, detail, created_at) VALUES (?,?,?,?,?,?)",
            (goal_id, task_id, actor, kind, detail, self._now()),
        )

    # ------------------------------------------------------------------ 序列化

    @staticmethod
    def _agent_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "name": r["name"],
            "role": r["role"],
            "types": json.loads(r["types"]),
            "description": r["description"],
            "online": bool(r["online"]),
            "last_seen": r["last_seen"],
            "created_at": r["created_at"],
            "instance_id": r["instance_id"],
        }

    @staticmethod
    def _goal_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {k: r[k] for k in ("id", "title", "description", "status", "created_by", "created_at", "updated_at",
                                  "category", "owner")}

    @staticmethod
    def _task_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "goal_id": r["goal_id"],
            "title": r["title"],
            "type": r["type"],
            "description": r["description"],
            "acceptance_criteria": json.loads(r["acceptance_criteria"]),
            "assignee": r["assignee"],
            "depends_on": json.loads(r["depends_on"]),
            "status": r["status"],
            "reject_count": r["reject_count"],
            "max_rejects": r["max_rejects"],
            "escalation_reason": r["escalation_reason"],
            "reviewer": r["reviewer"],
            "merged": bool(r["merged"]),
            "req_version": r["req_version"],
            "dev_open": bool(r["dev_open"]),
            "latest_submission_id": r["latest_submission_id"],
            "merged_submission_id": r["merged_submission_id"],
            "merged_sha": r["merged_sha"],
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    @staticmethod
    def _submission_dict(s: sqlite3.Row) -> dict[str, Any]:
        out = {k: s[k] for k in ("id", "task_id", "attempt", "summary", "created_by", "created_at", "status", "sha",
                                 "base_sha", "req_version", "snapshot_path", "superseded_by", "published_at",
                                 "request_id", "reviewer")}
        out["requirements"] = json.loads(s["requirements"]) if s["requirements"] else None
        return out

    @staticmethod
    def _run_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {k: r[k] for k in ("id", "submission_id", "task_id", "reviewer", "status", "run_dir", "verdict",
                                  "detail", "started_at", "finished_at", "owner_pid", "process_pid")}

    def _submission_row(self, submission_id: int) -> sqlite3.Row:
        s = self._q1("SELECT * FROM submissions WHERE id=?", submission_id)
        if s is None:
            raise BoardError(f"提交不存在：S{submission_id}")
        return s

    def _run_row(self, run_id: int) -> sqlite3.Row:
        r = self._q1("SELECT * FROM review_runs WHERE id=?", run_id)
        if r is None:
            raise BoardError(f"验收运行不存在：R{run_id}")
        return r

    def _set_submission(self, submission_id: int, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE submissions SET {cols} WHERE id=?", (*fields.values(), submission_id))

    @staticmethod
    def _message_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {k: r[k] for k in ("id", "goal_id", "task_id", "author", "recipient", "content", "created_at")}

    # ------------------------------------------------------------------ 查询辅助

    def _agent_row(self, name: str) -> sqlite3.Row:
        r = self._q1("SELECT * FROM agents WHERE name=?", name)
        if r is None:
            raise BoardError(f"agent 不存在：{name}")
        return r

    def _goal_row(self, goal_id: int) -> sqlite3.Row:
        r = self._q1("SELECT * FROM goals WHERE id=?", goal_id)
        if r is None:
            raise BoardError(f"目标不存在：G{goal_id}")
        return r

    def _task_row(self, task_id: int) -> sqlite3.Row:
        r = self._q1("SELECT * FROM tasks WHERE id=?", task_id)
        if r is None:
            raise BoardError(f"任务不存在：T{task_id}")
        return r

    def _set_task(self, task_id: int, **fields: Any) -> None:
        fields["updated_at"] = self._now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))

    def _set_goal_status(self, goal_id: int, status: GoalStatus, actor: str, detail: str = "") -> None:
        self.conn.execute("UPDATE goals SET status=?, updated_at=? WHERE id=?", (status, self._now(), goal_id))
        self._log(actor, f"goal_{status}", detail, goal_id=goal_id)

    def _require_status(self, row: sqlite3.Row, allowed: set[str], action: str) -> None:
        if row["status"] not in allowed:
            label = f"T{row['id']}" if "goal_id" in row.keys() else f"G{row['id']}"
            raise BoardError(f"{label} 当前状态为 {row['status']}，不能{action}（允许的状态：{', '.join(sorted(allowed))}）")

    def _has_code_artifacts(self, task_id: int) -> bool:
        return self._q1(
            "SELECT 1 FROM artifacts WHERE task_id=? AND kind IN ('branch','worktree','commit')", task_id
        ) is not None

    def _is_settled(self, task_id: int) -> bool:
        """任务真正落地：验收通过，且如果有代码分支，已经合并到主分支。"""
        t = self._q1("SELECT status, merged FROM tasks WHERE id=?", task_id)
        if t is None or t["status"] != TaskStatus.DONE:
            return False
        return bool(t["merged"]) or not self._has_code_artifacts(task_id)

    def _deps_done(self, deps: list[int]) -> bool:
        return all(self._is_settled(d) for d in deps)

    def _validate_task_fields(
        self,
        goal_id: int,
        task_id: int | None,
        type_: str,
        criteria: list[str],
        depends_on: list[int],
        assignee: str | None,
    ) -> None:
        if not type_.strip():
            raise BoardError("任务类型不能为空")
        if not criteria or not all(c.strip() for c in criteria):
            raise BoardError("至少需要一条验收标准，且每条都不能为空。验收标准必须是可以检查的，例如“npm test 全部通过”")
        for dep in depends_on:
            d = self._q1("SELECT goal_id FROM tasks WHERE id=?", dep)
            if d is None:
                raise BoardError(f"依赖的任务不存在：T{dep}")
            if d["goal_id"] != goal_id:
                raise BoardError(f"依赖的任务 T{dep} 不属于同一个目标")
            if task_id is not None and dep >= task_id:
                raise BoardError(f"任务只能依赖比自己先创建的任务（T{dep} 不早于 T{task_id}），以避免循环依赖")
        if assignee is not None:
            a = self._agent_row(assignee)
            if a["role"] != Role.WORKER:
                raise BoardError(f"{assignee} 不是执行 agent，不能被指派任务")
            if type_ not in json.loads(a["types"]):
                raise BoardError(f"{assignee} 不处理 {type_} 类型的任务（它的类型：{', '.join(json.loads(a['types']))}）")

    def _type_warnings(self, type_: str) -> list[str]:
        """该类型没有（在线的）执行 agent 时给出提示，避免任务一直没人领取。"""
        workers = [(r["name"], json.loads(r["types"]), bool(r["online"]))
                   for r in self._q("SELECT name, types, online FROM agents WHERE role=?", Role.WORKER)]
        capable = [w for w in workers if type_ in w[1]]
        if not capable:
            known = sorted({t for w in workers for t in w[1]})
            return [
                f"目前没有任何执行 agent 处理 {type_} 类型的任务，它会一直没人领取。"
                f"请改用已有的类型（{', '.join(known) or '暂无执行 agent'}），或留言请人增加该类型的 agent"
            ]
        if not any(online for _, _, online in capable):
            return [f"能处理 {type_} 类型的 agent（{', '.join(n for n, _, _ in capable)}）目前都离线"]
        return []

    def _activate(self, task_id: int, actor: str) -> str:
        """草稿或升级后的任务进入执行队列：依赖完成则 assigned，否则 blocked。"""
        t = self._task_row(task_id)
        status = TaskStatus.ASSIGNED if self._deps_done(json.loads(t["depends_on"])) else TaskStatus.BLOCKED
        self._set_task(task_id, status=status, escalation_reason=None, reviewer=None, dev_open=0)
        self._log(actor, f"task_{status}", t["assignee"] or f"类型池：{t['type']}", goal_id=t["goal_id"], task_id=task_id)
        return status

    def _refresh_blocked(self, goal_id: int, actor: str) -> None:
        for t in self._q("SELECT id, depends_on FROM tasks WHERE goal_id=? AND status=?", goal_id, TaskStatus.BLOCKED):
            if self._deps_done(json.loads(t["depends_on"])):
                self._set_task(t["id"], status=TaskStatus.ASSIGNED)
                self._log(actor, "task_unblocked", goal_id=goal_id, task_id=t["id"])

    def _check_goal_complete(self, goal_id: int, actor: str) -> None:
        g = self._goal_row(goal_id)
        if g["status"] != GoalStatus.ACTIVE:
            return
        rows = self._q("SELECT id, status FROM tasks WHERE goal_id=?", goal_id)
        statuses = {r["status"] for r in rows}
        if not (statuses and statuses <= TERMINAL_TASK_STATUSES and TaskStatus.DONE in statuses):
            return
        if not all(self._is_settled(r["id"]) for r in rows if r["status"] == TaskStatus.DONE):
            return  # 还有验收通过但未合并的任务
        new = GoalStatus.AWAITING_ACCEPTANCE if self.config.require_delivery_approval else GoalStatus.ACCEPTED
        self._set_goal_status(goal_id, new, actor, "全部任务已完成并合并")

    # ------------------------------------------------------------------ agent

    def register_agent(self, name: str, role: Role | str, types: list[str] | None = None, description: str = "",
                       online: bool = True) -> dict[str, Any]:
        """登记 agent。online=False 只登记配置（agent-hub init / add-agent），等 agent 真正接入时才算在线。"""
        role = Role(role)
        types = [t.strip() for t in (types or []) if t.strip()]
        if name == HUMAN:
            raise BoardError(f"名字 {HUMAN} 保留给人使用")
        now = self._now()
        with self._tx():
            existing = self._q1("SELECT role FROM agents WHERE name=?", name)
            if existing is None:
                if role == Role.WORKER and not types:
                    raise BoardError("执行 agent 至少要声明一种任务类型")
                self.conn.execute(
                    "INSERT INTO agents (name, role, types, description, online, last_seen, created_at, instance_id) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (name, role, json.dumps(types, ensure_ascii=False), description, int(online), now, now,
                     secrets.token_hex(8)),
                )
                self._log(name, "agent_registered", f"{role} {types}")
            else:
                if existing["role"] != role:
                    raise BoardError(f"{name} 已登记为 {existing['role']}，不能以 {role} 重新接入")
                if not online:
                    return self.get_agent(name)  # 只是重新生成配置：不改在线状态
                self.conn.execute(
                    "UPDATE agents SET online=1, last_seen=? WHERE name=?",
                    (now, name),
                )
                self._log(name, "agent_online", f"{role} {types}")
        return self.get_agent(name)

    def get_agent(self, name: str) -> dict[str, Any]:
        return self._agent_dict(self._agent_row(name))

    def set_agent_types(self, name: str, types: list[str], actor: str = HUMAN) -> dict[str, Any]:
        """修改执行 agent 的任务类型，或主 agent 分管的分类（空表示通用主 agent），立即生效，不需要重启 agent。"""
        types = [t.strip() for t in types if t.strip()]
        with self._tx():
            a = self._agent_row(name)
            if a["role"] == Role.REVIEWER:
                raise BoardError(f"{name} 是验收 agent，没有任务类型或分类")
            if a["role"] == Role.WORKER and not types:
                raise BoardError("执行 agent 至少要有一种任务类型")
            self.conn.execute("UPDATE agents SET types=? WHERE name=?", (json.dumps(types, ensure_ascii=False), name))
            self._log(actor, "agent_types_changed", f"{name}: {', '.join(types)}")
        return self.get_agent(name)

    def remove_agent(self, name: str, actor: str = HUMAN) -> dict[str, Any]:
        """移除一个 agent（#30 第 5 步，agent 管理页）。正在进行的工作（执行中、已提交、验收中）不能中途丢下，
        有这些工作时拒绝；还没开始的工作退回：指派给它的任务回到类型池，它负责的目标交给通用主 agent。
        历史记录（事件、提交、用量）保留。返回退回了哪些任务和目标。"""
        busy_status = (TaskStatus.IN_PROGRESS, TaskStatus.SUBMITTED, TaskStatus.REVIEWING)
        with self._tx():
            self._agent_row(name)
            busy = self._q(f"SELECT id FROM tasks WHERE (assignee=? OR reviewer=?) AND status IN "
                           f"({','.join('?' * len(busy_status))})", name, name, *busy_status)
            runs = self._q("SELECT task_id FROM review_runs WHERE reviewer=? AND status='running'", name)
            ids = sorted({r["id"] for r in busy} | {r["task_id"] for r in runs})
            if ids:
                raise BoardError(f"{name} 手上还有进行中的工作（{', '.join(f'T{i}' for i in ids)}），"
                                 "等它完成，或先取消这些任务再移除")
            released = []
            terminal = tuple(TERMINAL_TASK_STATUSES)
            for t in self._q(f"SELECT id, goal_id, status FROM tasks WHERE assignee=? AND status NOT IN "
                             f"({','.join('?' * len(terminal))})", name, *terminal):
                self._set_task(t["id"], assignee=None, **({"status": TaskStatus.ASSIGNED}
                                                           if t["status"] == TaskStatus.REJECTED else {}))
                self._log(actor, "task_reclaimed", f"{name} 被移除，任务退回类型池", goal_id=t["goal_id"], task_id=t["id"])
                released.append(t["id"])
            goals = [g["id"] for g in self._q("SELECT id FROM goals WHERE owner=? AND status NOT IN (?, ?)",
                                              name, GoalStatus.ACCEPTED, GoalStatus.CANCELLED)]
            for gid in goals:
                self.conn.execute("UPDATE goals SET owner=NULL WHERE id=?", (gid,))
                self._log(actor, "goal_assigned", f"{name} 被移除，目标交给通用主 agent", goal_id=gid)
            self.conn.execute("DELETE FROM agents WHERE name=?", (name,))
            self.conn.execute("DELETE FROM agent_runtime WHERE name=?", (name,))
            # 不再算作任何额度来源的成员：同名的新实例可能用别的账号，不能被旧账号的限制挡住（#41 评审）。
            # 账号的额度窗口和历史用量保留，共用这个账号的其他实例不受影响。
            for q in self._q("SELECT source, agents FROM quotas"):
                members = json.loads(q["agents"])
                if name in members:
                    self.conn.execute("UPDATE quotas SET agents=? WHERE source=?",
                                      (json.dumps([n for n in members if n != name]), q["source"]))
            self._log(actor, "agent_removed", name)
        return {"name": name, "released_tasks": released, "released_goals": goals}

    def type_warnings(self, type_: str) -> list[str]:
        return self._type_warnings(type_)

    # ------------------------------------------------------------------ 进程状态（守护进程写入）

    RUNTIME_FIELDS = ("state", "pid", "run_count", "failures", "last_exit_code",
                      "last_started_at", "last_finished_at", "last_log", "detail")
    SUPERVISOR_STALE_S = 30

    def set_runtime(self, name: str, **fields: Any) -> None:
        unknown = set(fields) - set(self.RUNTIME_FIELDS)
        if unknown:
            raise BoardError(f"未知的进程状态字段：{', '.join(sorted(unknown))}")
        now = self._now()
        with self._tx():
            if self._q1("SELECT 1 FROM agent_runtime WHERE name=?", name) is None:
                self.conn.execute("INSERT INTO agent_runtime (name, state, heartbeat) VALUES (?,?,?)",
                                  (name, fields.get("state", "idle"), now))
            sets = ", ".join(f"{k}=?" for k in fields)
            self.conn.execute(f"UPDATE agent_runtime SET {sets}{', ' if sets else ''}heartbeat=? WHERE name=?",
                              (*fields.values(), now, name))

    def list_runtime(self) -> dict[str, dict[str, Any]]:
        """各 agent 的进程状态。守护进程超过 30 秒没更新时，supervised 为 False。"""
        cutoff = (self.clock() - timedelta(seconds=self.SUPERVISOR_STALE_S)).isoformat(timespec="seconds")
        out = {}
        for r in self._q("SELECT * FROM agent_runtime ORDER BY name"):
            d = dict(r)
            d["supervised"] = r["heartbeat"] >= cutoff
            out[r["name"]] = d
        return out

    def touch(self, name: str) -> None:
        with self._tx():
            r = self._agent_row(name)
            self.conn.execute("UPDATE agents SET online=1, last_seen=? WHERE name=?", (self._now(), name))
            if not r["online"]:
                self._log(name, "agent_online")

    def list_agents(self, role: str | None = None, type_: str | None = None) -> list[dict[str, Any]]:
        self.sweep_stale()
        runtime = self.list_runtime()
        out = []
        for r in self._q("SELECT * FROM agents ORDER BY role, name"):
            a = self._agent_dict(r)
            if role and a["role"] != role:
                continue
            if type_ and type_ not in a["types"]:
                continue
            active = self._q(
                "SELECT id FROM tasks WHERE (assignee=? AND status=?) OR (reviewer=? AND status=?)",
                a["name"], TaskStatus.IN_PROGRESS, a["name"], TaskStatus.REVIEWING,
            )
            a["busy_with"] = [x["id"] for x in active]
            a["status"] = "offline" if not a["online"] else ("busy" if active else "idle")
            a["runtime"] = runtime.get(a["name"])
            out.append(a)
        return out

    def sweep_stale(self) -> list[str]:
        """心跳超时的 agent 标记为离线，并收回它手上进行中的任务。返回本次被标记离线的 agent。"""
        cutoff = (self.clock() - timedelta(seconds=self.config.heartbeat_timeout_s)).isoformat(timespec="seconds")
        stale = [r["name"] for r in self._q("SELECT name FROM agents WHERE online=1 AND last_seen < ?", cutoff)]
        if not stale:
            return []
        with self._tx():
            for name in stale:
                self.conn.execute("UPDATE agents SET online=0 WHERE name=?", (name,))
                self._log("system", "agent_offline", f"{name} 心跳超时")
                for t in self._q("SELECT id, goal_id FROM tasks WHERE assignee=? AND status=?", name, TaskStatus.IN_PROGRESS):
                    self._set_task(t["id"], status=TaskStatus.ASSIGNED, assignee=None)
                    self._log("system", "task_reclaimed", f"{name} 离线，任务退回类型池等待重新指派", goal_id=t["goal_id"], task_id=t["id"])
                # 验收按运行回收（#35 F03）：只改任务状态会让提交和验收运行一直占着“验收中”，别的 reviewer 领不到。
                # 心跳超时不等于进程已退出：记录的进程还活着时不回收，避免同一个版本被派发两次。
                for run in self._q("SELECT * FROM review_runs WHERE reviewer=? AND status='running'", name):
                    alive = sorted(pid for pid in {run["owner_pid"], run["process_pid"]}
                                   if pid and pid != os.getpid() and pid_alive(pid))
                    if alive:
                        self._log("system", "review_kept", f"{name} 心跳超时，但 R{run['id']} 的进程（pid {alive}）仍在运行，暂不回收",
                                  task_id=run["task_id"])
                        continue
                    self._abandon_run(run, f"{name} 心跳超时，运行的进程已不在", "system")
                for t in self._q("SELECT id, goal_id FROM tasks WHERE reviewer=? AND status=?", name, TaskStatus.REVIEWING):
                    if self._q1("SELECT 1 FROM review_runs WHERE reviewer=? AND task_id=? AND status='running'", name, t["id"]):
                        continue  # 进程还在的验收运行：保留
                    self._set_task(t["id"], status=TaskStatus.SUBMITTED, reviewer=None)  # 没有运行记录的旧版验收
                    self._log("system", "review_reclaimed", f"{name} 离线，验收退回队列", goal_id=t["goal_id"], task_id=t["id"])
        return stale

    # ------------------------------------------------------------------ 目标（人提交）

    def create_goal(self, title: str, description: str = "", actor: str = HUMAN, category: str | None = None) -> dict[str, Any]:
        """新建目标，按分类交给分管的主 agent（issue #15）。"""
        if not title.strip():
            raise BoardError("目标标题不能为空")
        category = (category or "").strip() or None
        now = self._now()
        with self._tx():
            owner, note = self._route_goal(category)
            cur = self.conn.execute(
                "INSERT INTO goals (title, description, status, created_by, created_at, updated_at, category, owner) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (title, description, GoalStatus.OPEN, actor, now, now, category, owner),
            )
            gid = cur.lastrowid
            detail = title + (f"（分类：{category}）" if category else "") + (f" → {owner}" if owner else "")
            self._log(actor, "goal_created", detail, goal_id=gid)
            if note:
                self._post_message("system", f"G{gid}「{title}」：{note}", gid, None, HUMAN)
        return self.get_goal(gid)

    # ------------------------------------------------------------------ 主 agent 分管（issue #15）

    _UNFINISHED_GOALS = (GoalStatus.OPEN, GoalStatus.PLAN_REVIEW, GoalStatus.ACTIVE)

    def _orchestrator_rows(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM agents WHERE role=? ORDER BY name", Role.ORCHESTRATOR)

    @staticmethod
    def _categories(agent: sqlite3.Row) -> list[str]:
        return json.loads(agent["types"])

    def _route_goal(self, category: str | None) -> tuple[str | None, str]:
        """按分类选负责的主 agent。返回（负责人，要告诉人的说明）。

        有分管这个分类的主 agent 就交给它；否则交给通用主 agent（没配置分类的）；都没有时交给最空闲的主 agent
        并提醒人。同类有多个时选手上未完成目标最少的（在线的优先，一样多按名字）。还没有任何主 agent 时不分派。
        """
        orchs = self._orchestrator_rows()
        if not orchs:
            return None, ""

        def pick(cands: list[sqlite3.Row]) -> str:
            pool = [c for c in cands if c["online"]] or cands
            marks = ",".join("?" * len(self._UNFINISHED_GOALS))

            def load(name: str) -> int:
                return self._q1(f"SELECT COUNT(*) FROM goals WHERE owner=? AND status IN ({marks})",
                                name, *self._UNFINISHED_GOALS)[0]

            return min(pool, key=lambda c: (load(c["name"]), c["name"]))["name"]

        if category:
            matched = [o for o in orchs if category in self._categories(o)]
            if matched:
                return pick(matched), ""
        generalists = [o for o in orchs if not self._categories(o)]
        if generalists:
            return pick(generalists), ""
        chosen = pick(orchs)
        why = f"分类 {category} 没有分管的主 agent" if category else "没有选择分类"
        return chosen, f"{why}，也没有通用主 agent，已交给当前最空闲的 {chosen}。可以用 agent-hub goal assign 改派"

    def _goal_visible(self, goal: sqlite3.Row, orch: sqlite3.Row, generalist_exists: bool | None = None) -> bool:
        """这个目标是否归这个主 agent 处理：负责人是它；或者还没有负责人、而它是通用主 agent（没有通用主 agent 时都可以）。"""
        if goal["owner"] is not None:
            return goal["owner"] == orch["name"]
        if generalist_exists is None:
            generalist_exists = any(not self._categories(o) for o in self._orchestrator_rows())
        return not self._categories(orch) or not generalist_exists

    def _check_goal_owner(self, goal_id: int, actor: str) -> None:
        """主 agent 修改目标或其任务前核对负责人；还没有负责人时由它认领。人和系统不受限制。"""
        a = self._q1("SELECT * FROM agents WHERE name=?", actor)
        if a is None or a["role"] != Role.ORCHESTRATOR:
            return
        g = self._goal_row(goal_id)
        if g["owner"] == actor:
            return
        if g["owner"] is not None:
            raise BoardError(f"G{goal_id} 由 {g['owner']} 负责，你不能处理它。认为应该由你负责时，请 {g['owner']} 转交或请人改派")
        if not self._goal_visible(g, a):
            raise BoardError(f"G{goal_id} 还没有负责人，由通用主 agent 处理，不归你分管")
        self.conn.execute("UPDATE goals SET owner=? WHERE id=?", (actor, goal_id))
        self._log(actor, "goal_assigned", f"→ {actor}（认领）", goal_id=goal_id)

    def reassign_goal(self, goal_id: int, actor: str = HUMAN, owner: str | None = None, category: str | None = None,
                      reason: str = "") -> dict[str, Any]:
        """改派或转交目标：指定新的负责人，或者改分类后按规则重新分派。

        人可以改派任何目标；主 agent 只能转交自己负责的目标（转交时要说明原因）。
        """
        if owner is None and category is None:
            raise BoardError("请指定新的负责人，或者新的分类")
        with self._tx():
            g = self._goal_row(goal_id)
            if g["status"] in (GoalStatus.ACCEPTED, GoalStatus.CANCELLED):
                raise BoardError(f"G{goal_id} 已经{'交付' if g['status'] == GoalStatus.ACCEPTED else '取消'}，不需要改派")
            a = self._q1("SELECT * FROM agents WHERE name=?", actor)
            by_orch = a is not None and a["role"] == Role.ORCHESTRATOR
            if by_orch:
                if not reason.strip():
                    raise BoardError("转交目标时请说明原因，方便接手的主 agent 理解")
                if g["owner"] != actor and not (g["owner"] is None and self._goal_visible(g, a)):
                    raise BoardError(f"G{goal_id} 不是你负责的目标，不能转交")
            if category is not None:
                category = category.strip() or None
                self.conn.execute("UPDATE goals SET category=? WHERE id=?", (category, goal_id))
            note = ""
            if owner is None:
                owner, note = self._route_goal(category)
                if owner is None:
                    raise BoardError("还没有任何主 agent，无法分派")
            target = self._agent_row(owner)
            if target["role"] != Role.ORCHESTRATOR:
                raise BoardError(f"{owner} 不是主 agent")
            old = g["owner"]
            self.conn.execute("UPDATE goals SET owner=?, updated_at=? WHERE id=?", (owner, self._now(), goal_id))
            detail = f"{old or '无'} → {owner}" + (f"（分类：{category}）" if category else "") + (f"：{reason}" if reason else "")
            self._log(actor, "goal_assigned", detail, goal_id=goal_id)
            if owner != old:
                self._post_message(actor, f"[目标转交给你] G{goal_id}「{g['title']}」" + (f"：{reason}" if reason else ""),
                                   goal_id, None, owner)
            if note:
                self._post_message("system", f"G{goal_id}「{g['title']}」：{note}", goal_id, None, HUMAN)
        return self.get_goal(goal_id)

    def get_goal(self, goal_id: int) -> dict[str, Any]:
        g = self._goal_dict(self._goal_row(goal_id))
        g["tasks"] = [self._task_dict(t) for t in self._q("SELECT * FROM tasks WHERE goal_id=? ORDER BY id", goal_id)]
        g["messages"] = [
            self._message_dict(m) for m in self._q("SELECT * FROM messages WHERE goal_id=? AND task_id IS NULL ORDER BY id", goal_id)
        ]
        return g

    def list_goals(self, status: str | None = None, owner: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM goals WHERE 1=1", []
        if status:
            sql += " AND status=?"
            params.append(status)
        if owner:
            sql += " AND owner=?"
            params.append(owner)
        rows = self._q(sql + " ORDER BY id", *params)
        out = []
        for r in rows:
            g = self._goal_dict(r)
            counts = self._q("SELECT status, COUNT(*) AS n FROM tasks WHERE goal_id=? GROUP BY status", r["id"])
            g["task_counts"] = {c["status"]: c["n"] for c in counts}
            out.append(g)
        return out

    def submit_plan(self, goal_id: int, actor: str) -> dict[str, Any]:
        """主 agent 拆分完成。需要人审批时进入 plan_review，否则直接激活草稿任务。"""
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.OPEN, GoalStatus.ACTIVE}, "提交拆分")
            self._check_goal_owner(goal_id, actor)
            drafts = self._q("SELECT id, type, assignee FROM tasks WHERE goal_id=? AND status=? ORDER BY id", goal_id, TaskStatus.DRAFT)
            if not drafts:
                raise BoardError(f"G{goal_id} 没有草稿任务，请先用 create_task 创建任务")
            warnings = [f"T{d['id']}：{w}" for d in drafts if not d["assignee"] for w in self._type_warnings(d["type"])]
            if self.config.require_plan_approval:
                self._set_goal_status(goal_id, GoalStatus.PLAN_REVIEW, actor, f"{len(drafts)} 个任务等待人审批")
            else:
                self._approve_drafts(goal_id, actor)
        return {**self.get_goal(goal_id), "warnings": warnings}

    def _approve_drafts(self, goal_id: int, actor: str) -> None:
        for d in self._q("SELECT id FROM tasks WHERE goal_id=? AND status=? ORDER BY id", goal_id, TaskStatus.DRAFT):
            self._activate(d["id"], actor)
        self._set_goal_status(goal_id, GoalStatus.ACTIVE, actor)

    def approve_plan(self, goal_id: int, actor: str = HUMAN) -> dict[str, Any]:
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.PLAN_REVIEW}, "审批拆分")
            self._approve_drafts(goal_id, actor)
        return self.get_goal(goal_id)

    def reject_plan(self, goal_id: int, comment: str, actor: str = HUMAN) -> dict[str, Any]:
        if not comment.strip():
            raise BoardError("打回拆分时请说明原因")
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.PLAN_REVIEW}, "打回拆分")
            has_live = self._q1(
                "SELECT 1 FROM tasks WHERE goal_id=? AND status NOT IN (?,?)", goal_id, TaskStatus.DRAFT, TaskStatus.CANCELLED
            )
            self._set_goal_status(goal_id, GoalStatus.ACTIVE if has_live else GoalStatus.OPEN, actor, comment)
            self._post_message(actor, f"[拆分被打回] {comment}", goal_id=goal_id, task_id=None, recipient=None)
        return self.get_goal(goal_id)

    def accept_goal(self, goal_id: int, actor: str = HUMAN) -> dict[str, Any]:
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.AWAITING_ACCEPTANCE}, "确认交付")
            self._set_goal_status(goal_id, GoalStatus.ACCEPTED, actor)
        return self.get_goal(goal_id)

    def reopen_goal(self, goal_id: int, comment: str, actor: str = HUMAN) -> dict[str, Any]:
        if not comment.strip():
            raise BoardError("重新打开目标时请说明还需要做什么")
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.AWAITING_ACCEPTANCE, GoalStatus.ACCEPTED}, "重新打开")
            self._set_goal_status(goal_id, GoalStatus.ACTIVE, actor, comment)
            self._post_message(actor, f"[交付未通过] {comment}", goal_id=goal_id, task_id=None, recipient=None)
        return self.get_goal(goal_id)

    def cancel_goal(self, goal_id: int, actor: str = HUMAN) -> dict[str, Any]:
        with self._tx():
            self._goal_row(goal_id)
            for t in self._q("SELECT id FROM tasks WHERE goal_id=?", goal_id):
                self._merge_guard(t["id"], "取消目标")
            for t in self._q("SELECT id FROM tasks WHERE goal_id=? AND status NOT IN (?,?)", goal_id, TaskStatus.DONE, TaskStatus.CANCELLED):
                self._set_task(t["id"], status=TaskStatus.CANCELLED, dev_open=0)
            for t in self._q("SELECT id FROM tasks WHERE goal_id=?", goal_id):
                self._cancel_waiting_submissions(t["id"], actor)
            self._set_goal_status(goal_id, GoalStatus.CANCELLED, actor)
        return self.get_goal(goal_id)

    def _cancel_waiting_submissions(self, task_id: int, actor: str) -> None:
        """取消后，等待中的提交不能再被领取；正在验收的继续运行，结果只留档。"""
        rows = self._q("SELECT id FROM submissions WHERE task_id=? AND status IN (?,?)",
                       task_id, SubmissionStatus.PREPARING, SubmissionStatus.QUEUED)
        for s in rows:
            self._set_submission(s["id"], status=SubmissionStatus.CANCELLED)
            self._log(actor, "submission_cancelled", f"S{s['id']}", task_id=task_id,
                      goal_id=self._task_row(task_id)["goal_id"])

    # ------------------------------------------------------------------ 任务（主 agent）

    def create_task(
        self,
        actor: str,
        goal_id: int,
        title: str,
        type: str,
        description: str,
        acceptance_criteria: list[str],
        depends_on: list[int] | None = None,
        assignee: str | None = None,
        max_rejects: int | None = None,
    ) -> dict[str, Any]:
        depends_on = list(dict.fromkeys(depends_on or []))
        if not title.strip():
            raise BoardError("任务标题不能为空")
        with self._tx():
            g = self._goal_row(goal_id)
            self._require_status(g, {GoalStatus.OPEN, GoalStatus.ACTIVE}, "添加任务")
            self._check_goal_owner(goal_id, actor)
            self._validate_task_fields(goal_id, None, type, acceptance_criteria, depends_on, assignee)
            now = self._now()
            cur = self.conn.execute(
                """INSERT INTO tasks (goal_id, title, type, description, acceptance_criteria, assignee, depends_on,
                   status, max_rejects, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    goal_id, title, type, description,
                    json.dumps(acceptance_criteria, ensure_ascii=False), assignee, json.dumps(depends_on),
                    TaskStatus.DRAFT, max_rejects or self.config.default_max_rejects, actor, now, now,
                ),
            )
            tid = cur.lastrowid
            self._log(actor, "task_created", title, goal_id=goal_id, task_id=tid)
            warnings = [] if assignee else self._type_warnings(type)
        return {**self.get_task(tid), "warnings": warnings}

    def update_task(
        self,
        actor: str,
        task_id: int,
        title: str | None = None,
        type: str | None = None,
        description: str | None = None,
        acceptance_criteria: list[str] | None = None,
        depends_on: list[int] | None = None,
        max_rejects: int | None = None,
    ) -> dict[str, Any]:
        with self._tx():
            t = self._task_row(task_id)
            self._merge_guard(task_id, "修改")
            self._require_status(t, _EDITABLE_STATUSES, "修改")
            self._check_goal_owner(t["goal_id"], actor)
            new = self._task_dict(t)
            if title is not None:
                new["title"] = title
            if type is not None:
                new["type"] = type
            if description is not None:
                new["description"] = description
            if acceptance_criteria is not None:
                new["acceptance_criteria"] = acceptance_criteria
            if depends_on is not None:
                new["depends_on"] = list(dict.fromkeys(depends_on))
            if max_rejects is not None:
                new["max_rejects"] = max_rejects
            self._validate_task_fields(t["goal_id"], task_id, new["type"], new["acceptance_criteria"], new["depends_on"], new["assignee"])
            # 要求或验收标准变了就升一个要求版本：旧要求下的验收结果只留档，不能用来确认新要求
            changed = (new["description"] != t["description"]
                       or new["acceptance_criteria"] != json.loads(t["acceptance_criteria"]))
            self._set_task(
                task_id,
                title=new["title"], type=new["type"], description=new["description"],
                acceptance_criteria=json.dumps(new["acceptance_criteria"], ensure_ascii=False),
                depends_on=json.dumps(new["depends_on"]), max_rejects=new["max_rejects"],
                req_version=t["req_version"] + (1 if changed else 0),
            )
            if t["status"] in (TaskStatus.ASSIGNED, TaskStatus.BLOCKED):
                self._activate(task_id, actor)  # 依赖可能变了，重新判断
            self._log(actor, "task_updated", goal_id=t["goal_id"], task_id=task_id)
            warnings = [] if new["assignee"] else self._type_warnings(new["type"])
        return {**self.get_task(task_id), "warnings": warnings}

    def assign_task(self, actor: str, task_id: int, assignee: str | None) -> dict[str, Any]:
        """指派给具体 agent；assignee 为 None 表示放回该类型的任务池，由同类型空闲 agent 领取。"""
        with self._tx():
            t = self._task_row(task_id)
            self._merge_guard(task_id, "指派")
            self._require_status(t, _EDITABLE_STATUSES, "重新指派")
            self._check_goal_owner(t["goal_id"], actor)
            self._validate_task_fields(
                t["goal_id"], task_id, t["type"], json.loads(t["acceptance_criteria"]), json.loads(t["depends_on"]), assignee
            )
            self._set_task(task_id, assignee=assignee)
            self._log(actor, "task_assigned", assignee or f"类型池：{t['type']}", goal_id=t["goal_id"], task_id=task_id)
            warnings = [] if assignee else self._type_warnings(t["type"])
        return {**self.get_task(task_id), "warnings": warnings}

    def reactivate_task(self, actor: str, task_id: int, reset_rejects: bool = True) -> dict[str, Any]:
        """处理升级：修改任务或改派之后，把 escalated 的任务重新放回执行队列。"""
        with self._tx():
            t = self._task_row(task_id)
            self._merge_guard(task_id, "重新激活")
            self._require_status(t, {TaskStatus.ESCALATED}, "重新激活")
            self._check_goal_owner(t["goal_id"], actor)
            if reset_rejects:
                self._set_task(task_id, reject_count=0)
            self._activate(task_id, actor)
        return self.get_task(task_id)

    def cancel_task(self, actor: str, task_id: int, reason: str = "") -> dict[str, Any]:
        with self._tx():
            t = self._task_row(task_id)
            self._merge_guard(task_id, "取消")
            self._require_status(t, set(TaskStatus) - TERMINAL_TASK_STATUSES, "取消")
            self._check_goal_owner(t["goal_id"], actor)
            self._set_task(task_id, status=TaskStatus.CANCELLED, dev_open=0)
            self._cancel_waiting_submissions(task_id, actor)
            self._log(actor, "task_cancelled", reason, goal_id=t["goal_id"], task_id=task_id)
            dependents = [
                r["id"] for r in self._q("SELECT id, depends_on FROM tasks WHERE goal_id=? AND status NOT IN (?,?)",
                                         t["goal_id"], TaskStatus.DONE, TaskStatus.CANCELLED)
                if task_id in json.loads(r["depends_on"])
            ]
            if dependents:
                self._post_message(
                    "system",
                    f"T{task_id} 已取消，但 {', '.join(f'T{d}' for d in dependents)} 依赖它，需要修改依赖或一并取消",
                    goal_id=t["goal_id"], task_id=None, recipient=None,
                )
            self._check_goal_complete(t["goal_id"], actor)
        return self.get_task(task_id)

    def require_executing(self, actor: str, task_id: int) -> dict[str, Any]:
        """确认 actor 对这个任务有开放的开发轮次，返回任务。用于在改动工作区之前做权限检查。"""
        t = self._task_row(task_id)
        if t["status"] != TaskStatus.IN_PROGRESS or not t["dev_open"] or t["assignee"] != actor:
            raise BoardError(f"T{task_id} 不是你正在执行的任务（状态：{t['status']}，执行：{t['assignee'] or '无'}），请先 start_task")
        return self._task_dict(t)

    def return_for_rework(self, actor: str, task_id: int, reason: str, check_owner: bool = True) -> dict[str, Any]:
        """验收通过但合并时发生冲突：退回执行 agent 解决冲突，不计入打回次数。"""
        with self._tx():
            t = self._task_row(task_id)
            self._merge_guard(task_id, "退回")
            self._require_status(t, {TaskStatus.DONE}, "退回处理冲突")
            if check_owner:
                self._check_goal_owner(t["goal_id"], actor)
            if t["merged"]:
                raise BoardError(f"T{task_id} 已经合并，不能退回")
            self._set_task(task_id, status=TaskStatus.REJECTED, reviewer=None, dev_open=0)
            self._log(actor, "task_returned", reason, goal_id=t["goal_id"], task_id=task_id)
            self._post_message(actor, f"[合并冲突，需要处理] {reason}", t["goal_id"], task_id, t["assignee"])
        return self.get_task(task_id)

    def mark_merged(self, actor: str, task_id: int, submission_id: int | None = None,
                    merge_sha: str | None = None, check_owner: bool = True) -> dict[str, Any]:
        """标记已合并。记录实际合并的提交和合并提交 SHA，之后才解锁依赖。"""
        with self.merging_task(task_id, submission_id, actor if check_owner else None):
            t = self._task_row(task_id)
            sid = submission_id if submission_id is not None else t["latest_submission_id"]
            self._set_task(task_id, merged=1, merged_submission_id=sid, merged_sha=merge_sha)
            s = self._q1("SELECT sha FROM submissions WHERE id=?", sid) if sid is not None else None
            detail = f"S{sid}" + (f" {s['sha'][:12]}" if s and s["sha"] else "") + (f" → {merge_sha[:12]}" if merge_sha else "")
            self._log(actor, "task_merged", detail, goal_id=t["goal_id"], task_id=task_id)
            self._refresh_blocked(t["goal_id"], actor)
            self._check_goal_complete(t["goal_id"], actor)
        return self.get_task(task_id)

    def list_tasks(
        self, goal_id: int | None = None, status: str | None = None, assignee: str | None = None, type_: str | None = None
    ) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM tasks WHERE 1=1", []
        for col, val in (("goal_id", goal_id), ("status", status), ("assignee", assignee), ("type", type_)):
            if val is not None:
                sql += f" AND {col}=?"
                params.append(val)
        return [self._task_dict(r) for r in self._q(sql + " ORDER BY id", *params)]

    def get_task(self, task_id: int) -> dict[str, Any]:
        t = self._task_dict(self._task_row(task_id))
        t["dependencies"] = [
            {"id": d["id"], "title": d["title"], "status": d["status"]}
            for d in (self._q1("SELECT id, title, status FROM tasks WHERE id=?", dep) for dep in t["depends_on"])
            if d is not None
        ]
        t["submissions"] = [self._submission_dict(s)
                            for s in self._q("SELECT * FROM submissions WHERE task_id=? ORDER BY id", task_id)]
        t["artifacts"] = [
            {k: a[k] for k in ("attempt", "submission_id", "kind", "value", "description", "created_by", "created_at")}
            for a in self._q("SELECT * FROM artifacts WHERE task_id=? ORDER BY id", task_id)
        ]
        t["reviews"] = [
            {
                "attempt": r["attempt"], "submission_id": r["submission_id"], "run_id": r["run_id"],
                "reviewer": r["reviewer"], "verdict": r["verdict"],
                "per_criterion": json.loads(r["per_criterion"]), "comments": r["comments"], "created_at": r["created_at"],
            }
            for r in self._q("SELECT * FROM reviews WHERE task_id=? ORDER BY id", task_id)
        ]
        t["review_runs"] = [self._run_dict(r) for r in self._q("SELECT * FROM review_runs WHERE task_id=? ORDER BY id", task_id)]
        t["messages"] = [self._message_dict(m) for m in self._q("SELECT * FROM messages WHERE task_id=? ORDER BY id", task_id)]
        return t

    def get_submission(self, submission_id: int) -> dict[str, Any]:
        return self._submission_dict(self._submission_row(submission_id))

    def snapshot_records(self) -> list[dict[str, Any]]:
        """所有登记过快照的提交（按发布顺序），并标出是否受保护。

        受保护：准备中、排队、验收中，以及已通过验收但所属任务尚未合并的提交。
        """
        out = []
        for s in self._q("SELECT s.*, t.merged AS task_merged FROM submissions s JOIN tasks t ON t.id=s.task_id "
                         "WHERE s.snapshot_path IS NOT NULL ORDER BY s.published_at, s.id"):
            protected = s["status"] in ACTIVE_SUBMISSION_STATUSES or (
                s["status"] == SubmissionStatus.PASSED and not s["task_merged"])
            out.append({"id": s["id"], "task_id": s["task_id"], "snapshot_path": s["snapshot_path"],
                        "sha": s["sha"], "status": s["status"], "protected": protected})
        return out

    def meta_get(self, key: str) -> str | None:
        r = self._q1("SELECT value FROM meta WHERE key=?", key)
        return r["value"] if r else None

    def meta_set(self, key: str, value: str) -> None:
        with self._tx():
            self.conn.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, value))

    def list_queue(self) -> list[dict[str, Any]]:
        """准备中、等待领取、验收中的提交（按发布顺序）。"""
        rows = self._q(
            "SELECT * FROM submissions WHERE status IN (?,?,?) ORDER BY COALESCE(published_at, created_at), id",
            *ACTIVE_SUBMISSION_STATUSES,
        )
        return [self._submission_dict(s) for s in rows]

    # ------------------------------------------------------------------ 执行 agent

    def _worker_can_take(self, agent: sqlite3.Row, t: sqlite3.Row) -> bool:
        if t["assignee"] == agent["name"]:
            return True
        return t["assignee"] is None and t["type"] in json.loads(agent["types"])

    # worker 可以开启开发轮次的任务状态。验收进行中（submitted / reviewing）也可以开始下一轮开发，
    # 新版本发布后进入缓存待办区，正在验收的旧版本不受影响。
    _STARTABLE = {TaskStatus.ASSIGNED, TaskStatus.REJECTED, TaskStatus.SUBMITTED, TaskStatus.REVIEWING, TaskStatus.DONE}

    def start_task(self, actor: str, task_id: int) -> dict[str, Any]:
        """开启一个开发轮次。"""
        with self._tx():
            a = self._agent_row(actor)
            t = self._task_row(task_id)
            self._merge_guard(task_id, "开始新的开发轮次")
            if t["status"] == TaskStatus.BLOCKED:
                raise BoardError(f"T{task_id} 的依赖还没完成，暂时不能开始")
            if t["status"] == TaskStatus.IN_PROGRESS and t["dev_open"] and t["assignee"] == actor:
                return self.get_task(task_id)  # 已经在开发中
            self._require_status(t, self._STARTABLE, "开始")
            if t["merged"]:
                raise BoardError(f"T{task_id} 已经合并，不能再开发")
            if not self._worker_can_take(a, t):
                raise BoardError(f"T{task_id} 没有指派给你（指派给：{t['assignee'] or '类型池 ' + t['type']}）")
            during = {TaskStatus.SUBMITTED: "，上一版本仍在排队", TaskStatus.REVIEWING: "，上一版本正在验收",
                      TaskStatus.DONE: "，上一版本已通过但尚未合并（合并要等新版本通过）"}.get(t["status"], "")
            self._set_task(task_id, status=TaskStatus.IN_PROGRESS, assignee=actor, dev_open=1)
            self._log(actor, "task_started", f"开始第 {self.next_attempt(task_id)} 轮开发{during}", goal_id=t["goal_id"], task_id=task_id)
        return self.get_task(task_id)

    def _existing_submission(self, s: sqlite3.Row, actor: str) -> dict[str, Any]:
        """同一 request_id 的重试：只有已经发布过的提交才算成功，其余情况明确报错，不冒充已提交。"""
        sid = s["id"]
        if s["created_by"] != actor:
            raise BoardError(f"request_id 已被 S{sid} 使用（提交者：{s['created_by']}），请换一个")
        if s["status"] == SubmissionStatus.PREPARING:
            raise BoardError(f"S{sid}（同一 request_id）还在准备中，没有发布。若上次调用已经中断，请换一个新的 request_id 重新提交")
        if s["status"] == SubmissionStatus.FAILED or (s["status"] == SubmissionStatus.CANCELLED and s["published_at"] is None):
            raise BoardError(f"S{sid}（同一 request_id）发布未成功（{s['status']}），没有进入验收。"
                             "处理问题后请换一个新的 request_id 重新提交")
        return self._submission_dict(s)

    def begin_submission(self, actor: str, task_id: int, summary: str, request_id: str | None = None) -> dict[str, Any]:
        """发布的第一步：登记一条 preparing 状态的提交（不会被领取）。

        之后由调用方在锁外生成 Git 提交和快照，再调用 publish_submission 发布。
        request_id 用于重试时保证幂等：同一任务的同一个 request_id 只会登记一次。
        """
        if not summary.strip():
            raise BoardError("提交时请写明做了什么、怎么验证")
        with self._tx():
            t = self._task_row(task_id)
            if request_id:
                old = self._q1("SELECT * FROM submissions WHERE task_id=? AND request_id=?", task_id, request_id)
                if old is not None:
                    return {**self._existing_submission(old, actor), "existing": True}
            self._require_status(t, {TaskStatus.IN_PROGRESS}, "提交验收")
            if t["assignee"] != actor or not t["dev_open"]:
                raise BoardError(f"T{task_id} 不是由你执行的，或者没有开放的开发轮次（请先 start_task）")
            if self._goal_row(t["goal_id"])["status"] == GoalStatus.CANCELLED:
                raise BoardError(f"G{t['goal_id']} 已取消，不能再提交")
            requirements = {"description": t["description"], "acceptance_criteria": json.loads(t["acceptance_criteria"])}
            cur = self.conn.execute(
                "INSERT INTO submissions (task_id, attempt, summary, created_by, created_at, status, req_version, "
                "requirements, request_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (task_id, self.next_attempt(task_id), summary, actor, self._now(), SubmissionStatus.PREPARING,
                 t["req_version"], json.dumps(requirements, ensure_ascii=False), request_id),
            )
            sid = cur.lastrowid
        return {**self.get_submission(sid), "existing": False}

    def publish_submission(
        self,
        actor: str,
        submission_id: int,
        sha: str | None = None,
        base_sha: str | None = None,
        snapshot_path: str | None = None,
        artifacts: list[ArtifactIn] | None = None,
    ) -> dict[str, Any]:
        """发布的第二步：在一个事务里把提交置为 queued、更新任务的最新版本、关闭开发轮次。

        同一任务里更早的等待版本记为 superseded；正在验收的旧版本保持 reviewing，只记下替代关系。
        发布与合并共用写锁：合并已经开始时，这里会等它结束，然后因任务已合并而拒绝。
        """
        with self._tx():
            s = self._submission_row(submission_id)
            if s["status"] != SubmissionStatus.PREPARING:
                return self.get_task(s["task_id"])  # 已经发布过（重试），直接返回
            t = self._task_row(s["task_id"])
            task_id, gid = t["id"], t["goal_id"]
            if self._goal_row(gid)["status"] == GoalStatus.CANCELLED or t["status"] == TaskStatus.CANCELLED:
                self._set_submission(submission_id, status=SubmissionStatus.CANCELLED)
                raise BoardError(f"T{task_id} 已取消，这次提交不会进入验收")
            if t["merged"]:
                self._set_submission(submission_id, status=SubmissionStatus.CANCELLED)
                raise BoardError(f"T{task_id} 已经合并，不能再发布新版本；需要继续修改请让主 agent 重新打开目标")
            if t["status"] != TaskStatus.IN_PROGRESS or not t["dev_open"] or t["assignee"] != actor:
                self._set_submission(submission_id, status=SubmissionStatus.FAILED)
                raise BoardError(f"T{task_id} 的开发轮次已经不属于你，这次提交未发布")
            now = self._now()
            self._set_submission(submission_id, status=SubmissionStatus.QUEUED, sha=sha, base_sha=base_sha,
                                 snapshot_path=snapshot_path, published_at=now)
            for art in artifacts or []:
                art = ArtifactIn.model_validate(art)
                self.conn.execute(
                    "INSERT INTO artifacts (task_id, attempt, submission_id, kind, value, description, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, s["attempt"], submission_id, art.kind, art.value, art.description, actor, now),
                )
            for old in self._q("SELECT id, status FROM submissions WHERE task_id=? AND id<? AND status IN (?,?)",
                               task_id, submission_id, SubmissionStatus.QUEUED, SubmissionStatus.REVIEWING):
                if old["status"] == SubmissionStatus.QUEUED:
                    self._set_submission(old["id"], status=SubmissionStatus.SUPERSEDED, superseded_by=submission_id)
                    self._log(actor, "submission_superseded", f"S{old['id']} 被 S{submission_id} 替代", goal_id=gid, task_id=task_id)
                else:
                    self._set_submission(old["id"], superseded_by=submission_id)  # 验收继续，结果只留档
            self._set_task(task_id, status=TaskStatus.SUBMITTED, reviewer=None, dev_open=0, latest_submission_id=submission_id)
            self._log(actor, "task_submitted", f"第 {s['attempt']} 次提交（S{submission_id}{' ' + sha[:12] if sha else ''}）",
                      goal_id=gid, task_id=task_id)
        return self.get_task(task_id)

    def fail_submission(self, submission_id: int, reason: str) -> None:
        """发布前失败：记为 failed，不会被领取。"""
        with self._tx():
            s = self._submission_row(submission_id)
            if s["status"] == SubmissionStatus.PREPARING:
                self._set_submission(submission_id, status=SubmissionStatus.FAILED)
                t = self._task_row(s["task_id"])
                self._log(s["created_by"], "submission_failed", f"S{submission_id}：{reason}", goal_id=t["goal_id"], task_id=t["id"])

    def submit_task(self, actor: str, task_id: int, summary: str, artifacts: list[ArtifactIn] | None = None,
                    request_id: str | None = None) -> dict[str, Any]:
        """不需要快照时（没有 Git 仓库的任务）一步完成登记和发布。"""
        s = self.begin_submission(actor, task_id, summary, request_id)
        if s["existing"]:
            return self.get_task(task_id)
        return self.publish_submission(actor, s["id"], artifacts=artifacts)

    # ------------------------------------------------------------------ 验收：领取与运行

    def claim_submission(self, reviewer: str, task_id: int | None = None,
                         submission_id: int | None = None) -> dict[str, Any] | None:
        """领取一条等待中的提交，生成验收运行和领取凭证。没有可领取的提交时返回 None。

        守护进程在启动 reviewer 会话之前调用（先领取，再按本次运行生成配置）。
        不指定时按发布顺序领取最早的一条。
        """
        with self._tx():
            a = self._agent_row(reviewer)
            if a["role"] != Role.REVIEWER:
                raise BoardError(f"{reviewer} 不是验收 agent")
            if self._q1("SELECT 1 FROM review_runs WHERE reviewer=? AND status='running'", reviewer):
                return None  # 同一个 reviewer 不能同时持有两个运行；遗留运行由启动自查恢复。
            sql = ("SELECT s.* FROM submissions s JOIN tasks t ON t.id=s.task_id "
                   "WHERE s.status=? AND (t.assignee IS NULL OR t.assignee!=?)")
            params: list[Any] = [SubmissionStatus.QUEUED, reviewer]
            if task_id is not None:
                sql += " AND s.task_id=?"
                params.append(task_id)
            if submission_id is not None:
                sql += " AND s.id=?"
                params.append(submission_id)
            s = self._q1(sql + " ORDER BY s.published_at, s.id LIMIT 1", *params)
            if s is None:
                return None
            now = self._now()
            token = secrets.token_hex(16)
            cur = self.conn.execute(
                "INSERT INTO review_runs (submission_id, task_id, reviewer, token, status, started_at, owner_pid) "
                "VALUES (?,?,?,?,?,?,?)",
                (s["id"], s["task_id"], reviewer, token, "running", now, os.getpid()),
            )
            run_id = cur.lastrowid
            self._set_submission(s["id"], status=SubmissionStatus.REVIEWING, reviewer=reviewer)
            t = self._task_row(s["task_id"])
            if t["latest_submission_id"] == s["id"] and t["status"] == TaskStatus.SUBMITTED:
                self._set_task(t["id"], status=TaskStatus.REVIEWING, reviewer=reviewer)
            self._log(reviewer, "review_started", f"S{s['id']} 运行 R{run_id}", goal_id=t["goal_id"], task_id=t["id"])
        return {"run_id": run_id, "token": token, "submission": self.get_submission(s["id"]), "task_id": s["task_id"]}

    def get_run(self, run_id: int) -> dict[str, Any]:
        return self._run_dict(self._run_row(run_id))

    def running_review_runs(self, reviewer: str) -> list[dict[str, Any]]:
        return [self._run_dict(r) for r in self._q(
            "SELECT * FROM review_runs WHERE reviewer=? AND status='running' ORDER BY id", reviewer)]

    def set_run_process(self, run_id: int, pid: int) -> None:
        """在启动 reviewer 后记录子进程，防止父进程退出后把仍存活的会话当成遗留记录。"""
        with self._tx():
            self.conn.execute("UPDATE review_runs SET process_pid=? WHERE id=?", (pid, run_id))

    def set_run_dir(self, run_id: int, run_dir: str) -> None:
        with self._tx():
            self.conn.execute("UPDATE review_runs SET run_dir=? WHERE id=?", (run_dir, run_id))

    def check_run(self, run_id: int, token: str, reviewer: str) -> dict[str, Any]:
        """核对验收运行的凭证：必须是这个 reviewer 的、仍在运行中的那次。"""
        r = self._run_row(run_id)
        # 按字节比较：compare_digest 不接受含非 ASCII 字符的 str，agent 传错的凭证不能让它抛 TypeError
        if r["reviewer"] != reviewer or not secrets.compare_digest(r["token"].encode(), (token or "").encode()):
            raise BoardError(f"验收运行 R{run_id} 的凭证不对，不能代表它提交结果")
        if r["status"] != "running":
            raise BoardError(f"验收运行 R{run_id} 已经结束（{r['status']}），不能再提交结果")
        return self._run_dict(r)

    def abandon_run(self, run_id: int, reason: str, actor: str = "supervisor") -> dict[str, Any]:
        """运行结束但没有结果（异常退出、超时、启动失败等）：撤销领取，把提交退回队列。

        退回时若它已被更新的版本替代，就不再验收（记为 superseded）；任务已取消则记为 cancelled。
        """
        with self._tx():
            r = self._run_row(run_id)
            if r["status"] != "running":
                return self._run_dict(r)
            self._abandon_run(r, reason, actor)
        return self.get_run(run_id)

    def _abandon_run(self, r: sqlite3.Row, reason: str, actor: str) -> None:
        """在已打开的事务里撤销一次验收运行（abandon_run 和离线回收共用）。"""
        run_id = r["id"]
        self.conn.execute("UPDATE review_runs SET status='abandoned', detail=?, finished_at=? WHERE id=?",
                          (reason, self._now(), run_id))
        s = self._submission_row(r["submission_id"])
        t = self._task_row(s["task_id"])
        if s["status"] == SubmissionStatus.REVIEWING and s["reviewer"] == r["reviewer"]:
            cancelled = (t["status"] == TaskStatus.CANCELLED
                         or self._goal_row(t["goal_id"])["status"] == GoalStatus.CANCELLED)
            if cancelled:
                new = SubmissionStatus.CANCELLED
            elif s["superseded_by"] is not None:
                new = SubmissionStatus.SUPERSEDED
            else:
                new = SubmissionStatus.QUEUED
            self._set_submission(s["id"], status=new, reviewer=None)
            if t["latest_submission_id"] == s["id"] and t["status"] == TaskStatus.REVIEWING:
                self._set_task(t["id"], status=TaskStatus.SUBMITTED, reviewer=None)
            self._log(actor, "review_abandoned", f"R{run_id}（S{s['id']} → {new}）：{reason}",
                      goal_id=t["goal_id"], task_id=t["id"])

    # ------------------------------------------------------------------ 验收：提交结果

    def start_review(self, actor: str, task_id: int) -> dict[str, Any]:
        """领取指定任务最新等待中的提交（供命令行和测试使用；agent 由守护进程派发）。"""
        if self._q1("SELECT 1 FROM tasks WHERE id=? AND assignee=?", task_id, actor):
            raise BoardError("不能验收自己执行的任务")
        claim = self.claim_submission(actor, task_id=task_id)
        if claim is None:
            t = self._task_row(task_id)
            raise BoardError(f"T{task_id} 当前状态为 {t['status']}，没有等待验收的提交，不能开始验收")
        return self.get_task(task_id)

    def submit_review(
        self,
        actor: str,
        task_id: int,
        verdict: Verdict | str,
        per_criterion: list[CriterionResult] | None = None,
        comments: str = "",
    ) -> dict[str, Any]:
        """以 actor 在这个任务上正在进行的验收运行提交结果（供命令行和测试使用）。"""
        r = self._q1("SELECT * FROM review_runs WHERE task_id=? AND reviewer=? AND status='running' ORDER BY id DESC LIMIT 1",
                     task_id, actor)
        if r is None:
            t = self._task_row(task_id)
            raise BoardError(f"T{task_id} 当前状态为 {t['status']}，你没有正在进行的验收，不能提交验收结果")
        return self.submit_review_run(actor, r["id"], r["token"], verdict, per_criterion, comments)

    def submit_review_run(
        self,
        actor: str,
        run_id: int,
        token: str,
        verdict: Verdict | str,
        per_criterion: list[CriterionResult] | None = None,
        comments: str = "",
    ) -> dict[str, Any]:
        """提交一次验收运行的结果。结果只写入这次运行实际领取的版本。

        只有当这个版本仍是任务的最新版本、要求版本也一致时，结果才会改变任务状态；
        否则只留档，并把意见转给 worker（docs/submission-review-workflow.md 第 4 节）。
        """
        verdict = Verdict(verdict)
        results = [CriterionResult.model_validate(c) for c in (per_criterion or [])]
        with self._tx():
            run = self.check_run(run_id, token, actor)
            s = self._submission_row(run["submission_id"])
            if s["status"] != SubmissionStatus.REVIEWING or s["reviewer"] != actor:
                raise BoardError(f"S{s['id']} 当前状态为 {s['status']}，不能提交验收结果")
            t = self._task_row(s["task_id"])
            task_id, gid = t["id"], t["goal_id"]
            requirements = json.loads(s["requirements"]) if s["requirements"] else None
            criteria = requirements["acceptance_criteria"] if requirements else json.loads(t["acceptance_criteria"])

            if verdict == Verdict.CRITERIA_UNCLEAR:
                if not comments.strip():
                    raise BoardError("请说明哪条验收标准无法检查、为什么")
            else:
                if len(results) != len(criteria):
                    raise BoardError(f"需要逐条给出结果：该任务有 {len(criteria)} 条验收标准，你提交了 {len(results)} 条")
                if [r.criterion for r in results] != criteria:
                    raise BoardError("验收结果必须按原顺序逐条对应验收标准原文，不能遗漏、替换或重复其他标准")
                if any(not r.evidence.strip() for r in results):
                    raise BoardError("每条验收结果都要写明检查方式和证据")
                all_passed = all(r.passed for r in results)
                if verdict == Verdict.PASS and not all_passed:
                    raise BoardError("有验收标准未通过，结论不能是 pass")
                if verdict == Verdict.REJECT and not comments.strip():
                    raise BoardError("打回时请写明需要修改什么")

            now = self._now()
            self.conn.execute(
                "INSERT INTO reviews (task_id, attempt, submission_id, run_id, reviewer, verdict, per_criterion, comments, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (task_id, s["attempt"], s["id"], run_id, actor, verdict,
                 json.dumps([r.model_dump() for r in results], ensure_ascii=False), comments, now),
            )
            self.conn.execute("UPDATE review_runs SET status='finished', verdict=?, finished_at=? WHERE id=?",
                              (verdict, now, run_id))
            new_status = {Verdict.PASS: SubmissionStatus.PASSED, Verdict.REJECT: SubmissionStatus.REJECTED,
                          Verdict.CRITERIA_UNCLEAR: SubmissionStatus.CRITERIA_UNCLEAR}[verdict]
            self._set_submission(s["id"], status=new_status)
            self._log(actor, "submission_reviewed", f"S{s['id']} {verdict}", goal_id=gid, task_id=task_id)

            flow = {TaskStatus.IN_PROGRESS, TaskStatus.SUBMITTED, TaskStatus.REVIEWING, TaskStatus.REJECTED, TaskStatus.DONE}
            is_latest = t["latest_submission_id"] == s["id"]
            same_req = s["req_version"] is None or s["req_version"] == t["req_version"]
            if is_latest and same_req and t["status"] in flow and not t["merged"]:
                self._apply_review(actor, t, verdict, comments)
            else:
                self._forward_stale_review(actor, t, s, verdict, results, comments, is_latest, same_req)
        return self.get_task(task_id)

    def _apply_review(self, actor: str, t: sqlite3.Row, verdict: Verdict, comments: str) -> None:
        """最新版本的结论改变任务状态。worker 已开启新开发轮次时，任务保持执行中。"""
        task_id, gid, dev_open = t["id"], t["goal_id"], bool(t["dev_open"])
        if verdict == Verdict.PASS:
            if dev_open:
                self._log(actor, "task_review_passed", "最新版本通过，但执行 agent 已开始新的开发轮次", goal_id=gid, task_id=task_id)
                return
            self._set_task(task_id, status=TaskStatus.DONE)
            self._log(actor, "task_done", goal_id=gid, task_id=task_id)
            self._refresh_blocked(gid, actor)
            self._check_goal_complete(gid, actor)
        elif verdict == Verdict.REJECT:
            count = t["reject_count"] + 1
            if count >= t["max_rejects"]:
                reason = f"已被打回 {count} 次，达到上限 {t['max_rejects']}"
                self._set_task(task_id, status=TaskStatus.ESCALATED, reject_count=count, escalation_reason=reason, dev_open=0)
                self._log(actor, "task_escalated", reason, goal_id=gid, task_id=task_id)
            else:
                self._set_task(task_id, reject_count=count, **({} if dev_open else {"status": TaskStatus.REJECTED}))
                self._log(actor, "task_rejected", f"第 {count} 次打回", goal_id=gid, task_id=task_id)
        else:
            reason = f"验收标准无法检查：{comments}"
            self._set_task(task_id, status=TaskStatus.ESCALATED, escalation_reason=reason, dev_open=0)
            self._log(actor, "task_escalated", reason, goal_id=gid, task_id=task_id)

    def _forward_stale_review(self, actor: str, t: sqlite3.Row, s: sqlite3.Row, verdict: Verdict,
                              results: list[CriterionResult], comments: str, is_latest: bool, same_req: bool) -> None:
        """旧版本（或按旧要求验收）的结果只留档，不改变任务状态，并把意见转给 worker。"""
        task_id, gid = t["id"], t["goal_id"]
        if is_latest and not same_req and t["status"] in (TaskStatus.SUBMITTED, TaskStatus.REVIEWING):
            # 最新版本是按旧要求做的：需要按新要求重新提交（不计入打回次数）
            self._set_task(task_id, status=TaskStatus.REJECTED, reviewer=None)
        if not t["assignee"]:
            return
        why = (f"它已被 S{s['superseded_by']} 替代" if s["superseded_by"] else
               "它是按旧版要求验收的，任务要求已更新" if not same_req else "任务当前不在等待这个结论的状态")
        lines = [f"[旧版本的验收结果] S{s['id']}（第 {s['attempt']} 次提交"
                 + (f"，{s['sha']}" if s["sha"] else "") + f"）结论：{verdict}。{why}，这个结论只留档，"
                 "不改变最新版本的状态，也不计入打回次数。"]
        failed = [r for r in results if not r.passed]
        if failed:
            lines.append("未通过的标准：" + "；".join(f"{r.criterion}（{r.evidence}）" for r in failed))
        if comments.strip():
            lines.append(f"意见：{comments}")
        if verdict != Verdict.PASS:
            lines.append("请判断较新的版本是否也有同样的问题；需要修改时 start_task 开启新的开发轮次，修改后再提交。")
        self._post_message(actor, "\n".join(lines), gid, task_id, t["assignee"])

    # ------------------------------------------------------------------ 消息

    def _post_message(self, actor: str, content: str, goal_id: int | None, task_id: int | None, recipient: str | None) -> int:
        cur = self.conn.execute(
            "INSERT INTO messages (goal_id, task_id, author, recipient, content, created_at) VALUES (?,?,?,?,?,?)",
            (goal_id, task_id, actor, recipient, content, self._now()),
        )
        self._log(actor, "message", content[:80], goal_id=goal_id, task_id=task_id)
        return cur.lastrowid

    def post_message(
        self, actor: str, content: str, task_id: int | None = None, goal_id: int | None = None, recipient: str | None = None
    ) -> dict[str, Any]:
        if not content.strip():
            raise BoardError("消息内容不能为空")
        with self._tx():
            if task_id is not None:
                goal_id = self._task_row(task_id)["goal_id"]
            elif goal_id is not None:
                self._goal_row(goal_id)
            if recipient is not None and recipient != HUMAN:
                self._agent_row(recipient)
            mid = self._post_message(actor, content, goal_id, task_id, recipient)
        return self._message_dict(self._q1("SELECT * FROM messages WHERE id=?", mid))

    def human_messages(self, include_read: bool = False, mark_read: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        """发给人的留言。默认只返回未读的，并标记为已读。"""
        with self._tx():
            row = self._q1("SELECT value FROM meta WHERE key='human_last_msg_seen'")
            last = int(row["value"]) if row else 0
            if include_read:
                rows = self._q("SELECT * FROM messages WHERE recipient=? ORDER BY id DESC LIMIT ?", HUMAN, limit)[::-1]
            else:
                rows = self._q("SELECT * FROM messages WHERE recipient=? AND id>? ORDER BY id", HUMAN, last)
            out = [{**self._message_dict(m), "unread": m["id"] > last} for m in rows]
            if mark_read and rows:
                newest = max(last, rows[-1]["id"])
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('human_last_msg_seen', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(newest),),
                )
        return out

    def _new_messages_for(self, agent: sqlite3.Row, mark_read: bool = True) -> list[dict[str, Any]]:
        name, role = agent["name"], agent["role"]
        rows = self._q("SELECT * FROM messages WHERE id>? AND author!=? ORDER BY id", agent["last_msg_seen"], name)
        out = []
        for m in rows:
            if m["recipient"] is not None:
                relevant = m["recipient"] == name
            elif role == Role.ORCHESTRATOR:
                goal_id = m["goal_id"]
                if goal_id is None and m["task_id"] is not None:
                    goal_id = self._task_row(m["task_id"])["goal_id"]
                goal = self._q1("SELECT * FROM goals WHERE id=?", goal_id) if goal_id is not None else None
                relevant = goal is None or self._goal_visible(goal, agent)
            elif m["task_id"] is not None:
                t = self._q1("SELECT assignee, reviewer FROM tasks WHERE id=?", m["task_id"])
                relevant = t is not None and name in (t["assignee"], t["reviewer"])
            else:
                relevant = False
            if relevant:
                out.append(self._message_dict(m))
        if rows and mark_read:
            self.conn.execute("UPDATE agents SET last_msg_seen=? WHERE name=?", (rows[-1]["id"], name))
        return out

    # ------------------------------------------------------------------ 收件箱

    def inbox(self, name: str) -> dict[str, Any]:
        """返回该 agent 现在需要处理的事项。has_work 为 True 表示有事可做。留言会被标为已读。"""
        self.sweep_stale()
        self.touch(name)
        with self._tx():
            a = self._agent_row(name)
            box, actionable = self._work_items(a)
            box["new_messages"] = self._new_messages_for(a)
            box["has_work"] = actionable or bool(box["new_messages"])
        return box

    def peek_work(self, name: str) -> dict[str, Any]:
        """只读地查看 agent 的待办，不标记已读、不更新心跳。供守护进程判断是否需要拉起 agent。

        keys：每个待办事项的指纹（事项或其状态变化时指纹随之变化），用来判断“有没有新的事”。
        unfinished：一轮正常结束后还摆在这个 agent 面前、只能由它推进的事项（如 "T3"、"G2"）。
        守护进程据此有限续跑：进程正常退出不等于待办已经处理（#35 F04）。等人决定的事项（待审批、待确认交付）
        不在这里，不会反复拉起。
        """
        a = self._agent_row(name)
        box, _ = self._work_items(a)
        msgs = self._new_messages_for(a, mark_read=False)
        role = Role(a["role"])
        keys: list[str] = [f"msg:{m['id']}" for m in msgs]
        unfinished: list[str] = []
        if role == Role.WORKER:
            for t in box["my_tasks"]:
                keys.append(f"task:{t['id']}:{t['status']}:{t['reject_count']}")
                # 做到一半的，以及明确指派给它、它还没开始的（指派后或被打回后）；类型池里的任务可能留给别的 worker
                if t["status"] == TaskStatus.IN_PROGRESS or (
                        t["assignee"] == name and t["status"] in (TaskStatus.ASSIGNED, TaskStatus.REJECTED)):
                    unfinished.append(f"T{t['id']}")
        elif role == Role.REVIEWER:
            # 按提交 ID 判断（docs/submission-review-workflow.md 第 8 节）；守护进程实际按领取派发
            for sub in box["review_queue"]:
                keys.append(f"submission:{sub['id']}:{sub['status']}")
                if sub["status"] == SubmissionStatus.REVIEWING:
                    unfinished.append(f"T{sub['task_id']}")
        else:
            keys += [f"plan:{g['id']}:{g['status']}:{g['updated_at']}" for g in box["goals_needing_plan"]]
            keys += [f"escalated:{t['id']}:{t['updated_at']}" for t in box["escalated_tasks"]]
            keys += [f"merge:{t['id']}:{t['updated_at']}" for t in box["done_unmerged"]]
            keys += [f"assign:{t['id']}:{t['assignee']}:{t['updated_at']}" for t in box["needs_assignment"]]
            # 都只能由主 agent 推进：拆分目标、处理升级、合并、指派
            unfinished = ([f"G{g['id']}" for g in box["goals_needing_plan"]]
                          + [f"T{t['id']}" for t in box["escalated_tasks"] + box["done_unmerged"] + box["needs_assignment"]])
        return {"agent": name, "role": role.value, "keys": sorted(keys), "unfinished": list(dict.fromkeys(unfinished))}

    def _work_items(self, a: sqlite3.Row) -> tuple[dict[str, Any], bool]:
        name = a["name"]
        role = Role(a["role"])
        box: dict[str, Any] = {"agent": name, "role": role}
        if role == Role.WORKER:
            types = json.loads(a["types"])
            box["my_types"] = types
            marks = ",".join("?" * len(types))
            rows = self._q(
                f"""SELECT * FROM tasks WHERE
                    (assignee=? AND status IN (?,?,?))
                    OR (assignee IS NULL AND status=? AND type IN ({marks}))
                    ORDER BY id""",
                name, TaskStatus.IN_PROGRESS, TaskStatus.REJECTED, TaskStatus.ASSIGNED, TaskStatus.ASSIGNED, *types,
            )
            box["my_tasks"] = [self._task_dict(r) for r in rows]
            box["upcoming_blocked"] = [
                self._task_dict(r) for r in self._q("SELECT * FROM tasks WHERE assignee=? AND status=? ORDER BY id", name, TaskStatus.BLOCKED)
            ]
            actionable = bool(box["my_tasks"])
        elif role == Role.REVIEWER:
            # 等待领取的提交，以及这个 reviewer 正在验收的提交
            rows = self._q(
                "SELECT s.* FROM submissions s JOIN tasks t ON t.id=s.task_id WHERE "
                "(s.status=? AND (t.assignee IS NULL OR t.assignee!=?)) OR (s.status=? AND s.reviewer=?) "
                "ORDER BY s.published_at, s.id",
                SubmissionStatus.QUEUED, name, SubmissionStatus.REVIEWING, name,
            )
            box["review_queue"] = [
                {**self._submission_dict(r), "task_title": self._task_row(r["task_id"])["title"]} for r in rows
            ]
            actionable = bool(rows)
        else:
            # 只处理归自己的目标：负责人是自己，或还没有负责人而自己是通用主 agent（issue #15）
            box["my_categories"] = json.loads(a["types"])
            generalist_exists = any(not self._categories(o) for o in self._orchestrator_rows())
            mine = {g["id"] for g in self._q("SELECT * FROM goals") if self._goal_visible(g, a, generalist_exists)}
            box["goals_needing_plan"] = [
                self._goal_dict(g)
                for g in self._q("SELECT * FROM goals WHERE status IN (?,?) ORDER BY id", GoalStatus.OPEN, GoalStatus.ACTIVE)
                if g["id"] in mine and (
                    g["status"] == GoalStatus.OPEN
                    or not self._q1("SELECT 1 FROM tasks WHERE goal_id=? AND status NOT IN (?,?)",
                                    g["id"], TaskStatus.DONE, TaskStatus.CANCELLED))
            ]
            box["escalated_tasks"] = [self._task_dict(r) for r in self._q("SELECT * FROM tasks WHERE status=? ORDER BY id", TaskStatus.ESCALATED)
                                      if r["goal_id"] in mine]
            box["done_unmerged"] = [
                self._task_dict(r)
                for r in self._q(
                    "SELECT * FROM tasks WHERE status=? AND merged=0 AND goal_id IN (SELECT id FROM goals WHERE status!=?) "
                    "AND id IN (SELECT task_id FROM artifacts WHERE kind IN ('branch','worktree','commit')) ORDER BY id",
                    TaskStatus.DONE, GoalStatus.CANCELLED,
                )
                if r["goal_id"] in mine
            ]
            # 没人能接的任务：指派给离线 agent，或类型池里没有在线 agent
            online = {r["name"]: json.loads(r["types"]) for r in self._q("SELECT name, types FROM agents WHERE role=? AND online=1", Role.WORKER)}
            needs = []
            for r in self._q("SELECT * FROM tasks WHERE status IN (?,?) ORDER BY id", TaskStatus.ASSIGNED, TaskStatus.REJECTED):
                if r["goal_id"] not in mine:
                    continue
                if r["assignee"] is not None:
                    if r["assignee"] not in online:
                        needs.append(self._task_dict(r))
                elif not any(r["type"] in ts for ts in online.values()):
                    needs.append(self._task_dict(r))
            box["needs_assignment"] = needs
            actionable = any(box[k] for k in ("goals_needing_plan", "escalated_tasks", "done_unmerged", "needs_assignment"))
        return box, actionable

    # ------------------------------------------------------------------ 事件

    def list_events(self, limit: int = 50, after_id: int = 0) -> list[dict[str, Any]]:
        """after_id 之后最新的 limit 条（按时间正序）。"""
        rows = self._q("SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT ?", after_id, limit)
        return [dict(r) for r in reversed(rows)]

    def events_after(self, after_id: int, limit: int = 200) -> list[dict[str, Any]]:
        """after_id 之后最早的 limit 条（按时间正序），用于增量拉取，不会漏掉事件。"""
        return [dict(r) for r in self._q("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", after_id, limit)]

    def last_event_id(self) -> int:
        return self._q1("SELECT COALESCE(MAX(id), 0) FROM events")[0]

    def unread_human_count(self) -> int:
        row = self._q1("SELECT value FROM meta WHERE key='human_last_msg_seen'")
        last = int(row["value"]) if row else 0
        return self._q1("SELECT COUNT(*) FROM messages WHERE recipient=? AND id>?", HUMAN, last)[0]

