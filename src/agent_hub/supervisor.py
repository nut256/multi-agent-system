"""守护进程：一条命令托管所有 agent。

不让 agent 一直开着空等（空等也在消耗 token），而是由守护进程盯着黑板：
某个 agent 有新的待办时，才按它的启动配置（经 ACP）拉起一轮“单轮模式”的会话，处理完就退出。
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
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .acp_agents import LaunchMissing, launch_path, migrate_legacy_launches, read_launch
from .adapters import Adapter, adapter_for
from .compat import IS_WINDOWS, kill_tree, new_group_kwargs, pid_alive, request_stop, safe_python_env
from .board import HUMAN, Board, BoardConfig, BoardError
from .models import Role
from .runtime import AgentRuntime
from .submissions import SubmissionStore
from .workspace import Workspace, worker_root

PIDFILE = "supervisor.pid"
STOPFILE = "supervisor.stop"  # agent-hub down 写入的停止请求：不依赖 POSIX 信号，Windows 上也能让守护进程正常收尾
LOG_DIR = "logs"
KEEP_LOGS = 50

LIMIT_FALLBACK_S = 1800  # 读不出重置时间时，等 30 分钟再试


# ACP 运行器写进日志的用量上限标记（见 acp_runner.USAGE_LIMIT_MARK），resets_at 是 Unix 时间戳
ACP_LIMIT_RE = re.compile(r"# agent-hub: usage-limit resets_at=(\d*)")
AUTH_REQUIRED_MARK = "# agent-hub: auth-required"  # 与 acp_runner.AUTH_REQUIRED_MARK 一致
AUTH_RETRY_S = 300  # 未登录时每 5 分钟重试一次


def usage_limit_delay(text: str, now: datetime | None = None, *, adapter: Adapter | None = None) -> float | None:
    """如果这一轮因为用量上限结束，返回距离重置还要等多少秒（多留 1 分钟）；否则返回 None。

    先看 ACP 运行器写下的标记（来自 agent 的结构化额度信息）；只在输出文字里给出额度的 agent，由它的适配器识别。
    """
    acp = ACP_LIMIT_RE.search(text)
    if acp:
        if not acp.group(1):
            return LIMIT_FALLBACK_S
        current = (now or datetime.now().astimezone()).timestamp()
        return max(int(acp.group(1)) - current, 0) + 60
    return adapter.limit_from_text(text, now) if adapter is not None else None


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


@dataclass
class SupervisorConfig:
    poll_interval: float = 3.0
    run_timeout: float = 1800.0
    max_resume: int = 2
    backoff_base: float = 10.0
    backoff_max: float = 300.0
    max_failures: int = 5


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
    launch: dict[str, Any] = field(default_factory=dict)  # .agent-hub/launch/<名字>.json
    result_path: Path | None = None  # 本轮的结构化结果（运行器写入，结束后记进黑板）
    started_iso: str | None = None
    task_at_start: int | None = None  # 这一轮只涉及一个任务时记下（用量按任务汇总）
    quota_notified: bool = False
    stuck: str | None = None  # 超时后没能结束的进程：原因。旧进程退出前不收尾、不启动新一轮（#44 评审）
    stuck_pid: int | None = None  # 上一次守护进程留下、仍在运行的进程（没有句柄，只能按 pid 查）。退出前不调度
    run: dict[str, Any] | None = None  # reviewer 当前绑定的验收运行（领取结果）
    identity: tuple[str, str] = ("", "")  # 黑板上的实例 ID 和角色：同名实例被删掉重建时会变（#41 评审）
    blocked: bool = False  # 接入时检查出无法启动（命令不存在、缺沙箱依赖等）而暂停
    files_stamp: tuple[tuple[int, bytes], ...] = ()  # MCP 配置和启动配置：被暂停的实例改过配置就重新检查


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
        _cleanup_run(hub_dir, run["reviewer"], run["id"])
    if recovered:
        board.post_message(
            "supervisor", "启动自查已恢复中断的验收：" + ", ".join(f"R{r['id']}（S{r['submission_id']}）" for r in recovered)
            + "。有效提交重新排队，已取消或被替代的版本不再派发。", recipient=HUMAN,
        )
    return [run["id"] for run in recovered]


def _cleanup_run(hub_dir: Path, name: str, run_id: int) -> None:
    """一次验收运行结束后，清理按运行生成的沙箱配置和适配器的文件。"""
    from .sandbox import remove_run_settings

    remove_run_settings(hub_dir, name, run_id)
    try:
        adapter_for(read_launch(hub_dir, name)).cleanup_run(hub_dir, name, run_id)
    except LaunchMissing:
        pass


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
        self.migrated = migrate_legacy_launches(self.hub_dir)
        self.board = Board(self.hub_dir / "board.db", BoardConfig.from_env())
        # 没有指定名字时托管全部实例，并跟随配置变化：引导界面或 agent 管理页接入、移除的实例自动增减（#30 第 5 步）
        self.follow_config = not names
        names = names or configured_names(self.hub_dir)
        self.slots: dict[str, Slot] = {}
        for name in names:
            if not (self.hub_dir / "mcp" / f"{name}.json").exists():
                raise BoardError(f"没有名为 {name} 的 agent")
            self.slots[name] = self._make_slot(name)
        self.ws = Workspace(self.root)
        self.store = SubmissionStore(self.hub_dir)
        self._stop = threading.Event()

    def _make_slot(self, name: str) -> Slot:
        stamp = self._files_stamp(name)
        role, types, desc, cfg = read_agent_config(self.hub_dir, name)
        self.board.register_agent(name, role, types, desc)  # 还没启动过的 agent 也能被查询待办
        try:
            launch = read_launch(self.hub_dir, name)
        except LaunchMissing as e:
            raise BoardError(str(e)) from None
        return Slot(name, role, cfg, launch=launch, identity=self._identity(name), files_stamp=stamp)

    def _identity(self, name: str) -> tuple[str, str]:
        agent = self.board.get_agent(name)
        return agent["instance_id"], agent["role"]

    def _files_stamp(self, name: str) -> tuple[tuple[int, bytes], ...]:
        """MCP 配置和启动配置的修改时间和内容。只看修改时间不够：有的文件系统时间精度很粗，连续两次写入可能相同。"""
        def stamp(path: Path) -> tuple[int, bytes]:
            try:
                return path.stat().st_mtime_ns, path.read_bytes()
            except OSError:
                return 0, b""

        return stamp(self.hub_dir / "mcp" / f"{name}.json"), stamp(launch_path(self.hub_dir, name))

    def sync_slots(self) -> tuple[list[str], list[str]]:
        """跟随配置增减托管的实例。返回（新托管的，停止托管的）；同名实例被替换时两边都有它。

        已托管的实例也会检查（#41 评审）：
        - 在两次检查之间被删掉、又以同名重建（每次登记都有新的实例 ID），结束旧实例的这一轮，按新配置重新托管，
          不继承旧实例的重试等待；
        - 因为无法启动而暂停的实例，配置文件改过（例如用正确的命令重新接入）就重新检查，没问题时恢复。
        启动命令等其他改动不需要这里处理：每轮启动前都会重读启动配置。
        """
        if not self.follow_config:
            return [], []
        current = set(configured_names(self.hub_dir))
        added, removed = [], []
        for name in sorted(current):
            old = self.slots.get(name)
            try:
                # 接入时先在黑板上登记、再写配置文件；黑板上没有的是正在移除的实例，不要重新登记
                if old is not None and self._identity(name) == old.identity:
                    self._refresh_slot(old)
                    continue
                if old is None:
                    self.board.get_agent(name)
                slot = self._make_slot(name)
            except (OSError, ValueError, KeyError, BoardError, LaunchMissing):
                continue  # 配置还没写完，或正在移除：下一次再试
            if old is not None:
                self._drop_slot(old, "实例已被替换")
                removed.append(name)
            self.slots[name] = slot
            added.append(name)
            self._admit(slot, "新接入的")
        for name in sorted(set(self.slots) - current):
            self._drop_slot(self.slots[name])
            removed.append(name)
        return added, removed

    def _refresh_slot(self, slot: Slot) -> None:
        """同一个实例的配置文件改过：更新 MCP 配置（描述等）；因为无法启动而暂停的，重新检查。"""
        stamp = self._files_stamp(slot.name)
        if stamp == slot.files_stamp:
            return
        role, _, _, cfg = read_agent_config(self.hub_dir, slot.name)
        launch = read_launch(self.hub_dir, slot.name)
        slot.files_stamp, slot.mcp_config = stamp, cfg
        if slot.blocked and slot.proc is None:
            slot.launch = launch
            slot.paused = slot.blocked = False
            slot.failures, slot.next_allowed = 0, 0.0
            self._admit(slot, "重新接入的")

    def _admit(self, slot: Slot, what: str) -> None:
        """开始托管前检查能否启动；不能启动就暂停并通知人，等配置改好后（_refresh_slot）再检查。"""
        runtime = self.runtime(slot)
        problems = runtime.problems(self.hub_dir)
        if runtime.needs_platform_sandbox(self.hub_dir):
            from .compat import platform_problems

            problem, _ = platform_problems(self.root)
            problems += [problem] if problem else []
        if problems:
            slot.paused = slot.blocked = True
            self.board.set_runtime(slot.name, state="failed", pid=None, run_count=0, failures=0,
                                   detail=f"无法启动：{'；'.join(problems)}")
            self._notify_human(f"{what} {slot.name} 无法启动：{'；'.join(problems)}。处理后重新接入，或重启守护进程。")
        else:
            self.board.set_runtime(slot.name, state="idle", pid=None, run_count=0, failures=0, detail="已托管，等待工作")

    def _drop_slot(self, slot: Slot, why: str = "实例已被移除") -> None:
        """实例被移除或替换：停止它正在运行的一轮，不再托管。"""
        self._terminate(slot)
        slot.proc = None
        if slot.run is not None:
            try:
                self._close_run(slot, -1, False, why)
            except BoardError:
                pass
        self.slots.pop(slot.name, None)

    # ------------------------------------------------------------------ 拉起与回收

    def runtime(self, slot: Slot) -> AgentRuntime:
        return AgentRuntime(slot.launch)

    def _reload_launch(self, slot: Slot) -> None:
        """每轮启动前重读启动配置：守护进程运行期间保存的 API key（secret_env）等改动在下一轮生效（#40 评审）。
        读不到时沿用已有的配置。"""
        try:
            slot.launch = read_launch(self.hub_dir, slot.name)
        except (LaunchMissing, OSError, ValueError):
            pass

    def unsandboxed(self) -> list[str]:
        """接入时明确同意以无沙箱方式运行的 agent。"""
        return [s.name for s in self.slots.values() if not self.runtime(s).sandboxed]

    def agent_cwd(self, slot: Slot, run: dict[str, Any] | None = None) -> Path:
        if run is not None:
            return Path(run["run_dir"])  # 运行目录在领取后、启动前已经建好
        return worker_root(self.root, slot.name) if slot.role == Role.WORKER else self.root

    def command(self, slot: Slot, run: dict[str, Any] | None = None, prompt: str | None = None,
                result_path: Path | None = None, preview: bool = False) -> list[str]:
        cfg = json.loads(json.dumps(slot.mcp_config))
        args = cfg["mcpServers"]["agent-hub"]["args"]
        types = self.board.get_agent(slot.name)["types"]
        if "--types" in args:
            args[args.index("--types") + 1] = ",".join(types)
        elif types:
            args += ["--types", ",".join(types)]
        if run is not None:  # reviewer：会话绑定一次验收运行，配置按运行单独生成
            args += ["--mode", "review", "--run-id", str(run["run_id"]), "--run-token", run["token"]]
            prompt = prompt or REVIEW_PROMPT
        else:
            args += ["--mode", "cycle"]
            prompt = prompt or CYCLE_PROMPT
        runtime = self.runtime(slot)
        return runtime.command(self.context(slot, run, preview=preview), cfg["mcpServers"]["agent-hub"], prompt,
                               str(result_path) if result_path else None)

    def context(self, slot: Slot, run: dict[str, Any] | None = None, preview: bool = False):
        return self.runtime(slot).context(self.hub_dir, slot.name, slot.role, self.agent_cwd(slot, run),
                                          run_id=run["run_id"] if run is not None else None, preview=preview)

    def _launch(self, slot: Slot, keys: set[str], reason: str, now: float, run: dict[str, Any] | None = None) -> None:
        if run is None:
            self._reload_launch(slot)  # reviewer 在领取后已经重读过
        log_dir = self.hub_dir / LOG_DIR / slot.name
        slot.run_count += 1
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slot.log_path = log_dir / f"{stamp}-{slot.run_count:04d}.log"
        slot.result_path = slot.log_path.with_suffix(".result.json")
        slot.started_iso = self.board._now()
        slot.task_at_start = run["submission"]["task_id"] if run is not None else self._single_task(keys)
        log_dir.mkdir(parents=True, exist_ok=True)
        cwd = self.agent_cwd(slot, run)
        if run is None:
            cwd.mkdir(parents=True, exist_ok=True)
            self.runtime(slot).prepare(self.context(slot))
        with slot.log_path.open("wb") as log:
            log.write(f"# agent-hub: 拉起 {slot.name}（{reason}）\n".encode())
            log.flush()
            try:
                slot.proc = subprocess.Popen(
                    self.command(slot, run, result_path=slot.result_path), cwd=cwd, stdin=subprocess.DEVNULL,
                    env=safe_python_env(cwd=cwd),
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

    def _terminate(self, slot: Slot, grace: float = 10.0) -> str | None:
        """结束这一轮的进程。确认结束干净时返回 None；否则返回说明（已记进本轮日志并通知人）。

        不抛异常，等待都有上限（#44 评审）：一个实例清理失败，不影响守护进程继续清理其他实例。
        """
        proc = slot.proc
        if proc is None or proc.poll() is not None:
            return None
        try:
            # 先只通知运行器，让它发送 session/cancel；此时 agent 必须仍然存活。
            request_stop(proc)
            proc.wait(timeout=grace)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # ACP 运行器已结束或宽限期已到，再清理本轮进程组，避免遗留 agent 或工具子进程。
        try:
            problem = kill_tree(proc)
        except Exception as e:  # noqa: BLE001 — 清理失败也要继续
            problem = f"结束进程树时出错：{e}"
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            if not problem or "仍在运行" not in problem:
                problem = f"{problem + '；' if problem else ''}进程 {proc.pid} 仍在运行"
        if problem:  # 例如 Windows 上 taskkill 失败（#42）：可能有遗留进程
            try:
                if slot.log_path is not None:
                    with slot.log_path.open("ab") as log:
                        log.write(f"# agent-hub: 结束进程树失败：{problem}\n".encode())
                self._notify_human(f"结束 {slot.name} 的进程时出了问题：{problem}。请检查是否有遗留的 agent 进程。")
            except (OSError, BoardError):
                pass
        return problem

    @staticmethod
    def _log_tail(slot: Slot, size: int = 4096) -> str:
        if slot.log_path is None or not slot.log_path.exists():
            return ""
        with slot.log_path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read().decode("utf-8", errors="replace")

    def _notify_human(self, content: str) -> None:
        self.board.post_message("supervisor", content, recipient=HUMAN)

    @staticmethod
    def _single_task(keys: set[str]) -> int | None:
        """这一轮开始时只涉及一个任务的话，返回它（用量按任务汇总；涉及多个时不归到某一个任务）。"""
        ids = {int(k.split(":")[1]) for k in keys if k.startswith(("task:", "escalated:", "merge:", "assign:"))}
        return ids.pop() if len(ids) == 1 else None

    def _record_usage(self, slot: Slot, run: dict[str, Any] | None) -> None:
        """把运行器写下的结构化结果记进黑板：用量，以及账号的额度窗口。"""
        path, slot.result_path = slot.result_path, None
        if path is None or not path.exists():
            return
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        try:
            self.board.record_usage(slot.name, "review" if run is not None else "cycle", result,
                                    task_id=slot.task_at_start, review_run_id=run["run_id"] if run else None,
                                    started_at=slot.started_iso)
            windows = self.runtime(slot).adapter.parse_quota(result.get("limited") or result.get("rate_limit"))
            account = result.get("account") or {}
            source = account.get("key") or f"agent:{slot.name}"
            if windows:
                self.board.set_quota(source, slot.name, windows, label=account.get("label", ""))
            elif account.get("key"):  # 只报告了账号：只更新归属，不动别的实例报告过的额度
                self.board.join_quota(source, slot.name, label=account.get("label", ""))
        finally:
            path.unlink(missing_ok=True)

    def _quota_wait(self, slot: Slot, now: float) -> bool:
        """这个实例所属的额度（同一账号的实例共用）已经用完：不启动，等到重置时间。返回是否在等。"""
        quota = self.board.quota_for_agent(slot.name)
        until = (quota or {}).get("blocked_until")
        if not until or until <= time.time():
            slot.quota_notified = False
            return False
        delay = until - time.time() + 60
        slot.next_allowed = now + delay
        resume_at = datetime.fromtimestamp(until).strftime("%m-%d %H:%M")
        shared = [a for a in quota["agents"] if a != slot.name]
        self.board.set_runtime(slot.name, state="rate_limited",
                               detail=f"额度已用完，约 {resume_at} 重置后再拉起" + (f"（与 {', '.join(shared)} 共用账号）" if shared else ""))
        if not slot.quota_notified and not slot.limit_notified:  # 刚因为用量上限结束的那一轮已经通知过
            slot.quota_notified = True
            self._notify_human(f"{slot.name} 所在账号的额度已用完，守护进程会在约 {resume_at} 重置后自动继续，不需要处理。")
        return True

    def _finish(self, slot: Slot, code: int, now: float, timed_out: bool = False, launch_error: str | None = None) -> None:
        slot.proc = None
        self._record_usage(slot, slot.run)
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
                    f"{slot.name} 的 agent 未登录或登录已失效。请在运行 agent-hub 的机器上运行 agent-hub login {slot.name}"
                    "（或在看板的 agent 栏点“登录”），"
                    f"守护进程每 {AUTH_RETRY_S // 60} 分钟重试一次，登录后会自动继续。日志：{slot.log_path}"
                )
            return
        delay = usage_limit_delay(tail, adapter=self.runtime(slot).adapter) if tail else None
        if delay is not None:
            # 用量上限不是 agent 的问题：不计入失败次数，等到重置时间再拉起
            slot.next_allowed = now + delay
            resume_at = (datetime.now() + timedelta(seconds=delay)).strftime("%m-%d %H:%M")
            self.board.set_runtime(slot.name, state="rate_limited",
                                   detail=f"agent 用量已达上限，约 {resume_at} 恢复后再拉起", **fields)
            if not slot.limit_notified:
                slot.limit_notified = True
                self._notify_human(f"{slot.name} 遇到 agent 用量上限，守护进程会在约 {resume_at} 恢复后自动继续，不需要处理。")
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
        self.sync_slots()
        for slot in list(self.slots.values()):
            try:
                self.board.touch(slot.name)  # 被托管期间保持在线，避免空闲时被判离线、收回任务
            except BoardError:
                if self.follow_config:  # 刚在黑板上移除、配置文件还没删
                    self._drop_slot(slot)
                    continue
                raise
            if slot.stuck_pid is not None:
                if _pid_alive(slot.stuck_pid):
                    self.board.set_runtime(slot.name)  # 上一次留下的进程还在：不调度，免得同一实例同时跑两轮
                    continue
                self.board.set_runtime(slot.name, state="idle", pid=None,
                                       detail=f"上一次留下的进程（pid {slot.stuck_pid}）已退出，恢复调度")
                slot.stuck_pid = slot.stuck = None
            if slot.proc is not None:
                code = slot.proc.poll()
                if code is None:
                    if slot.stuck is not None:
                        # 超时后没能结束的旧进程还活着：保留句柄、pid 和验收领取，不安排新一轮，免得两个进程同时处理同一任务
                        self.board.set_runtime(slot.name)
                    elif now - slot.started_at > self.config.run_timeout:
                        problem = self._terminate(slot)
                        if slot.proc.poll() is None:
                            slot.stuck = problem or "进程没有退出"
                            self.board.set_runtime(
                                slot.name, state="failed", pid=slot.proc.pid,
                                detail=f"运行超时，进程（pid {slot.proc.pid}）没能结束：{slot.stuck}。它退出前不会启动新一轮")
                        else:
                            self._finish(slot, slot.proc.returncode, now, timed_out=True)
                    else:
                        self.board.set_runtime(slot.name)  # 只刷新心跳
                    continue
                if slot.stuck is not None:  # 卡住的旧进程终于退出了：按超时收尾，之后照常调度
                    slot.stuck = None
                    self._finish(slot, code, now, timed_out=True)
                else:
                    self._finish(slot, code, now)
            if slot.paused:
                self.board.set_runtime(slot.name)
                continue
            if now < slot.next_allowed:
                self.board.set_runtime(slot.name)
                continue
            if self._quota_wait(slot, now):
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
        self._reload_launch(slot)
        self.runtime(slot).prepare(self.context(slot, claim))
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
            _cleanup_run(self.hub_dir, slot.name, run_id)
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
            ids = ", ".join(peek["unfinished"])
            if slot.resume_count < self.config.max_resume:
                slot.resume_count += 1
                self._launch(slot, keys, f"{ids} 还没有处理完，续跑第 {slot.resume_count} 轮", now)
                return
            if not slot.stall_notified:
                slot.stall_notified = True
                self._notify_human(
                    f"{slot.name} 手上的 {ids} 连续 {self.config.max_resume + 1} 轮都没有进展，守护进程不再自动续跑。"
                    f"请查看日志 {slot.log_path}；有新的待办或留言时会再拉起它。"
                )
            self.board.set_runtime(slot.name, state="idle", detail=f"{ids} 连续几轮没有进展，等待新的待办或人处理")
            return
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
        from .merging import recover as recover_merges

        merges = recover_merges(self.board, self.ws)
        print(f"启动自查完成：恢复 {len(restored)} 个中断的验收运行" + (f"，收尾 {len(merges)} 个中断的合并" if merges else "") + "。")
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
            self._restore_runtime()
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

    def _restore_runtime(self) -> None:
        """启动时清掉上一次守护进程留下的计数。上一次留下的进程还活着时（结束不了，或守护进程异常退出），
        保留它的 pid 和失败状态，这个实例在它退出前不调度，并通知人（#44 评审）。"""
        runtime = self.board.list_runtime()
        for slot in self.slots.values():
            old = runtime.get(slot.name, {})
            pid = old.get("pid")
            if pid and pid != os.getpid() and _pid_alive(pid):
                slot.stuck_pid, slot.stuck = pid, old.get("detail") or "上一次守护进程留下的进程还在运行"
                self.board.set_runtime(slot.name, state="failed", pid=pid,
                                       detail=f"上一次留下的进程（pid {pid}）还在运行，它退出前不会启动新一轮"
                                              f"（原状态：{old.get('state')}，{old.get('detail')}）")
                self._notify_human(f"{slot.name} 上一次留下的进程（pid {pid}）还在运行，守护进程在它退出前不会启动这个实例。"
                                   "请检查并结束这个进程。")
            else:
                self.board.set_runtime(slot.name, state="idle", pid=None, run_count=0, failures=0,
                                       detail="已托管，等待工作")

    def stop(self) -> None:
        self._stop.set()

    def shutdown(self) -> None:
        """停止所有实例。一个实例清理失败时继续清理其他实例（#44 评审）；没能结束的进程在黑板上留下 pid 和失败状态。"""
        for slot in self.slots.values():
            proc = slot.proc
            try:
                problem = self._terminate(slot)
            except Exception as e:  # noqa: BLE001
                problem = f"清理时出错：{e}"
            slot.proc = None
            try:
                if proc is not None and proc.poll() is None:
                    # 进程还活着：不撤销验收领取（否则提交回到队列，别的验收者会领到同一个提交；#44 评审）。
                    # 领取记录着这个进程的 pid，下次启动自查会等它退出后再回收。
                    self.board.set_runtime(slot.name, state="failed", pid=proc.pid,
                                           detail=f"守护进程停止时没能结束进程（pid {proc.pid}）：{problem}")
                    continue
                if slot.stuck_pid is not None and _pid_alive(slot.stuck_pid):
                    # 启动时发现的上一次遗留进程还在（没有句柄）：保留 pid，下次启动继续挡住（#44 评审）
                    self.board.set_runtime(slot.name, state="failed", pid=slot.stuck_pid,
                                           detail=f"上一次留下的进程（pid {slot.stuck_pid}）还在运行：{slot.stuck}")
                    continue
                if slot.run is not None:
                    self._close_run(slot, -1, False, "守护进程停止")
                self.board.set_runtime(slot.name, state="stopped", pid=None, detail="守护进程已停止")
            except (OSError, BoardError):
                continue
        self._prune_logs()

    def _prune_logs(self) -> None:
        for slot in self.slots.values():
            logs = sorted((self.hub_dir / LOG_DIR / slot.name).glob("*.log"))
            for old in logs[:-KEEP_LOGS]:
                old.unlink(missing_ok=True)


def stop_running(hub_dir: Path, timeout: float = 30.0) -> tuple[int, bool] | None:
    """请求正在运行的守护进程停止，等它退出。没有在运行时返回 None；否则返回 (pid, 是否已确认退出)。
    等待超时时返回 (pid, False)：停止请求已经发出，但还不能说已经停止（#44 评审）。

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
    return pid, not _pid_alive(pid)
