"""通过 ACP（Agent Client Protocol）驱动 agent 运行一轮。

守护进程把每一轮交给这个独立进程：它以子进程启动实例配置的 ACP agent，
建立会话、注入 agent-hub 的 MCP 服务、发送本轮提示词，等 agent 返回结束原因后退出。
守护进程仍然只看进程退出码和日志，调度、超时、回收逻辑不变（docs: issue #14）。

用法：python -m agent_hub.acp_runner --spec '<JSON>'

spec 字段：
  agent         {"command": [...], "env": {...}}  ACP agent 的启动命令
  cwd           会话的工作目录（绝对路径）
  prompt        本轮提示词
  mcp           {"name", "command", "args", "env"}  注入给 agent 的 MCP 服务
  session_meta  新建会话时的 _meta（由适配器提供，例如某个 agent 的扩展选项）
  require_mode  会话必须处于的权限模式（例如 "default"）；切换不过去就放弃本轮
  rate_limit_meta_key  usage_update 的 _meta 里额度信息的键（由适配器提供；公共键 agent-hub/rateLimit 总是读取）
  quota_domain  额度属于哪个服务（由适配器给出）；账号标识按“额度域 + 账号”生成，不同厂商的同一个邮箱不共用额度
  result_path   本轮结束时把结构化结果（结束原因、用量、费用、额度、账号标识）写到这个文件（JSON），供守护进程记录
  sandbox       {"settings", "srt", "tmp"}：在 agent-hub 的沙箱（srt）里运行 agent。MCP 服务留在沙箱外，
                运行器开一个只给本轮用的转发口，沙箱里的 agent 经 mcp_bridge 连回来；需要授权的操作一律允许
                （沙箱才是边界）。没有这一项时 agent 无沙箱运行，需要授权的操作一律拒绝。

退出码：0 正常结束（end_turn）；1 运行失败；2 agent 未登录；3 agent 拒绝或达到上限；
130 被取消（收到 SIGTERM / SIGINT）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from typing import Any

from .compat import IS_WINDOWS, SAFE_PYTHON, agent_process_env, resolve_command, safe_python_env

EXIT_OK, EXIT_FAILED, EXIT_AUTH, EXIT_STOPPED, EXIT_CANCELLED = 0, 1, 2, 3, 130
STOP_EXIT = {"end_turn": EXIT_OK, "cancelled": EXIT_CANCELLED,
             "max_tokens": EXIT_STOPPED, "max_turn_requests": EXIT_STOPPED, "refusal": EXIT_STOPPED}
STOP_TEXT = {"max_tokens": "输出达到长度上限", "max_turn_requests": "达到单轮请求次数上限", "refusal": "agent 拒绝继续"}
# 写进日志、供守护进程识别用量上限的标记（supervisor.usage_limit_delay 会读取）
USAGE_LIMIT_MARK = "# agent-hub: usage-limit"
# agent 未登录或登录失效的标记（supervisor 读取后等待登录，不计入失败次数）
AUTH_REQUIRED_MARK = "# agent-hub: auth-required"
AUTH_REQUIRED_CODE = -32000  # ACP 的 auth_required 错误码


def out(line: str = "") -> None:
    print(line, flush=True)


class _QuietUnknownNotifications(logging.Filter):
    """agent 会发一些非标准通知（例如 auth/status_update），SDK 不认识时会打印整段报错；这些通知可以忽略。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith("Unhandled error while handling notification")


class RunnerClient:
    """ACP 客户端一侧：记录 agent 的过程，回答授权请求。

    不声明文件和终端能力，agent 用自己的工具。在沙箱里运行时（approve=True）授权请求一律允许，
    写入和网络由沙箱限制；无沙箱运行时一律拒绝，效果等同 dontAsk。
    """

    def __init__(self, rate_limit_meta_key: str | None = None, approve: bool = False, quota_domain: str = "") -> None:
        self.approve = approve
        self.quota_domain = quota_domain
        self._text: list[str] = []
        self.tool_titles: dict[str, str] = {}
        self.rate_limit: dict[str, Any] | None = None
        self.rate_limit_meta_key = rate_limit_meta_key
        self.raw_limit: dict[str, Any] | None = None  # 最近一次的额度信息（原样，含未用完时的窗口占用）
        self.context: dict[str, int] | None = None  # 上下文占用 {used, size}
        self.cost: dict[str, Any] | None = None  # 会话累计费用 {amount, currency}
        self.model: str | None = None
        self.account: dict[str, str] | None = None  # {key: 不可逆的账号标识, label: 套餐等，不含邮箱}
        self.usage: dict[str, Any] | None = None  # 本轮的 token 数（PromptResponse.usage）
        self.stop_reason: str | None = None
        self.limited: dict[str, Any] | None = None  # 本轮因额度用完而结束时的额度信息

    def flush_text(self) -> None:
        if self._text:
            out("".join(self._text).rstrip())
            self._text.clear()

    def on_connect(self, conn: Any) -> None:  # SDK 回调
        pass

    async def request_permission(self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any) -> Any:
        from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

        self.flush_text()
        title = tool_call.title or self.tool_titles.get(tool_call.tool_call_id, tool_call.tool_call_id)
        if self.approve:
            allow = next((o for o in options if o.kind == "allow_once"), None) or \
                next((o for o in options if o.kind == "allow_always"), None)
            if allow is not None:
                out(f"[允许（沙箱内）] {title}")
                return RequestPermissionResponse(outcome=AllowedOutcome(option_id=allow.option_id))
        out(f"[拒绝授权] {title}")
        reject = next((o for o in options if o.kind == "reject_once"), None) or \
            next((o for o in options if o.kind == "reject_always"), None)
        if reject is None:
            return RequestPermissionResponse(outcome=DeniedOutcome())
        return RequestPermissionResponse(outcome=AllowedOutcome(option_id=reject.option_id))

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        kind = getattr(update, "session_update", None)
        if kind == "agent_message_chunk":
            text = getattr(update.content, "text", None)
            if text:
                self._text.append(text)
            return
        if kind == "tool_call":
            self.tool_titles[update.tool_call_id] = update.title
        elif kind == "tool_call_update":
            if update.title:  # 开始时的标题往往很笼统（如 Terminal），具体命令在后续更新里
                self.tool_titles[update.tool_call_id] = update.title
            if update.status in ("completed", "failed"):
                self.flush_text()
                title = self.tool_titles.get(update.tool_call_id, update.tool_call_id)
                out(f"[{'工具失败' if update.status == 'failed' else '工具'}] {title}")
        elif kind == "usage_update":
            meta = getattr(update, "field_meta", None) or {}
            if getattr(update, "used", None) is not None:
                self.context = {"used": update.used, "size": getattr(update, "size", None)}
            cost = getattr(update, "cost", None)
            if cost is not None:
                self.cost = {"amount": cost.amount, "currency": cost.currency}
            model = next((v for k, v in meta.items() if k.endswith("/model") and isinstance(v, str)), None)
            self.model = model or self.model
            limit = meta.get("agent-hub/rateLimit")
            if not isinstance(limit, dict) and self.rate_limit_meta_key:
                limit = meta.get(self.rate_limit_meta_key)
            if isinstance(limit, dict):
                self.raw_limit = limit
                self.rate_limit = _normalize_limit(limit)

    async def auth_status_update(self, state: str, accounts: list[Any] | None = None, **kwargs: Any) -> None:
        """标准的登录状态通知（ACP auth/status_update）：取当前使用的账号做额度标识。"""
        active = [a for a in (accounts or []) if getattr(a, "active", None) is not False]
        if active:
            a = active[0]
            self.account = _account({"authStatus": {"label": a.label, "account": {
                "id": (getattr(a, "field_meta", None) or {}).get("id"), "email": getattr(a, "email", None),
                "organization": getattr(a, "organization", None), "plan": a.label}}}, self.quota_domain) or self.account

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        if method.endswith("auth/status_update"):  # 账号信息：只保留不可逆的标识（判断共用额度）和套餐名，不存邮箱
            self.account = _account(params, self.quota_domain) or self.account

    def result(self) -> dict[str, Any]:
        """本轮的结构化结果（不含结束原因和退出码，由 run 补上）。"""
        return {"stop_reason": self.stop_reason, "usage": self.usage, "context": self.context, "cost": self.cost,
                "model": self.model, "rate_limit": self.raw_limit, "limited": self.limited, "account": self.account}

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {}


def _account(params: dict[str, Any], domain: str = "") -> dict[str, str] | None:
    """不可逆的账号标识：额度域 + 账号（优先用厂商的账号 ID，其次邮箱、组织）。不保存邮箱本身。"""
    import hashlib

    status = params.get("authStatus") if isinstance(params, dict) else None
    if not isinstance(status, dict):
        return None
    account = status.get("account") if isinstance(status.get("account"), dict) else {}
    ident = account.get("id") or account.get("email") or account.get("organization")
    if not ident:
        return None
    return {"key": hashlib.sha256(f"{domain}\0{ident}".encode()).hexdigest()[:16],
            "label": str(account.get("plan") or status.get("label") or "")}


def _limit_hit(limit: dict[str, Any] | None) -> bool:
    return bool(limit) and limit.get("status") not in (None, "allowed", "allowed_warning")


def _normalize_limit(limit: dict[str, Any]) -> dict[str, Any]:
    """公共限额格式允许绝对重置时间或 retryAfter 秒；厂商扩展由启动配置指定。"""
    result = dict(limit)
    resets = result.get("resetsAt", result.get("resets_at"))
    retry = result.get("retryAfter", result.get("retry_after"))
    if resets is None and isinstance(retry, (int, float)):
        resets = time.time() + max(retry, 0)
    result["resetsAt"] = resets
    return result


def _report_limit(limit: dict[str, Any]) -> None:
    resets = limit.get("resetsAt")
    when = datetime.fromtimestamp(resets, tz=timezone.utc).isoformat() if isinstance(resets, (int, float)) else ""
    out(f"{USAGE_LIMIT_MARK} resets_at={int(resets) if isinstance(resets, (int, float)) else ''} {when}".rstrip())


def _on_stop_request(loop: asyncio.AbstractEventLoop, callback: Any) -> None:
    """守护进程请求停止时取消本轮：POSIX 收到 SIGTERM / SIGINT，Windows 收到 CTRL_BREAK / CTRL_C。"""
    if IS_WINDOWS:  # Windows 的事件循环不支持 add_signal_handler
        for sig in (signal.SIGINT, signal.SIGBREAK):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(callback))
        return
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, callback)


class McpRelay:
    """宿主机上的 MCP 转发口：只监听 127.0.0.1，凭本轮的随机令牌接受连接，每个连接启动一个真正的 MCP 服务（在沙箱外）。"""

    def __init__(self, mcp: dict[str, Any]) -> None:
        import secrets

        self.mcp = mcp
        self.token = secrets.token_hex(16)
        self.port = 0
        self._server: asyncio.base_events.Server | None = None
        self._procs: list[asyncio.subprocess.Process] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        import hmac

        try:
            line = await asyncio.wait_for(reader.readline(), timeout=15)
        except (asyncio.TimeoutError, OSError):
            writer.close()
            return
        if not hmac.compare_digest(line.strip(), self.token.encode()):
            out("# agent-hub: MCP 转发口收到令牌不对的连接，已断开")
            writer.close()
            return
        # MCP 服务在沙箱外运行，而运行器的工作目录是 agent 可写的目录：不能从当前目录导入模块（见 compat.SAFE_PYTHON）
        args = list(self.mcp["args"])
        if args[:1] == ["-m"]:
            args = [*SAFE_PYTHON, *args]
        proc = await asyncio.create_subprocess_exec(
            self.mcp["command"], *args, env=safe_python_env({**os.environ, **self.mcp.get("env", {})}),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self._procs.append(proc)

        async def pump(src: asyncio.StreamReader, dst: Any) -> None:
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (OSError, ConnectionError):
                pass
            finally:
                try:
                    dst.close()
                except (OSError, RuntimeError):
                    pass

        await asyncio.gather(pump(reader, proc.stdin), pump(proc.stdout, writer))
        if proc.returncode is None:
            proc.terminate()
        await proc.wait()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for proc in self._procs:
            if proc.returncode is None:
                proc.terminate()

    def bridge(self) -> dict[str, Any]:
        """交给 agent 的 MCP 服务：沙箱里的转发程序。"""
        return {"name": self.mcp["name"], "command": sys.executable, "args": [*SAFE_PYTHON, "-m", "agent_hub.mcp_bridge"],
                "env": {"AGENT_HUB_RELAY": f"127.0.0.1:{self.port}", "AGENT_HUB_RELAY_TOKEN": self.token}}


def sandboxed_command(sandbox: dict[str, Any], command: list[str], relay: McpRelay) -> list[str]:
    return [sys.executable, *SAFE_PYTHON, "-m", "agent_hub.sandbox", "--settings", sandbox["settings"],
            "--extra-domain", f"127.0.0.1:{relay.port}", "--srt", json.dumps(sandbox["srt"]),
            "--tmp", sandbox["tmp"], "--", *command]


def _report_auth(error: Exception) -> int:
    out(AUTH_REQUIRED_MARK)
    out(f"# agent-hub: agent 未登录或登录已失效，请先在这台机器上登录该 agent：{error}")
    return EXIT_AUTH


async def run(spec: dict[str, Any], state: dict[str, Any] | None = None) -> int:
    logging.getLogger("acp").addFilter(_QuietUnknownNotifications())
    logging.getLogger("acp.connection").addFilter(_QuietUnknownNotifications())
    sandbox = spec.get("sandbox")
    client = RunnerClient(spec.get("rate_limit_meta_key"), approve=bool(sandbox), quota_domain=spec.get("quota_domain", ""))
    if state is not None:
        state["client"] = client
    agent = spec["agent"]
    env = agent_process_env({**os.environ, **agent.get("env", {})}, agent.get("env"))
    if spec.get("secret_env"):
        # API key 从系统钥匙串读出来交给 agent（运行器在沙箱外）；不经过命令行参数、日志或配置文件
        from .auth import load_secrets

        secrets, missing = load_secrets(spec.get("secret_scope", ""), spec["secret_env"])
        if missing:
            out(AUTH_REQUIRED_MARK)
            out(f"# agent-hub: 系统钥匙串里没有 {'、'.join(missing)}，用 agent-hub login <名字> --api-key {missing[0]} 保存")
            return EXIT_AUTH
        env.update(secrets)
    mcp = spec["mcp"]
    cancelled = asyncio.Event()
    _on_stop_request(asyncio.get_running_loop(), cancelled.set)

    out(f"# agent-hub: ACP agent {' '.join(agent['command'])}{'（沙箱内）' if sandbox else '（无沙箱）'}")
    command = resolve_command(agent["command"])
    relay = None
    if sandbox:
        relay = McpRelay(mcp)
        await relay.start()
        mcp = relay.bridge()
        command = sandboxed_command(sandbox, command, relay)
        # 沙箱启动器也是沙箱外的 Python 进程，工作目录是 agent 可写的目录：清理 PYTHONPATH（它以 -P 启动，不需要
        # PYTHONSAFEPATH）。它把环境原样交给 srt 和 agent，所以 PYTHONSAFEPATH 不能留在这里（v0.3.0 真机验证发现）
        env = agent_process_env(safe_python_env(env, spec["cwd"]), agent.get("env"))
    try:
        return await _run_session(spec, client, command, env, mcp, cancelled)
    finally:
        if relay is not None:
            await relay.close()


async def _run_session(spec: dict[str, Any], client: RunnerClient, command: list[str], env: dict[str, str],
                       mcp: dict[str, Any], cancelled: asyncio.Event) -> int:
    import acp
    from acp.exceptions import RequestError
    from acp.schema import ClientCapabilities, EnvVariable, Implementation, McpServerStdio, TextContentBlock

    from . import __version__

    # use_unstable_protocol：接收标准的 auth/status_update 等通知（账号标识用）
    async with acp.spawn_agent_process(client, command[0], *command[1:], env=env, cwd=spec["cwd"],
                                       transport_kwargs={"stderr": None}, use_unstable_protocol=True) as (conn, _proc):
        await conn.initialize(protocol_version=acp.PROTOCOL_VERSION, client_capabilities=ClientCapabilities(),
                              client_info=Implementation(name="agent-hub", version=__version__))
        try:
            session = await conn.new_session(
                cwd=spec["cwd"],
                mcp_servers=[McpServerStdio(
                    name=mcp["name"], command=mcp["command"], args=mcp["args"],
                    env=[EnvVariable(name=k, value=v) for k, v in mcp.get("env", {}).items()],
                )],
                **spec.get("session_meta", {}),
            )
        except RequestError as e:
            if e.code == AUTH_REQUIRED_CODE:
                return _report_auth(e)
            raise
        required = spec.get("require_mode")
        if required and session.modes is None:
            out(f"# agent-hub: agent 没有声明权限模式，无法确认必需的模式 {required}")
            return EXIT_FAILED
        if required and session.modes is not None and session.modes.current_mode_id != required:
            await conn.set_session_mode(session_id=session.session_id, mode_id=required)
            out(f"# agent-hub: 权限模式 {session.modes.current_mode_id} → {required}")

        prompt = asyncio.ensure_future(conn.prompt(session_id=session.session_id,
                                                   prompt=[TextContentBlock(text=spec["prompt"])]))
        stop = asyncio.ensure_future(cancelled.wait())
        await asyncio.wait({prompt, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not prompt.done():
            out("# agent-hub: 收到停止信号，取消本轮")
            await conn.cancel(session_id=session.session_id)
            try:
                await asyncio.wait_for(prompt, timeout=5)
            except (asyncio.TimeoutError, Exception):
                prompt.cancel()
                client.flush_text()
                return EXIT_CANCELLED
        stop.cancel()
        try:
            response = prompt.result()
        except RequestError as e:
            client.flush_text()
            if e.code == AUTH_REQUIRED_CODE:  # 本轮进行中登录失效
                return _report_auth(e)
            # 限额在首条 usage_update 之前触发时，适配器把信息放在错误的 data 中。
            data = e.data if isinstance(e.data, dict) else {}
            limit = data.get("rateLimit", data.get("rate_limit"))
            if not isinstance(limit, dict):
                limit = client.rate_limit
            if e.code == 429 or data.get("errorKind") == "rate_limit" or _limit_hit(limit):
                client.limited = _normalize_limit(limit or data)
                _report_limit(client.limited)
                return EXIT_FAILED
            raise
        client.flush_text()
        client.stop_reason = response.stop_reason
        if response.usage is not None:
            client.usage = response.usage.model_dump(mode="json", by_alias=True, exclude={"field_meta"})
        if _limit_hit(client.rate_limit):
            client.limited = client.rate_limit
            _report_limit(client.rate_limit)
            return EXIT_FAILED
        reason = response.stop_reason
        out(f"# agent-hub: 本轮结束（{reason}{'：' + STOP_TEXT[reason] if reason in STOP_TEXT else ''}）")
        return STOP_EXIT.get(reason, EXIT_FAILED)


async def _probe(command: list[str], env: dict[str, str], session_meta: dict[str, Any], cwd: str) -> str:
    import acp
    from acp.exceptions import RequestError
    from acp.schema import ClientCapabilities, Implementation

    from . import __version__

    logging.getLogger("acp").addFilter(_QuietUnknownNotifications())
    logging.getLogger("acp.connection").addFilter(_QuietUnknownNotifications())
    command = resolve_command(command)
    async with acp.spawn_agent_process(RunnerClient(), command[0], *command[1:], env=agent_process_env({**os.environ, **env}, env), cwd=cwd,
                                       transport_kwargs={"stderr": asyncio.subprocess.DEVNULL}) as (conn, _proc):
        await conn.initialize(protocol_version=acp.PROTOCOL_VERSION, client_capabilities=ClientCapabilities(),
                              client_info=Implementation(name="agent-hub", version=__version__))
        try:
            await conn.new_session(cwd=cwd, mcp_servers=[], **session_meta)
        except RequestError as e:
            if e.code == AUTH_REQUIRED_CODE:
                return "未登录"
            return f"新建会话失败：{e}"
    return "可以使用"


def probe(command: list[str], env: dict[str, str] | None = None, session_meta: dict[str, Any] | None = None,
          cwd: str | None = None, timeout: float = 120) -> str:
    """检查 agent 能否通过 ACP 启动、是否已登录：握手并新建一个会话，不发送任务（不产生模型调用）。"""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="agent-hub-probe-") as tmp:
        try:
            return asyncio.run(asyncio.wait_for(_probe(command, env or {}, session_meta or {}, cwd or tmp), timeout))
        except asyncio.TimeoutError:
            return f"超过 {int(timeout)} 秒没有响应"
        except FileNotFoundError:
            return f"找不到命令 {command[0]}"
        except Exception as e:  # noqa: BLE001 — 探测失败的原因原样告诉用户
            return f"启动失败：{type(e).__name__}: {e}"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="agent-hub-acp-runner", description="通过 ACP 驱动 agent 运行一轮")
    p.add_argument("--spec", required=True, help="本轮的 JSON 配置")
    args = p.parse_args(argv)
    spec = json.loads(args.spec)
    state: dict[str, Any] = {}
    try:
        code = asyncio.run(run(spec, state))
    except FileNotFoundError as e:
        out(f"# agent-hub: 找不到 ACP agent 的启动命令：{e}")
        code = EXIT_FAILED
    except Exception as e:  # noqa: BLE001 — 任何异常都要写进日志并以失败退出，交给守护进程退避重试
        out(f"# agent-hub: ACP 运行失败：{type(e).__name__}: {e}")
        code = EXIT_FAILED
    if spec.get("result_path"):
        write_result(spec["result_path"], code, state.get("client"))
    sys.exit(code)


def write_result(path: str, code: int, client: RunnerClient | None) -> None:
    """本轮的结构化结果（版本化格式，原子写入）。写不出来只记一行日志，不影响退出码。"""
    data = {"version": 1, "exit_code": code, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **(client.result() if client is not None else {})}
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        out(f"# agent-hub: 写不出本轮结果：{e}")


if __name__ == "__main__":
    main()
