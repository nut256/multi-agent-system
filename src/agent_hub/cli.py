"""人用的命令行工具：初始化工作区、提交目标、审批、查看进度、留言。"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil  # noqa: F401 — 测试通过 cli.shutil 替换 which
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .acp_agents import LaunchMissing, describe, launch_lock, load_registry, migrate_legacy_launches, read_launch, scan
from .onboarding import configured_agents, write_agent_files, write_mcp_config  # noqa: F401 — 测试和旧代码从这里引用
from .board import HUMAN, Board, BoardConfig, BoardError
from .compat import platform_problems, safe_python_env
from .models import GoalStatus, Role
from .permissions import POLICY_FILE, load_policy
from .runtime import AgentRuntime

HUB_DIR = ".agent-hub"
DB_NAME = "board.db"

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

def cmd_init(args: argparse.Namespace) -> None:
    """只建黑板和策略文件；接入哪些 agent、担任什么角色由用户决定（add-agent，或之后的引导界面）。"""
    root = Path(args.dir).resolve()
    hub = root / HUB_DIR
    hub.mkdir(parents=True, exist_ok=True)
    (hub / ".gitignore").write_text("*\n", encoding="utf-8")
    Board(hub / DB_NAME).close()
    load_policy(hub)
    print(f"已初始化黑板：{hub / DB_NAME}")
    print(f"安全策略：{hub / POLICY_FILE}（修改后运行 `agent-hub policy apply`）")
    migrated = migrate_legacy_launches(hub)
    if migrated:
        print(f"已为旧项目的 {len(migrated)} 个 agent 补写启动配置：{', '.join(migrated)}")
    agents = configured_agents(hub)
    if agents:
        print("\n已接入的 agent：" + "、".join(f"{n}（{r.value}）" for n, r in agents))
    else:
        print("\n还没有接入 agent。先查看本机可接入的 agent 和登录状态，再按角色接入，例如：")
        print("  agent-hub agents scan --check")
        print("  agent-hub add-agent lead --role orchestrator --agent <ID>")
        print("  agent-hub add-agent dev --role worker --types backend --agent <ID>")
        print("  agent-hub add-agent qa --role reviewer --agent <ID>")
    for warning in platform_problems(root)[1]:
        print(f"\n提醒：{warning}")
    if not (root / ".git").exists():
        print("\n提示：该目录还不是 git 仓库。agent 用 git 分支和 worktree 协作，请先运行 `git init` 并做一次初始提交。")


def cmd_add_agent(args: argparse.Namespace) -> None:
    from .onboarding import SetupError, add_agent

    hub = find_db(args.db).parent
    role = Role(args.role)
    if role == Role.WORKER and not [t for t in (args.types or "").split(",") if t.strip()]:
        raise SystemExit("执行 agent 需要用 --types 指定任务类型")
    if not args.agent and not args.command:
        raise SystemExit("请用 --agent <ID> 指定 agent（agent-hub agents scan 查看本机可接入的 agent），"
                         "或用 --command 指定 ACP 启动命令")
    try:
        launch = add_agent(hub, args.name, role, agent_id=args.agent, command=args.command, types=args.types,
                           description=args.description or "", no_sandbox=args.no_sandbox, domains=args.domains,
                           home_paths=args.home or None)
    except SetupError as e:
        hint = "，请加上 --no-sandbox" if "沙箱里运行" in str(e) else ""
        raise SystemExit(f"{e}{hint}") from None
    print(f"已接入 {args.name}（{role.value}，{launch.get('name') or launch.get('agent')}，{launch.get('via', '')}）。"
          "托管：agent-hub up")
    if not launch["sandbox"]:
        print("注意：这个 agent 无沙箱运行，agent-hub 无法限制它能写哪些文件、能否联网，只会拒绝它请求授权的操作。")
    else:
        from .sandbox import suggested_domains

        allowed = launch.get("allowed_domains", [])
        print(f"沙箱放行的域名：{'、'.join(allowed) if allowed else '无'}")
        missing = [d for d in suggested_domains(launch) if d not in allowed]
        if not allowed:
            hint = f"建议：{'、'.join(missing)}；" if missing else ""
            print(f"它在沙箱里还连不上模型服务。{hint}用 agent-hub network {args.name} add <域名>"
                  f"{'（或 suggested）' if missing else ''} 放行它的模型服务")
    print("确认它能启动、已登录：agent-hub doctor --check")


def _ask(prompt: str, default: str = "") -> str:
    try:
        value = input(f"{prompt}{f'（回车：{default}）' if default else ''}：").strip()
    except EOFError:
        value = ""
    return value or default


def _yes(prompt: str, default: bool = True) -> bool:
    value = _ask(f"{prompt} [{'Y/n' if default else 'y/N'}]").lower()
    return default if not value else value in ("y", "yes", "是", "好")


def cmd_setup(args: argparse.Namespace) -> None:
    """引导配置（#30 第 5 步）：和看板的引导界面同样的步骤，给没有浏览器的环境用。"""
    from .onboarding import (SetupError, add_agent, default_name, environment_checks, finish_setup, instances,
                             mark_setup_started, scan_candidates, set_domains)

    if not sys.stdin.isatty() and not args.yes_tty:
        raise SystemExit("agent-hub setup 需要在终端里交互运行；没有终端时用 add-agent、network、login 命令配置")
    try:
        hub = find_db(args.db).parent
    except SystemExit:
        root = Path(args.dir).resolve()
        cmd_init(argparse.Namespace(dir=str(root)))
        hub = root / HUB_DIR
    project = hub.parent
    mark_setup_started(hub)

    print("\n第 1 步：环境检查")
    env = environment_checks(project, platform_problems=platform_problems)
    for c in env["checks"]:
        if c.get("agent") is None and c["what"] not in ("agent", "登录"):
            print(f"  {({True: '✓', False: '✗', None: '!'})[c['ok']]} {c['what']}{'：' + c['detail'] if c['detail'] else ''}")
    if env["problems"] and not _yes("有需要处理的项（见上面的 ✗）。先继续配置？", default=False):
        raise SystemExit("处理后重新运行 agent-hub setup")

    print("\n第 2 步：选择 agent，安排角色")
    found = [c for c in scan_candidates(hub)["agents"] if c["runnable"]]
    if not found:
        print("  本机没有发现可接入的 agent。安装一个支持 ACP 的 agent 后重新运行；"
              "或用 agent-hub add-agent <名字> --role <角色> --command '<ACP 启动命令>' 接入自定义命令。")
    for i, c in enumerate(found, 1):
        extra = "" if c["sandboxed"] else "，不能在沙箱里运行"
        print(f"  {i}. {c['name']}（{c['id']}，{c['status']}{extra}）")
    roles = {"1": "orchestrator", "2": "worker", "3": "reviewer"}
    role_zh = {"orchestrator": "主 agent", "worker": "执行 agent", "reviewer": "验收 agent"}
    while found:
        have = instances(hub)
        if have:
            print("  已接入：" + "、".join(f"{a['name']}（{role_zh[a['role']]}，{a.get('agent_name', '?')}）" for a in have))
        missing = [r for r in ("orchestrator", "worker", "reviewer") if r not in {a["role"] for a in have}]
        hint = f"还缺 {'、'.join(role_zh[r] for r in missing)}；" if missing else ""
        choice = _ask(f"  {hint}添加实例：1 主 agent，2 执行 agent，3 验收 agent，回车结束",
                      "1" if "orchestrator" in missing else ("2" if "worker" in missing else
                                                             ("3" if "reviewer" in missing else "")))
        if not choice:
            break
        if choice not in roles:
            print("  请输入 1、2 或 3")
            continue
        role = roles[choice]
        pick = _ask("  用哪个 agent（序号）", "1")
        if not pick.isdigit() or not 1 <= int(pick) <= len(found):
            print("  没有这个序号")
            continue
        c = found[int(pick) - 1]
        name = _ask("  实例名字", default_name(hub, role))
        types = ""
        if role == "worker":
            types = _ask("  任务类型（逗号分隔，例如 backend,frontend）", "backend")
        elif role == "orchestrator":
            types = _ask("  分管的分类（逗号分隔；回车表示通用主 agent）")
        no_sandbox = False
        if not c["sandboxed"]:
            no_sandbox = _yes(f"  {c['name']} 不能在沙箱里运行。确认无沙箱运行（agent-hub 无法限制它的文件和网络访问）？",
                              default=False)
            if not no_sandbox:
                continue
        try:
            add_agent(hub, name, role, agent_id=c["id"], types=types, no_sandbox=no_sandbox)
            print(f"  已接入 {name}")
        except SetupError as e:
            print(f"  没有接入：{e}")

    print("\n第 3 步：放行模型服务的域名（沙箱里只能连接放行的域名）")
    for a in instances(hub):
        if not a.get("sandbox"):
            continue
        rest = [x for x in a.get("suggested_domains", []) if x not in a.get("allowed_domains", [])]
        print(f"  {a['name']}：已放行 {'、'.join(a['allowed_domains']) or '无'}")
        add = []
        if rest and _yes(f"  放行建议的域名 {'、'.join(rest)}？"):
            add += rest
        more = _ask("  其他要放行的域名（逗号分隔，回车跳过）")
        if more:
            add.append(more)
        if add:
            try:
                print(f"  已放行：{'、'.join(set_domains(hub, a['name'], add=add)['allowed'])}")
            except SetupError as e:
                print(f"  没有修改：{e}")

    print("\n第 4 步：登录")
    for a in instances(hub):
        runtime, ctx = _login_runtime(hub, a["name"])
        from .auth import login_status

        status = login_status(runtime, ctx)
        _print_status(a["name"], status)
        if status["state"] in ("authenticated", "not_required"):
            continue
        if _yes(f"  现在登录 {a['name']}？"):
            try:
                main(["--db", str(hub / DB_NAME), "login", a["name"]])
            except SystemExit as e:
                if e.code not in (None, 0):
                    print(f"  {a['name']} 还没有登录{'：' + str(e.code) if isinstance(e.code, str) else ''}。"
                          f"之后运行 agent-hub login {a['name']}")

    print("\n第 5 步：完成")
    try:
        start = _yes("现在在后台启动守护进程？")
        result = finish_setup(hub, start=start)
    except SetupError as e:
        raise SystemExit(f"还没有完成：{e}。重新运行 agent-hub setup") from None
    if result["missing_roles"]:
        print(f"提醒：还没有{'、'.join(role_zh[r] for r in result['missing_roles'])}，相关的工作不会有人处理。")
    if result["error"]:
        print(f"配置已保存，但守护进程没有启动：{result['error']}。处理后运行 agent-hub up（日志 {result['log']}）。")
    elif result["started"]:
        print(f"守护进程已在后台启动（pid {result['daemon']}，日志 {result['log']}）。")
    elif result["daemon"]:
        print(f"守护进程已经在运行（pid {result['daemon']}），会自动托管新接入的 agent。")
    else:
        print("用 agent-hub up --web 启动守护进程和看板。")
    print("配置完成。之后可以在看板的 agent 管理页增删 agent、改放行域名、重新登录。")


def cmd_remove_agent(args: argparse.Namespace) -> None:
    from .onboarding import SetupError, remove_agent

    hub = find_db(args.db).parent
    try:
        result = remove_agent(hub, args.name)
    except SetupError as e:
        raise SystemExit(f"错误：{e}") from None
    print(f"已移除 {args.name}。" + (f"退回任务：{', '.join(f'T{i}' for i in result['released_tasks'])}。"
                                    if result["released_tasks"] else "") +
          (f"交给通用主 agent 的目标：{', '.join(f'G{i}' for i in result['released_goals'])}。"
           if result["released_goals"] else ""))
    print("运行中的守护进程会自动停止托管它。")


STATE_ZH = {"authenticated": "已登录", "unauthenticated": "未登录", "not_required": "不需要登录", "unknown": "未知"}


def _login_runtime(hub: Path, name: str) -> tuple[AgentRuntime, Any]:
    roles = dict(configured_agents(hub))
    if name not in roles:
        raise SystemExit(f"没有名为 {name} 的 agent。可用：{', '.join(roles) or '无'}")
    try:
        runtime = AgentRuntime(read_launch(hub, name))
    except LaunchMissing as e:
        raise SystemExit(str(e)) from None
    return runtime, runtime.context(hub, name, roles[name], hub.parent, probe=True)


def _print_status(name: str, status: dict[str, Any]) -> None:
    line = f"{name}：{STATE_ZH.get(status['state'], status['state'])}"
    if status.get("accounts"):
        line += f"（{'、'.join(status['accounts'])}）"
    if status.get("error"):
        line += f"，检查失败：{status['error']}"
    print(line)
    if status.get("missing_secrets"):
        print(f"  系统钥匙串里还没有：{'、'.join(status['missing_secrets'])}（agent-hub login {name} --api-key <变量名>）")


def cmd_login(args: argparse.Namespace) -> None:
    """登录（#30 第 4 步）：查看状态，用 agent 自己给出的方式登录，或把 API key 存进系统钥匙串。"""
    import getpass

    from .auth import AuthError, authenticate, display_command, login_status, run_in_this_terminal, terminal_command
    from .onboarding import SetupError, remove_api_key, set_api_key

    hub = find_db(args.db).parent
    names = [n for n, _ in configured_agents(hub)] if args.all else [args.name]
    if not args.all and not args.name:
        raise SystemExit("请给出 agent 的名字，或用 --all 查看全部")
    if args.all:
        for name in names:
            runtime, ctx = _login_runtime(hub, name)
            _print_status(name, login_status(runtime, ctx))
        return
    name = args.name
    runtime, ctx = _login_runtime(hub, name)
    try:
        if args.api_key:
            value = getpass.getpass(f"{args.api_key} 的值（输入时不显示，存进系统钥匙串）：")
            set_api_key(hub, name, args.api_key, value)
            print(f"已把 {args.api_key} 存进系统钥匙串；每一轮运行时交给 {name}（同一种 agent 的实例共用）。")
            runtime, ctx = _login_runtime(hub, name)
            _print_status(name, login_status(runtime, ctx))
            return
        if args.remove_key:
            removed = remove_api_key(hub, name, args.remove_key)
            print(f"已{'从系统钥匙串删除' if removed else '不再使用'} {args.remove_key}。")
            return
    except SetupError as e:
        raise SystemExit(f"错误：{e}") from None
    except AuthError as e:
        raise SystemExit(f"错误：{e}") from None
    status = login_status(runtime, ctx)
    _print_status(name, status)
    if args.status or (status["state"] in ("authenticated", "not_required") and not args.method):
        return
    methods = status["methods"]
    if not methods:
        print(f"{name} 没有给出登录方式。请按它自己的说明登录，或用 --api-key 保存 API key。")
        return
    if args.method:
        method = next((m for m in methods if m["id"] == args.method), None)
        if method is None:
            raise SystemExit(f"{name} 没有登录方式 {args.method}。可用：{', '.join(m['id'] for m in methods)}")
    elif len(methods) == 1:
        method = methods[0]
    else:
        print("登录方式：")
        for i, m in enumerate(methods, 1):
            print(f"  {i}. {m['name']}（{m['id']}）{'：' + m['description'] if m.get('description') else ''}")
        if not sys.stdin.isatty():
            print(f"用 agent-hub login {name} --method <ID> 选择一种。")
            return
        choice = input("选择（序号）：").strip()
        if not choice.isdigit() or not 1 <= int(choice) <= len(methods):
            raise SystemExit("没有选择登录方式")
        method = methods[int(choice) - 1]
    if method["type"] == "terminal":
        command, env = terminal_command(runtime, ctx, method)
        print(f"在这个终端里运行 {method['name']} 的登录命令：{display_command(command, method)}")
        run_in_this_terminal(command, env)
    else:
        print(f"交给 {name} 处理 {method['name']}（它可能会打开浏览器），完成后回到这里……")
        try:
            authenticate(runtime, ctx, method["id"])
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"登录没有完成：{e}") from None
    status = login_status(runtime, ctx)
    _print_status(name, status)
    if status["state"] != "authenticated":
        raise SystemExit(1)


def cmd_network(args: argparse.Namespace) -> None:
    """查看、增加、移除一个实例在沙箱里放行的域名。运行中的实例立即同步，下一个连接就按新列表判断。"""
    from .onboarding import SetupError, set_domains
    from .sandbox import suggested_domains

    hub = find_db(args.db).parent
    try:
        launch = read_launch(hub, args.name)
    except LaunchMissing as e:
        raise SystemExit(str(e)) from None
    allowed = list(launch.get("allowed_domains", []))
    if args.action in ("add", "remove"):
        if not args.domains:
            raise SystemExit(f"请给出要{'放行' if args.action == 'add' else '移除'}的域名")
        try:
            result = set_domains(hub, args.name, **{args.action: args.domains})
        except SetupError as e:
            raise SystemExit(f"错误：{e}") from None
        if result["unknown"]:
            print(f"没有放行过：{'、'.join(result['unknown'])}")
        allowed = result["allowed"]
        print(f"已更新 {args.name} 放行的域名。" + ("已同步到它的沙箱配置，运行中的会话从下一个连接起生效。"
                                             if result["synced"] else ""))
    print(f"{args.name}（{describe(launch)}）放行的域名：{'、'.join(allowed) if allowed else '无'}")
    if not launch.get("sandbox", True):
        print("这个实例无沙箱运行，放行列表不起作用。")
    rest = [d for d in suggested_domains(launch) if d not in allowed]
    if rest:
        print(f"建议（未放行）：{'、'.join(rest)}。放行：agent-hub network {args.name} add <域名>，或 add suggested")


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
            try:
                connected.setdefault(read_launch(hub, name)["agent"], []).append(name)
            except LaunchMissing:
                pass
    except SystemExit:
        pass  # 不在 agent-hub 项目里也可以扫描
    if not found:
        print("\n本机没有发现可接入的 agent。用 --all 查看清单里的全部 agent。")
        return
    print("\n本机可接入的 agent：" if not args.all else "\n清单里的全部 agent：")
    for c in found:
        if args.check and c.runnable and c.found:  # 只探测本机发现的：没装的 npx 包会被下载并运行
            runtime = AgentRuntime({"agent": c.id, "command": c.command, "env": c.env})
            ctx = runtime.context(Path.cwd(), c.id, None, Path.cwd(), probe=True)
            c.check = probe(runtime.agent_command(), runtime.agent_env(ctx), runtime.session_meta(ctx))
        print(f"\n  {c.id}  {c.name}  v{c.version}")
        print(f"    状态：{c.status()}{'（' + c.installed + '）' if c.installed else ''}")
        if c.auth_hint:
            print(f"    登录信息：{c.auth_hint}")
        if c.check:
            print(f"    检查结果：{c.check}")
        print(f"    启动方式：{c.via}" if c.runnable else f"    无法启动：{c.problem}")
        if c.sandboxed:
            from .sandbox import suggested_domains

            hint = suggested_domains({"agent": c.id, "command": c.command})
            print(f"    沙箱：可以在 agent-hub 的沙箱里运行{'；建议放行 ' + '、'.join(hint) if hint else ''}")
        else:
            print("    沙箱：不能在 agent-hub 的沙箱里运行，接入需加 --no-sandbox")
        if c.id in connected:
            print(f"    已接入：{', '.join(connected[c.id])}")
    if args.check and args.all:
        print("\n--check 只探测本机发现的 agent；本机没装的不会被下载和运行。")
    if not args.check:
        print("\n这里的“已安装”“登录信息”只是本机线索；加 --check 会实际启动 agent 握手并新建一个会话（不发送任务），确认能否使用。")
    print("接入示例：agent-hub add-agent be-2 --role worker --types backend --agent <ID>")


def cmd_policy(args: argparse.Namespace) -> None:
    from .sandbox import refresh_network

    hub = find_db(args.db).parent
    if args.policy_cmd == "show":
        print(json.dumps(load_policy(hub), ensure_ascii=False, indent=2))
        return
    synced = []
    for name, _ in configured_agents(hub):
        if refresh_network(hub, name, read_launch(hub, name)):
            synced.append(name)
    print(f"已按 {hub / POLICY_FILE} 更新 {len(synced)} 个实例的沙箱配置：{', '.join(synced) or '无'}。"
          "共用的放行域名立即生效；其他修改从下一轮起生效。")


RUNTIME_ZH = {"idle": "等待工作", "running": "运行中", "backoff": "等待重试", "rate_limited": "用量上限", "auth_required": "等待登录", "failed": "已暂停", "stopped": "已停止"}


def cmd_up(args: argparse.Namespace) -> None:
    import signal
    import threading

    from .supervisor import Supervisor, SupervisorConfig

    hub = find_db(args.db).parent
    config = SupervisorConfig(poll_interval=args.poll, run_timeout=args.run_timeout)
    if args.web:
        from . import dashboard

        state, port = dashboard.probe(hub, args.port)
        if state == dashboard.RUNNING:
            print("本项目已有看板运行，沿用原有托管配置。")
            dashboard.show_dashboard(port, args.no_browser, wait=True)
            return
        if state == dashboard.UNKNOWN:
            # 看板可能只是繁忙：不打开新页面，也不建议 down，免得中断正在执行的任务
            raise SystemExit(f"守护进程正在运行，暂时无法确认看板状态（http://127.0.0.1:{port}/），请稍后重试。")
    # 守护进程已在运行（例如之前没带 --web）时，新进程会在 run_forever 里退出，
    # 不能先启动看板、打开浏览器，再让页面随进程消失。
    from .onboarding import daemon_pid

    if pid := daemon_pid(hub):
        hint = "，但它没有开看板" if args.web else ""
        raise SystemExit(f"已经有守护进程在运行（pid {pid}）{hint}。用 agent-hub down 停止它后再启动")
    sup = Supervisor(hub, args.names or None, config)
    if not sup.slots and not args.web:
        sup.board.close()
        raise SystemExit("还没有接入 agent。用 agent-hub agents scan --check 查看本机可接入的 agent，再用 add-agent 接入")
    check_platform(hub.parent, require_sandbox=any(sup.runtime(s).needs_platform_sandbox(hub) for s in sup.slots.values()))
    for s in sup.slots.values():
        problems = sup.runtime(s).problems(hub)
        if problems:
            raise SystemExit(f"{s.name}（{describe(s.launch)}）无法启动：{'；'.join(problems)}。"
                             "用 agent-hub doctor 检查，或用 add-agent 重新接入")
    for s in sup.slots.values():
        print(f"{s.name}：{describe(s.launch)}，{s.launch.get('via') or ' '.join(s.launch['command'])}")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: sup.stop())
    web = None
    if args.web:
        from .web import make_server

        try:
            web = make_server(Board(hub / DB_NAME, BoardConfig.from_env()), "127.0.0.1", args.port)
        except OSError as e:
            sup.board.close()
            raise SystemExit(f"看板启动失败：{e}。端口被占用时可用 --port 0 自动选择空闲端口。") from None
        threading.Thread(target=web.serve_forever, daemon=True).start()
        port = web.server_address[1]
        marker = hub / f"dashboard-{os.getpid()}.port"
        try:
            marker.write_text(str(port), encoding="ascii")
        except OSError:
            print("无法记录看板端口，重复启动时请指定相同端口。")
        show_dashboard(port, args.no_browser)
    if sup.slots:
        print(f"已托管 {len(sup.slots)} 个 agent：{', '.join(sup.slots)}")
        print("有待办时自动拉起对应的 agent，处理完自动退出；日志在 .agent-hub/logs/。按 Ctrl-C 或运行 agent-hub down 停止。")
        if not args.names:
            print("之后接入或移除的 agent 会自动增减托管，不需要重启。")
    else:
        print("还没有接入 agent：看板已启动，在看板的引导界面里接入 agent（或用 agent-hub setup），接入后自动托管。")
    try:
        sup.run_forever()
    finally:
        if web is not None:
            web.shutdown()
            web.server_close()
            marker.unlink(missing_ok=True)
    print("守护进程已停止。")


def cmd_down(args: argparse.Namespace) -> None:
    from .supervisor import stop_running

    result = stop_running(find_db(args.db).parent)
    if result is None:
        print("没有正在运行的守护进程。")
        return
    pid, stopped = result
    if not stopped:  # 只是发出了停止请求：不能报“已停止”（#44 评审）
        raise SystemExit(f"已请求守护进程（pid {pid}）停止，但它在等待时间内没有退出，可能还在清理 agent 进程。"
                         "稍后再运行 agent-hub down 确认，或用 agent-hub ps 查看。")
    print(f"已停止守护进程（pid {pid}）。")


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
    """前台验收循环，和守护进程走同一条路径：领取一个版本 → 准备运行目录 → 经 ACP 运行一次会话 → 回收。"""
    import subprocess

    from .compat import new_group_kwargs
    from .supervisor import Supervisor, recover_review_runs

    sup = Supervisor(hub, [name])
    slot = sup.slots[name]
    runtime = sup.runtime(slot)
    problems = runtime.problems(hub)
    if problems:
        sup.board.close()
        raise SystemExit(f"{name} 无法启动：{'；'.join(problems)}")
    restored = recover_review_runs(sup.board, hub, [name])
    print(f"启动自查完成：恢复 {len(restored)} 个中断的验收运行。")
    if not runtime.sandboxed:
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
                runtime.prepare(sup.context(slot, claim))
                print(f"\n验收 S{sub['id']}（运行 R{claim['run_id']}），目录 {paths['run_dir']}", flush=True)
                _foreground_result(sup, slot, sub["task_id"])
                # 单独的进程组：Ctrl-C 只交给这里，再由 _terminate 先请求运行器取消本轮
                slot.proc = subprocess.Popen(sup.command(slot, claim, result_path=slot.result_path),
                                             cwd=paths["run_dir"], stdin=subprocess.DEVNULL,
                                             env=safe_python_env(cwd=paths["run_dir"]), **new_group_kwargs())
                sup.board.set_run_process(claim["run_id"], slot.proc.pid)
                slot.proc.wait()
            finally:
                sup._terminate(slot)
                code = slot.proc.returncode if slot.proc is not None else -1
                slot.proc = None
                sup._record_usage(slot, claim)
                sup._close_run(slot, code if code is not None else -1, False, None)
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
    """检查运行 agent-hub 需要的环境，以及项目里接入的每个 agent 能否启动（Windows 安装脚本也会在 WSL2 里调用）。"""
    from .onboarding import environment_checks

    project = Path(args.dir).resolve()
    print(f"agent-hub {__version__} 环境检查（项目目录：{project}）")
    result = environment_checks(project, check_login=args.check, platform_problems=platform_problems)
    for note in result["notes"]:
        print(f"  {note}")
    for c in result["checks"]:
        mark = {True: "✓", False: "✗", None: "!"}[c["ok"]]
        print(f"  {mark} {c['what']}{'：' + c['detail'] if c['detail'] else ''}")
    problems = result["problems"]
    if problems:
        raise SystemExit(f"\n有 {len(problems)} 项需要处理：{'、'.join(problems)}")
    print("\n环境检查通过。")


def _foreground_result(sup: Any, slot: Any, task_id: int | None) -> None:
    """前台运行也记录用量：结果文件放在实例的日志目录里，结束后记进黑板。"""
    from datetime import datetime

    from .supervisor import LOG_DIR

    log_dir = sup.hub_dir / LOG_DIR / slot.name
    log_dir.mkdir(parents=True, exist_ok=True)
    slot.result_path = log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-foreground.result.json"
    slot.started_iso = sup.board._now()
    slot.task_at_start = task_id


def _sigterm_as_interrupt() -> None:
    """前台运行被 kill / timeout 结束时，和 Ctrl-C 一样先取消本轮、退回验收领取。"""
    import signal

    def handler(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handler)


def cmd_start(args: argparse.Namespace) -> None:
    """前台运行一个实例：执行 agent、主 agent 处理一轮待办；验收 agent 进入前台验收循环。和守护进程走同一条路径。"""
    import subprocess

    from .compat import kill_tree, new_group_kwargs, request_stop
    from .supervisor import Supervisor

    hub = find_db(args.db).parent
    if not (hub / "mcp" / f"{args.name}.json").exists():
        raise SystemExit(f"没有名为 {args.name} 的 agent。可用：{', '.join(n for n, _ in configured_agents(hub)) or '无'}")
    role = dict(configured_agents(hub))[args.name]
    _sigterm_as_interrupt()
    if role == Role.REVIEWER:
        if args.print:
            print("验收 agent 的命令在领取提交后按每次运行生成，无法提前打印。用 agent-hub start <名字> 进入前台验收循环。")
            return
        sup = Supervisor(hub, [args.name])
        require = sup.runtime(sup.slots[args.name]).needs_platform_sandbox(hub)
        sup.board.close()
        check_platform(hub.parent, require_sandbox=require)
        return reviewer_loop(hub, args.name)
    sup = Supervisor(hub, [args.name])
    try:
        slot = sup.slots[args.name]
        runtime = sup.runtime(slot)
        if args.print:  # 只预览命令：不创建临时目录、不写沙箱配置（#42）
            cmd = sup.command(slot, prompt=args.prompt, preview=True)
            print(subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd))
            return
        # 先检查平台和启动条件，再生成命令：生成命令会建临时目录，不支持的平台上应该看到平台提示，而不是权限错误（#42）
        check_platform(hub.parent, require_sandbox=runtime.needs_platform_sandbox(hub))
        problems = runtime.problems(hub)
        if problems:
            raise SystemExit(f"{args.name} 无法启动：{'；'.join(problems)}")
        _foreground_result(sup, slot, None)
        cmd = sup.command(slot, prompt=args.prompt, result_path=slot.result_path)
        cwd = sup.agent_cwd(slot)
        cwd.mkdir(parents=True, exist_ok=True)
        runtime.prepare(sup.context(slot))
        if not runtime.sandboxed:
            print(f"注意：{args.name} 以无沙箱方式运行；agent-hub 无法限制文件和网络访问。", flush=True)
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, env=safe_python_env(cwd=cwd),
                                **new_group_kwargs())
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            request_stop(proc)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                problem = kill_tree(proc)
                try:
                    proc.wait(timeout=10)  # 等待有上限：进程结束不了时不卡住（#44 评审）
                except subprocess.TimeoutExpired:
                    problem = problem if problem and "仍在运行" in problem else (
                        f"{problem + '；' if problem else ''}进程 {proc.pid} 仍在运行")
                if problem:  # 例如 Windows 上 taskkill 失败（#42）
                    print(f"结束进程时出了问题：{problem}。请检查是否有遗留的 agent 进程。", file=sys.stderr)
            raise
        finally:
            # 正常结束和取消收尾都完成之后统一记一次：运行器在取消时也会写出用量（#39 评审）。
            # _record_usage 记过之后就清掉结果路径，不会重复入库。
            if proc.poll() is not None:
                sup._record_usage(slot, None)
        if code:
            raise SystemExit(code)
    finally:
        sup.board.close()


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
    with launch_lock(board_dir(board), args.name):  # 和移除互斥，先实例锁、再黑板事务（#41 评审）
        a = board.set_agent_types(args.name, [] if args.types.strip() == "-" else args.types.split(","))
        cfg = board_dir(board) / "mcp" / f"{a['name']}.json"
        synced = cfg.exists()
        if synced:
            write_mcp_config(board_dir(board), a["name"], Role(a["role"]), a["types"], a["description"])
    what = "分管的分类" if a["role"] == Role.ORCHESTRATOR else "任务类型"
    print(f"{a['name']} 的{what}已改为：{', '.join(a['types']) or '通用（不分管特定分类）'}（立即生效，无需重启）")
    if synced:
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
        try:
            agent = describe(read_launch(hub, a["name"]))
        except LaunchMissing:
            agent = "-"
        print(f"  {a['name']:<14} {a['role']:<13} {','.join(a['types']) or '-':<18} {agent:<20} {a['status']:<8} "
              f"最后活动 {a['last_seen']}")


def _num(n: Any) -> str:
    if n is None:
        return "-"
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _costs(row: dict[str, Any]) -> str:
    """费用按币种分开汇总；agent 没有报告费用的轮次不估算。"""
    if not row["costs"]:
        return "未报告"
    text = " + ".join(f"{c['amount']:.2f} {c['currency']}" for c in row["costs"])
    return text + ("（部分轮次未报告）" if row["cost_reported"] < row["runs"] else "")


def quota_lines(q: dict[str, Any]) -> list[str]:
    from datetime import datetime

    name = q["label"] or ("未知账号" if not q["source"].startswith("agent:") else q["source"][6:])
    head = f"  {name}（{', '.join(q['agents'])}）"
    if q.get("blocked_until") and q["blocked_until"] > time.time():
        head += f"  已用完，约 {datetime.fromtimestamp(q['blocked_until']):%m-%d %H:%M} 重置"
    lines = [head]
    if not q["windows"]:
        lines.append("    额度：agent 没有提供")
    for w in q["windows"]:
        used = f"{w['utilization'] * 100:.0f}%" if w.get("utilization") is not None else "占用未知"
        reset = f"，{datetime.fromtimestamp(w['resets_at']):%m-%d %H:%M} 重置" if w.get("resets_at") else ""
        lines.append(f"    {w['name']}：{used}{reset}" + ("" if w.get("status") in (None, "allowed", "allowed_warning")
                                                         else f"（{w['status']}）"))
    return lines


def cmd_usage(board: Board, args: argparse.Namespace) -> None:
    """用量（#30 第 3 步）：按 agent / 任务 / 账号汇总 token 和费用，以及各账号的额度窗口。"""
    from datetime import datetime, timedelta, timezone

    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat(timespec="seconds") if args.days else None
    if args.runs:
        for r in board.usage_records(since=since, limit=args.runs):
            task = f"T{r['task_id']}" if r["task_id"] else "-"
            cost = f"{r['cost_amount']:.2f} {r['cost_currency']}" if r["cost_amount"] is not None else "-"
            print(f"  {r['finished_at']}  {r['agent']:<14} {r['kind']:<6} {task:<6} {_num(r['total_tokens']):>7}  {cost:<12} "
                  f"{r['stop_reason'] or ('退出码 ' + str(r['exit_code']))}")
        return
    rows = board.usage_summary(args.by, since)
    label = {"agent": "agent", "task": "任务", "account": "账号"}[args.by]
    print(f"按{label}汇总{f'（最近 {args.days} 天）' if args.days else ''}：")
    if not rows:
        print("  还没有用量记录。")
    for r in rows:
        key = r["key"] if args.by != "task" else (f"T{r['key']}" if r["key"] is not None else "（多个任务或无任务）")
        if args.by == "account" and r["key"]:
            q = board.quota(r["key"])
            key = (q or {}).get("label") or r["key"]
        elif args.by == "account":
            key = "（agent 没有报告账号）"
        reported = "" if r["reported"] == r["runs"] else f"（{r['runs'] - r['reported']} 轮没有报告用量）"
        print(f"  {str(key):<16} {r['runs']:>3} 轮  输入 {_num(r['input_tokens'])}  输出 {_num(r['output_tokens'])}  "
              f"缓存 读 {_num(r['cache_read_tokens'])} / 写 {_num(r['cache_write_tokens'])}  合计 {_num(r['total_tokens'])}  "
              f"费用 {_costs(r)}{'  失败 ' + str(r['failed']) + ' 轮' if r['failed'] else ''}{reported}")
    quotas = board.list_quotas()
    print("\n额度：" if quotas else "\n额度：还没有 agent 报告过额度信息（没有报告的显示为未知）。")
    for q in quotas:
        for line in quota_lines(q):
            print(line)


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

    s = sub.add_parser("init", help="在项目目录初始化黑板（不接入任何 agent；之后用 add-agent 接入）")
    s.add_argument("dir", nargs="?", default=".")
    s.add_argument("--no-agents", action="store_true", help=argparse.SUPPRESS)  # 兼容旧脚本：init 本来就不再生成 agent

    s = sub.add_parser("add-agent", help="接入一个 agent 实例并指定角色（同名实例会被改为新的配置）")
    s.add_argument("name")
    s.add_argument("--role", required=True, choices=[r.value for r in Role])
    s.add_argument("--types", help="执行 agent：任务类型，逗号分隔（必填）；主 agent：分管的分类，不填表示通用主 agent")
    s.add_argument("--description")
    s.add_argument("--agent", help="用哪个 ACP agent（清单里的 ID，见 agent-hub agents scan）")
    s.add_argument("--command", help="自定义 ACP 启动命令，支持 shell 引号或 JSON 数组；可与 --agent 一起用来指定 agent 种类")
    s.add_argument("--domains", action="append",
                   help="沙箱里放行的域名，逗号分隔；suggested 表示这个 agent 的建议域名（可重复）")
    s.add_argument("--home", action="append", help="agent 自己的配置或登录目录，在沙箱里可写（可重复）")
    s.add_argument("--no-sandbox", "--allow-unsandboxed", dest="no_sandbox", action="store_true",
                   help="无沙箱运行（agent-hub 无法限制它的文件和网络访问）")

    s = sub.add_parser("remove-agent", help="移除一个 agent 实例（还没开始的工作退回，进行中的工作要先完成或取消）")
    s.add_argument("name")

    s = sub.add_parser("setup", help="引导配置：环境检查、选择 agent 和角色、放行域名、登录（和看板的引导界面相同）")
    s.add_argument("dir", nargs="?", default=".", help="项目目录（还没初始化时先初始化）")
    s.add_argument("--yes-tty", action="store_true", help=argparse.SUPPRESS)  # 测试用：没有终端也交互

    s = sub.add_parser("login", help="查看登录状态，用 agent 自己的方式登录，或把 API key 存进系统钥匙串")
    s.add_argument("name", nargs="?")
    s.add_argument("--all", action="store_true", help="查看所有实例的登录状态")
    s.add_argument("--status", action="store_true", help="只看状态，不登录")
    s.add_argument("--method", help="使用这个登录方式（agent 给出的 ID）")
    s.add_argument("--api-key", metavar="ENV", help="把这个环境变量的值（例如 ANTHROPIC_API_KEY）存进系统钥匙串")
    s.add_argument("--remove-key", metavar="ENV", help="从系统钥匙串删除，不再交给 agent")

    s = sub.add_parser("network", help="查看、增加、移除一个实例在沙箱里放行的域名（运行中的实例立即同步）")
    s.add_argument("name")
    s.add_argument("action", nargs="?", choices=["list", "add", "remove"], default="list")
    s.add_argument("domains", nargs="*", help="域名；add suggested 放行建议的域名")

    s = sub.add_parser("start", help="前台运行一个 agent：处理一轮待办（验收 agent 进入前台验收循环）")
    s.add_argument("name")
    s.add_argument("--prompt", help="替换本轮的提示词")
    s.add_argument("--print", action="store_true", help="只打印启动命令，不执行")

    s = sub.add_parser("up", help="一键托管所有 agent：有待办时自动拉起，异常时自动重启")
    s.add_argument("names", nargs="*", help="只托管这些 agent（默认全部）")
    s.add_argument("--web", action="store_true", help="同时启动网页看板并打开浏览器")
    s.add_argument("--no-browser", action="store_true", help="只显示看板地址，不打开浏览器")
    s.add_argument("--port", type=int, default=8780, help="看板端口")
    s.add_argument("--poll", type=float, default=3.0, help="检查黑板的间隔秒数")
    s.add_argument("--run-timeout", type=float, default=1800.0, help="单轮最长运行秒数，超时终止")

    sub.add_parser("down", help="停止 agent-hub up 启动的守护进程")
    s = sub.add_parser("doctor", help="检查运行环境，以及项目里接入的每个 agent 能否启动")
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

    s = sub.add_parser("usage", help="用量：按 agent / 任务 / 账号汇总 token 和费用，以及额度")
    s.add_argument("--by", choices=["agent", "task", "account"], default="agent")
    s.add_argument("--days", type=int, help="只看最近几天")
    s.add_argument("--runs", type=int, nargs="?", const=30, help="列出最近几轮的明细（默认 30）")

    m = sub.add_parser("msg", help="给 agent 留言")
    m.add_argument("text")
    m.add_argument("--task", type=int)
    m.add_argument("--goal", type=int)
    m.add_argument("--to", help="收件 agent 名字")

    e = sub.add_parser("events", help="查看事件流水")
    e.add_argument("-n", type=int, default=30)
    e.add_argument("-f", "--follow", action="store_true", help="持续输出新事件")
    return p


REMOVED_ENV = {
    "AGENT_HUB_LAUNCHER": "所有 agent 都通过 ACP 运行，不再支持直接运行 claude -p",
    "AGENT_HUB_ACP_AGENT": "每个实例的启动命令记在 .agent-hub/launch/<名字>.json，修改那里的 command，或用 add-agent --command 重新接入",
}


def _migrate_if_in_project(args: argparse.Namespace) -> None:
    """旧项目里没有启动配置的实例，在第一次运行任何命令时补写（见 acp_agents.migrate_legacy_launches）。"""
    try:
        hub = find_db(args.db).parent
    except SystemExit:
        return
    migrated = migrate_legacy_launches(hub)
    if migrated:
        print(f"提示：已为旧项目的 {len(migrated)} 个 agent 补写启动配置（{', '.join(migrated)}），"
              "内容在 .agent-hub/launch/ 下。", file=sys.stderr)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    for env, why in REMOVED_ENV.items():
        if os.environ.get(env):
            print(f"提示：{env} 已不再使用：{why}。", file=sys.stderr)
    if args.cmd not in ("init", "doctor"):
        _migrate_if_in_project(args)
    try:
        if args.cmd == "init":
            return cmd_init(args)
        if args.cmd == "add-agent":
            return cmd_add_agent(args)
        if args.cmd == "remove-agent":
            return cmd_remove_agent(args)
        if args.cmd == "setup":
            return cmd_setup(args)
        if args.cmd == "network":
            return cmd_network(args)
        if args.cmd == "login":
            return cmd_login(args)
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
            "ps": cmd_ps, "logs": cmd_logs, "queue": cmd_queue, "usage": cmd_usage,
        }[args.cmd](board, args)
    except BoardError as e:
        raise SystemExit(f"错误：{e}") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
