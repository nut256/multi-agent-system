"""共享黑板：SQLite 存储 + 任务流转规则。

所有 agent（各自的 MCP 服务进程）和人用的命令行工具都读写同一个 SQLite 文件。
规则（状态流转、打回上限、依赖、掉线处理）都在这一层实现，MCP 层只负责按角色暴露。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .models import (
    TERMINAL_TASK_STATUSES,
    ArtifactIn,
    CriterionResult,
    GoalStatus,
    Role,
    TaskStatus,
    Verdict,
)

HUMAN = "human"


class BoardError(Exception):
    """违反规则或参数错误。信息会原样返回给调用方（agent 或人）。"""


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
    created_at  TEXT NOT NULL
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

    def next_attempt(self, task_id: int) -> int:
        return self._q1("SELECT COALESCE(MAX(attempt), 0)+1 FROM submissions WHERE task_id=?", task_id)[0]

    @contextmanager
    def merging_task(self, task_id: int) -> Iterator[dict[str, Any]]:
        """合并与取消共用数据库写锁，避免检查状态后目标才被取消。"""
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, {TaskStatus.DONE}, "合并")
            if self._goal_row(t["goal_id"])["status"] == GoalStatus.CANCELLED:
                raise BoardError(f"G{t['goal_id']} 已取消，不能合并 T{task_id}")
            if t["merged"]:
                raise BoardError(f"T{task_id} 已经合并过了")
            yield self._task_dict(t)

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
        }

    @staticmethod
    def _goal_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {k: r[k] for k in ("id", "title", "description", "status", "created_by", "created_at", "updated_at")}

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
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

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
        self._set_task(task_id, status=status, escalation_reason=None, reviewer=None)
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

    def register_agent(self, name: str, role: Role | str, types: list[str] | None = None, description: str = "") -> dict[str, Any]:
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
                    "INSERT INTO agents (name, role, types, description, online, last_seen, created_at) VALUES (?,?,?,?,1,?,?)",
                    (name, role, json.dumps(types, ensure_ascii=False), description, now, now),
                )
                self._log(name, "agent_registered", f"{role} {types}")
            else:
                if existing["role"] != role:
                    raise BoardError(f"{name} 已登记为 {existing['role']}，不能以 {role} 重新接入")
                self.conn.execute(
                    "UPDATE agents SET online=1, last_seen=? WHERE name=?",
                    (now, name),
                )
                self._log(name, "agent_online", f"{role} {types}")
        return self.get_agent(name)

    def get_agent(self, name: str) -> dict[str, Any]:
        return self._agent_dict(self._agent_row(name))

    def set_agent_types(self, name: str, types: list[str], actor: str = HUMAN) -> dict[str, Any]:
        """修改执行 agent 能处理的任务类型，立即生效，不需要重启 agent。"""
        types = [t.strip() for t in types if t.strip()]
        with self._tx():
            a = self._agent_row(name)
            if a["role"] != Role.WORKER:
                raise BoardError(f"{name} 不是执行 agent，没有任务类型")
            if not types:
                raise BoardError("执行 agent 至少要有一种任务类型")
            self.conn.execute("UPDATE agents SET types=? WHERE name=?", (json.dumps(types, ensure_ascii=False), name))
            self._log(actor, "agent_types_changed", f"{name}: {', '.join(types)}")
        return self.get_agent(name)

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
                for t in self._q("SELECT id, goal_id FROM tasks WHERE reviewer=? AND status=?", name, TaskStatus.REVIEWING):
                    self._set_task(t["id"], status=TaskStatus.SUBMITTED, reviewer=None)
                    self._log("system", "review_reclaimed", f"{name} 离线，验收退回队列", goal_id=t["goal_id"], task_id=t["id"])
        return stale

    # ------------------------------------------------------------------ 目标（人提交）

    def create_goal(self, title: str, description: str = "", actor: str = HUMAN) -> dict[str, Any]:
        if not title.strip():
            raise BoardError("目标标题不能为空")
        now = self._now()
        with self._tx():
            cur = self.conn.execute(
                "INSERT INTO goals (title, description, status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (title, description, GoalStatus.OPEN, actor, now, now),
            )
            gid = cur.lastrowid
            self._log(actor, "goal_created", title, goal_id=gid)
        return self.get_goal(gid)

    def get_goal(self, goal_id: int) -> dict[str, Any]:
        g = self._goal_dict(self._goal_row(goal_id))
        g["tasks"] = [self._task_dict(t) for t in self._q("SELECT * FROM tasks WHERE goal_id=? ORDER BY id", goal_id)]
        g["messages"] = [
            self._message_dict(m) for m in self._q("SELECT * FROM messages WHERE goal_id=? AND task_id IS NULL ORDER BY id", goal_id)
        ]
        return g

    def list_goals(self, status: str | None = None) -> list[dict[str, Any]]:
        rows = (
            self._q("SELECT * FROM goals WHERE status=? ORDER BY id", status)
            if status
            else self._q("SELECT * FROM goals ORDER BY id")
        )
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
            for t in self._q("SELECT id FROM tasks WHERE goal_id=? AND status NOT IN (?,?)", goal_id, TaskStatus.DONE, TaskStatus.CANCELLED):
                self._set_task(t["id"], status=TaskStatus.CANCELLED)
            self._set_goal_status(goal_id, GoalStatus.CANCELLED, actor)
        return self.get_goal(goal_id)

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
            self._require_status(t, _EDITABLE_STATUSES, "修改")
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
            self._set_task(
                task_id,
                title=new["title"], type=new["type"], description=new["description"],
                acceptance_criteria=json.dumps(new["acceptance_criteria"], ensure_ascii=False),
                depends_on=json.dumps(new["depends_on"]), max_rejects=new["max_rejects"],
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
            self._require_status(t, _EDITABLE_STATUSES, "重新指派")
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
            self._require_status(t, {TaskStatus.ESCALATED}, "重新激活")
            if reset_rejects:
                self._set_task(task_id, reject_count=0)
            self._activate(task_id, actor)
        return self.get_task(task_id)

    def cancel_task(self, actor: str, task_id: int, reason: str = "") -> dict[str, Any]:
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, set(TaskStatus) - TERMINAL_TASK_STATUSES, "取消")
            self._set_task(task_id, status=TaskStatus.CANCELLED)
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
        """确认任务正由 actor 执行中，返回任务。用于在改动工作区之前做权限检查。"""
        t = self._task_row(task_id)
        if t["status"] != TaskStatus.IN_PROGRESS or t["assignee"] != actor:
            raise BoardError(f"T{task_id} 不是你正在执行的任务（状态：{t['status']}，执行：{t['assignee'] or '无'}），请先 start_task")
        return self._task_dict(t)

    def return_for_rework(self, actor: str, task_id: int, reason: str) -> dict[str, Any]:
        """验收通过但合并时发生冲突：退回执行 agent 解决冲突，不计入打回次数。"""
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, {TaskStatus.DONE}, "退回处理冲突")
            if t["merged"]:
                raise BoardError(f"T{task_id} 已经合并，不能退回")
            self._set_task(task_id, status=TaskStatus.REJECTED, reviewer=None)
            self._log(actor, "task_returned", reason, goal_id=t["goal_id"], task_id=task_id)
            self._post_message(actor, f"[合并冲突，需要处理] {reason}", t["goal_id"], task_id, t["assignee"])
        return self.get_task(task_id)

    def mark_merged(self, actor: str, task_id: int) -> dict[str, Any]:
        with self.merging_task(task_id):
            t = self._task_row(task_id)
            self._set_task(task_id, merged=1)
            self._log(actor, "task_merged", goal_id=t["goal_id"], task_id=task_id)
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
        t["submissions"] = [
            {k: s[k] for k in ("id", "attempt", "summary", "created_by", "created_at")}
            for s in self._q("SELECT * FROM submissions WHERE task_id=? ORDER BY id", task_id)
        ]
        t["artifacts"] = [
            {k: a[k] for k in ("attempt", "submission_id", "kind", "value", "description", "created_by", "created_at")}
            for a in self._q("SELECT * FROM artifacts WHERE task_id=? ORDER BY id", task_id)
        ]
        t["reviews"] = [
            {
                "attempt": r["attempt"], "submission_id": r["submission_id"], "reviewer": r["reviewer"], "verdict": r["verdict"],
                "per_criterion": json.loads(r["per_criterion"]), "comments": r["comments"], "created_at": r["created_at"],
            }
            for r in self._q("SELECT * FROM reviews WHERE task_id=? ORDER BY id", task_id)
        ]
        t["messages"] = [self._message_dict(m) for m in self._q("SELECT * FROM messages WHERE task_id=? ORDER BY id", task_id)]
        return t

    # ------------------------------------------------------------------ 执行 agent

    def _worker_can_take(self, agent: sqlite3.Row, t: sqlite3.Row) -> bool:
        if t["assignee"] == agent["name"]:
            return True
        return t["assignee"] is None and t["type"] in json.loads(agent["types"])

    def start_task(self, actor: str, task_id: int) -> dict[str, Any]:
        with self._tx():
            a = self._agent_row(actor)
            t = self._task_row(task_id)
            if t["status"] == TaskStatus.BLOCKED:
                raise BoardError(f"T{task_id} 的依赖还没完成，暂时不能开始")
            self._require_status(t, {TaskStatus.ASSIGNED, TaskStatus.REJECTED}, "开始")
            if not self._worker_can_take(a, t):
                raise BoardError(f"T{task_id} 没有指派给你（指派给：{t['assignee'] or '类型池 ' + t['type']}）")
            self._set_task(task_id, status=TaskStatus.IN_PROGRESS, assignee=actor)
            self._log(actor, "task_started", f"第 {self.next_attempt(task_id)} 次尝试", goal_id=t["goal_id"], task_id=task_id)
        return self.get_task(task_id)

    def submit_task(self, actor: str, task_id: int, summary: str, artifacts: list[ArtifactIn] | None = None) -> dict[str, Any]:
        if not summary.strip():
            raise BoardError("提交时请写明做了什么、怎么验证")
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, {TaskStatus.IN_PROGRESS}, "提交验收")
            if t["assignee"] != actor:
                raise BoardError(f"T{task_id} 不是由你执行的")
            attempt = self.next_attempt(task_id)
            now = self._now()
            submission = self.conn.execute(
                "INSERT INTO submissions (task_id, attempt, summary, created_by, created_at) VALUES (?,?,?,?,?)",
                (task_id, attempt, summary, actor, now),
            )
            for art in artifacts or []:
                art = ArtifactIn.model_validate(art)
                self.conn.execute(
                    "INSERT INTO artifacts (task_id, attempt, submission_id, kind, value, description, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, attempt, submission.lastrowid, art.kind, art.value, art.description, actor, now),
                )
            self._set_task(task_id, status=TaskStatus.SUBMITTED, reviewer=None)
            self._log(actor, "task_submitted", f"第 {attempt} 次提交", goal_id=t["goal_id"], task_id=task_id)
        return self.get_task(task_id)

    # ------------------------------------------------------------------ 验收 agent

    def start_review(self, actor: str, task_id: int) -> dict[str, Any]:
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, {TaskStatus.SUBMITTED}, "开始验收")
            if t["assignee"] == actor:
                raise BoardError("不能验收自己执行的任务")
            self._set_task(task_id, status=TaskStatus.REVIEWING, reviewer=actor)
            self._log(actor, "review_started", goal_id=t["goal_id"], task_id=task_id)
        return self.get_task(task_id)

    def submit_review(
        self,
        actor: str,
        task_id: int,
        verdict: Verdict | str,
        per_criterion: list[CriterionResult] | None = None,
        comments: str = "",
    ) -> dict[str, Any]:
        verdict = Verdict(verdict)
        results = [CriterionResult.model_validate(c) for c in (per_criterion or [])]
        with self._tx():
            t = self._task_row(task_id)
            self._require_status(t, {TaskStatus.REVIEWING}, "提交验收结果")
            if t["reviewer"] != actor:
                raise BoardError(f"T{task_id} 正在由 {t['reviewer']} 验收，不是你")
            criteria = json.loads(t["acceptance_criteria"])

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

            submission = self._q1("SELECT id, attempt FROM submissions WHERE task_id=? ORDER BY id DESC LIMIT 1", task_id)
            if submission is None:
                raise BoardError(f"T{task_id} 没有可验收的提交记录")
            attempt = submission["attempt"]
            self.conn.execute(
                "INSERT INTO reviews (task_id, attempt, submission_id, reviewer, verdict, per_criterion, comments, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (task_id, attempt, submission["id"], actor, verdict,
                 json.dumps([r.model_dump() for r in results], ensure_ascii=False), comments, self._now()),
            )

            gid = t["goal_id"]
            if verdict == Verdict.PASS:
                self._set_task(task_id, status=TaskStatus.DONE)
                self._log(actor, "task_done", goal_id=gid, task_id=task_id)
                self._refresh_blocked(gid, actor)
                self._check_goal_complete(gid, actor)
            elif verdict == Verdict.REJECT:
                count = t["reject_count"] + 1
                if count >= t["max_rejects"]:
                    reason = f"已被打回 {count} 次，达到上限 {t['max_rejects']}"
                    self._set_task(task_id, status=TaskStatus.ESCALATED, reject_count=count, escalation_reason=reason)
                    self._log(actor, "task_escalated", reason, goal_id=gid, task_id=task_id)
                else:
                    self._set_task(task_id, status=TaskStatus.REJECTED, reject_count=count)
                    self._log(actor, "task_rejected", f"第 {count} 次打回", goal_id=gid, task_id=task_id)
            else:
                reason = f"验收标准无法检查：{comments}"
                self._set_task(task_id, status=TaskStatus.ESCALATED, escalation_reason=reason)
                self._log(actor, "task_escalated", reason, goal_id=gid, task_id=task_id)
        return self.get_task(task_id)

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
                relevant = True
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
        unfinished：agent 自己做到一半的任务（执行中 / 验收中），一轮结束后还剩着说明没做完。
        """
        a = self._agent_row(name)
        box, _ = self._work_items(a)
        msgs = self._new_messages_for(a, mark_read=False)
        role = Role(a["role"])
        keys: list[str] = [f"msg:{m['id']}" for m in msgs]
        unfinished: list[int] = []
        if role == Role.WORKER:
            for t in box["my_tasks"]:
                keys.append(f"task:{t['id']}:{t['status']}:{t['reject_count']}")
                if t["status"] == TaskStatus.IN_PROGRESS:
                    unfinished.append(t["id"])
        elif role == Role.REVIEWER:
            for t in box["review_queue"]:
                attempt = len(self._q("SELECT 1 FROM submissions WHERE task_id=?", t["id"]))
                keys.append(f"review:{t['id']}:{attempt}")
                if t["status"] == TaskStatus.REVIEWING:
                    unfinished.append(t["id"])
        else:
            keys += [f"plan:{g['id']}:{g['status']}:{g['updated_at']}" for g in box["goals_needing_plan"]]
            keys += [f"escalated:{t['id']}:{t['updated_at']}" for t in box["escalated_tasks"]]
            keys += [f"merge:{t['id']}:{t['updated_at']}" for t in box["done_unmerged"]]
            keys += [f"assign:{t['id']}:{t['assignee']}:{t['updated_at']}" for t in box["needs_assignment"]]
            unfinished = [t["id"] for t in box["done_unmerged"]]
        return {"agent": name, "role": role.value, "keys": sorted(keys), "unfinished": unfinished}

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
            rows = self._q(
                "SELECT * FROM tasks WHERE (status=? AND (assignee IS NULL OR assignee!=?)) OR (status=? AND reviewer=?) ORDER BY id",
                TaskStatus.SUBMITTED, name, TaskStatus.REVIEWING, name,
            )
            box["review_queue"] = [self._task_dict(r) for r in rows]
            actionable = bool(rows)
        else:
            box["goals_needing_plan"] = [
                self._goal_dict(g)
                for g in self._q("SELECT * FROM goals WHERE status IN (?,?) ORDER BY id", GoalStatus.OPEN, GoalStatus.ACTIVE)
                if g["status"] == GoalStatus.OPEN
                or not self._q1("SELECT 1 FROM tasks WHERE goal_id=? AND status NOT IN (?,?)", g["id"], TaskStatus.DONE, TaskStatus.CANCELLED)
            ]
            box["escalated_tasks"] = [self._task_dict(r) for r in self._q("SELECT * FROM tasks WHERE status=? ORDER BY id", TaskStatus.ESCALATED)]
            box["done_unmerged"] = [
                self._task_dict(r)
                for r in self._q(
                    "SELECT * FROM tasks WHERE status=? AND merged=0 AND goal_id IN (SELECT id FROM goals WHERE status!=?) "
                    "AND id IN (SELECT task_id FROM artifacts WHERE kind IN ('branch','worktree','commit')) ORDER BY id",
                    TaskStatus.DONE, GoalStatus.CANCELLED,
                )
            ]
            # 没人能接的任务：指派给离线 agent，或类型池里没有在线 agent
            online = {r["name"]: json.loads(r["types"]) for r in self._q("SELECT name, types FROM agents WHERE role=? AND online=1", Role.WORKER)}
            needs = []
            for r in self._q("SELECT * FROM tasks WHERE status IN (?,?) ORDER BY id", TaskStatus.ASSIGNED, TaskStatus.REJECTED):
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
