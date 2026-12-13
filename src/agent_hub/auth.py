"""只探测登录状态。第三方账号由用户自行登录，API key 只存入系统钥匙串。"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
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

@asynccontextmanager
async def _connect(command: list[str], env: dict[str, str], cwd: str):
    import acp
    from acp.schema import ClientCapabilities, Implementation

    from . import __version__
    from .acp_runner import RunnerClient, _QuietUnknownNotifications
    from .compat import resolve_command

    import logging

    logging.getLogger("acp").addFilter(_QuietUnknownNotifications())
    logging.getLogger("acp.connection").addFilter(_QuietUnknownNotifications())
    command = resolve_command(command)
    # auth/status 在 ACP 里还是“不稳定”的方法，要显式打开
    async with acp.spawn_agent_process(
        RunnerClient(), command[0], *command[1:], env={**os.environ, **env}, cwd=cwd,
        transport_kwargs={"stderr": asyncio.subprocess.DEVNULL}, use_unstable_protocol=True,
    ) as (conn, _proc):
        init = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION,
                                     client_capabilities=ClientCapabilities(),
                                     client_info=Implementation(name="agent-hub", version=__version__))
        yield conn, init


def check_handshake(command: list[str], env: dict[str, str], timeout: float = 60) -> None:
    """只验证 initialize，未登录也可接入。不新建会话，不取钥匙串。"""
    async def check(cwd: str):
        async with _connect(command, env, cwd):
            pass
    _run(check, timeout)


async def _status(command: list[str], env: dict[str, str], session_meta: dict[str, Any], cwd: str) -> dict[str, Any]:
    from acp.exceptions import RequestError

    from .acp_runner import AUTH_REQUIRED_CODE

    async with _connect(command, env, cwd) as (conn, init):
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
        return {"state": state, "accounts": accounts, "methods": []}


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
        return {"state": "unknown", "accounts": [], "methods": [], "error": f"ACP 启动或通信失败（{type(e).__name__}），请检查适配器和网络，必要时重新接入",
                "missing_secrets": missing}
    if missing:
        # 和运行器一致：配置了的 key 缺一个，这一轮就不会启动（即使 agent 还有别的凭据），所以算没登录（#40 评审）
        result["state"] = "unauthenticated"
    from .acp_agents import KNOWN

    result["login_command"] = KNOWN.get(runtime.secret_scope(), {}).get("login")
    result["missing_secrets"] = missing
    return result
