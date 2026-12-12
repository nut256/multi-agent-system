"""测试用的假 ACP agent：记录会话参数，按环境变量决定这一轮怎么结束、对黑板做什么。

FAKE_ACP_LOG          记录调用的文件（每次一行 JSON：cwd、MCP 服务、_meta、切换过的模式、授权结果）
FAKE_ACP_ACTION       对黑板的动作：submit_first（执行 agent 开始并提交第一个任务）
FAKE_ACP_STOP         结束原因（默认 end_turn）
FAKE_ACP_SLEEP        prompt 期间等待的秒数（可被 session/cancel 打断）
FAKE_ACP_MODE         新会话的初始权限模式（默认 default）
FAKE_ACP_ASK          非空时先请求一次工具授权，并记下客户端的回答
FAKE_ACP_AUTH         非空时 session/new 返回“需要登录”
FAKE_ACP_RATE_LIMIT   非空时发出一条用量上限的 usage_update，值为重置时间（Unix 时间戳）
FAKE_ACP_CRASH        非空时 prompt 期间直接退出进程（模拟 agent 崩溃）
FAKE_ACP_LIMIT_ERROR  设置时 prompt 以结构化限额错误结束（errorKind=rate_limit）；非空值作为 rateLimit.resetsAt
FAKE_ACP_OTHER_ERROR  非空时 prompt 以其他结构化错误结束
FAKE_ACP_AUTH_MIDTURN 非空时 prompt 返回“需要登录”（本轮进行中登录失效）
FAKE_ACP_OUTPUT       本轮回复的文字（默认“假 ACP agent 完成了这一轮”）
FAKE_ACP_MCP_CALL     非空时按会话给的 MCP 服务启动它并调用这个工具（无参数），结果记在 mcp_call
FAKE_ACP_WRITE        逗号分隔的路径：逐个尝试写入，结果记在 writes（检查沙箱的写入边界）
FAKE_ACP_HOLD         prompt 期间等这个文件出现再结束（测试运行中修改放行的域名）
FAKE_ACP_USAGE        "输入,输出[,缓存读,缓存写]"：本轮结束时在 PromptResponse.usage 里报告 token 数
FAKE_ACP_COST         会话累计费用（美元），连同上下文占用和模型名在 usage_update 里报告
FAKE_ACP_ACCOUNT      账号（邮箱）：发一条 auth/status_update，套餐名 Fake Pro
FAKE_ACP_QUOTA        JSON：在 usage_update 的 _meta["agent-hub/rateLimit"] 里报告的额度信息
FAKE_ACP_AUTH_FILE    登录状态文件：存在时算已登录，不存在时 session/new 返回“需要登录”
FAKE_ACP_AUTH_METHODS 逗号分隔：terminal（客户端声明 auth.terminal 时给出，运行 agent --login 写登录文件）、
                      agent（authenticate 时写登录文件）
FAKE_ACP_AUTH_STATUS  非空时声明支持 auth/status，按登录文件回答
FAKE_ACP_NEED_KEY     需要的环境变量名：没有这个环境变量时 session/new 返回“需要登录”（测试 API key）
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import acp
from acp.exceptions import RequestError
from acp.schema import (AgentCapabilities, AgentMessageChunk, InitializeResponse, NewSessionResponse, PermissionOption,
                        PromptResponse, SessionMode, SessionModeState, TextContentBlock, ToolCallUpdate, UsageUpdate)

LOG = os.environ.get("FAKE_ACP_LOG")


class FakeAgent:
    def __init__(self) -> None:
        self.conn: Any = None
        self.record: dict[str, Any] = {}
        self.cancelled = asyncio.Event()

    def on_connect(self, conn: Any) -> None:
        self.conn = conn

    def _write(self) -> None:
        if LOG:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(self.record, ensure_ascii=False) + "\n")

    async def initialize(self, protocol_version: int, client_capabilities: Any = None, client_info: Any = None,
                         **kwargs: Any) -> InitializeResponse:
        from acp.schema import AgentAuthCapabilities, AuthMethodAgent, AuthStatusCapabilities, TerminalAuthMethod

        self.record["client_capabilities"] = client_capabilities.model_dump(mode="json", by_alias=True) \
            if client_capabilities else None
        kinds = [k for k in os.environ.get("FAKE_ACP_AUTH_METHODS", "").split(",") if k]
        terminal_ok = bool(client_capabilities and client_capabilities.auth and client_capabilities.auth.terminal)
        methods: list[Any] = []
        if "terminal" in kinds and terminal_ok:
            methods.append(TerminalAuthMethod(id="term-login", name="终端登录", description="在终端里登录",
                                              args=["--login"], env={"FAKE_LOGIN_VIA": "terminal"}))
        if "agent" in kinds:
            methods.append(AuthMethodAgent(id="agent-login", name="浏览器登录"))
        caps = AgentCapabilities(auth=AgentAuthCapabilities(status=AuthStatusCapabilities())) \
            if os.environ.get("FAKE_ACP_AUTH_STATUS") else AgentCapabilities()
        return InitializeResponse(protocol_version=protocol_version, agent_capabilities=caps, auth_methods=methods)

    def _logged_in(self) -> bool:
        need = os.environ.get("FAKE_ACP_NEED_KEY")
        if need and not os.environ.get(need):
            return False
        path = os.environ.get("FAKE_ACP_AUTH_FILE")
        return not path or os.path.exists(path)

    async def authenticate(self, method_id: str, **kwargs: Any) -> Any:
        path = os.environ.get("FAKE_ACP_AUTH_FILE")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(method_id)
        return None

    async def auth_status(self, **kwargs: Any) -> Any:
        from acp.schema import AuthAccount, AuthStatusResponse

        if not self._logged_in():
            return AuthStatusResponse(state="unauthenticated")
        return AuthStatusResponse(state="authenticated", accounts=[AuthAccount(label="Fake Pro", active=True,
                                                                               email="secret@example.com")])

    async def new_session(self, cwd: str, mcp_servers: list[Any] | None = None, **kwargs: Any) -> NewSessionResponse:
        if os.environ.get("FAKE_ACP_AUTH") or not self._logged_in():
            raise RequestError.auth_required()
        self.record.update({
            "cwd": cwd, "process_cwd": os.getcwd(),
            "mcp": [s.model_dump(mode="json", by_alias=True) for s in mcp_servers or []],
            "meta": kwargs.get("field_meta") or {k: v for k, v in kwargs.items() if v is not None},
            "env_claude": os.environ.get("CLAUDE_CODE_EXECUTABLE"),
            "env_safepath": os.environ.get("PYTHONSAFEPATH"),
        })
        modes = [SessionMode(id=m, name=m) for m in ("default", "acceptEdits", "plan", "auto")]
        if os.environ.get("FAKE_ACP_MODE") == "none":
            return NewSessionResponse(session_id="fake-session")
        return NewSessionResponse(session_id="fake-session", modes=SessionModeState(
            current_mode_id=os.environ.get("FAKE_ACP_MODE", "default"), available_modes=modes))

    async def _call_mcp(self, tool: str) -> str:
        """像真正的 agent 那样，按会话给的配置启动 MCP 服务并调用一个工具。"""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        server = self.record["mcp"][0]
        env = {**os.environ, **{e["name"]: e["value"] for e in server.get("env", [])}}
        params = StdioServerParameters(command=server["command"], args=server["args"], env=env)
        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, {})
                    return "".join(getattr(c, "text", "") for c in result.content)
        except Exception as e:  # noqa: BLE001 — 把失败原因记下来给测试看
            return f"失败：{type(e).__name__}: {e}"

    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs: Any) -> None:
        self.record["set_mode"] = mode_id

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self.record["cancel_received"] = True
        self.cancelled.set()

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        self.record["prompt"] = prompt[0].text
        if os.environ.get("FAKE_ACP_CRASH"):
            self._write()
            os._exit(9)
        if os.environ.get("FAKE_ACP_ACTION") == "submit_first":
            args = self.record["mcp"][0]["args"]
            db, name = args[args.index("--db") + 1], args[args.index("--name") + 1]
            from agent_hub.board import Board

            board = Board(db)
            task = board.inbox(name)["my_tasks"][0]
            if task["status"] != "in_progress":
                board.start_task(name, task["id"])
            board.submit_task(name, task["id"], "假 ACP agent 提交")
        if os.environ.get("FAKE_ACP_MCP_CALL"):
            self.record["mcp_call"] = await self._call_mcp(os.environ["FAKE_ACP_MCP_CALL"])
        if os.environ.get("FAKE_ACP_WRITE"):
            writes = {}
            for path in os.environ["FAKE_ACP_WRITE"].split(","):
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write("x")
                    writes[path] = "ok"
                except OSError as e:
                    writes[path] = type(e).__name__
            self.record["writes"] = writes
        hold = os.environ.get("FAKE_ACP_HOLD")
        if hold:
            for _ in range(300):
                if os.path.exists(hold):
                    break
                await asyncio.sleep(0.1)
        if os.environ.get("FAKE_ACP_ASK"):
            answer = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="t1", title="rm -rf /", status="pending"),
                options=[PermissionOption(option_id="yes", name="允许", kind="allow_once"),
                         PermissionOption(option_id="no", name="拒绝", kind="reject_once")],
            )
            self.record["permission_answer"] = answer.outcome.model_dump(mode="json", by_alias=True)
        await self.conn.session_update(session_id=session_id, update=AgentMessageChunk(
            content=TextContentBlock(text=os.environ.get("FAKE_ACP_OUTPUT", "假 ACP agent 完成了这一轮"))))
        if "FAKE_ACP_LIMIT_ERROR" in os.environ:  # 以结构化错误结束本轮（额度在首条用量通知之前用完）
            data: dict[str, Any] = {"errorKind": "rate_limit"}
            if os.environ["FAKE_ACP_LIMIT_ERROR"]:
                data["rateLimit"] = {"status": "rejected", "resetsAt": int(os.environ["FAKE_ACP_LIMIT_ERROR"])}
            self._write()
            raise RequestError(-32603, "Internal error", data)
        if os.environ.get("FAKE_ACP_OTHER_ERROR"):
            self._write()
            raise RequestError(-32603, "Internal error", {"errorKind": "server_error"})
        if os.environ.get("FAKE_ACP_AUTH_MIDTURN"):  # 本轮进行中登录失效
            self._write()
            raise RequestError.auth_required()
        if os.environ.get("FAKE_ACP_RATE_LIMIT"):
            await self.conn.session_update(session_id=session_id, update=UsageUpdate(
                used=1, size=10, field_meta={os.environ.get("FAKE_ACP_LIMIT_KEY", "_claude/rateLimit"): {
                    "status": "rejected", "resetsAt": int(os.environ["FAKE_ACP_RATE_LIMIT"])}}))
        if os.environ.get("FAKE_ACP_ACCOUNT"):
            await self.conn.ext_notification("auth/status_update", {"authStatus": {
                "kind": "account", "label": "Fake Pro",
                "account": {"plan": "Fake Pro", "email": os.environ["FAKE_ACP_ACCOUNT"]}}})
        if os.environ.get("FAKE_ACP_COST") or os.environ.get("FAKE_ACP_QUOTA"):
            from acp.schema import Cost

            meta: dict[str, Any] = {"fake/model": "fake-model-1"}
            if os.environ.get("FAKE_ACP_QUOTA"):
                meta["agent-hub/rateLimit"] = json.loads(os.environ["FAKE_ACP_QUOTA"])
            cost = Cost(amount=float(os.environ["FAKE_ACP_COST"]), currency="USD") if os.environ.get("FAKE_ACP_COST") else None
            await self.conn.session_update(session_id=session_id, update=UsageUpdate(
                used=1200, size=200000, cost=cost, field_meta=meta))
        sleep = float(os.environ.get("FAKE_ACP_SLEEP", "0"))
        if sleep:
            try:
                await asyncio.wait_for(self.cancelled.wait(), timeout=sleep)
            except asyncio.TimeoutError:
                pass
        self._write()
        if self.cancelled.is_set():
            return PromptResponse(stop_reason="cancelled")
        usage = None
        if os.environ.get("FAKE_ACP_USAGE"):
            from acp.schema import Usage

            n = [int(x) for x in os.environ["FAKE_ACP_USAGE"].split(",")] + [0, 0]
            usage = Usage(input_tokens=n[0], output_tokens=n[1], cached_read_tokens=n[2], cached_write_tokens=n[3],
                          total_tokens=sum(n[:4]))
        return PromptResponse(stop_reason=os.environ.get("FAKE_ACP_STOP", "end_turn"), usage=usage)


def main() -> None:
    if "--login" in sys.argv:  # terminal 类型的登录：交互地运行 agent 加上方法给出的参数
        path = os.environ.get("FAKE_ACP_AUTH_FILE")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(os.environ.get("FAKE_LOGIN_VIA", "terminal"))
        print("假 agent：已登录")
        return
    asyncio.run(acp.run_agent(FakeAgent(), use_unstable_protocol=True))


if __name__ == "__main__":
    sys.exit(main())
