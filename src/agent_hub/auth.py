"""登录（#30 第 4 步）：查看每个实例的登录状态，帮用户用 agent 自己的方式登录；API key 存进系统钥匙串。

都按 ACP 的认证流程，以 agent 在 initialize 里给出的 authMethods 为准，不写死任何 agent：

- agent 类型：agent 自己处理（例如打开浏览器），agent-hub 调用 authenticate 等它完成。
- terminal 类型：agent-hub 声明 auth.terminal 能力后 agent 才会给出。按规范不发给 authenticate，而是在终端里
  交互地运行 agent 的启动命令加上方法给出的参数和环境变量；完成后重新连接确认。
- API key：agent-hub 自己的方式。key 存进系统钥匙串（keyring），启动配置只记下环境变量名（secret_env），
  每一轮由运行器（在沙箱外）读出来交给 agent，不写进黑板、日志、配置文件或命令行参数。钥匙串不可用时直接报错，
  不退回明文保存。

登录状态优先用 agent 的 auth/status（ACP 可选能力）；agent 不支持时，按能否新建会话判断。
登录命令在沙箱外运行：它要打开浏览器、写 agent 自己的凭据，是用户发起的操作。
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

KEYRING_SERVICE = "agent-hub"


class AuthError(Exception):
    pass


# ---------------------------------------------------------------------- 钥匙串

def _keyring():
    try:
        import keyring
        from keyring.backends import fail
    except ImportError as e:  # pragma: no cover — keyring 是依赖
        raise AuthError("没有安装 keyring，无法使用系统钥匙串") from e
    backend = keyring.get_keyring()
    if isinstance(backend, fail.Keyring) or "fail" in type(backend).__module__:
        raise AuthError("这台机器没有可用的系统钥匙串（Linux 需要 Secret Service，例如 GNOME Keyring 或 KWallet）。"
                        "agent-hub 不会把 API key 存成明文。")
    return keyring


def secret_name(scope: str, env: str) -> str:
    """钥匙串里的条目名：按 agent 种类（启动配置的 agent ID）和环境变量名，同一种 agent 的实例共用。"""
    return f"{scope}:{env}"


def store_secret(scope: str, env: str, value: str) -> None:
    if not value:
        raise AuthError("API key 不能为空")
    try:
        _keyring().set_password(KEYRING_SERVICE, secret_name(scope, env), value)
    except AuthError:
        raise
    except Exception as e:  # noqa: BLE001 — 各种钥匙串后端的错误原样告诉用户
        raise AuthError(f"写入系统钥匙串失败：{e}") from e


def delete_secret(scope: str, env: str) -> bool:
    kr = _keyring()
    try:
        kr.delete_password(KEYRING_SERVICE, secret_name(scope, env))
        return True
    except Exception:  # noqa: BLE001 — 本来就没有
        return False


def load_secrets(scope: str, names: list[str]) -> tuple[dict[str, str], list[str]]:
    """从钥匙串读出这些环境变量。返回（读到的，缺少的）。钥匙串不可用时全部算缺少。"""
    if not names:
        return {}, []
    try:
        kr = _keyring()
    except AuthError:
        return {}, list(names)
    found, missing = {}, []
    for env in names:
        try:
            value = kr.get_password(KEYRING_SERVICE, secret_name(scope, env))
        except Exception:  # noqa: BLE001
            value = None
        if value:
            found[env] = value
        else:
            missing.append(env)
    return found, missing


# ---------------------------------------------------------------------- 登录状态和登录方式

def _method(m: Any) -> dict[str, Any]:
    """规范里没写 type 的方法是 agent 类型；SDK 解析时会给它填上默认的 terminal，按实际收到的字段改回来。"""
    d = m.model_dump(mode="json", by_alias=True, exclude_none=True)
    if "type" not in getattr(m, "model_fields_set", {"type"}):
        d["type"] = "agent"
    d.setdefault("type", "agent")
    return d


async def _connect(command: list[str], env: dict[str, str], cwd: str):
    import acp
    from acp.schema import AuthCapabilities, ClientCapabilities, Implementation

    from . import __version__
    from .acp_runner import RunnerClient, _QuietUnknownNotifications
    from .compat import resolve_command

    import logging

    logging.getLogger("acp").addFilter(_QuietUnknownNotifications())
    logging.getLogger("acp.connection").addFilter(_QuietUnknownNotifications())
    command = resolve_command(command)
    # auth/status 在 ACP 里还是“不稳定”的方法，要显式打开
    cm = acp.spawn_agent_process(RunnerClient(), command[0], *command[1:], env={**os.environ, **env}, cwd=cwd,
                                 transport_kwargs={"stderr": asyncio.subprocess.DEVNULL}, use_unstable_protocol=True)
    conn, _proc = await cm.__aenter__()
    init = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION,
                                 client_capabilities=ClientCapabilities(auth=AuthCapabilities(terminal=True)),
                                 client_info=Implementation(name="agent-hub", version=__version__))
    return cm, conn, init


async def _status(command: list[str], env: dict[str, str], session_meta: dict[str, Any], cwd: str) -> dict[str, Any]:
    from acp.exceptions import RequestError

    from .acp_runner import AUTH_REQUIRED_CODE

    cm, conn, init = await _connect(command, env, cwd)
    try:
        methods = [_method(m) for m in (init.auth_methods or [])]
        caps = getattr(getattr(init, "agent_capabilities", None), "auth", None)
        accounts: list[str] = []
        state = "unknown"
        if caps is not None and getattr(caps, "status", None) is not None:
            try:
                st = await conn.auth_status()
                state = st.state
                # 只保留账号的显示名，不保存邮箱
                accounts = [a.label for a in (st.accounts or []) if getattr(a, "active", True) is not False]
            except RequestError:
                state = "unknown"
        if state not in ("authenticated", "unauthenticated", "not_required"):
            try:
                await conn.new_session(cwd=cwd, mcp_servers=[], **session_meta)
                state = "authenticated"
            except RequestError as e:
                state = "unauthenticated" if e.code == AUTH_REQUIRED_CODE else "unknown"
        return {"state": state, "accounts": accounts, "methods": methods}
    finally:
        await cm.__aexit__(None, None, None)


async def _authenticate(command: list[str], env: dict[str, str], method_id: str, cwd: str) -> None:
    cm, conn, init = await _connect(command, env, cwd)
    try:
        await conn.authenticate(method_id=method_id)
    finally:
        await cm.__aexit__(None, None, None)


def _run(coro_factory, timeout: float):
    with tempfile.TemporaryDirectory(prefix="agent-hub-login-") as tmp:
        try:
            return asyncio.run(asyncio.wait_for(coro_factory(tmp), timeout))
        except asyncio.TimeoutError:
            raise AuthError(f"超过 {int(timeout)} 秒没有响应") from None
        except FileNotFoundError as e:
            raise AuthError(f"找不到 agent 的启动命令：{e}") from None


def agent_invocation(runtime: Any, ctx: Any) -> tuple[list[str], dict[str, str], dict[str, Any]]:
    """登录用的 agent 命令和环境：和运行时相同（含钥匙串里的 API key），不经过沙箱。"""
    env = runtime.agent_env(ctx)
    secrets, _ = load_secrets(runtime.secret_scope(), runtime.secret_env())
    return runtime.agent_command(), {**env, **secrets}, runtime.session_meta(ctx)


def login_status(runtime: Any, ctx: Any, timeout: float = 120) -> dict[str, Any]:
    """{state: authenticated / unauthenticated / not_required / unknown, accounts: [显示名], methods: [...],
    missing_secrets: [没有存进钥匙串的环境变量]}。"""
    command, env, meta = agent_invocation(runtime, ctx)
    _, missing = load_secrets(runtime.secret_scope(), runtime.secret_env())
    try:
        result = _run(lambda tmp: _status(command, env, meta, tmp), timeout)
    except AuthError as e:
        return {"state": "unknown", "accounts": [], "methods": [], "error": str(e), "missing_secrets": missing}
    except Exception as e:  # noqa: BLE001 — 探测失败的原因原样告诉用户
        return {"state": "unknown", "accounts": [], "methods": [], "error": f"{type(e).__name__}: {e}",
                "missing_secrets": missing}
    if missing:
        # 和运行器一致：配置了的 key 缺一个，这一轮就不会启动（即使 agent 还有别的凭据），所以算没登录（#40 评审）
        result["state"] = "unauthenticated"
    result["missing_secrets"] = missing
    return result


def authenticate(runtime: Any, ctx: Any, method_id: str, timeout: float = 600) -> None:
    """agent 类型的登录：交给 agent 自己处理（例如打开浏览器），等它完成。"""
    command, env, _ = agent_invocation(runtime, ctx)
    _run(lambda tmp: _authenticate(command, env, method_id, tmp), timeout)


def terminal_command(runtime: Any, ctx: Any, method: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """terminal 类型的登录命令：agent 的启动命令加上方法给出的参数和环境变量（方法的环境变量优先）。"""
    command, env, _ = agent_invocation(runtime, ctx)
    return [*command, *method.get("args", [])], {**env, **method.get("env", {})}


def run_in_this_terminal(command: list[str], env: dict[str, str]) -> int:
    from .compat import resolve_command

    return subprocess.call(resolve_command(command), env={**os.environ, **env})


def login_cli_command(db: str, name: str, method_id: str) -> list[str]:
    """看板上选了 terminal 类型的登录方式时，在新终端窗口里运行的命令：agent-hub 自己的 login 命令。

    钥匙串里的 key 由这个命令在新窗口里自己读出来、经进程环境交给 agent，不出现在任何命令行参数里（#40 评审）。"""
    from .compat import SAFE_PYTHON

    return [sys.executable, *SAFE_PYTHON, "-m", "agent_hub.cli", "--db", db, "login", name, "--method", method_id]


def open_terminal(command: list[str], cwd: str | None = None) -> str | None:
    """在新的终端窗口里运行命令（看板上点“登录”时用）。返回打开方式；打不开时返回 None，由调用方显示命令。

    WSL：用 Windows 的 cmd.exe 打开一个进入当前发行版的控制台窗口；macOS：Terminal；Linux 桌面：常见的终端程序。
    命令行参数会被同一台机器上的其他进程看到，所以这里不接受环境变量：带密钥的命令不要从这里运行。
    """
    from .compat import wsl_version

    script = " ".join(shlex.quote(x) for x in command)
    if cwd:
        script = f"cd {shlex.quote(cwd)} && {script}"
    script += "; echo; read -r -p '登录命令已结束，按回车关闭窗口' _"
    if wsl_version() and shutil.which("cmd.exe"):
        distro = os.environ.get("WSL_DISTRO_NAME", "")
        args = ["cmd.exe", "/c", "start", "agent-hub 登录", "wsl.exe", *(["-d", distro] if distro else []),
                "--", "bash", "-lc", script]
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "Windows 控制台窗口"
    if sys.platform == "darwin" and shutil.which("osascript"):
        quoted = script.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(["osascript", "-e", f'tell application "Terminal" to do script "{quoted}"'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "Terminal"
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        for term, flag in (("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"),
                           ("xfce4-terminal", "-x"), ("xterm", "-e")):
            if shutil.which(term):
                subprocess.Popen([term, flag, "bash", "-lc", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return term
    return None


def display_command(command: list[str], method: dict[str, Any]) -> str:
    """给用户看的登录命令（不含 API key 等环境变量的值）。"""
    names = sorted(method.get("env", {}))
    prefix = " ".join(f"{k}=…" for k in names)
    return (prefix + " " if prefix else "") + " ".join(shlex.quote(x) for x in command)
