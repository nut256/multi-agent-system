"""引导配置和 agent 管理（#30 第 5 步）：看板的引导界面、agent 管理页和 `agent-hub setup` 共用这里的函数。

步骤：环境检查 → 选择 agent 并安排角色 → 放行模型域名 → 登录 → 完成（保存配置，启动守护进程）。
这里只按启动配置和 agent 适配器的统一接口处理，不针对任何具体 agent。

出错时抛出 SetupError，消息直接给用户看。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .acp_agents import (Candidate, LaunchMissing, describe, find, launch_lock, load_registry, migrate_legacy_launches,
                         read_launch, remove_launch, save_launch, scan, split_command, write_launch)
from .adapters import adapter_for
from .board import HUMAN, Board, BoardError
from .compat import platform_problems as _platform_problems
from .models import Role
from .runtime import AgentRuntime

HUB_DIR = ".agent-hub"
DB_NAME = "board.db"
SETUP_FILE = "setup.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][\w.\-]{0,39}$")
DOMAIN_RE = re.compile(r"^((\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+|localhost)$")
LOGIN_ZH = {"authenticated": "已登录", "unauthenticated": "未登录", "not_required": "不需要登录", "unknown": "未知"}


class SetupError(Exception):
    pass


# ---------------------------------------------------------------------- 实例配置

def write_mcp_config(hub_dir: Path, name: str, role: Role, types: list[str], description: str = "") -> Path:
    from .compat import SAFE_PYTHON

    args = [*SAFE_PYTHON, "-m", "agent_hub.server", "--db", str((hub_dir / DB_NAME).resolve()), "--name", name,
            "--role", role.value]
    if types:
        args += ["--types", ",".join(types)]
    if description:
        args += ["--description", description]
    cfg = {"mcpServers": {"agent-hub": {"command": sys.executable, "args": args}}}
    path = hub_dir / "mcp" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def configured_agents(hub: Path) -> list[tuple[str, Role]]:
    """读取 .agent-hub/mcp/ 下已配置的 agent（名字和角色）。"""
    out = []
    for cfg in sorted((hub / "mcp").glob("*.json")):
        args = json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["agent-hub"]["args"]
        out.append((cfg.stem, Role(args[args.index("--role") + 1])))
    return out


def write_agent_files(hub: Path, name: str, role: Role, types: list[str], description: str,
                      candidate: Candidate, *, sandbox: bool = True, domains: list[str] | None = None,
                      home_paths: list[str] | None = None) -> dict[str, Any]:
    """生成实例的 MCP 配置和启动配置，并在黑板上登记（离线），让新目标能按分类分派给还没启动的主 agent。

    domains 为 None 时：同一种 agent 重新接入，沿用原来放行的域名；否则不放行任何域名，由用户之后添加。
    返回写入的启动配置。
    """
    def write() -> dict[str, Any]:
        try:
            old = read_launch(hub, name)
        except LaunchMissing:
            old = None
        write_mcp_config(hub, name, role, types, description)
        if old is not None and old.get("agent") != candidate.id:
            adapter_for(old).forget(hub, name)  # 改用其他 agent：清理原来的 agent 专属文件
        keep = domains if domains is not None else (
            old.get("allowed_domains", []) if old is not None and old.get("agent") == candidate.id else [])
        write_launch(hub, name, candidate, sandbox=sandbox, allowed_domains=keep, home_paths=home_paths)
        if old is not None and old.get("agent") == candidate.id and old.get("secret_env"):
            data = read_launch(hub, name)  # 同一种 agent 重新接入：保留已经存进钥匙串的 key
            data["secret_env"] = old["secret_env"]
            save_launch(hub, name, data)
        return read_launch(hub, name)

    # 锁的顺序：先实例锁、再黑板事务，和 remove_agent 一致（#41 评审）
    with launch_lock(hub, name):
        if (hub / DB_NAME).exists():
            board = Board(hub / DB_NAME)
            try:
                with board._tx():
                    # 先校验并登记角色，再写文件；角色冲突时保留原有配置。
                    board.register_agent(name, role, types, description, online=False)
                    return write()
            finally:
                board.close()
        return write()


def candidate_for(agent_id: str | None = None, command: str | list[str] | None = None, *,
                  no_sandbox: bool = False) -> Candidate:
    """按 ACP 清单里的 ID 或自定义 ACP 启动命令得到要接入的 agent。没有默认值。"""
    if not agent_id and not command:
        raise SetupError("请指定 agent（ACP 清单里的 ID），或给出 ACP 启动命令")
    if command:
        try:
            cmd = split_command(command) if isinstance(command, str) else [str(x) for x in command]
        except (ValueError, TypeError) as e:
            raise SetupError(f"启动命令格式不对：{e}") from None
        if not cmd:
            raise SetupError("启动命令是空的")
        aid = agent_id or "custom"
        candidate = Candidate(aid, aid, "", command=cmd, via="自定义 ACP 命令")
    else:
        try:
            candidate = find(load_registry(), str(agent_id))
        except KeyError:
            raise SetupError(f"ACP agent 清单里没有 {agent_id}。查看本机可接入的 agent，或给出启动命令") from None
        if not candidate.runnable:
            raise SetupError(f"{candidate.name} 现在无法启动：{candidate.problem}")
    if not candidate.sandboxed and not no_sandbox:
        raise SetupError(
            f"{candidate.name} 不能在 agent-hub 的沙箱里运行。确认要无沙箱运行（agent-hub 无法限制它能写哪些文件、"
            "能否联网，只会拒绝它请求授权的操作）才能接入")
    return candidate


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.match(name) or name == HUMAN:
        raise SetupError("名字只能用字母、数字、下划线、点和连字符，以字母或数字开头，最长 40 个字符" +
                         (f"；{HUMAN} 保留给人使用" if name == HUMAN else ""))
    return name


def parse_types(value: str | list[str] | None) -> list[str]:
    items = value if isinstance(value, list) else str(value or "").replace("，", ",").split(",")
    return list(dict.fromkeys(t.strip() for t in items if t and t.strip()))


def add_agent(hub: Path, name: str, role: str | Role, *, agent_id: str | None = None,
              command: str | list[str] | None = None, types: str | list[str] | None = None, description: str = "",
              no_sandbox: bool = False, domains: list[str] | None = None,
              home_paths: list[str] | None = None, report: Callable[[str], None] = print) -> dict[str, Any]:
    """接入一个实例。返回它的启动配置。"""
    name = check_name(name)
    try:
        role = Role(role)
    except ValueError:
        raise SetupError(f"没有这个角色：{role}") from None
    type_list = parse_types(types)
    if role == Role.WORKER and not type_list:
        raise SetupError("执行 agent 需要至少一种任务类型（例如 backend）")
    if role == Role.REVIEWER:
        type_list = []
    candidate = candidate_for(agent_id, command, no_sandbox=no_sandbox)
    if domains is not None:
        domains = check_domains(domains, {"agent": candidate.id, "command": candidate.command})
    if not command:
        from .adapter_install import AdapterError, prepare

        try:
            prepare(candidate, report)
        except AdapterError as e:
            raise SetupError(str(e)) from None
    try:
        return write_agent_files(hub, name, role, type_list, description, candidate, sandbox=not no_sandbox,
                                 domains=domains, home_paths=home_paths)
    except BoardError as e:
        raise SetupError(str(e)) from None


def remove_agent(hub: Path, name: str) -> dict[str, Any]:
    """移除一个实例：黑板上退回它还没开始的工作，删掉它的配置。正在进行的工作不能中途丢下。
    运行中的守护进程在下一次检查时停止托管它。系统钥匙串里的 key 按 agent 种类共用，不删除。"""
    # 从检查、删除黑板记录到删除文件，整段持有实例锁（#41 评审）：并发的同名接入要等移除做完，
    # 不会出现新接入的配置被旧的移除请求删掉。锁的顺序和接入一致：先实例锁、再黑板事务。
    with launch_lock(hub, name):
        if not (hub / "mcp" / f"{name}.json").exists():
            raise SetupError(f"没有名为 {name} 的 agent")
        board = Board(hub / DB_NAME)
        try:
            try:
                result = board.remove_agent(name)
            except BoardError as e:
                if "agent 不存在" not in str(e):
                    raise SetupError(str(e)) from None
                result = {"name": name, "released_tasks": [], "released_goals": []}  # 只有配置文件
        finally:
            board.close()
        try:
            adapter_for(read_launch(hub, name)).forget(hub, name)
        except LaunchMissing:
            pass
        (hub / "mcp" / f"{name}.json").unlink(missing_ok=True)
        remove_launch(hub, name)
    return result


def check_domains(values: list[str], launch: dict[str, Any]) -> list[str]:
    """逗号或空格分隔的域名；suggested 展开为这个 agent 的建议域名。格式不对时报错。"""
    from .sandbox import suggested_domains

    out: list[str] = []
    for value in values:
        for item in str(value).replace(",", " ").replace("，", " ").split():
            out += suggested_domains(launch) if item == "suggested" else [item.strip().lower()]
    out = list(dict.fromkeys(d for d in out if d))
    bad = [d for d in out if not DOMAIN_RE.match(d)]
    if bad:
        raise SetupError(f"域名格式不对：{'、'.join(bad)}（例如 api.example.com，或 *.example.com）")
    return out


def set_domains(hub: Path, name: str, *, allowed: list[str] | None = None, add: list[str] | None = None,
                remove: list[str] | None = None) -> dict[str, Any]:
    """设置实例放行的域名（整个列表，或增删）。运行中的实例立即同步。返回 {allowed, synced, unknown}。"""
    from .sandbox import refresh_network

    # 整段持有锁（#41 评审）：并发的增删不会互相覆盖；同步给运行中实例的顺序也和保存的顺序一致
    with launch_lock(hub, name):
        launch = _launch(hub, name)
        current = list(launch.get("allowed_domains", []))
        unknown: list[str] = []
        if allowed is not None:
            current = check_domains(allowed, launch)
        if add:
            current = list(dict.fromkeys(current + check_domains(add, launch)))
        if remove:
            items = check_domains(remove, launch)
            unknown = [d for d in items if d not in current]
            current = [d for d in current if d not in items]
        launch["allowed_domains"] = current
        save_launch(hub, name, launch)
        synced = bool(refresh_network(hub, name, launch))
    return {"allowed": current, "synced": synced, "unknown": unknown}


def set_types(hub: Path, name: str, types: str | list[str]) -> dict[str, Any]:
    """修改任务类型（执行 agent）或分管的分类（主 agent）：黑板立即生效，MCP 配置同步改写。"""
    type_list = parse_types(types)
    with launch_lock(hub, name):  # 和移除互斥：已移除的实例不会被写回 MCP 配置（#41 评审）
        board = Board(hub / DB_NAME)
        try:
            try:
                agent = board.set_agent_types(name, type_list)
            except BoardError as e:
                raise SetupError(str(e)) from None
        finally:
            board.close()
        write_mcp_config(hub, name, Role(agent["role"]), agent["types"], agent.get("description", ""))
    return agent


def set_api_key(hub: Path, name: str, env: str, value: str) -> dict[str, Any]:
    """把 API key 存进系统钥匙串，启动配置只记变量名。返回启动配置。"""
    from .auth import AuthError, store_secret

    env = (env or "").strip()
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", env):
        raise SetupError("环境变量名只能用字母、数字和下划线，不能以数字开头（例如 ANTHROPIC_API_KEY）")
    with launch_lock(hub, name):
        launch = _launch(hub, name)
        try:
            store_secret(AgentRuntime(launch).secret_scope(), env, value)
        except AuthError as e:
            raise SetupError(str(e)) from None
        launch["secret_env"] = sorted(set(launch.get("secret_env", [])) | {env})
        save_launch(hub, name, launch)
    return launch


def remove_api_key(hub: Path, name: str, env: str) -> bool:
    from .auth import AuthError, delete_secret

    with launch_lock(hub, name):
        launch = _launch(hub, name)
        try:
            removed = delete_secret(AgentRuntime(launch).secret_scope(), env)
        except AuthError as e:
            raise SetupError(str(e)) from None
        launch["secret_env"] = [e for e in launch.get("secret_env", []) if e != env]
        save_launch(hub, name, launch)
    return removed


def _launch(hub: Path, name: str) -> dict[str, Any]:
    try:
        return read_launch(hub, name)
    except LaunchMissing as e:
        raise SetupError(str(e)) from None


def instances(hub: Path) -> list[dict[str, Any]]:
    """已接入的实例：角色、类型、用的哪个 agent、沙箱、放行和建议的域名、钥匙串里的变量名。"""
    from .sandbox import suggested_domains

    board = Board(hub / DB_NAME) if (hub / DB_NAME).exists() else None
    out = []
    try:
        for name, role in configured_agents(hub):
            item: dict[str, Any] = {"name": name, "role": role.value, "types": [], "description": ""}
            if board is not None:
                try:
                    a = board.get_agent(name)
                    item.update(types=a["types"], description=a.get("description", ""))
                except BoardError:
                    pass
            try:
                launch = read_launch(hub, name)
            except LaunchMissing as e:
                item.update(problem=str(e))
                out.append(item)
                continue
            rt = AgentRuntime(launch)
            item.update(agent=launch.get("agent"), agent_name=describe(launch), via=launch.get("via", ""),
                        sandbox=rt.sandboxed, allowed_domains=list(launch.get("allowed_domains", [])),
                        suggested_domains=suggested_domains(launch), secret_env=list(launch.get("secret_env", [])),
                        problems=rt.problems(hub))
            out.append(item)
    finally:
        if board is not None:
            board.close()
    return out


def scan_candidates(hub: Path | None = None, *, include_all: bool = False, check: bool = False,
                    refresh: bool = False) -> dict[str, Any]:
    """本机可接入的 agent，及每个已经接入了哪些实例。check=True 时实际启动握手（只探测本机发现的）。"""
    from .acp_runner import probe
    from .sandbox import suggested_domains

    registry = load_registry(refresh=refresh)
    connected: dict[str, list[str]] = {}
    if hub is not None:
        for name, _ in configured_agents(hub):
            try:
                connected.setdefault(read_launch(hub, name)["agent"], []).append(name)
            except LaunchMissing:
                pass
    out = []
    from .adapter_install import use_cached

    for c in scan(registry, include_all=include_all):
        use_cached(c)  # 和接入后保存的命令一致：已有本地适配器时不再走 npx
        if check and c.runnable and c.found:  # 没装的 npx 包会被下载并运行，所以只探测本机发现的
            runtime = AgentRuntime({"agent": c.id, "command": c.command, "env": c.env})
            cwd = Path.cwd()
            ctx = runtime.context(cwd, c.id, None, cwd, probe=True)
            c.check = probe(runtime.agent_command(), runtime.agent_env(ctx), runtime.session_meta(ctx))
        out.append({"id": c.id, "name": c.name, "version": c.version, "description": c.description,
                    "status": c.status(), "installed": c.installed, "auth_hint": c.auth_hint, "runnable": c.runnable,
                    "via": c.via, "problem": c.problem, "check": c.check, "sandboxed": c.sandboxed,
                    "suggested_domains": suggested_domains({"agent": c.id, "command": c.command}),
                    "connected": connected.get(c.id, [])})
    return {"source": registry.source, "note": registry.note, "total": len(registry.agents), "agents": out}


def default_name(hub: Path, role: str | Role) -> str:
    base = {"orchestrator": "lead", "worker": "dev", "reviewer": "qa"}[Role(role).value]
    taken = {n for n, _ in configured_agents(hub)}
    if base not in taken:
        return base
    i = 2
    while f"{base}-{i}" in taken:
        i += 1
    return f"{base}-{i}"


# ---------------------------------------------------------------------- 环境检查

def environment_checks(project: Path, *, check_login: bool = False, sandbox: bool | None = None,
                       platform_problems: Callable[..., tuple[str | None, list[str]]] | None = None,
                       ) -> dict[str, Any]:
    """运行 agent-hub 需要的环境，以及每个已接入 agent 能否启动（check_login 时实际握手确认登录）。

    sandbox：是否检查沙箱依赖。None 按已接入的实例决定；引导界面在接入之前传 True（新接入的实例默认在沙箱里运行）。

    返回 {checks: [{ok: True/False/None, what, detail}], notes: [...], problems: [what]}。ok 为 None 表示提醒。
    """
    from .compat import IS_WINDOWS, wsl_version

    platform_problems = platform_problems or _platform_problems
    hub = project / HUB_DIR
    checks: list[dict[str, Any]] = []
    notes: list[str] = []

    def line(ok: bool | None, what: str, detail: str = "", **extra: Any) -> None:
        checks.append({"ok": ok, "what": what, "detail": detail, **extra})

    agents: list[tuple[str, Role, AgentRuntime]] = []
    if (hub / "mcp").is_dir():
        migrated = migrate_legacy_launches(hub)
        if migrated:
            notes.append(f"已为旧项目的 {len(migrated)} 个 agent 补写启动配置：{', '.join(migrated)}")
        for name, role in configured_agents(hub):
            agents.append((name, role, AgentRuntime(read_launch(hub, name))))
    require_sandbox = any(rt.needs_platform_sandbox(hub) for _, _, rt in agents) if sandbox is None else sandbox
    problem, warnings = platform_problems(project, require_sandbox=require_sandbox)
    wsl = None if IS_WINDOWS else wsl_version()
    where = "原生 Windows" if IS_WINDOWS else (f"WSL{wsl}" if wsl else sys.platform)
    line(problem is None, "平台", f"{where}" + (f"。{problem}" if problem else ""))
    for warning in warnings:
        line(None, "项目位置", warning)
    line(sys.version_info >= (3, 11), "Python",
         sys.version.split()[0] + ("" if sys.version_info >= (3, 11) else "，需要 3.11 以上"))
    line(bool(shutil.which("git")), "Git", shutil.which("git") or "没有找到")
    if require_sandbox:
        from .sandbox import SRT_PACKAGE, srt_command

        srt = srt_command()
        line(bool(srt), "沙箱（srt）", " ".join(srt) if srt else
             f"没有找到 srt。安装：npm install -g {SRT_PACKAGE}（或用 AGENT_HUB_SRT 指定）")
        if not IS_WINDOWS and sys.platform.startswith("linux"):
            for exe, what in (("bwrap", "bubblewrap（沙箱）"), ("socat", "socat（沙箱网络）"), ("rg", "ripgrep（沙箱）")):
                path = shutil.which(exe)
                line(bool(path), what, path or "没有找到，用系统的包管理器安装（例如 sudo apt install bubblewrap socat ripgrep）")
    if not agents:
        line(None, "agent", "还没有接入 agent。agent-hub agents scan --check 查看本机可接入的 agent 和登录状态，再用 add-agent 接入")
    for name, role, rt in agents:
        requirements = rt.requirements()
        for r in requirements:
            line(r.ok, f"{name} {r.what}", r.detail, agent=name)
        if rt.uses_sandbox(hub):
            domains = rt.launch.get("allowed_domains", [])
            line(True if domains else None, f"{name} 放行的域名", "、".join(domains) if domains else
                 f"没有放行任何域名，它在沙箱里连不上模型服务（agent-hub network {name} add <域名>）", agent=name)
        else:
            line(None, f"{name} 沙箱", "无沙箱运行（接入时用了 --no-sandbox，或 policy.json 关闭了沙箱）", agent=name)
        if not check_login:
            continue
        if not all(r.ok for r in requirements):
            line(None, f"{name} 登录", "启动条件不满足，未检查", agent=name)
            continue
        from .auth import login_status

        status = login_status(rt, rt.context(hub, name, role, project, probe=True))
        state = status["state"]
        detail = LOGIN_ZH.get(state, state) + (f"（{'、'.join(status['accounts'])}）" if status.get("accounts") else "")
        if status.get("error"):
            detail += f"：{status['error']}"
        elif state == "unauthenticated":
            detail += f"，运行 agent-hub login {name}"
        line(True if state in ("authenticated", "not_required") else (False if state == "unauthenticated" else None),
             f"{name} 登录", detail, agent=name)
    if agents and not check_login:
        line(None, "登录", "未检查；加 --check 会实际启动各 agent 握手确认")
    return {"version": __version__, "project": str(project), "checks": checks, "notes": notes,
            "problems": [c["what"] for c in checks if c["ok"] is False],
            "platform_ok": problem is None}


# ---------------------------------------------------------------------- 引导状态和守护进程

def mark_setup_started(hub: Path) -> None:
    """还没接入任何 agent 时开始引导：记下来，引导中途刷新页面也继续引导（而不是因为已经接入了一个就算完成）。"""
    marker = hub / SETUP_FILE
    if not marker.exists() and not configured_agents(hub):
        marker.write_text(json.dumps({"started_at": datetime.now().astimezone().isoformat(timespec="seconds")}) + "\n",
                          encoding="utf-8")


def setup_state(hub: Path) -> dict[str, Any]:
    """引导是否完成：完成过引导算完成；没有开始过引导、已经接入了 agent 的（用命令行配置的项目）也算完成。"""
    marker = hub / SETUP_FILE
    agents = configured_agents(hub) if (hub / "mcp").is_dir() else []
    roles = {r.value for _, r in agents}
    data: dict[str, Any] = {}
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    return {"done": bool(data.get("done_at")) or (bool(agents) and not marker.exists()), "finished_at": data.get("done_at"),
            "agents": len(agents), "missing_roles": [r.value for r in Role if r.value not in roles],
            "daemon": daemon_pid(hub)}


def daemon_pid(hub: Path) -> int | None:
    from .supervisor import PIDFILE, _pid_alive

    pidfile = hub / PIDFILE
    try:
        pid = int(pidfile.read_text().strip() or 0)
    except (OSError, ValueError):
        return None
    return pid if pid and _pid_alive(pid) else None


def start_daemon(hub: Path, settle: float = 2.0) -> int:
    """在后台启动守护进程（agent-hub up），输出写到 .agent-hub/logs/daemon.log。返回 pid。

    等 settle 秒确认它没有立即退出（例如缺少沙箱依赖）；退出了就把日志最后几行作为错误报告。"""
    from .compat import IS_WINDOWS, SAFE_PYTHON, safe_python_env

    log_dir = hub / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = (log_dir / "daemon.log").open("ab")
    try:
        log.write(f"\n# {datetime.now().isoformat(timespec='seconds')} 从引导界面启动守护进程\n".encode())
        log.flush()
        kwargs: dict[str, Any] = {"start_new_session": True} if not IS_WINDOWS else {
            "creationflags": getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        proc = subprocess.Popen([sys.executable, *SAFE_PYTHON, "-m", "agent_hub.cli", "--db", str(hub / DB_NAME), "up"],
                                cwd=hub.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                env=safe_python_env(cwd=hub.parent), **kwargs)
    finally:
        log.close()
    try:
        code = proc.wait(timeout=settle)
    except subprocess.TimeoutExpired:
        return proc.pid
    tail = (log_dir / "daemon.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:]
    raise SetupError(f"守护进程没有启动（退出码 {code}）：{' '.join(tail[1:] if tail and tail[0].startswith('#') else tail)}")


def finish_setup(hub: Path, *, start: bool = True) -> dict[str, Any]:
    """完成引导：记下完成时间；守护进程没有在运行时在后台启动它（已经在运行的会自动托管新接入的 agent）。"""
    agents = configured_agents(hub)
    if not agents:
        raise SetupError("还没有接入任何 agent")
    roles = {r for _, r in agents}
    missing = [r for r in Role if r not in roles]
    marker = hub / SETUP_FILE
    data = {}
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    data["done_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    marker.write_text(json.dumps(data) + "\n", encoding="utf-8")
    pid = daemon_pid(hub)
    started, error = False, None
    if pid is None and start:
        try:
            pid, started = start_daemon(hub), True
        except SetupError as e:  # 配置已经保存；守护进程的问题单独告诉用户
            error = str(e)
    return {"daemon": pid, "started": started, "error": error, "missing_roles": [r.value for r in missing],
            "log": str(hub / "logs" / "daemon.log") if started or error else None}

