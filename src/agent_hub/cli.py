"""人用的命令行工具：初始化工作区、提交目标、审批、查看进度、留言。"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .acp_agents import (CLAUDE_ID, Candidate, describe, find, load_registry, read_launch, remove_launch,
                         scan, split_command, uses_claude, write_launch)
from .board import HUMAN, Board, BoardConfig, BoardError
from .compat import platform_problems
from .models import GoalStatus, Role
from .permissions import POLICY_FILE, load_policy, settings_path, start_command, write_agent_settings
from .runtime import AgentRuntime
from .workspace import worker_root

HUB_DIR = ".agent-hub"
DB_NAME = "board.db"

DEFAULT_AGENTS = [
    ("orchestrator", Role.ORCHESTRATOR, []),
    ("reviewer", Role.REVIEWER, []),
    ("worker", Role.WORKER, ["backend", "frontend"]),
]

STATUS_ZH = {
    "open": "待拆分", "plan_review": "待审批拆分", "active": "进行中", "awaiting_acceptance": "待确认交付",
    "accepted": "已交付", "cancelled": "已取消",
    "draft": "草稿", "blocked": "等待依赖", "assigned": "已指派", "in_progress": "执行中", "submitted": "待验收",
    "reviewing": "验收中", "rejected": "被打回", "escalated": "已升级", "done": "完成",
}


# ---------------------------------------------------------------------- 工具函数

def find_db(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    if os.environ.get("AGENT_HUB_DB"):
        return Path(os.environ["AGENT_HUB_DB"]).resolve()
    here = Path.cwd().resolve()
    for d in (here, *here.parents):
        if (d / HUB_DIR / DB_NAME).exists():
            return d / HUB_DIR / DB_NAME
    raise SystemExit(f"找不到 {HUB_DIR}/{DB_NAME}。请先在项目目录运行 `agent-hub init`，或用 --db 指定。")


def zh(status: str) -> str:
    return f"{STATUS_ZH.get(status, status)}({status})"


def write_mcp_config(hub_dir: Path, name: str, role: Role, types: list[str], description: str = "") -> Path:
    args = ["-m", "agent_hub.server", "--db", str((hub_dir / DB_NAME).resolve()), "--name", name, "--role", role.value]
    if types:
        args += ["--types", ",".join(types)]
    if description:
        args += ["--description", description]
    cfg = {"mcpServers": {"agent-hub": {"command": sys.executable, "args": args}}}
    path = hub_dir / "mcp" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def print_task_line(t: dict[str, Any]) -> None:
    who = t["assignee"] or f"[类型池 {t['type']}]"
    extra = f"  打回 {t['reject_count']}/{t['max_rejects']}" if t["reject_count"] else ""
    deps = f"  依赖 {','.join(f'T{d}' for d in t['depends_on'])}" if t["depends_on"] else ""
    print(f"  T{t['id']:<4} {zh(t['status']):<22} {t['type']:<10} {who:<16} {t['title']}{deps}{extra}")


def print_task_detail(t: dict[str, Any]) -> None:
    print(f"T{t['id']}  {t['title']}")
    print(f"  目标：G{t['goal_id']}   类型：{t['type']}   状态：{zh(t['status'])}")
    print(f"  指派：{t['assignee'] or '类型池'}   验收人：{t['reviewer'] or '-'}   打回：{t['reject_count']}/{t['max_rejects']}")
    if t["escalation_reason"]:
        print(f"  升级原因：{t['escalation_reason']}")
    if t["dependencies"]:
        print("  依赖：" + "，".join(f"T{d['id']}({STATUS_ZH.get(d['status'], d['status'])})" for d in t["dependencies"]))
    print("\n要求：")
    print("  " + (t["description"] or "（无）").replace("\n", "\n  "))
    print("\n验收标准：")
    for i, c in enumerate(t["acceptance_criteria"], 1):
        print(f"  {i}. {c}")
    for s in t["submissions"]:
        state = SUB_ZH.get(s["status"], s["status"]) if s["status"] else "历史"
        extra = "".join([
            f"，{s['sha'][:12]}" if s["sha"] else "",
            f"，被 S{s['superseded_by']} 替代" if s["superseded_by"] else "",
            "，最新版本" if s["id"] == t["latest_submission_id"] else "",
            "，已合并" if s["id"] == t["merged_submission_id"] else "",
        ])
        print(f"\n第 {s['attempt']} 次提交 S{s['id']}（{s['created_by']}，{s['created_at']}，{state}{extra}）：")
        print("  " + s["summary"].replace("\n", "\n  "))
        for a in (a for a in t["artifacts"] if a["submission_id"] == s["id"]):
            print(f"  - [{a['kind']}] {a['value']}  {a['description']}")
        for r in (r for r in t["reviews"] if r["submission_id"] == s["id"]):
            print(f"  验收（{r['reviewer']}）：{r['verdict']}")
            for pc in r["per_criterion"]:
                print(f"    {'✓' if pc['passed'] else '✗'} {pc['criterion']}：{pc['evidence']}")
            if r["comments"]:
                print("    意见：" + r["comments"].replace("\n", "\n    "))
    legacy_artifacts = [a for a in t["artifacts"] if a["submission_id"] is None]
    legacy_reviews = [r for r in t["reviews"] if r["submission_id"] is None]
    if legacy_artifacts or legacy_reviews:
        print("\n未关联的历史记录（旧轮次不能唯一定位提交）：")
        for a in legacy_artifacts:
            print(f"  - [{a['kind']}] {a['value']}  {a['description']}")
        for r in legacy_reviews:
            print(f"  验收（原第 {r['attempt']} 轮，{r['reviewer']}）：{r['verdict']}")
            for pc in r["per_criterion"]:
                print(f"    {'✓' if pc['passed'] else '✗'} {pc['criterion']}：{pc['evidence']}")
            if r["comments"]:
                print("    意见：" + r["comments"].replace("\n", "\n    "))
    if t["messages"]:
        print("\n留言：")
        for m in t["messages"]:
            to = f" → {m['recipient']}" if m["recipient"] else ""
            print(f"  [{m['created_at']}] {m['author']}{to}：{m['content']}")


# ---------------------------------------------------------------------- 命令

START_PROMPT = "Start working according to your agent-hub role. Communicate in Chinese."


def write_agent_files(hub: Path, name: str, role: Role, types: list[str], description: str = "",
                      candidate: Candidate | None = None) -> tuple[Path, Path | None]:
    """生成一个 agent 的 MCP 配置和安全配置，并在黑板上登记（离线），让新目标能按分类分派给还没启动的主 agent。"""
    if (hub / DB_NAME).exists():
        board = Board(hub / DB_NAME)
        try:
            with board._tx():
                # 先校验并登记角色，再写文件；角色冲突时保留原有配置。
                board.register_agent(name, role, types, description, online=False)
                return write_mcp_config(hub, name, role, types, description), (write_agent_settings(hub, name, role) if candidate is None or candidate.sandboxed else None)
        finally:
            board.close()
    return write_mcp_config(hub, name, role, types, description), (write_agent_settings(hub, name, role) if candidate is None or candidate.sandboxed else None)


def configured_agents(hub: Path) -> list[tuple[str, Role]]:
    """读取 .agent-hub/mcp/ 下已配置的 agent（名字和角色）。"""
    out = []
    for cfg in sorted((hub / "mcp").glob("*.json")):
        args = json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["agent-hub"]["args"]
        out.append((cfg.stem, Role(args[args.index("--role") + 1])))
    return out


def cmd_init(args: argparse.Namespace) -> None:
    candidate = select_candidate(args) if not args.no_agents else None
    root = Path(args.dir).resolve()
    hub = root / HUB_DIR
    hub.mkdir(parents=True, exist_ok=True)
    (hub / ".gitignore").write_text("*\n", encoding="utf-8")
    Board(hub / DB_NAME).close()
    load_policy(hub)
    print(f"已初始化黑板：{hub / DB_NAME}")
    print(f"安全策略：{hub / POLICY_FILE}（修改后运行 `agent-hub policy apply`）")
    if not args.no_agents:
        print("\n已生成 agent 配置：")
        for name, role, types in DEFAULT_AGENTS:
            existing = read_launch(hub, name)
            effective = candidate
            if effective is None and not args.agent and not args.command and existing is not None:
                effective = Candidate(existing["agent"], existing.get("name", existing["agent"]),
                                      existing.get("version", ""), profile=existing.get("profile", "generic"))
            write_agent_files(hub, name, role, types, candidate=effective)
            if candidate is not None:
                write_launch(hub, name, candidate)
                settings_path(hub, name).unlink(missing_ok=True)
            elif args.agent:
                remove_launch(hub, name)
            print(f"  {name:<14} {role.value:<13} {','.join(types) or '-'}")
        print("\n在项目目录分别打开终端，启动各个 agent：")
        for name, _, _ in DEFAULT_AGENTS:
            print(f"  agent-hub start {name}")
        if all(uses_claude(read_launch(hub, name)) for name, _, _ in DEFAULT_AGENTS):
            print("\nagent 运行在沙箱里：执行 agent 只能写自己的工作目录，主 agent 和验收 agent 对项目只读；默认不能联网。")
        else:
            print("\n按各实例的启动配置运行；非 Claude agent 没有 agent-hub 能配置的沙箱。")
    for warning in platform_problems(root)[1]:
        print(f"\n提醒：{warning}")
    if not (root / ".git").exists():
        print("\n提示：该目录还不是 git 仓库。agent 用 git 分支和 worktree 协作，请先运行 `git init` 并做一次初始提交。")


def select_candidate(args: argparse.Namespace) -> Candidate | None:
    agent_id = args.agent or CLAUDE_ID
    if args.command:
        if agent_id == CLAUDE_ID:
            if args.agent:
                raise SystemExit("自定义 ACP 命令请使用独立的 --agent ID；Claude 的适配器命令用 AGENT_HUB_ACP_AGENT 配置")
            agent_id = "custom"
        try:
            command = split_command(args.command)
        except (ValueError, TypeError) as e:
            raise SystemExit(f"启动命令格式不对：{e}") from None
        if not args.allow_unsandboxed:
            raise SystemExit("自定义 ACP 命令没有 agent-hub 沙箱配置；请加 --allow-unsandboxed 明确同意")
        return Candidate(agent_id, agent_id, "", command=command, via="自定义 ACP 命令")
    candidate = None
    if agent_id != CLAUDE_ID:
        registry = load_registry()
        try:
            candidate = find(registry, agent_id)
        except KeyError:
            raise SystemExit(f"ACP agent 清单里没有 {agent_id}。用 agent-hub agents scan --all 查看可用的 ID") from None
        if not candidate.runnable:
            raise SystemExit(f"{candidate.name} 现在无法启动：{candidate.problem}")
        if not candidate.sandboxed and not args.allow_unsandboxed:
            raise SystemExit(
                f"{candidate.name} 没有 agent-hub 能配置的沙箱：agent-hub 无法限制它能写哪些文件、能否联网，"
                "只会拒绝它请求授权的操作。确认要以无沙箱方式接入，请加上 --allow-unsandboxed"
            )
    return candidate


def cmd_add_agent(args: argparse.Namespace) -> None:
    db = find_db(args.db)
    role = Role(args.role)
    types = [t for t in (args.types or "").split(",") if t.strip()]
    if role == Role.WORKER and not types:
        raise SystemExit("执行 agent 需要用 --types 指定任务类型")
    hub = db.parent
    candidate = select_candidate(args)
    write_agent_files(hub, args.name, role, types, args.description or "", candidate=candidate)
    if candidate is None:
        remove_launch(hub, args.name)  # 默认的 Claude Code，沿用守护进程的全局设置
        print(f"已生成 {args.name} 的配置（Claude Code）。托管：agent-hub up；直接对话：agent-hub start {args.name}")
        return
    write_launch(hub, args.name, candidate)
    settings_path(hub, args.name).unlink(missing_ok=True)  # 不留下会被误认为生效的旧权限配置
    print(f"已生成 {args.name} 的配置（{candidate.name}，{candidate.via}）。由 agent-hub up 托管。")
    if not candidate.sandboxed:
        print("注意：这个 agent 以无沙箱方式运行，agent-hub 只会拒绝它请求授权的操作。")
    print(f"建议先确认它已登录：agent-hub agents scan --check")


def cmd_scan(args: argparse.Namespace) -> None:
    """列出本机可接入的 ACP agent（issue #14 第 2 步）。"""
    from .acp_runner import probe

    registry = load_registry(refresh=args.refresh)
    print(f"ACP agent 清单：{registry.source}，共 {len(registry.agents)} 个")
    if registry.note:
        print(f"  {registry.note}")
    found = scan(registry, include_all=args.all)
    connected: dict[str, list[str]] = {}
    try:
        hub = find_db(args.db).parent
        for name, _ in configured_agents(hub):
            launch = read_launch(hub, name)
            connected.setdefault(launch["agent"] if launch else CLAUDE_ID, []).append(name)
    except SystemExit:
        pass  # 不在 agent-hub 项目里也可以扫描
    if not found:
        print("\n本机没有发现可接入的 agent。用 --all 查看清单里的全部 agent。")
        return
    print("\n本机可接入的 agent：" if not args.all else "\n清单里的全部 agent：")
    for c in found:
        if args.check and c.runnable and c.found:  # 只探测本机发现的：没装的 npx 包会被下载并运行
            meta = {"claudeCode": {"options": {"allowDangerouslySkipPermissions": False}}} if c.sandboxed else {}
            env = dict(c.env)
            if c.sandboxed:
                env["CLAUDE_CODE_EXECUTABLE"] = c.installed or "claude"
            c.check = probe(c.command, env, meta)
        print(f"\n  {c.id}  {c.name}  v{c.version}")
        print(f"    状态：{c.status()}{'（' + c.installed + '）' if c.installed else ''}")
        if c.auth_hint:
            print(f"    登录信息：{c.auth_hint}")
        if c.check:
            print(f"    检查结果：{c.check}")
        print(f"    启动方式：{c.via}" if c.runnable else f"    无法启动：{c.problem}")
        print(f"    沙箱：{'agent-hub 生成 Claude Code 的沙箱配置' if c.sandboxed else 'agent-hub 无法为它配置沙箱，接入需加 --allow-unsandboxed'}")
        if c.id in connected:
            print(f"    已接入：{', '.join(connected[c.id])}")
    if args.check and args.all:
        print("\n--check 只探测本机发现的 agent；本机没装的不会被下载和运行。")
    if not args.check:
        print("\n这里的“已安装”“登录信息”只是本机线索；加 --check 会实际启动 agent 握手并新建一个会话（不发送任务），确认能否使用。")
    print("接入示例：agent-hub add-agent be-2 --role worker --types backend --agent <ID>")


def cmd_policy(args: argparse.Namespace) -> None:
    hub = find_db(args.db).parent
    if args.policy_cmd == "show":
        print(json.dumps(load_policy(hub), ensure_ascii=False, indent=2))
        return
    agents = [(name, role) for name, role in configured_agents(hub) if uses_claude(read_launch(hub, name))]
    for name, role in agents:
        write_agent_settings(hub, name, role)
    print(f"已按 {hub / POLICY_FILE} 重新生成 {len(agents)} 个 agent 的安全配置：{', '.join(n for n, _ in agents)}")
    print("正在运行的 agent 需要重启才会生效。")


RUNTIME_ZH = {"idle": "等待工作", "running": "运行中", "backoff": "等待重试", "rate_limited": "用量上限", "auth_required": "等待登录", "failed": "已暂停", "stopped": "已停止"}


def cmd_up(args: argparse.Namespace) -> None:
    import signal
    import threading

    from .supervisor import Supervisor, SupervisorConfig

    hub = find_db(args.db).parent
    config = SupervisorConfig(poll_interval=args.poll, run_timeout=args.run_timeout)
    sup = Supervisor(hub, args.names or None, config)
    check_platform(hub.parent, require_sandbox=any(
        AgentRuntime(slot.launch, config).needs_sandbox(hub) for slot in sup.slots.values()))
    claude_slots = [s for s in sup.slots.values() if uses_claude(s.launch)]
    if claude_slots and shutil.which(config.claude_cmd) is None:
        raise SystemExit(f"找不到 Claude Code（{config.claude_cmd}）。请先安装并登录，或用 AGENT_HUB_CLAUDE 指定路径")
    if claude_slots and config.launcher == "acp" and shutil.which(config.acp_agent[0]) is None:
        raise SystemExit(
            f"找不到 ACP agent 的启动命令 {config.acp_agent[0]}（默认通过 npx 运行 Claude Code 的 ACP 适配器，需要 Node.js）。"
            "请安装 Node.js，或用 AGENT_HUB_ACP_AGENT 指定适配器命令；"
            "也可以设置 AGENT_HUB_LAUNCHER=claude，改回直接运行 claude -p"
        )
    for s in sup.slots.values():
        if not uses_claude(s.launch) and shutil.which(s.launch["command"][0]) is None:
            raise SystemExit(f"{s.name} 的启动命令 {s.launch['command'][0]} 找不到。用 agent-hub agents scan 检查后重新 add-agent")
    if claude_slots:
        print(f"Claude Code 启动方式：{'ACP（' + ' '.join(config.acp_agent) + '）' if config.launcher == 'acp' else 'claude -p'}")
    for s in sup.slots.values():
        if not uses_claude(s.launch):
            print(f"{s.name}：{describe(s.launch)}，{s.launch.get('via', ' '.join(s.launch['command']))}")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: sup.stop())
    web = None
    if args.web:
        from .web import make_server

        web = make_server(Board(hub / DB_NAME, BoardConfig.from_env()), "127.0.0.1", args.port)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        print(f"看板：http://127.0.0.1:{web.server_address[1]}/")
    names = ", ".join(sup.slots)
    print(f"已托管 {len(sup.slots)} 个 agent：{names}")
    print("有待办时自动拉起对应的 agent，处理完自动退出；日志在 .agent-hub/logs/。按 Ctrl-C 或运行 agent-hub down 停止。")
    try:
        sup.run_forever()
    finally:
        if web is not None:
            web.shutdown()
            web.server_close()
    print("守护进程已停止。")


def cmd_down(args: argparse.Namespace) -> None:
    from .supervisor import stop_running

    pid = stop_running(find_db(args.db).parent)
    print("没有正在运行的守护进程。" if pid is None else f"已停止守护进程（pid {pid}）。")


def cmd_ps(board: Board, args: argparse.Namespace) -> None:
    runtime = board.list_runtime()
    if not runtime:
        print("没有守护进程托管的 agent。用 agent-hub up 启动。")
        return
    alive = any(r["supervised"] for r in runtime.values())
    print("守护进程：" + ("运行中" if alive else "未运行（以下是最后一次记录的状态）"))
    for name, r in runtime.items():
        state = RUNTIME_ZH.get(r["state"], r["state"]) if r["supervised"] or r["state"] == "stopped" else "未托管"
        pid = f"pid {r['pid']}" if r["pid"] else ""
        print(f"  {name:<14} {state:<6} 第 {r['run_count']} 轮  失败 {r['failures']}  {pid:<10} {r['detail']}")


def cmd_logs(board: Board, args: argparse.Namespace) -> None:
    from .supervisor import LOG_DIR

    logs = sorted((Path(board.path).parent / LOG_DIR / args.name).glob("*.log"))
    if not logs:
        print(f"{args.name} 还没有日志。")
        return
    for path in logs[-args.n:]:
        print(f"==> {path.name}")
        print(path.read_text(encoding="utf-8", errors="replace").rstrip())
        print()


SUB_ZH = {"preparing": "准备中", "queued": "排队中", "reviewing": "验收中", "passed": "通过", "rejected": "打回",
          "criteria_unclear": "标准不清", "superseded": "已被替代", "cancelled": "已取消", "failed": "发布失败",
          "legacy": "历史"}


def cmd_queue(board: Board, args: argparse.Namespace) -> None:
    """验收队列：准备中、排队中、验收中的版本。"""
    queue = board.list_queue()
    if not queue:
        print("验收队列是空的。")
        return
    for s in queue:
        t = board.get_task(s["task_id"])
        who = f" ← {s['reviewer']}" if s["reviewer"] else ""
        sha = s["sha"][:12] if s["sha"] else "（无快照）"
        print(f"  S{s['id']:<4} {SUB_ZH.get(s['status'], s['status']):<4} T{t['id']} {t['title']}  第 {s['attempt']} 次  {sha}{who}")


def reviewer_loop(hub: Path, name: str, poll: float = 3.0) -> None:
    """前台验收循环，复用守护进程的领取、配置、启动和回收路径。"""
    import subprocess

    from .supervisor import Supervisor, recover_review_runs

    sup = Supervisor(hub, [name])
    slot = sup.slots[name]
    runtime = AgentRuntime(slot.launch, sup.config)
    problem = runtime.check_command(interactive=runtime.claude)
    if problem:
        sup.board.close()
        raise SystemExit(problem)
    restored = recover_review_runs(sup.board, hub, [name])
    print(f"启动自查完成：恢复 {len(restored)} 个中断的验收运行。")
    if not runtime.claude:
        print(f"注意：{name} 以无沙箱方式运行；agent-hub 无法限制文件和网络访问。")
    print(f"{name} 开始等待验收任务（Ctrl-C 退出）……")
    try:
        while True:
            sup.board.touch(name)
            claim = sup.board.claim_submission(name)
            if claim is None:
                time.sleep(poll)
                continue
            slot.run = claim
            sub = claim["submission"]
            try:
                paths = sup.store.prepare_run(sup.ws, name, claim)
                claim["run_dir"] = str(paths["run_dir"])
                sup.board.set_run_dir(claim["run_id"], claim["run_dir"])
                runtime.prepare_review(hub, name, claim["run_id"], paths["run_dir"])
                cmd = sup.command(slot, claim)
                if runtime.claude:
                    spec_mcp = json.loads(json.dumps(slot.mcp_config))["mcpServers"]["agent-hub"]
                    spec_mcp["args"] += ["--mode", "review", "--run-id", str(claim["run_id"]),
                                         "--run-token", claim["token"]]
                    from .supervisor import REVIEW_PROMPT
                    cmd = runtime.command(hub, name, spec_mcp, REVIEW_PROMPT, paths["run_dir"],
                                          run_id=claim["run_id"], interactive=True)
                print(f"\n验收 S{sub['id']}（运行 R{claim['run_id']}），目录 {paths['run_dir']}")
                from .compat import new_group_kwargs
                slot.proc = subprocess.Popen(cmd, cwd=paths["run_dir"], **new_group_kwargs())
                sup.board.set_run_process(claim["run_id"], slot.proc.pid)
                slot.proc.wait()
            finally:
                sup._terminate(slot)
                slot.proc = None
                sup._close_run(slot, 0, False, None)
    finally:
        sup.board.close()


def check_platform(project: Path, *, require_sandbox: bool = True) -> None:
    """只为需要沙箱的实例限制平台；WSL2 下提醒 Windows 盘的性能差异。"""
    problem, warnings = (platform_problems(project) if require_sandbox else
                         platform_problems(project, require_sandbox=False))
    if problem:
        raise SystemExit(problem)
    for warning in warnings:
        print(f"提醒：{warning}")


def cmd_doctor(args: argparse.Namespace) -> None:
    """检查运行 agent-hub 需要的环境（Windows 安装脚本也会在 WSL2 里调用它）。"""
    import subprocess

    from .compat import IS_WINDOWS, wsl_version

    project = Path(args.dir).resolve()
    problems: list[str] = []

    def line(ok: bool | None, what: str, detail: str = "") -> None:
        mark = {True: "✓", False: "✗", None: "!"}[ok]
        print(f"  {mark} {what}{'：' + detail if detail else ''}")
        if ok is False:
            problems.append(what)

    print(f"agent-hub {__version__} 环境检查（项目目录：{project}）")
    # Claude Code 只是默认的 agent，不是 agent-hub 本身的依赖：项目里有 Claude Code agent 时才必需。
    # 还没有配置 agent（例如安装脚本在家目录里检查）时只提醒，不算失败。
    hub = project / HUB_DIR
    launches = [read_launch(hub, name) for name, _ in configured_agents(hub)] if (hub / "mcp").is_dir() else []
    need_claude: bool | None = any(uses_claude(x) for x in launches) if launches else None
    from .supervisor import SupervisorConfig
    config = SupervisorConfig()
    runtimes = [AgentRuntime(launch, config) for launch in launches]
    require_sandbox = any(runtime.needs_sandbox(hub) for runtime in runtimes)
    problem, warnings = (platform_problems(project) if require_sandbox else
                         platform_problems(project, require_sandbox=False))
    wsl = None if IS_WINDOWS else wsl_version()
    where = "原生 Windows" if IS_WINDOWS else (f"WSL{wsl}" if wsl else sys.platform)
    line(problem is None, "平台", f"{where}" + (f"。{problem}" if problem else ""))
    for warning in warnings:
        line(None, "项目位置", warning)
    line(sys.version_info >= (3, 11), "Python", sys.version.split()[0])
    need_npx = any(runtime.agent_command()[0].lower() in ("npx", "npx.cmd", "npx.exe") for runtime in runtimes)
    if need_claude is None:
        why = "还没有配置 agent；默认的 agent 使用 Claude Code，只接入其他 agent 时可以不装"
    elif need_claude:
        why = "项目里有使用 Claude Code 的 agent"
    else:
        why = "项目里的 agent 都不使用 Claude Code，不需要"

    def require(ok: bool, need: bool | None, what: str, detail: str) -> None:
        line(True if ok else (False if need else None), what, detail)

    line(bool(shutil.which("git")), "Git", shutil.which("git") or "没有找到")
    claude = shutil.which(config.claude_cmd)
    require(bool(claude), need_claude, "Claude Code", claude or f"没有找到（{why}）")
    npx = shutil.which("npx")
    require(bool(npx), need_npx, "Node.js（npx）", npx or "没有找到（Claude Code 的 ACP 适配器和 npx 方式启动的 agent 需要）")
    for (name, _), runtime in zip(configured_agents(hub), runtimes):
        command = runtime.agent_command()
        require(shutil.which(command[0]) is not None, True, f"{name} 启动命令", command[0])
    node_ok = False
    node_version = "没有找到 node"
    node = shutil.which("node")
    if node:
        try:
            result = subprocess.run([node, "-p", "process.versions.node"], check=True,
                                    capture_output=True, text=True, timeout=10)
            node_version = result.stdout.strip()
            node_ok = int(node_version.split(".", 1)[0]) >= 22
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            node_version = f"无法检查：{e}"
    need_node22 = any(runtime.claude and runtime.acp and any("@agentclientprotocol/claude-agent-acp@" in arg for arg in runtime.agent_command()) for runtime in runtimes)
    require(node_ok, need_node22, "Node.js 版本", node_version + "（Claude ACP 适配器需要 22 以上）")
    if not IS_WINDOWS and sys.platform.startswith("linux"):
        for exe, what in (("bwrap", "bubblewrap（沙箱）"), ("socat", "socat（沙箱网络）")):
            path = shutil.which(exe)
            # 沙箱是 Claude Code 的沙箱：项目里没有 Claude Code agent 时用不上
            require(bool(path), require_sandbox, what, path or "没有找到，用系统的包管理器安装（例如 sudo apt install bubblewrap socat）")
    if args.check:
        from .acp_runner import probe
        for (name, _), runtime in zip(configured_agents(hub), runtimes):
            if runtime.check_command() is not None or (runtime.claude and need_node22 and not node_ok):
                continue
            # doctor 始终用 ACP 握手；直接 CLI 模式没有无任务登录探测接口。
            if not runtime.acp:
                line(None, f"{name} 登录", "直接 CLI 模式，请使用 agent 自己的登录命令确认")
                continue
            mcp = {"command": sys.executable, "args": []}
            spec = runtime.spec(mcp, "", project, settings_path(hub, name))
            result = probe(spec["agent"]["command"], spec["agent"]["env"], spec["session_meta"])
            label = "Claude Code 登录" if runtime.claude else f"{name} 登录"
            line(result == "可以使用", label, result)
    elif need_claude is not False:
        line(None, "Claude Code 登录", "未检查；加 --check 会按项目配置确认登录")
    if problems:
        raise SystemExit(f"\n有 {len(problems)} 项需要处理：{'、'.join(problems)}")
    print("\n环境检查通过。")


def cmd_start(args: argparse.Namespace) -> None:
    hub = find_db(args.db).parent
    if not (hub / "mcp" / f"{args.name}.json").exists():
        raise SystemExit(f"没有名为 {args.name} 的 agent。可用：{', '.join(n for n, _ in configured_agents(hub)) or '无'}")
    role = dict(configured_agents(hub))[args.name]
    from .supervisor import CYCLE_PROMPT, SupervisorConfig
    import subprocess

    launch = read_launch(hub, args.name)
    runtime = AgentRuntime(launch, SupervisorConfig())
    if not args.print:
        check_platform(hub.parent, require_sandbox=runtime.needs_sandbox(hub))
    if role == Role.REVIEWER and not args.print:
        return reviewer_loop(hub, args.name)
    mcp = json.loads((hub / "mcp" / f"{args.name}.json").read_text(encoding="utf-8"))["mcpServers"]["agent-hub"]
    prompt = args.prompt
    if not runtime.claude:
        mcp["args"] += ["--mode", "cycle"]
        if prompt == START_PROMPT:
            prompt = CYCLE_PROMPT
    cwd = worker_root(hub.parent, args.name) if role == Role.WORKER else hub.parent
    cmd = runtime.command(hub, args.name, mcp, prompt, cwd, interactive=runtime.claude)
    if args.print:
        print(subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd))
        return
    problem = runtime.check_command(interactive=runtime.claude)
    if problem:
        raise SystemExit(problem)
    runtime.prepare(hub, args.name, role)
    if not runtime.claude:
        print(f"注意：{args.name} 以无沙箱方式运行；agent-hub 无法限制文件和网络访问。")
    cwd.mkdir(parents=True, exist_ok=True)
    if runtime.claude:
        os.chdir(cwd)
        os.execvp(cmd[0], cmd)
    else:
        from .compat import kill_tree, new_group_kwargs, request_stop
        proc = subprocess.Popen(cmd, cwd=cwd, **new_group_kwargs())
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            request_stop(proc)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
                proc.wait()
            raise
        if code:
            raise SystemExit(code)


def cmd_status(board: Board, args: argparse.Namespace) -> None:
    """汇总需要人处理的事项。"""
    need = False
    for g in board.list_goals(GoalStatus.PLAN_REVIEW):
        need = True
        print(f"[待审批拆分] G{g['id']} {g['title']}   → agent-hub goal show {g['id']} / goal approve {g['id']}")
        for t in board.list_tasks(goal_id=g["id"], status="draft"):
            if not t["assignee"]:
                for w in board.type_warnings(t["type"]):
                    print(f"    ⚠ T{t['id']}：{w}")
    for g in board.list_goals(GoalStatus.AWAITING_ACCEPTANCE):
        need = True
        print(f"[待确认交付] G{g['id']} {g['title']}   → agent-hub goal accept {g['id']}")
    for t in board.list_tasks(status="escalated"):
        need = True
        print(f"[已升级] T{t['id']} {t['title']}：{t['escalation_reason']}")
    for m in board.human_messages(include_read=args.all):
        need = need or m["unread"]
        where = f"T{m['task_id']}" if m["task_id"] else (f"G{m['goal_id']}" if m["goal_id"] else "")
        tag = "新留言" if m["unread"] else "留言"
        print(f"[{tag}] {m['created_at']} {m['author']} {where}：{m['content']}")
    if not need:
        print("目前没有需要你处理的事项。")
    print("\nagent：")
    for a in board.list_agents():
        busy = f" 正在处理 {','.join(f'T{i}' for i in a['busy_with'])}" if a["busy_with"] else ""
        print(f"  {a['name']:<14} {a['role']:<13} {a['status']:<8}{busy}")
    active = board.list_goals(GoalStatus.ACTIVE)
    if active:
        print("\n进行中的目标：")
        for g in active:
            counts = "，".join(f"{STATUS_ZH.get(k, k)} {v}" for k, v in g["task_counts"].items())
            print(f"  G{g['id']} {g['title']}（{counts}）")


def cmd_goal(board: Board, args: argparse.Namespace) -> None:
    a = args.goal_cmd
    if a == "new":
        g = board.create_goal(args.title, args.description or "", category=args.category)
        who = f"由 {g['owner']} 负责拆分" if g["owner"] else "主 agent 会来拆分任务"
        print(f"已创建目标 G{g['id']}：{g['title']}{'（分类：' + g['category'] + '）' if g['category'] else ''}。{who}。")
    elif a == "list":
        for g in board.list_goals(args.status, owner=args.owner):
            counts = "，".join(f"{STATUS_ZH.get(k, k)} {v}" for k, v in g["task_counts"].items())
            who = f"[{g['category'] or '-'} / {g['owner'] or '未分派'}]"
            print(f"  G{g['id']:<4} {zh(g['status']):<34} {who:<24} {g['title']}  {counts}")
    elif a == "assign":
        g = board.reassign_goal(args.id, HUMAN, owner=args.to, category=args.category, reason=args.message or "")
        print(f"G{g['id']} 现在由 {g['owner']} 负责{'（分类：' + g['category'] + '）' if g['category'] else ''}。")
    elif a == "show":
        g = board.get_goal(args.id)
        print(f"G{g['id']}  {g['title']}   状态：{zh(g['status'])}")
        print(f"  分类：{g['category'] or '-'}   负责的主 agent：{g['owner'] or '未分派'}")
        if g["description"]:
            print("  " + g["description"].replace("\n", "\n  "))
        print("\n任务：")
        for t in g["tasks"]:
            print_task_line(t)
            if t["status"] in ("draft", "assigned", "blocked") and not t["assignee"]:
                for w in board.type_warnings(t["type"]):
                    print(f"         ⚠ {w}")
            if args.verbose:
                for i, c in enumerate(t["acceptance_criteria"], 1):
                    print(f"         {i}. {c}")
        if g["messages"]:
            print("\n留言：")
            for m in g["messages"]:
                print(f"  [{m['created_at']}] {m['author']}：{m['content']}")
    elif a == "approve":
        g = board.approve_plan(args.id)
        print(f"已批准 G{g['id']} 的拆分，任务进入执行队列。")
    elif a == "reject":
        board.reject_plan(args.id, args.message)
        print(f"已打回 G{args.id} 的拆分，主 agent 会根据意见修改。")
    elif a == "accept":
        board.accept_goal(args.id)
        print(f"已确认交付 G{args.id}。")
    elif a == "reopen":
        board.reopen_goal(args.id, args.message)
        print(f"已重新打开 G{args.id}，主 agent 会补充任务。")
    elif a == "cancel":
        board.cancel_goal(args.id)
        print(f"已取消 G{args.id}。")


def cmd_task(board: Board, args: argparse.Namespace) -> None:
    a = args.task_cmd
    if a == "list":
        for t in board.list_tasks(goal_id=args.goal, status=args.status):
            print_task_line(t)
    elif a == "show":
        print_task_detail(board.get_task(args.id))
    elif a == "cancel":
        board.cancel_task(HUMAN, args.id, args.message or "")
        print(f"已取消 T{args.id}。")


def cmd_set_types(board: Board, args: argparse.Namespace) -> None:
    a = board.set_agent_types(args.name, [] if args.types.strip() == "-" else args.types.split(","))
    what = "分管的分类" if a["role"] == Role.ORCHESTRATOR else "任务类型"
    print(f"{a['name']} 的{what}已改为：{', '.join(a['types']) or '通用（不分管特定分类）'}（立即生效，无需重启）")
    cfg = board_dir(board) / "mcp" / f"{a['name']}.json"
    if cfg.exists():
        write_mcp_config(board_dir(board), a["name"], Role(a["role"]), a["types"], a["description"])
        print(f"已同步更新配置：{cfg}（下次启动沿用新类型）")


def cmd_web(board: Board, args: argparse.Namespace) -> None:
    from .web import make_server

    try:
        server = make_server(board, args.host, args.port, args.allow_remote)
    except (ValueError, OSError) as e:
        raise SystemExit(f"错误：{e}") from None
    host, port = server.server_address[:2]
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"看板已启动：http://{shown}:{port}/   （黑板：{board.path}）")
    if args.allow_remote:
        print("警告：看板没有登录功能，能访问这个地址的人都可以审批和取消任务。")
    print("按 Ctrl-C 停止。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def board_dir(board: Board) -> Path:
    return Path(board.path).resolve().parent


def cmd_agents(board: Board, args: argparse.Namespace) -> None:
    hub = Path(board.path).parent
    for a in board.list_agents():
        agent = describe(read_launch(hub, a["name"])) if (hub / "mcp" / f"{a['name']}.json").exists() else "-"
        print(f"  {a['name']:<14} {a['role']:<13} {','.join(a['types']) or '-':<18} {agent:<20} {a['status']:<8} "
              f"最后活动 {a['last_seen']}")


def cmd_msg(board: Board, args: argparse.Namespace) -> None:
    m = board.post_message(HUMAN, args.text, task_id=args.task, goal_id=args.goal, recipient=args.to)
    print(f"已留言（#{m['id']}）。")


def cmd_events(board: Board, args: argparse.Namespace) -> None:
    last = 0
    while True:
        evs = board.list_events(limit=args.n, after_id=last)
        for e in evs:
            where = " ".join(x for x in (f"G{e['goal_id']}" if e["goal_id"] else "", f"T{e['task_id']}" if e["task_id"] else "") if x)
            print(f"{e['created_at']}  {e['actor']:<14} {e['kind']:<20} {where:<10} {e['detail']}")
            last = e["id"]
        if not args.follow:
            break
        time.sleep(2)


# ---------------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-hub", description="多 agent 协作工作环境：人用的命令行工具")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--db", help="黑板数据库路径（默认向上查找 .agent-hub/board.db）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="在项目目录初始化黑板和默认的 3 个 agent 配置")
    s.add_argument("dir", nargs="?", default=".")
    s.add_argument("--no-agents", action="store_true", help="不生成默认 agent 配置")
    s.add_argument("--agent", help="三个初始实例使用的 ACP agent ID（默认 Claude Code）")
    s.add_argument("--command", help="自定义 ACP 启动命令，支持 shell 引号或 JSON 数组；无需查询清单")
    s.add_argument("--allow-unsandboxed", action="store_true", help="同意以无沙箱方式接入")

    s = sub.add_parser("add-agent", help="增加一个 agent，生成它的 MCP 配置和安全配置")
    s.add_argument("name")
    s.add_argument("--role", required=True, choices=[r.value for r in Role])
    s.add_argument("--types", help="执行 agent：任务类型，逗号分隔（必填）；主 agent：分管的分类，不填表示通用主 agent")
    s.add_argument("--description")
    s.add_argument("--agent", help="用哪个 ACP agent（清单里的 ID，见 agent-hub agents scan；默认 Claude Code）")
    s.add_argument("--command", help="自定义 ACP 启动命令，支持 shell 引号或 JSON 数组；无需查询清单")
    s.add_argument("--allow-unsandboxed", action="store_true",
                   help="确认以无沙箱方式接入没有 agent-hub 沙箱配置的 agent")

    s = sub.add_parser("start", help="前台启动所选 agent；Claude 直接对话，其他 ACP agent 处理一轮待办")
    s.add_argument("name")
    s.add_argument("--prompt", default=START_PROMPT, help="启动后的第一句话")
    s.add_argument("--print", action="store_true", help="只打印启动命令，不执行")

    s = sub.add_parser("up", help="一键托管所有 agent：有待办时自动拉起，异常时自动重启")
    s.add_argument("names", nargs="*", help="只托管这些 agent（默认全部）")
    s.add_argument("--web", action="store_true", help="同时启动网页看板")
    s.add_argument("--port", type=int, default=8780, help="看板端口")
    s.add_argument("--poll", type=float, default=3.0, help="检查黑板的间隔秒数")
    s.add_argument("--run-timeout", type=float, default=1800.0, help="单轮最长运行秒数，超时终止")

    sub.add_parser("down", help="停止 agent-hub up 启动的守护进程")
    s = sub.add_parser("doctor", help="检查运行 agent-hub 需要的环境（平台、Git、Claude Code、Node.js、沙箱依赖）")
    s.add_argument("dir", nargs="?", default=".", help="项目目录（默认当前目录）")
    s.add_argument("--check", action="store_true", help="按配置实际启动各 ACP agent，握手确认可用和登录状态")
    sub.add_parser("ps", help="查看守护进程托管的 agent 进程状态")
    sub.add_parser("queue", help="查看验收队列（排队中和验收中的版本）")
    s = sub.add_parser("logs", help="查看 agent 最近几轮的日志")
    s.add_argument("name")
    s.add_argument("-n", type=int, default=1, help="显示最近几轮（默认 1）")

    s = sub.add_parser("policy", help="查看或重新应用 agent 安全策略")
    ps = s.add_subparsers(dest="policy_cmd", required=True)
    ps.add_parser("show", help="显示当前策略")
    ps.add_parser("apply", help="按 policy.json 重新生成所有 agent 的安全配置")

    s = sub.add_parser("status", help="查看需要你处理的事项和整体进度")
    s.add_argument("--all", action="store_true", help="同时显示已读的留言")

    s = sub.add_parser("web", help="启动网页看板")
    s.add_argument("--host", default="127.0.0.1", help="监听地址（默认只允许本机访问）")
    s.add_argument("--port", type=int, default=8780)
    s.add_argument("--allow-remote", action="store_true", help="允许监听非本机地址（看板没有登录功能，慎用）")

    s = sub.add_parser("set-types", help="修改执行 agent 的任务类型，或主 agent 分管的分类（立即生效）")
    s.add_argument("name")
    s.add_argument("types", help="逗号分隔，如 backend,frontend,docs；主 agent 用 - 表示通用（不分管特定分类）")

    g = sub.add_parser("goal", help="目标：新建、查看、审批、交付")
    gs = g.add_subparsers(dest="goal_cmd", required=True)
    x = gs.add_parser("new", help="提交一个新目标")
    x.add_argument("title")
    x.add_argument("-d", "--description")
    x.add_argument("-c", "--category", help="分类，交给分管这个分类的主 agent（不填交给通用主 agent）")
    x = gs.add_parser("list")
    x.add_argument("--status")
    x.add_argument("--owner", help="只看某个主 agent 负责的目标")
    x = gs.add_parser("assign", help="改派目标：指定负责的主 agent，或改分类后按规则重新分派")
    x.add_argument("id", type=int)
    who = x.add_mutually_exclusive_group(required=True)
    who.add_argument("--to", help="新的负责人（主 agent 名字）")
    who.add_argument("--category", help="新的分类，按规则重新分派")
    x.add_argument("-m", "--message", help="原因，会留言给接手的主 agent")
    x = gs.add_parser("show")
    x.add_argument("id", type=int)
    x.add_argument("-v", "--verbose", action="store_true", help="同时显示每个任务的验收标准")
    for name, helptext in (("approve", "批准任务拆分"), ("accept", "确认交付"), ("cancel", "取消目标")):
        gs.add_parser(name, help=helptext).add_argument("id", type=int)
    for name, helptext in (("reject", "打回任务拆分"), ("reopen", "交付不满意，重新打开")):
        x = gs.add_parser(name, help=helptext)
        x.add_argument("id", type=int)
        x.add_argument("-m", "--message", required=True)

    t = sub.add_parser("task", help="任务：查看、取消")
    ts = t.add_subparsers(dest="task_cmd", required=True)
    x = ts.add_parser("list")
    x.add_argument("--goal", type=int)
    x.add_argument("--status")
    ts.add_parser("show").add_argument("id", type=int)
    x = ts.add_parser("cancel")
    x.add_argument("id", type=int)
    x.add_argument("-m", "--message")

    s = sub.add_parser("agents", help="查看已接入的 agent；agents scan 列出本机可接入的 agent")
    asub = s.add_subparsers(dest="agents_cmd")
    s = asub.add_parser("scan", help="列出本机可接入的 ACP agent（以 ACP 官方清单为候选）")
    s.add_argument("--all", action="store_true", help="列出清单里的全部 agent，而不只是本机发现的")
    s.add_argument("--refresh", action="store_true", help="重新获取 ACP agent 清单（默认缓存 24 小时）")
    s.add_argument("--check", action="store_true", help="实际启动 agent 握手并新建会话，确认能否使用、是否已登录")

    m = sub.add_parser("msg", help="给 agent 留言")
    m.add_argument("text")
    m.add_argument("--task", type=int)
    m.add_argument("--goal", type=int)
    m.add_argument("--to", help="收件 agent 名字")

    e = sub.add_parser("events", help="查看事件流水")
    e.add_argument("-n", type=int, default=30)
    e.add_argument("-f", "--follow", action="store_true", help="持续输出新事件")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "init":
            return cmd_init(args)
        if args.cmd == "add-agent":
            return cmd_add_agent(args)
        if args.cmd == "start":
            return cmd_start(args)
        if args.cmd == "policy":
            return cmd_policy(args)
        if args.cmd == "up":
            return cmd_up(args)
        if args.cmd == "doctor":
            return cmd_doctor(args)
        if args.cmd == "down":
            return cmd_down(args)
        if args.cmd == "agents" and args.agents_cmd == "scan":
            return cmd_scan(args)
        board = Board(find_db(args.db), BoardConfig.from_env())
        {
            "status": cmd_status, "goal": cmd_goal, "task": cmd_task,
            "agents": cmd_agents, "msg": cmd_msg, "events": cmd_events, "set-types": cmd_set_types, "web": cmd_web,
            "ps": cmd_ps, "logs": cmd_logs, "queue": cmd_queue,
        }[args.cmd](board, args)
    except BoardError as e:
        raise SystemExit(f"错误：{e}") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
