"""agent-hub 统一提供的沙箱（issue #30 第 2 步）：用 srt（Anthropic Sandbox Runtime，开源的通用进程级沙箱）包住整个 agent 进程。

和 agent 无关：Linux / WSL2 上用 bubblewrap，macOS 上用 sandbox-exec，网络经 srt 的代理按域名放行。

- 写入边界按角色：执行 agent 只能写自己的工作区，主 agent 对项目只读，验收 agent 只能写本次验收的运行目录；
  另外可写本实例的临时目录、agent 自己的配置和登录目录（适配器或启动配置声明）、启动器的缓存（npx / uvx）。
  项目的 .git、.agent-hub/ 一律不可写；~/.ssh、~/.aws 等和其他 agent 的登录文件不可读。
- 网络默认全部禁止，只放行用户为这个实例选择的域名（启动配置的 allowed_domains）和 policy.json 里共用的域名。
  用户增删域名时，正在运行的实例经 srt 的 --control-fd 同步，下一个连接就按新列表判断，不用重启。
- agent-hub 的 MCP 服务要写黑板、代办 git，必须在沙箱外运行：运行器在宿主机上开一个只给这一轮用的转发口，
  沙箱里只放一个转发程序（mcp_bridge），经 srt 的代理连回来（见 acp_runner）。

这个模块也是沙箱启动器（python -m agent_hub.sandbox）：在沙箱外运行，启动 srt、持有控制通道、
监视本实例的沙箱配置文件，文件一变就把新配置发给 srt。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from .compat import IS_WINDOWS
from .models import Role
from .workspace import worker_root

SRT_VERSION = "0.0.83"  # agent-hub 测过的版本，升级前要实测
SRT_PACKAGE = f"@anthropic-ai/sandbox-runtime@{SRT_VERSION}"
SANDBOX_DIR = "sandbox"

# 所有实例都不能读的敏感文件（存在时才生效：Linux 上 bubblewrap 只能遮住已有的路径）
SECRET_READ = ["~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.netrc", "~/.docker/config.json", "~/.kube",
               "~/.git-credentials", "~/.pypirc", "~/.npmrc"]
PROJECT_SECRETS = [".env", ".env.local", ".env.development", ".env.production", ".env.test"]
# 启动器自己要写的缓存目录和要访问的域名（作为建议，由用户决定是否放行）
LAUNCHER_HOME = {"npx": ["~/.npm"], "uvx": ["~/.cache/uv", "~/.local/share/uv"]}
LAUNCHER_DOMAINS = {"npx": ["registry.npmjs.org"], "uvx": ["pypi.org", "files.pythonhosted.org"]}


def srt_command() -> list[str] | None:
    """srt 的启动命令：AGENT_HUB_SRT，或 PATH 上的 srt。不能经 npx 运行：npx 不会把控制通道的文件描述符交给 srt。"""
    from .acp_agents import split_command

    value = os.environ.get("AGENT_HUB_SRT", "").strip()
    if value:
        return split_command(value)
    path = shutil.which("srt")
    return [path] if path else None


def launcher_name(command: list[str]) -> str:
    return Path(command[0]).name.lower().removesuffix(".cmd").removesuffix(".exe") if command else ""


def suggested_domains(launch: dict[str, Any]) -> list[str]:
    """给用户选择用的建议域名：agent 自己的模型服务（适配器或 agent 资料里有的话），加上启动器需要的域名。"""
    from .adapters import adapter_for

    out = list(adapter_for(launch).suggested_domains(launch))
    out += LAUNCHER_DOMAINS.get(launcher_name(launch.get("command", [])), [])
    return list(dict.fromkeys(out))


def instance_tmp(hub: Path, name: str, create: bool = True) -> Path:
    """本实例的临时目录。路径要短：srt 在临时目录里建 Unix 套接字，路径长度有上限。create=False 只算路径（#42）。

    原生 Windows 上没有 srt，不需要短路径；/tmp 会落到盘符根目录，普通账户可能没有写权限，改用系统临时目录（#43 评审）。
    """
    uid = os.getuid() if hasattr(os, "getuid") else 0
    key = hashlib.sha256(str(hub.resolve()).encode()).hexdigest()[:10]
    base = Path(tempfile.gettempdir()) if IS_WINDOWS else Path("/tmp")
    path = base / f"agent-hub-{uid}" / key / name
    if not create:
        return path
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent.parent, 0o700)
    except OSError:
        pass
    return path


def _expand(p: str) -> Path:
    return Path(os.path.expanduser(p)).resolve()


def role_writable(role: Role | None, project: Path, name: str, cwd: Path) -> list[Path]:
    if role == Role.WORKER:
        return [worker_root(project, name)]
    if role == Role.REVIEWER and cwd.resolve() != project.resolve():
        return [cwd.resolve()]  # 本次验收运行的目录
    return []


def home_paths(launch: dict[str, Any]) -> list[str]:
    """agent 自己要写的配置和登录目录：适配器声明的，加上启动配置里用户补充的（home_paths），加上启动器的缓存。"""
    from .adapters import adapter_for

    out = list(adapter_for(launch).home_paths(launch)) + list(launch.get("home_paths", []))
    out += LAUNCHER_HOME.get(launcher_name(launch.get("command", [])), [])
    return list(dict.fromkeys(out))


def _other_agents_secrets(launch: dict[str, Any], own: list[Path]) -> list[Path]:
    """其他 agent 的登录文件：这个实例不需要读。"""
    from .acp_agents import KNOWN, _expand as expand_hint

    out = []
    for agent_id, info in KNOWN.items():
        if agent_id == launch.get("agent"):
            continue
        for hint in info.get("auth", []):
            p = expand_hint(hint)
            if p is None or not p.exists():
                continue
            p = p.resolve()
            if any(p == o or o in p.parents or p in o.parents for o in own):
                continue  # 和本实例自己的目录重叠的不遮
            out.append(p)
    return out


def build_settings(hub: Path, name: str, role: Role | None, cwd: Path, launch: dict[str, Any],
                   policy: dict[str, Any], create: bool = True) -> dict[str, Any]:
    """生成 srt 的配置。所有路径都是绝对路径。create=False 时只生成内容，不创建目录（#42）。"""
    hub = hub.resolve()
    project = hub.parent
    own = [_expand(p) for p in home_paths(launch)]
    for p in own if create else []:  # 目录要先存在，bubblewrap 才能放开它；文件（如 ~/.claude.json）不存在时由 agent 自己创建
        if not p.suffix and not p.exists():
            p.mkdir(parents=True, exist_ok=True)
    writable = role_writable(role, project, name, cwd) + [instance_tmp(hub, name, create)] + own
    deny_read = [_expand(p) for p in SECRET_READ + list(policy.get("read_deny", []))]
    deny_read += [project / f for f in PROJECT_SECRETS]
    deny_read += _other_agents_secrets(launch, own)
    domains = list(dict.fromkeys(list(launch.get("allowed_domains", [])) + list(policy.get("network_allowed_domains", []))))
    return {
        "network": {"allowedDomains": domains, "deniedDomains": []},
        "filesystem": {
            "denyRead": sorted({str(p) for p in deny_read if p.exists()}),
            "allowWrite": list(dict.fromkeys(str(p) for p in writable)),
            "denyWrite": [str(hub), str(project / ".git")],
        },
    }


def settings_path(hub: Path, name: str, run_id: int | None = None) -> Path:
    return hub / SANDBOX_DIR / (f"{name}.json" if run_id is None else f"{name}-R{run_id}.json")


def write_settings(hub: Path, name: str, role: Role | None, cwd: Path, launch: dict[str, Any],
                   run_id: int | None = None) -> Path:
    from .permissions import load_policy

    path = settings_path(hub, name, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = build_settings(hub, name, role, cwd, launch, load_policy(hub))
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


def remove_run_settings(hub: Path, name: str, run_id: int) -> None:
    settings_path(hub, name, run_id).unlink(missing_ok=True)


def refresh_network(hub: Path, name: str, launch: dict[str, Any]) -> list[Path]:
    """用户改了放行的域名：更新这个实例已有的沙箱配置（包括正在运行的验收），运行中的启动器会立即同步给 srt。"""
    from .permissions import load_policy

    policy = load_policy(hub)
    domains = list(dict.fromkeys(list(launch.get("allowed_domains", [])) + list(policy.get("network_allowed_domains", []))))
    changed = []
    for path in sorted((hub / SANDBOX_DIR).glob(f"{name}.json")) + sorted((hub / SANDBOX_DIR).glob(f"{name}-R*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["network"]["allowedDomains"] = domains
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        changed.append(path)
    return changed


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:  # sshfs 上替换可能失败（实测）：直接写
        tmp.unlink(missing_ok=True)
        path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------- 沙箱启动器

CONTROL_LOST_MARK = "# agent-hub: sandbox-control-lost 沙箱控制通道失效，放行的域名无法再同步："


def effective(settings: Path, extra_domains: list[str]) -> dict[str, Any]:
    data = json.loads(settings.read_text(encoding="utf-8"))
    domains = data["network"]["allowedDomains"]
    data["network"]["allowedDomains"] = list(dict.fromkeys(list(domains) + extra_domains))
    return data


def launch(argv: list[str] | None = None) -> int:
    """python -m agent_hub.sandbox --settings <文件> [--extra-domain 127.0.0.1:端口] --srt <JSON> --tmp <目录> -- <agent 命令>

    在沙箱外运行：生成本轮的实际配置（基础配置 + MCP 转发口），用 srt 启动 agent，并把配置文件的后续变化发给 srt。
    agent 的标准输入输出直接接在这个进程上（也就是 ACP 运行器的管道）。
    """
    p = argparse.ArgumentParser(prog="agent-hub-sandbox")
    p.add_argument("--settings", required=True, type=Path)
    p.add_argument("--extra-domain", action="append", default=[])
    p.add_argument("--srt", required=True, help="srt 的启动命令（JSON 数组）")
    p.add_argument("--tmp", required=True)
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        p.error("缺少 agent 命令")
    if IS_WINDOWS:
        # 控制通道靠传递文件描述符（pass_fds），原生 Windows 不支持；srt 本身也不支持原生 Windows。
        # 平台检查会先拒绝这种情况，这里给出明确原因，不让它在启动时报出看不懂的错误（#43 评审）。
        print("# agent-hub: 原生 Windows 上没有 agent-hub 的沙箱，请在 WSL2 里运行 agent-hub", file=sys.stderr)
        return 1
    live = args.settings.with_name(f".{args.settings.stem}.live-{os.getpid()}.json")
    current = effective(args.settings, args.extra_domain)
    live.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
    read_end, write_end = os.pipe()
    srt = json.loads(args.srt)
    try:
        child = subprocess.Popen([*srt, "--settings", str(live), "--control-fd", str(read_end), "--",
                                  "env", f"TMPDIR={args.tmp}", *command], pass_fds=(read_end,))
    except OSError as e:
        print(f"# agent-hub: 无法启动沙箱（{srt[0]}）：{e}", file=sys.stderr)
        live.unlink(missing_ok=True)
        return 1
    os.close(read_end)
    stop = threading.Event()

    def forward(signum: int, frame: Any) -> None:
        if child.poll() is None:
            child.send_signal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, forward)

    def watch() -> None:
        """不靠修改时间判断：每次都读一遍内容，和已经发给 srt 的配置比较（#35 F02）。

        按修改时间判断时，启动期间（读初始配置之后、监视开始之前）的修改会被当成基线漏掉；
        有的文件系统（如 sshfs）修改时间精度只有秒，同一秒内的两次修改也会漏掉。文件很小，每次读一遍代价很低。
        读不到或格式不对（正在写入）时保留已发送的配置，下一次再读。
        """
        nonlocal current
        while True:
            try:
                new = effective(args.settings, args.extra_domain)
            except (OSError, ValueError):
                new = None
            if new is not None and new != current:
                removed = set(current["network"]["allowedDomains"]) - set(new["network"]["allowedDomains"])
                added = set(new["network"]["allowedDomains"]) - set(current["network"]["allowedDomains"])
                try:
                    os.write(write_end, (json.dumps(new, ensure_ascii=False) + "\n").encode())
                except OSError as e:
                    if child.poll() is None:  # srt 还在运行，控制通道却坏了：放行列表无法再同步，写进日志
                        print(f"{CONTROL_LOST_MARK} {e}", file=sys.stderr, flush=True)
                    return
                current = new
                print(f"# agent-hub: 沙箱放行的域名已更新（新增 {sorted(added) or '无'}，移除 {sorted(removed) or '无'}）",
                      file=sys.stderr, flush=True)
            if stop.wait(0.5):
                return

    threading.Thread(target=watch, daemon=True).start()
    try:
        return child.wait()
    finally:
        stop.set()
        try:
            os.close(write_end)
        except OSError:
            pass
        live.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(launch())
