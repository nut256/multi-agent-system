"""平台差异集中在这里：进程存活检查、进程组、结束进程树、停止请求，以及 WSL 检测（issue #13）。

agent 的沙箱只在 Linux、macOS 和 WSL2 上可用；只有需要沙箱的实例才限制平台。
进程管理保持跨平台。
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# agent-hub 在沙箱外启动的 Python 进程（ACP 运行器、沙箱启动器、MCP 服务）都用安全的模块搜索路径：
# 它们的工作目录常常是 agent 可写的目录（执行 agent 的工作区、验收运行目录），而 `python -m` 默认把
# 当前目录排在搜索路径最前面——agent 在里面放一个同名的 agent_hub 包，下一轮就会在沙箱外被执行。
# -P / PYTHONSAFEPATH=1（Python 3.11+）不把当前目录或脚本目录加进搜索路径。
SAFE_PYTHON = ["-P"]
SAFE_PYTHON_ENV = {"PYTHONSAFEPATH": "1"}


def safe_python_env(env: dict[str, str] | None = None, cwd: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """沙箱外启动 Python 子进程用的环境：设置 PYTHONSAFEPATH，并清理 PYTHONPATH。

    -P 只管当前目录和脚本目录；PYTHONPATH 里的相对路径（如 .）和空项（开头、结尾的分隔符，或连续两个分隔符）
    仍会按子进程的工作目录解析，绕过 -P（#36 评审）。这里只保留绝对路径，并去掉指向子进程工作目录内的路径
    （那是 agent 可写的目录）。cwd 默认取当前进程的工作目录。
    """
    out = dict(os.environ if env is None else env)
    out.update(SAFE_PYTHON_ENV)
    raw = out.get("PYTHONPATH")
    if raw is None:
        return out
    base = Path(cwd if cwd is not None else os.getcwd()).resolve()
    keep = []
    for item in raw.split(os.pathsep):
        if not item or not os.path.isabs(item):
            continue
        resolved = Path(item).resolve()
        if resolved == base or base in resolved.parents:
            continue
        keep.append(item)
    if keep:
        out["PYTHONPATH"] = os.pathsep.join(keep)
    else:
        out.pop("PYTHONPATH")
    return out

def agent_process_env(env: dict[str, str], explicit: dict[str, str] | None = None) -> dict[str, str]:
    """交给 agent 进程的环境：去掉 agent-hub 给自己的 Python 进程设的 PYTHONSAFEPATH。

    PYTHONSAFEPATH 只是为了沙箱外的 agent-hub 进程（#35 F01）；它们都用 -P 启动，不依赖这个变量。
    传给 agent 时，agent 在项目里跑的 python -m pytest 等命令会找不到当前目录下的模块（v0.3.0 真机验证发现）。
    启动配置里明确设置了的（explicit）按原值恢复，包括空串：沙箱路径上 safe_python_env 已经把它改成 "1"（#45 评审）。
    """
    out = dict(env)
    explicit = explicit or {}
    if "PYTHONSAFEPATH" in explicit:
        out["PYTHONSAFEPATH"] = explicit["PYTHONSAFEPATH"]
    else:
        out.pop("PYTHONSAFEPATH", None)
    return out


WSL_GUIDE = "README 的“在 Windows 上使用（WSL2）”一节"


def pid_alive(pid: int) -> bool:
    """进程是否存活。注意：Windows 上 os.kill(pid, 0) 会直接结束目标进程，不能用来检查。"""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _windows_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE = 0x1000, 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED：进程存在，只是没有权限查询
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def new_group_kwargs() -> dict[str, Any]:
    """让子进程自成一组，之后能把它和它启动的所有进程一起结束。"""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def request_stop(proc: subprocess.Popen[Any]) -> None:
    """请求子进程自己收尾退出（POSIX：SIGTERM；Windows：CTRL_BREAK_EVENT，子进程需在新进程组里）。"""
    if proc.poll() is not None:
        return
    proc.send_signal(signal.CTRL_BREAK_EVENT if IS_WINDOWS else signal.SIGTERM)


def terminate_group(proc: subprocess.Popen[Any]) -> None:
    """请求整组进程退出（不等待）。"""
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        request_stop(proc)
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def kill_tree(proc: subprocess.Popen[Any]) -> str | None:
    """立即结束子进程及其启动的所有进程。确认结束干净时返回 None，否则返回说明（由调用方记录、通知人）。

    Windows 上用 taskkill 结束整棵进程树。#42 在受限环境（低完整性 AppContainer）里复现过：taskkill 立即失败
    （“The user name or password is incorrect.”），旧代码忽略失败、无限等待仍在运行的子进程。现在：
    - 调用时子进程仍在运行、taskkill 却失败了：即使它随后自己退出，也报告“整棵树是否结束无法确认”（#44 评审）；
    - 等不到它退出时，退回用已有的进程句柄只结束它本身；这一步也失败时不抛异常，带上两次的错误信息；
    - 最多等待有限的时间，不会卡住调用方。返回前不保证进程已退出，调用方用 proc.poll() 判断。
    """
    if IS_WINDOWS:
        return _kill_tree_windows(proc)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return None


def _kill_tree_windows(proc: subprocess.Popen[Any], wait: float = 5.0) -> str | None:
    was_running = proc.poll() is None
    try:
        r = subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, text=True,
                           errors="replace", timeout=30)
        # 调用时子进程还在运行：返回 128（找不到进程）只说明它恰好先退出了，后代进程可能还在（#44 评审）
        ok = r.returncode == 0
        detail = f"taskkill 退出码 {r.returncode}：{(r.stdout + r.stderr).strip() or '（没有输出）'}"
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, detail = False, f"taskkill 没有完成：{e}"
    if not was_running:
        return None  # 调用前就已退出：没有可以结束的进程树（它启动的进程无法再按父子关系找到）
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        pass
    else:
        return None if ok else (f"{detail}；进程 {proc.pid} 已经退出，但它启动的进程是否都已结束无法确认")
    try:
        proc.kill()  # TerminateProcess：用 Popen 自己的句柄，不依赖 taskkill
    except OSError as e:
        detail += f"；改为只结束进程 {proc.pid} 也失败了：{e}"
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        return f"{detail}；进程 {proc.pid} 仍在运行"
    return f"{detail}；已改为只结束进程 {proc.pid} 本身，它启动的进程可能还在"


def resolve_command(cmd: list[str]) -> list[str]:
    """把命令名解析成完整路径。Windows 上 npx 实际是 npx.cmd，不经过 shell 直接启动时必须写出完整路径。"""
    if not cmd:
        return cmd
    found = shutil.which(cmd[0])
    return [found, *cmd[1:]] if found else list(cmd)


# ---------------------------------------------------------------------- WSL

def wsl_version(proc_version: Path = Path("/proc/version"), env: dict[str, str] | None = None) -> int | None:
    """在 WSL 里返回 1 或 2，不在 WSL 里返回 None。"""
    env = os.environ if env is None else env
    try:
        text = proc_version.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return None
    if "microsoft" not in text:
        return None
    # WSL2 的内核版本里有 microsoft-standard-WSL2；WSL1 是 Microsoft（大写开头、没有 standard）
    return 2 if "wsl2" in text or "microsoft-standard" in text or env.get("WSL_INTEROP") else 1


def on_windows_drive(path: Path) -> bool:
    """WSL 里的路径是否在 Windows 盘上（/mnt/c/...）。"""
    parts = Path(path).resolve().parts
    return len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1 and parts[2].isalpha()


def platform_problems(project: Path, proc_version: Path = Path("/proc/version"), *,
                      require_sandbox: bool = True) -> tuple[str | None, list[str]]:
    """运行 agent 之前检查平台。返回（不能运行的原因，提醒）。"""
    if IS_WINDOWS and require_sandbox:
        return (f"agent 的沙箱在原生 Windows 上不可用，agent-hub 不会在没有沙箱的情况下运行 agent。"
                f"请在 WSL2 里安装和运行 agent-hub（双击 Windows 快捷方式会自动这样做），见 {WSL_GUIDE}"), []
    version = wsl_version(proc_version)
    if version == 1 and require_sandbox:
        return ("当前是 WSL1，agent 的沙箱需要 WSL2。请运行 `wsl --set-version <发行版> 2` 升级后再试，"
                f"见 {WSL_GUIDE}"), []
    warnings = []
    if version == 2 and on_windows_drive(project):
        warnings.append(f"项目在 Windows 盘上（{project}）。WSL2 访问 Windows 盘较慢，agent 的文件操作和沙箱都会明显变慢；"
                        "建议把项目放在 WSL 的 Linux 目录（例如 ~/code/）里。")
    return None, warnings
