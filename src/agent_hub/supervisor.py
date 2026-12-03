"""守护进程：一条命令托管所有 agent。

不让 agent 一直开着空等（空等也在消耗 token），而是由守护进程盯着黑板：
某个 agent 有新的待办时，才用 `claude -p` 拉起一轮“单轮模式”的会话，处理完就退出。
agent 的状态都在黑板上，所以每轮都是全新会话也不影响工作。

规则：
- 有新事才拉起：用 Board.peek_work() 的待办指纹判断。一轮结束时还留着的事项记为“已看过”，
  不会反复拉起（例如主 agent 在等人决定）；事项变化或出现新事项时再拉起。
- 没做完续跑：正常退出但手上还有做到一半的任务，最多续跑 max_resume 轮，仍没做完就通知人。
- 异常重启：非 0 退出或超时，按指数退避重启；连续失败 max_failures 次就暂停该 agent 并通知人。
- 心跳：守护进程定期更新 agent 的在线状态和进程状态，看板据此显示。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .acp_agents import CLAUDE_ACP_PACKAGE, read_launch, uses_claude
from .compat import IS_WINDOWS, kill_tree, new_group_kwargs, pid_alive, request_stop, terminate_group
from .board import HUMAN, Board, BoardConfig, BoardError
from .models import Role
from .permissions import run_settings_path, settings_path, write_agent_settings, write_run_settings
from .submissions import SubmissionStore
from .workspace import Workspace, worker_root

PIDFILE = "supervisor.pid"
STOPFILE = "supervisor.stop"  # agent-hub down 写入的停止请求：不依赖 POSIX 信号，Windows 上也能让守护进程正常收尾
LOG_DIR = "logs"
KEEP_LOGS = 50

# Claude 订阅的用量上限，例如：You've hit your 5-hour limit · resets 2:30am (Asia/Tokyo)
LIMIT_RE = re.compile(r"hit your [^\n]*?limit", re.IGNORECASE)
RESET_RE = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:\(([^)]+)\))?", re.IGNORECASE)
LIMIT_FALLBACK_S = 1800  # 读不出重置时间时，等 30 分钟再试


# ACP 运行器写进日志的用量上限标记（见 acp_runner.USAGE_LIMIT_MARK），resets_at 是 Unix 时间戳
ACP_LIMIT_RE = re.compile(r"# agent-hub: usage-limit resets_at=(\d*)")
AUTH_REQUIRED_MARK = "# agent-hub: auth-required"  # 与 acp_runner.AUTH_REQUIRED_MARK 一致
AUTH_RETRY_S = 300  # 未登录时每 5 分钟重试一次


def usage_limit_delay(text: str, now: datetime | None = None) -> float | None:
    """如果输出里是“用量已达上限”，返回距离重置还要等多少秒（多留 1 分钟）；否则返回 None。"""
    acp = ACP_LIMIT_RE.search(text)
    if acp:
        if not acp.group(1):
            return LIMIT_FALLBACK_S
        current = (now or datetime.now().astimezone()).timestamp()
        return max(int(acp.group(1)) - current, 0) + 60
    if not LIMIT_RE.search(text):
        return None
    m = RESET_RE.search(text)
    if not m:
        return LIMIT_FALLBACK_S
    hour, minute, ampm, tz_name = int(m.group(1)) % 12, int(m.group(2) or 0), m.group(3).lower(), m.group(4)
    if ampm == "pm":
        hour += 12
    try:
        tz = ZoneInfo(tz_name) if tz_name else None
    except (ZoneInfoNotFoundError, ValueError):
        tz = None
    if now is None:
        now = datetime.now().astimezone()
    elif now.tzinfo is None:
        now = now.astimezone()
    if tz is not None:
        now = now.astimezone(tz)  # 按提示里的时区理解“2:30am”
    reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return (reset - now).total_seconds() + 60

CYCLE_PROMPT = (
    "你被 agent-hub 守护进程拉起来处理一轮工作（单轮模式）。按照你的角色说明，"
    "调用 check_inbox 查看待办并逐项处理完；处理完再调用一次 check_inbox，has_work 为 false 就结束本轮。"
    "不要调用 wait_for_work，也不要为了等待而停留。Communicate in Chinese."
)
REVIEW_PROMPT = (
    "你被 agent-hub 守护进程拉起来验收一个固定版本（本次会话只绑定这一个提交）。"
    "先调用 get_review_assignment 查看要求、提交说明、快照副本和输出目录，按角色说明逐条检查，"
    "然后调用一次 submit_review 并结束本次会话。Communicate in Chinese."
)


# Claude Code 的 ACP 适配器（agentclientprotocol/claude-agent-acp）。版本锁定（见 acp_agents），升级前要在演示项目里实测。
DEFAULT_ACP_AGENT = ["npx", "-y", CLAUDE_ACP_PACKAGE]
LAUNCHERS = ("acp", "claude")


def _env_acp_agent() -> list[str]:
    value = os.environ.get("AGENT_HUB_ACP_AGENT", "").strip()
    return shlex.split(value) if value else list(DEFAULT_ACP_AGENT)


@dataclass
class SupervisorConfig:
    poll_interval: float = 3.0
    run_timeout: float = 1800.0
    max_resume: int = 2
    backoff_base: float = 10.0
    backoff_max: float = 300.0
    max_failures: int = 5
    claude_cmd: str = field(default_factory=lambda: os.environ.get("AGENT_HUB_CLAUDE", "claude"))
    # acp：通过 ACP 适配器驱动 agent（默认）；claude：直接运行 `claude -p`（v0.1.0 的方式，作为退路保留）
    launcher: str = field(default_factory=lambda: os.environ.get("AGENT_HUB_LAUNCHER", "acp"))
    acp_agent: list[str] = field(default_factory=_env_acp_agent)

    def __post_init__(self) -> None:
        if self.launcher not in LAUNCHERS:
            raise BoardError(f"AGENT_HUB_LAUNCHER 只能是 {' / '.join(LAUNCHERS)}，收到：{self.launcher}")


@dataclass
class Slot:
    """一个被托管 agent 的内存状态。"""

    name: str
    role: Role
    mcp_config: dict[str, Any]
    proc: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None
    started_at: float = 0.0
    keys_at_start: set[str] = field(default_factory=set)
    seen_keys: set[str] = field(default_factory=set)
    resume_count: int = 0
    stall_notified: bool = False
    failures: int = 0
    next_allowed: float = 0.0
    paused: bool = False
    run_count: int = 0
    last_exit_ok: bool = True
    limit_notified: bool = False
    auth_notified: bool = False
    launch: dict[str, Any] | None = None  # .agent-hub/launch/<名字>.json；None 表示默认的 Claude Code
    run: dict[str, Any] | None = None  # reviewer 当前绑定的验收运行（领取结果）


def read_agent_config(hub_dir: Path, name: str) -> tuple[Role, list[str], str, dict[str, Any]]:
    """从 .agent-hub/mcp/<名字>.json 读出角色、类型、描述和 MCP 配置。"""
    cfg = json.loads((hub_dir / "mcp" / f"{name}.json").read_text(encoding="utf-8"))
    args = cfg["mcpServers"]["agent-hub"]["args"]

    def opt(flag: str) -> str:
        return args[args.index(flag) + 1] if flag in args else ""

    types = [t for t in opt("--types").split(",") if t]
    return Role(opt("--role")), types, opt("--description"), cfg


def configured_names(hub_dir: Path) -> list[str]:
    return sorted(p.stem for p in (hub_dir / "mcp").glob("*.json"))


_pid_alive = pid_alive  # 跨平台：Windows 上不能用 os.kill(pid, 0) 检查（见 compat）


def recover_review_runs(board: Board, hub_dir: Path, reviewers: list[str]) -> list[int]:
    """启动自查：确认旧进程已退出，再撤销其遗留的验收领取。

    先检查全部运行，发现仍存活的进程就停止启动，不杀进程、不覆盖运行状态。
    升级前的运行没有 owner_pid / process_pid，兼容读取旧的 agent_runtime.pid；
    没有留下任何进程信息的旧手动会话，仍要求升级前先停止。
    """
    recovered: list[dict[str, Any]] = []
    store = SubmissionStore(hub_dir)
    with board._tx():
        runtime = board.list_runtime()
        pending = [run for name in reviewers for run in board.running_review_runs(name)]
        for run in pending:
            pids = {run.get("owner_pid"), run.get("process_pid")}
            if not any(pids):
                pids.add(runtime.get(run["reviewer"], {}).get("pid"))
            # 排除自己：容器重启后 pid 可能被复用，旧记录里的 pid 恰好等于当前进程时不能当成旧进程存活
            alive = sorted(pid for pid in pids if pid and pid != os.getpid() and _pid_alive(pid))
            if alive:
                raise BoardError(
                    f"启动自查：{run['reviewer']} 的验收 R{run['id']} 仍有关联进程存活（pid {alive}）。"
                    "请先停止旧会话，再重新启动；没有撤销领取或派发重复验收。"
                )
        for run in pending:
            board.abandon_run(run["id"], "启动自查：上次运行未结束，未发现存活的已记录关联进程")
            recovered.append(run)
    for run in recovered:
        store.write_review_index(run["reviewer"], board.get_submission(run["submission_id"]),
                                 board.get_run(run["id"]), None)
        run_settings_path(hub_dir, run["reviewer"], run["id"]).unlink(missing_ok=True)
    if recovered:
        board.post_message(
            "supervisor", "启动自查已恢复中断的验收：" + ", ".join(f"R{r['id']}（S{r['submission_id']}）" for r in recovered)
            + "。有效提交重新排队，已取消或被替代的版本不再派发。", recipient=HUMAN,
        )
    return [run["id"] for run in recovered]


class Supervisor:
    def __init__(
        self,
        hub_dir: Path,
        names: list[str] | None = None,
        config: SupervisorConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hub_dir = hub_dir.resolve()
        self.root = self.hub_dir.parent
        self.config = config or SupervisorConfig()
        self.clock = clock
        self.board = Board(self.hub_dir / "board.db", BoardConfig.from_env())
        names = names or configured_names(self.hub_dir)
        if not names:
            raise BoardError("没有可托管的 agent，请先运行 agent-hub init 或 agent-hub add-agent")
        self.slots: dict[str, Slot] = {}
        for name in names:
            if not (self.hub_dir / "mcp" / f"{name}.json").exists():
                raise BoardError(f"没有名为 {name} 的 agent")
            role, types, desc, cfg = read_agent_config(self.hub_dir, name)
            self.board.register_agent(name, role, types, desc)  # 还没启动过的 agent 也能被查询待办
            self.slots[name] = Slot(name, role, cfg, launch=read_launch(self.hub_dir, name))
        self.ws = Workspace(self.root)
        self.store = SubmissionStore(self.hub_dir)
        self._stop = threading.Event()

    # ------------------------------------------------------------------ 拉起与回收

    def unsandboxed(self) -> list[str]:
        """接入时明确同意以无沙箱方式运行的 agent。"""
        return [s.name for s in self.slots.values() if not uses_claude(s.launch) and not s.launch.get("sandbox")]

    def generic_command(self, launch: dict[str, Any], mcp: dict[str, Any], prompt: str, cwd: Path) -> list[str]:
        """非 Claude Code 的 ACP agent：没有 agent-hub 能配置的沙箱，需要授权的操作仍由运行器一律拒绝。"""
        spec = {
            "agent": {"command": launch["command"], "env": launch.get("env", {})},
            "cwd": str(cwd),
            "prompt": prompt,
            "mcp": {"name": "agent-hub", "command": mcp["command"], "args": mcp["args"], "env": mcp.get("env", {})},
            "session_meta": {},
        }
        return [sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec, ensure_ascii=False)]

    def acp_command(self, mcp: dict[str, Any], prompt: str, settings: Path, cwd: Path) -> list[str]:
        """通过 ACP 运行一轮的命令：agent_hub.acp_runner 作为客户端驱动 claude-agent-acp。

        安全配置原样交给 Claude Code：settings 文件里的沙箱和权限白名单照常生效。
        不允许跳过权限确认；会话固定在 default 模式，需要授权的操作由运行器一律拒绝，效果等同 dontAsk。
        """
        claude = shutil.which(self.config.claude_cmd) or self.config.claude_cmd
        spec = {
            "agent": {"command": self.config.acp_agent, "env": {"CLAUDE_CODE_EXECUTABLE": claude}},
            "cwd": str(cwd),
            "prompt": prompt,
            "mcp": {"name": "agent-hub", "command": mcp["command"], "args": mcp["args"], "env": mcp.get("env", {})},
            "session_meta": {"claudeCode": {"options": {
                "settings": str(settings),
                "allowDangerouslySkipPermissions": False,
                "extraArgs": {"strict-mcp-config": None},
            }}},
            "require_mode": "default",
        }
        return [sys.executable, "-m", "agent_hub.acp_runner", "--spec", json.dumps(spec, ensure_ascii=False)]

    def agent_cwd(self, slot: Slot, run: dict[str, Any] | None = None) -> Path:
        if run is not None:
            return Path(run["run_dir"])  # 运行目录在领取后、启动前已经建好
        return worker_root(self.root, slot.name) if slot.role == Role.WORKER else self.root

    def command(self, slot: Slot, run: dict[str, Any] | None = None) -> list[str]:
        cwd = self.agent_cwd(slot, run)
        cfg = json.loads(json.dumps(slot.mcp_config))
        args = cfg["mcpServers"]["agent-hub"]["args"]
        types = self.board.get_agent(slot.name)["types"]
        if "--types" in args:
            args[args.index("--types") + 1] = ",".join(types)
        elif types:
            args += ["--types", ",".join(types)]
        if run is not None:  # reviewer：会话绑定一次验收运行，配置按运行单独生成
            args += ["--mode", "review", "--run-id", str(run["run_id"]), "--run-token", run["token"]]
            prompt, settings = REVIEW_PROMPT, run_settings_path(self.hub_dir, slot.name, run["run_id"])
        else:
            args += ["--mode", "cycle"]
            prompt, settings = CYCLE_PROMPT, settings_path(self.hub_dir, slot.name)
        if not uses_claude(slot.launch):
            return self.generic_command(slot.launch, cfg["mcpServers"]["agent-hub"], prompt, cwd)
        if self.config.launcher == "acp":
            return self.acp_command(cfg["mcpServers"]["agent-hub"], prompt, settings, cwd)
        return [
            self.config.claude_cmd, "-p", prompt,
            "--settings", str(settings),
            "--permission-mode", "dontAsk",
            "--mcp-config", json.dumps(cfg, ensure_ascii=False),
            "--strict-mcp-config",
            "--output-format", "text",
        ]

    def _launch(self, slot: Slot, keys: set[str], reason: str, now: float, run: dict[str, Any] | None = None) -> None:
        log_dir = self.hub_dir / LOG_DIR / slot.name
        slot.run_count += 1
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slot.log_path = log_dir / f"{stamp}-{slot.run_count:04d}.log"
        log_dir.mkdir(parents=True, exist_ok=True)
        cwd = self.agent_cwd(slot, run)
        if run is None:
            cwd.mkdir(parents=True, exist_ok=True)
            write_agent_settings(self.hub_dir, slot.name, slot.role)
        with slot.log_path.open("wb") as log:
            log.write(f"# agent-hub: 拉起 {slot.name}（{reason}）\n".encode())
            log.flush()
            try:
                slot.proc = subprocess.Popen(
                    self.command(slot, run), cwd=cwd, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, **new_group_kwargs(),
                )
                if run is not None:
                    self.board.set_run_process(run["run_id"], slot.proc.pid)
            except OSError as e:
                log.write(f"# agent-hub: 启动失败：{e}\n".encode())
                raise
        slot.started_at = now
        slot.keys_at_start = keys
        self.board.set_runtime(
            slot.name, state="running", pid=slot.proc.pid, run_count=slot.run_count,
            last_started_at=self.board._now(), last_log=str(slot.log_path), detail=reason,
        )

    def _terminate(self, slot: Slot, grace: float = 10.0) -> None:
        if slot.proc is None or slot.proc.poll() is not None:
            return
        # 非 Claude agent 始终走 ACP；全局 launcher 只决定 Claude Code 的启动方式。
        acp = not uses_claude(slot.launch) or self.config.launcher == "acp"
        try:
            if acp:
                # 先只通知运行器，让它发送 session/cancel；此时 agent 必须仍然存活。
                request_stop(slot.proc)
            else:
                terminate_group(slot.proc)
            slot.proc.wait(timeout=grace)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        else:
            if not acp:
                return
        # ACP 运行器已结束或宽限期已到，再清理本轮进程组，避免遗留适配器或工具子进程。
        kill_tree(slot.proc)
        slot.proc.wait()

    @staticmethod
    def _log_tail(slot: Slot, size: int = 4096) -> str:
        if slot.log_path is None or not slot.log_path.exists():
            return ""
        with slot.log_path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read().decode("utf-8", errors="replace")

    def _notify_human(self, content: str) -> None:
        self.board.post_message("supervisor", content, recipient=HUMAN)

    def _finish(self, slot: Slot, code: int, now: float, timed_out: bool = False, launch_error: str | None = None) -> None:
        slot.proc = None
        no_result = self._close_run(slot, code, timed_out, launch_error)
        ok = code == 0 and not timed_out and not no_result
        slot.last_exit_ok = ok
        fields: dict[str, Any] = {
            "pid": None, "last_exit_code": code, "last_finished_at": self.board._now(),
            "run_count": slot.run_count, "last_log": str(slot.log_path) if slot.log_path else None,
        }
        if ok:
            slot.failures = 0
            slot.limit_notified = False
            slot.auth_notified = False
            slot.seen_keys |= slot.keys_at_start  # 这一轮看到的事项都算处理过了
            self.board.set_runtime(slot.name, state="idle", failures=0, detail="等待新的工作", **fields)
            return
        tail = "" if timed_out or launch_error else self._log_tail(slot)
        if AUTH_REQUIRED_MARK in tail:
            # 未登录或登录失效也不是 agent 的问题：不计入失败次数，定时再试，登录后自动继续
            slot.next_allowed = now + AUTH_RETRY_S
            self.board.set_runtime(slot.name, state="auth_required",
                                   detail=f"agent 未登录或登录已失效，登录后会自动继续（每 {AUTH_RETRY_S // 60} 分钟重试）",
                                   **fields)
            if not slot.auth_notified:
                slot.auth_notified = True
                self._notify_human(
                    f"{slot.name} 的 agent 未登录或登录已失效。请在运行 agent-hub 的机器上登录（例如运行 claude 后执行 /login），"
                    f"守护进程每 {AUTH_RETRY_S // 60} 分钟重试一次，登录后会自动继续。日志：{slot.log_path}"
                )
            return
        delay = usage_limit_delay(tail) if tail else None
        if delay is not None:
            # 用量上限不是 agent 的问题：不计入失败次数，等到重置时间再拉起
            slot.next_allowed = now + delay
            resume_at = (datetime.now() + timedelta(seconds=delay)).strftime("%m-%d %H:%M")
            self.board.set_runtime(slot.name, state="rate_limited",
                                   detail=f"Claude 用量已达上限，约 {resume_at} 恢复后再拉起", **fields)
            if not slot.limit_notified:
                slot.limit_notified = True
                self._notify_human(f"{slot.name} 遇到 Claude 用量上限，守护进程会在约 {resume_at} 恢复后自动继续，不需要处理。")
            return
        slot.failures += 1
        why = (f"启动失败：{launch_error}" if launch_error else
               f"运行超过 {int(self.config.run_timeout)} 秒被终止" if timed_out else
               "运行结束但没有提交验收结果" if no_result and code == 0 else f"异常退出（退出码 {code}）")
        if slot.failures >= self.config.max_failures:
            slot.paused = True
            self.board.set_runtime(slot.name, state="failed", failures=slot.failures,
                                   detail=f"连续失败 {slot.failures} 次，已暂停：{why}", **fields)
            self._notify_human(
                f"{slot.name} 连续失败 {slot.failures} 次（最近一次：{why}），守护进程已暂停拉起它。"
                f"请查看日志 {slot.log_path}，处理后重启 agent-hub up。"
            )
            return
        delay = min(self.config.backoff_base * 2 ** (slot.failures - 1), self.config.backoff_max)
        slot.next_allowed = now + delay
        self.board.set_runtime(slot.name, state="backoff", failures=slot.failures,
                               detail=f"{why}，{int(delay)} 秒后重试", **fields)

    # ------------------------------------------------------------------ 主循环

    def tick(self, now: float | None = None) -> None:
        """检查一遍所有 agent：回收结束的进程，按需拉起新的一轮。"""
        now = self.clock() if now is None else now
        for slot in self.slots.values():
            self.board.touch(slot.name)  # 被托管期间保持在线，避免空闲时被判离线、收回任务
            if slot.proc is not None:
                code = slot.proc.poll()
                if code is None:
                    if now - slot.started_at > self.config.run_timeout:
                        self._terminate(slot)
                        self._finish(slot, slot.proc.returncode if slot.proc else -1, now, timed_out=True)
                    else:
                        self.board.set_runtime(slot.name)  # 只刷新心跳
                    continue
                self._finish(slot, code, now)
            if slot.paused:
                self.board.set_runtime(slot.name)
                continue
            if now < slot.next_allowed:
                self.board.set_runtime(slot.name)
                continue
            try:
                if slot.role == Role.REVIEWER:
                    self._dispatch_review(slot, now)
                else:
                    self._maybe_launch(slot, now)
            except (OSError, BoardError) as e:
                # 找不到可执行文件、准备运行目录失败等也属于该 agent 的失败，不终止其他 agent。
                self._finish(slot, -1, now, launch_error=str(e))

    def _dispatch_review(self, slot: Slot, now: float) -> None:
        """reviewer：先领取一条等待中的提交，建好运行目录、生成本次运行的配置，再启动会话。"""
        claim = self.board.claim_submission(slot.name)
        if claim is None:
            self.board.set_runtime(slot.name, state="idle", detail="等待新的提交")
            return
        slot.run = claim
        sub = claim["submission"]
        paths = self.store.prepare_run(self.ws, slot.name, claim)
        claim["run_dir"] = str(paths["run_dir"])
        self.board.set_run_dir(claim["run_id"], claim["run_dir"])
        write_run_settings(self.hub_dir, slot.name, claim["run_id"], paths["run_dir"])
        self._launch(slot, set(), f"验收 S{sub['id']}（T{sub['task_id']}，运行 R{claim['run_id']}）", now, run=claim)

    def _close_run(self, slot: Slot, code: int, timed_out: bool, launch_error: str | None) -> bool:
        """reviewer 的一次运行结束：没有提交结果就撤销领取、把提交退回队列。返回是否“没有结果”。"""
        run, slot.run = slot.run, None
        if run is None:
            return False
        run_id = run["run_id"]
        no_result = False
        try:
            if self.board.get_run(run_id)["status"] == "running":
                why = (f"启动失败：{launch_error}" if launch_error else "运行超时" if timed_out else
                       f"会话结束（退出码 {code}）但没有提交验收结果")
                self.board.abandon_run(run_id, why)
                no_result = True
                self.store.write_review_index(slot.name, self.board.get_submission(run["submission"]["id"]),
                                              self.board.get_run(run_id), None)
        finally:
            run_settings_path(self.hub_dir, slot.name, run_id).unlink(missing_ok=True)
        return no_result

    def _maybe_launch(self, slot: Slot, now: float) -> None:
        peek = self.board.peek_work(slot.name)
        keys = set(peek["keys"])
        new = keys - slot.seen_keys
        slot.seen_keys &= keys  # 消失的事项不再记着，之后同样的事项再出现会被当成新的
        if new or not slot.last_exit_ok:
            slot.resume_count = 0
            slot.stall_notified = False
            reason = f"有 {len(new)} 项新的待办" if new else "上一轮异常，重试"
            self._launch(slot, keys, reason, now)
            return
        if peek["unfinished"]:
            if slot.resume_count < self.config.max_resume:
                slot.resume_count += 1
                ids = ", ".join(f"T{i}" for i in peek["unfinished"])
                self._launch(slot, keys, f"{ids} 还没做完，续跑第 {slot.resume_count} 轮", now)
                return
            if not slot.stall_notified:
                slot.stall_notified = True
                ids = ", ".join(f"T{i}" for i in peek["unfinished"])
                self._notify_human(
                    f"{slot.name} 手上的 {ids} 连续 {self.config.max_resume + 1} 轮都没做完，守护进程不再自动续跑。"
                    f"请查看日志 {slot.log_path}；有新的待办或留言时会再拉起它。"
                )
        self.board.set_runtime(slot.name, state="idle", detail="等待新的工作")

    def run_forever(self) -> None:
        pidfile = self.hub_dir / PIDFILE
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text().strip())
            except ValueError:
                pid = 0
            if pid and pid != os.getpid() and _pid_alive(pid):
                raise BoardError(f"已经有守护进程在运行（pid {pid}）。用 agent-hub down 停止它")
        reviewers = [slot.name for slot in self.slots.values() if slot.role == Role.REVIEWER]
        restored = recover_review_runs(self.board, self.hub_dir, reviewers)
        print(f"启动自查完成：恢复 {len(restored)} 个中断的验收运行。")
        bare = self.unsandboxed()
        if bare:
            warning = (f"注意：{', '.join(bare)} 以无沙箱方式运行（接入时已明确同意）。agent-hub 无法限制它们能写哪些文件、"
                       "能否联网，只会拒绝它们请求授权的操作。")
            print(warning)
            self._notify_human(warning)
        pidfile.write_text(str(os.getpid()))
        stopfile = self.hub_dir / STOPFILE
        stopfile.unlink(missing_ok=True)  # 上一次留下的停止请求不算数
        try:
            for slot in self.slots.values():  # 清掉上一次守护进程留下的计数
                self.board.set_runtime(slot.name, state="idle", pid=None, run_count=0, failures=0,
                                       detail="已托管，等待工作")
            while not self._stop.is_set():
                if stopfile.exists():
                    stopfile.unlink(missing_ok=True)
                    break
                self.tick()
                self._stop.wait(self.config.poll_interval)
        finally:
            self.shutdown()
            if pidfile.exists() and pidfile.read_text().strip() == str(os.getpid()):
                pidfile.unlink()

    def stop(self) -> None:
        self._stop.set()

    def shutdown(self) -> None:
        for slot in self.slots.values():
            self._terminate(slot)
            slot.proc = None
            if slot.run is not None:
                self._close_run(slot, -1, False, "守护进程停止")
            self.board.set_runtime(slot.name, state="stopped", pid=None, detail="守护进程已停止")
        self._prune_logs()

    def _prune_logs(self) -> None:
        for slot in self.slots.values():
            logs = sorted((self.hub_dir / LOG_DIR / slot.name).glob("*.log"))
            for old in logs[:-KEEP_LOGS]:
                old.unlink(missing_ok=True)


def stop_running(hub_dir: Path, timeout: float = 30.0) -> int | None:
    """请求正在运行的守护进程停止，等它退出。返回 pid；没有在运行则返回 None。

    写入停止请求文件（各平台通用，守护进程每一轮检查）；POSIX 上再发 SIGTERM 让它立刻醒来。
    """
    pidfile = hub_dir / PIDFILE
    if not pidfile.exists():
        return None
    pid = int(pidfile.read_text().strip() or 0)
    if not pid or not _pid_alive(pid):
        pidfile.unlink(missing_ok=True)
        return None
    (hub_dir / STOPFILE).write_text(str(pid))
    if not IS_WINDOWS:
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.3)
    return pid
