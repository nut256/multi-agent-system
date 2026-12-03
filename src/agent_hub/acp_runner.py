"""通过 ACP（Agent Client Protocol）驱动 agent 运行一轮。

守护进程把每一轮交给这个独立进程：它以子进程启动一个 ACP agent（例如 claude-agent-acp），
建立会话、注入 agent-hub 的 MCP 服务、发送本轮提示词，等 agent 返回结束原因后退出。
守护进程仍然只看进程退出码和日志，调度、超时、回收逻辑不变（docs: issue #14）。

用法：python -m agent_hub.acp_runner --spec '<JSON>'

spec 字段：
  agent         {"command": [...], "env": {...}}  ACP agent 的启动命令
  cwd           会话的工作目录（绝对路径）
  prompt        本轮提示词
  mcp           {"name", "command", "args", "env"}  注入给 agent 的 MCP 服务
  session_meta  新建会话时的 _meta（例如 claude-agent-acp 的 claudeCode.options）
  require_mode  会话必须处于的权限模式（例如 "default"）；切换不过去就放弃本轮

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

from .compat import IS_WINDOWS, resolve_command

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
    """ACP 客户端一侧：记录 agent 的过程，拒绝所有授权请求。

    不声明文件和终端能力，agent 用自己的工具（Claude Code 的 Bash 跑在它自己的沙箱里）。
    白名单里的工具和沙箱里的 Bash 由 agent 自己放行；剩下需要授权的一律拒绝，效果等同 dontAsk。
    """

    def __init__(self, rate_limit_meta_key: str | None = None) -> None:
        self._text: list[str] = []
        self.tool_titles: dict[str, str] = {}
        self.rate_limit: dict[str, Any] | None = None
        self.rate_limit_meta_key = rate_limit_meta_key

    def flush_text(self) -> None:
        if self._text:
            out("".join(self._text).rstrip())
            self._text.clear()

    def on_connect(self, conn: Any) -> None:  # SDK 回调
        pass

    async def request_permission(self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any) -> Any:
        from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

        self.flush_text()
        out(f"[拒绝授权] {tool_call.title or self.tool_titles.get(tool_call.tool_call_id, tool_call.tool_call_id)}")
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
            limit = meta.get("agent-hub/rateLimit")
            if not isinstance(limit, dict) and self.rate_limit_meta_key:
                limit = meta.get(self.rate_limit_meta_key)
            if isinstance(limit, dict):
                self.rate_limit = _normalize_limit(limit)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        pass

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {}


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


def _report_auth(error: Exception) -> int:
    out(AUTH_REQUIRED_MARK)
    out(f"# agent-hub: agent 未登录或登录已失效，请先在这台机器上登录该 agent：{error}")
    return EXIT_AUTH


async def run(spec: dict[str, Any]) -> int:
    import acp
    from acp.exceptions import RequestError
    from acp.schema import ClientCapabilities, EnvVariable, Implementation, McpServerStdio, TextContentBlock

    from . import __version__

    logging.getLogger("acp").addFilter(_QuietUnknownNotifications())
    logging.getLogger("acp.connection").addFilter(_QuietUnknownNotifications())
    # 兼容旧的 Claude spec；其他 agent 不读取 Claude 的扩展字段。
    meta_key = spec.get("rate_limit_meta_key")
    if meta_key is None and "claudeCode" in spec.get("session_meta", {}):
        meta_key = "_claude/rateLimit"
    client = RunnerClient(meta_key)
    agent = spec["agent"]
    env = {**os.environ, **agent.get("env", {})}
    mcp = spec["mcp"]
    cancelled = asyncio.Event()
    _on_stop_request(asyncio.get_running_loop(), cancelled.set)

    out(f"# agent-hub: ACP agent {' '.join(agent['command'])}")
    command = resolve_command(agent["command"])
    async with acp.spawn_agent_process(client, command[0], *command[1:], env=env, cwd=spec["cwd"],
                                       transport_kwargs={"stderr": None}) as (conn, _proc):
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
                _report_limit(_normalize_limit(limit or data))
                return EXIT_FAILED
            raise
        client.flush_text()
        if _limit_hit(client.rate_limit):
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
    async with acp.spawn_agent_process(RunnerClient(), command[0], *command[1:], env={**os.environ, **env}, cwd=cwd,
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
    try:
        code = asyncio.run(run(json.loads(args.spec)))
    except FileNotFoundError as e:
        out(f"# agent-hub: 找不到 ACP agent 的启动命令：{e}")
        code = EXIT_FAILED
    except Exception as e:  # noqa: BLE001 — 任何异常都要写进日志并以失败退出，交给守护进程退避重试
        out(f"# agent-hub: ACP 运行失败：{type(e).__name__}: {e}")
        code = EXIT_FAILED
    sys.exit(code)


if __name__ == "__main__":
    main()
