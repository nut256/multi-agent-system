"""为每个 agent 生成 Claude Code 的安全配置（--settings 文件）。

两层防护：
1. 权限规则（工具级）：每个角色只允许必要的工具，配合 dontAsk 模式，不在白名单里的操作直接拒绝，
   不会弹窗卡住无人值守的 agent；同时禁止切换到跳过权限确认的模式。
2. 沙箱（系统级，bubblewrap）：worker 从自己的目录启动，Bash 只写自己的目录；其他角色对项目只读。
   官方文档明确说 Bash 命令规则“不是安全边界”，真正的限制靠沙箱。

实测得出的约束（见 docs/phase2-permissions-log.md）：
- 沙箱里 .git 是只读的，所以 git 写操作由 agent-hub 的 MCP 服务代办（见 workspace.py）。
- 沙箱里每条命令有独立的网络空间：启动服务和用 curl 测试必须写在同一条命令里。
- 启动 worker 前建好 .worktrees/agents/<名字>/，任务工作区随后在这个目录内创建。

可调整的部分放在 .agent-hub/policy.json，修改后运行 `agent-hub policy apply` 重新生成。
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from .models import Role
from .workspace import worker_root

POLICY_FILE = "policy.json"
SETTINGS_DIR = "claude"

DEFAULT_POLICY: dict[str, Any] = {
    "_说明": "agent 安全策略。修改后运行 `agent-hub policy apply` 重新生成各 agent 的配置。",
    "sandbox": True,
    "network_allowed_domains": [],
    "roles": {
        "orchestrator": {"allow": [], "deny": []},
        "worker": {"allow": [], "deny": []},
        "reviewer": {"allow": [], "deny": []},
    },
}

# 所有角色都不允许读的敏感文件。
# 注意：相对项目目录的 Read 规则不能带通配符（如 Read(**/.env)、Read(./.env.*)）：
# 沙箱会因此用 tmpfs 盖住整个项目目录，Bash 里什么都看不到（2026-11-30 实测）。
# 家目录下的规则（~/...）不受影响。
SECRET_READ_DENY = [
    "Read(~/.ssh/**)",
    "Read(~/.aws/**)",
    "Read(~/.gnupg/**)",
    "Read(~/.config/gh/**)",
    "Read(~/.netrc)",
    "Read(~/.claude.json)",
    *(f"Read(./{name})" for name in (".env", ".env.local", ".env.development", ".env.production", ".env.test")),
]
EDIT_TOOLS = ["Edit", "Write", "NotebookEdit"]


def abs_rule(path: Path) -> str:
    """Claude Code 权限规则里的绝对路径写法：以 // 开头。"""
    return "//" + str(path.resolve()).lstrip("/")


def load_policy(hub_dir: Path) -> dict[str, Any]:
    """读取策略文件；不存在则写入默认策略。缺失的键用默认值补齐。"""
    path = hub_dir / POLICY_FILE
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_POLICY, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return deepcopy(DEFAULT_POLICY)
    data = json.loads(path.read_text(encoding="utf-8"))
    policy = deepcopy(DEFAULT_POLICY)
    policy.update({k: v for k, v in data.items() if k != "roles"})
    for role, extra in (data.get("roles") or {}).items():
        policy["roles"].setdefault(role, {"allow": [], "deny": []})
        policy["roles"][role].update(extra)
    return policy


def build_settings(role: Role | str, project_root: Path, hub_dir: Path, policy: dict[str, Any], name: str | None = None,
                   run_dir: Path | None = None) -> dict[str, Any]:
    """run_dir：reviewer 本次验收运行的目录（会话的启动目录和唯一可写目录）。

    每次运行的目录不同，而沙箱路径不能带通配符，所以 reviewer 的配置按运行单独生成，写入确切路径。
    """
    role = Role(role)
    project_root, hub_dir = project_root.resolve(), hub_dir.resolve()
    sandbox_on = bool(policy.get("sandbox", True))
    writable = worker_root(project_root, name) if role == Role.WORKER and name is not None else None
    bash_writable = writable if writable is not None else (
        run_dir.resolve() if role == Role.REVIEWER and run_dir is not None else None)

    allow = [
        "mcp__agent-hub",  # 黑板工具
        "Read", "Glob", "Grep",
        # git 只读命令；写操作在沙箱里会因 .git 只读而失败，由 agent-hub 代办
        "Bash(git status *)", "Bash(git diff *)", "Bash(git log *)", "Bash(git show *)",
        "Bash(git -C *)", "Bash(git rev-parse *)", "Bash(git branch *)",
    ]
    deny = [
        "WebFetch", "WebSearch",
        "Bash(git push *)", "Bash(git -C * push *)",
        f"Edit({abs_rule(hub_dir)}/**)",
        *(rule if not rule.startswith("Read(./") else
          f"Read({abs_rule(project_root / rule[7:-1])})" for rule in SECRET_READ_DENY),
    ]
    if writable is not None:
        # 只写 Edit 规则：Claude Code 只用 Edit(path) 检查文件编辑，它覆盖 Write 和 NotebookEdit。
        # 不能再加 Edit(<目录>/**/.git) 这类中间带 ** 的禁令：Claude Code 会把它转换成沙箱路径，
        # bubblewrap 把 ** 当成真实文件名去创建，沙箱启动失败，worker 的所有 Bash 命令都无法执行
        # （2026-12-01 实测）。worktree 里 .git 指针文件的保护改由 workspace.py 在执行 git 前校验。
        allow.append(f"Edit({abs_rule(writable)}/**)")
    else:
        deny.extend(EDIT_TOOLS)  # 没有明确身份的 worker 也不能取得通用编辑权限。

    extra = policy.get("roles", {}).get(role.value, {})
    allow += [r for r in extra.get("allow", []) if r not in allow]
    deny += [r for r in extra.get("deny", []) if r not in deny]

    settings: dict[str, Any] = {
        "permissions": {
            "allow": allow,
            "deny": deny,
            "defaultMode": "dontAsk",
            "disableBypassPermissionsMode": "disable",
        },
    }
    if sandbox_on:
        settings["sandbox"] = {
            "enabled": True,
            "failIfUnavailable": True,  # 沙箱起不来就拒绝启动，而不是无保护运行
            "allowUnsandboxedCommands": False,  # 不允许 agent 请求在沙箱外运行命令
            "autoAllowBashIfSandboxed": True,  # 沙箱内的命令不需要逐条授权
            # worker 必须从 writable 启动。其他角色的项目目录保持只读，测试输出用临时目录。
            # 沙箱路径不能带任何通配符（* 或 **，原因同上，均已实测）。
            "filesystem": {
                "allowWrite": [str(bash_writable)] if bash_writable is not None else [],
                "denyWrite": [str(hub_dir), str(project_root / ".git")]
                if bash_writable is not None else [str(project_root)],
            },
            "network": {"allowedDomains": list(policy.get("network_allowed_domains", []))},
        }
    return settings


def settings_path(hub_dir: Path, name: str) -> Path:
    return hub_dir / SETTINGS_DIR / f"{name}.json"


def write_agent_settings(hub_dir: Path, name: str, role: Role | str) -> Path:
    hub_dir = hub_dir.resolve()
    policy = load_policy(hub_dir)
    settings = build_settings(role, hub_dir.parent, hub_dir, policy, name=name)
    path = settings_path(hub_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def run_settings_path(hub_dir: Path, name: str, run_id: int) -> Path:
    return hub_dir / SETTINGS_DIR / "runs" / f"{name}-R{run_id}.json"


def write_run_settings(hub_dir: Path, name: str, run_id: int, run_dir: Path) -> Path:
    """为 reviewer 的一次验收运行生成配置：Bash 只能写这次运行的目录。"""
    hub_dir = hub_dir.resolve()
    settings = build_settings(Role.REVIEWER, hub_dir.parent, hub_dir, load_policy(hub_dir), name=name, run_dir=run_dir)
    path = run_settings_path(hub_dir, name, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def start_command(hub_dir: Path, name: str, prompt: str) -> list[str]:
    """启动一个 agent 的 claude 命令。提示词必须放在 --mcp-config 之前（它接受多个值）。"""
    hub_dir = hub_dir.resolve()
    return [
        "claude", prompt,
        "--settings", str(settings_path(hub_dir, name)),
        "--permission-mode", "dontAsk",
        "--mcp-config", str(hub_dir / "mcp" / f"{name}.json"),
        "--strict-mcp-config",
    ]
