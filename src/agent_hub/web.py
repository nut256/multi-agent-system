"""网页看板：用标准库 http.server 提供 JSON 接口和静态页面。

只依赖黑板层（Board），所有操作和命令行工具走同一套规则，操作人记为 human。

安全措施（看板没有登录功能，所以默认只允许本机访问）：
- 默认只监听 127.0.0.1；监听其他地址需要显式 --allow-remote。
- 校验 Host 头，防止 DNS 重绑定攻击。
- 写操作要求 JSON 请求体和自定义头 X-Agent-Hub，跨站页面无法伪造（会触发 CORS 预检，而服务不响应预检）。
- 页面只用 textContent 渲染内容，并设置 CSP。
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .board import HUMAN, Board, BoardError
from .models import GoalStatus, TaskStatus
from .onboarding import SetupError, setup_state

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
MAX_BODY = 1_000_000
CSRF_HEADER = "X-Agent-Hub"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Cache-Control": "no-store",
}


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Dashboard:
    """看板的业务逻辑：把黑板数据整理成页面需要的形状。所有黑板访问都串行化。"""

    def __init__(self, board: Board) -> None:
        from pathlib import Path

        self.board = board
        self.lock = threading.Lock()
        self.hub = Path(board.path).resolve().parent

    def _task_warnings(self, t: dict[str, Any]) -> list[str]:
        if t["assignee"] or t["status"] not in (TaskStatus.DRAFT, TaskStatus.BLOCKED, TaskStatus.ASSIGNED):
            return []
        return self.board.type_warnings(t["type"])

    def overview(self) -> dict[str, Any]:
        b = self.board
        goals = b.list_goals()
        plan_review = []
        for g in goals:
            if g["status"] == GoalStatus.PLAN_REVIEW:
                warnings = [
                    f"T{t['id']}：{w}" for t in b.list_tasks(goal_id=g["id"], status=TaskStatus.DRAFT) for w in self._task_warnings(t)
                ]
                plan_review.append({"id": g["id"], "title": g["title"], "warnings": warnings})
        return {
            "goals": goals,
            "agents": b.list_agents(),
            "attention": {
                "plan_review": plan_review,
                "awaiting_acceptance": [{"id": g["id"], "title": g["title"]} for g in goals if g["status"] == GoalStatus.AWAITING_ACCEPTANCE],
                "escalated": [
                    {"id": t["id"], "goal_id": t["goal_id"], "title": t["title"], "reason": t["escalation_reason"]}
                    for t in b.list_tasks(status=TaskStatus.ESCALATED)
                ],
                "unread_messages": b.unread_human_count(),
            },
            "last_event_id": b.last_event_id(),
            "db_path": b.path,
            "usage": {"by_agent": {r["key"]: r for r in b.usage_summary("agent")}, "quotas": b.list_quotas()},
            "setup": setup_state(self.hub),
        }

    def usage(self, q: dict[str, list[str]]) -> dict[str, Any]:
        b = self.board
        return {"by_agent": b.usage_summary("agent"), "by_task": b.usage_summary("task"),
                "by_account": b.usage_summary("account"), "quotas": b.list_quotas(),
                "recent": b.usage_records(limit=50)}

    def goal(self, goal_id: int) -> dict[str, Any]:
        g = self.board.get_goal(goal_id)
        for t in g["tasks"]:
            t["warnings"] = self._task_warnings(t)
        return g

    def task(self, task_id: int) -> dict[str, Any]:
        t = self.board.get_task(task_id)
        t["warnings"] = self._task_warnings(t)
        return t


Route = tuple[str, re.Pattern[str], Callable[..., Any]]


def build_routes(d: Dashboard) -> list[Route]:
    b = d.board

    def text(body: dict[str, Any], key: str, required: bool = True) -> str:
        v = body.get(key, "")
        if not isinstance(v, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} 必须是字符串")
        if required and not v.strip():
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} 不能为空")
        return v

    def opt_int(body: dict[str, Any], key: str) -> int | None:
        v = body.get(key)
        if v is None:
            return None
        if not isinstance(v, int) or isinstance(v, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} 必须是整数")
        return v

    def get_events(q: dict[str, list[str]]) -> dict[str, Any]:
        try:
            after = int(q.get("after", ["0"])[0])
            limit = max(1, min(int(q.get("limit", ["100"])[0]), 500))
        except ValueError as e:
            raise ApiError(HTTPStatus.BAD_REQUEST, "after / limit 必须是整数") from e
        events = b.events_after(after, limit) if after > 0 else b.list_events(limit=limit)
        return {"events": events, "last_event_id": b.last_event_id()}

    def post_message(body: dict[str, Any]) -> dict[str, Any]:
        recipient = body.get("recipient") or None
        if recipient is not None and not isinstance(recipient, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "recipient 必须是字符串")
        return b.post_message(HUMAN, text(body, "content"), task_id=opt_int(body, "task_id"),
                              goal_id=opt_int(body, "goal_id"), recipient=recipient)

    def login_runtime(name: str):
        from .acp_agents import LaunchMissing, read_launch
        from .runtime import AgentRuntime

        from .onboarding import configured_agents

        hub = d.hub
        roles = dict(configured_agents(hub))  # 只读配置文件，不用共享的黑板连接：登录检查不占看板的锁
        if name not in roles:
            raise ApiError(HTTPStatus.NOT_FOUND, f"agent 不存在：{name}")
        try:
            role = roles[name]
            runtime = AgentRuntime(read_launch(hub, name))
        except LaunchMissing as e:
            raise ApiError(HTTPStatus.NOT_FOUND, str(e)) from None
        return runtime, runtime.context(hub, name, role, hub.parent, probe=True), hub

    def login_status(name: str) -> dict[str, Any]:
        """登录状态（#30 第 4 步）：会实际启动 agent 握手，可能要几秒。"""
        from .auth import login_status as status

        runtime, ctx, _ = login_runtime(name)
        return status(runtime, ctx)

    def login(name: str, body: dict[str, Any]) -> dict[str, Any]:
        """按 agent 给出的方式登录：terminal 类型在新的终端窗口里运行登录命令；agent 类型交给 agent 自己处理（后台进行）。"""
        import threading

        from .auth import authenticate, login_cli_command, login_status as status, open_terminal

        method_id = text(body, "method_id")
        runtime, ctx, hub = login_runtime(name)
        method = next((m for m in status(runtime, ctx)["methods"] if m["id"] == method_id), None)
        if method is None:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} 没有登录方式 {method_id}")
        if method["type"] == "terminal":
            # 新窗口里运行 agent-hub 自己的 login 命令：它在窗口里读钥匙串，key 不经过任何命令行参数
            opened = open_terminal(login_cli_command(str(hub / "board.db"), name, method_id), cwd=str(hub.parent))
            return {"type": "terminal", "opened": opened, "command": f"agent-hub login {name} --method {method_id}"}
        threading.Thread(target=lambda: authenticate(runtime, ctx, method_id), daemon=True).start()
        return {"type": "agent", "started": True}

    def set_types(name: str, body: dict[str, Any]) -> dict[str, Any]:
        types = body.get("types")
        if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
            raise ApiError(HTTPStatus.BAD_REQUEST, "types 必须是字符串列表")
        return b.set_agent_types(name, types)

    def create_goal(body: dict[str, Any]) -> dict[str, Any]:
        category = body.get("category") or None
        if category is not None and not isinstance(category, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "category 必须是字符串")
        return b.create_goal(text(body, "title"), text(body, "description", False), category=category)

    def assign_goal(gid: int, body: dict[str, Any]) -> dict[str, Any]:
        owner, category = body.get("owner") or None, body.get("category")
        if owner is not None and not isinstance(owner, str) or category is not None and not isinstance(category, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "owner 和 category 必须是字符串")
        return b.reassign_goal(gid, HUMAN, owner=owner, category=category, reason=text(body, "message", False))

    # ---------------------------------------------------------------- 引导界面和 agent 管理（#30 第 5 步）

    def unlocked(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.unlocked = True  # type: ignore[attr-defined]
        return fn

    def flag(q: dict[str, list[str]], key: str) -> bool:
        return (q.get(key) or ["0"])[0] in ("1", "true", "yes")

    def str_list(body: dict[str, Any], key: str) -> list[str] | None:
        v = body.get(key)
        if v is None:
            return None
        if isinstance(v, str):
            return [v]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} 必须是字符串列表")
        return v

    @unlocked
    def setup_info(q: dict[str, list[str]]) -> dict[str, Any]:
        from .onboarding import instances

        return {**setup_state(d.hub), "instances": instances(d.hub)}

    @unlocked
    def environment(q: dict[str, list[str]]) -> dict[str, Any]:
        from .onboarding import environment_checks

        from .onboarding import configured_agents

        # 还没有接入时也检查沙箱依赖：新接入的实例默认在沙箱里运行
        sandbox = True if not configured_agents(d.hub) else None
        return environment_checks(d.hub.parent, check_login=flag(q, "login"), sandbox=sandbox)

    @unlocked
    def candidates(q: dict[str, list[str]]) -> dict[str, Any]:
        from .onboarding import scan_candidates

        return scan_candidates(d.hub, include_all=flag(q, "all"), check=flag(q, "check"), refresh=flag(q, "refresh"))

    @unlocked
    def add_agent(body: dict[str, Any]) -> dict[str, Any]:
        from .onboarding import add_agent as add, default_name, mark_setup_started

        mark_setup_started(d.hub)

        role = text(body, "role")
        name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) else ""
        command = body.get("command")
        if command is not None and not isinstance(command, (str, list)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "command 必须是字符串或字符串列表")
        types = body.get("types")
        if types is not None and not isinstance(types, (str, list)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "types 必须是字符串或字符串列表")
        agent_id = body.get("agent_id") or None
        if agent_id is not None and not isinstance(agent_id, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "agent_id 必须是字符串")
        try:
            name = name or default_name(d.hub, role)
        except (KeyError, ValueError):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"没有这个角色：{role}") from None
        launch = add(d.hub, name, role, agent_id=agent_id, command=command or None, types=types,
                     description=text(body, "description", False), no_sandbox=body.get("no_sandbox") is True,
                     domains=str_list(body, "domains"))
        return {"name": name, "launch": {k: launch.get(k) for k in ("agent", "name", "via", "sandbox", "allowed_domains")}}

    @unlocked
    def remove_agent(body: dict[str, Any], name: str) -> dict[str, Any]:
        from .onboarding import remove_agent as remove

        return remove(d.hub, name)

    @unlocked
    def network(body: dict[str, Any], name: str) -> dict[str, Any]:
        from .onboarding import set_domains

        return set_domains(d.hub, name, allowed=str_list(body, "allowed"), add=str_list(body, "add"),
                           remove=str_list(body, "remove"))

    @unlocked
    def api_key(body: dict[str, Any], name: str) -> dict[str, Any]:
        """API key 存进系统钥匙串：值只经过这个本机请求，不写进黑板、日志或配置文件，也不返回给页面。"""
        from .onboarding import set_api_key

        value = body.get("value")
        if not isinstance(value, str) or not value.strip():
            raise ApiError(HTTPStatus.BAD_REQUEST, "请填写 API key")
        launch = set_api_key(d.hub, name, text(body, "env"), value.strip())
        return {"secret_env": launch.get("secret_env", [])}

    @unlocked
    def remove_api_key(body: dict[str, Any], name: str) -> dict[str, Any]:
        from .onboarding import remove_api_key as remove

        return {"removed": remove(d.hub, name, text(body, "env"))}

    @unlocked
    def finish(body: dict[str, Any]) -> dict[str, Any]:
        from .onboarding import finish_setup

        return finish_setup(d.hub, start=body.get("start_daemon", True) is not False)

    def r(method: str, pattern: str, fn: Callable[..., Any]) -> Route:
        return method, re.compile(f"^{pattern}$"), fn

    return [
        r("GET", "/api/overview", lambda q: d.overview()),
        r("GET", r"/api/goals/(\d+)", lambda q, gid: d.goal(int(gid))),
        r("GET", r"/api/tasks/(\d+)", lambda q, tid: d.task(int(tid))),
        r("GET", "/api/events", get_events),
        r("GET", "/api/usage", d.usage),
        r("GET", "/api/inbox", lambda q: {"messages": b.human_messages(include_read=True, mark_read=False, limit=50)}),
        r("POST", "/api/inbox/read", lambda body: {"messages": b.human_messages(mark_read=True)}),
        r("POST", "/api/goals", create_goal),
        r("POST", r"/api/goals/(\d+)/assign", lambda body, gid: assign_goal(int(gid), body)),
        r("POST", r"/api/goals/(\d+)/approve", lambda body, gid: b.approve_plan(int(gid))),
        r("POST", r"/api/goals/(\d+)/reject", lambda body, gid: b.reject_plan(int(gid), text(body, "message"))),
        r("POST", r"/api/goals/(\d+)/accept", lambda body, gid: b.accept_goal(int(gid))),
        r("POST", r"/api/goals/(\d+)/reopen", lambda body, gid: b.reopen_goal(int(gid), text(body, "message"))),
        r("POST", r"/api/goals/(\d+)/cancel", lambda body, gid: b.cancel_goal(int(gid))),
        r("POST", r"/api/tasks/(\d+)/cancel", lambda body, tid: b.cancel_task(HUMAN, int(tid), text(body, "message", False))),
        r("POST", "/api/messages", post_message),
        r("POST", r"/api/agents/([\w.\-]+)/types", lambda body, name: set_types(name, body)),
        r("GET", r"/api/agents/([\w.\-]+)/login", unlocked(lambda q, name: login_status(name))),
        r("POST", r"/api/agents/([\w.\-]+)/login", unlocked(lambda body, name: login(name, body))),
        r("GET", "/api/setup", setup_info),
        r("GET", "/api/setup/environment", environment),
        r("GET", "/api/setup/candidates", candidates),
        r("POST", "/api/setup/finish", finish),
        r("POST", "/api/agents", add_agent),
        r("POST", r"/api/agents/([\w.\-]+)/remove", remove_agent),
        r("POST", r"/api/agents/([\w.\-]+)/network", network),
        r("POST", r"/api/agents/([\w.\-]+)/api-key", api_key),
        r("POST", r"/api/agents/([\w.\-]+)/api-key/remove", remove_api_key),
    ]


def make_handler(dashboard: Dashboard, allowed_hosts: set[str] | None) -> type[BaseHTTPRequestHandler]:
    routes = build_routes(dashboard)
    static_root = files(__package__).joinpath("webui")

    class Handler(BaseHTTPRequestHandler):
        server_version = "agent-hub"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖父类签名
            pass  # 看板每 2 秒轮询一次，不打印访问日志

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: HTTPStatus, data: Any) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _check_host(self) -> None:
            if allowed_hosts is not None and (self.headers.get("Host") or "").lower() not in allowed_hosts:
                raise ApiError(HTTPStatus.FORBIDDEN, "Host 不被允许")

        def _dispatch(self, method: str) -> None:
            try:
                self._check_host()
                url = urlsplit(self.path)
                if method in ("GET", "HEAD") and url.path in STATIC_FILES:
                    name, ctype = STATIC_FILES[url.path]
                    self._send(HTTPStatus.OK, static_root.joinpath(name).read_bytes(), ctype)
                    return
                for m, pattern, fn in routes:
                    match = pattern.match(url.path)
                    if not match:
                        continue
                    if m != ("GET" if method == "HEAD" else method):
                        continue
                    if method == "POST":
                        arg: Any = self._read_json()
                    else:
                        arg = parse_qs(url.query)
                    if getattr(fn, "unlocked", False):  # 只读写配置文件、自己开黑板连接的慢操作，不阻塞看板其他请求
                        result = fn(arg, *match.groups())
                    else:
                        with dashboard.lock:
                            result = fn(arg, *match.groups())
                    self._json(HTTPStatus.OK, result)
                    return
                if any(p.match(url.path) for _, p, _ in routes):
                    raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, "不支持该方法")
                raise ApiError(HTTPStatus.NOT_FOUND, "资源不存在")
            except ApiError as e:
                self._json(e.status, {"error": str(e)})
            except (BoardError, SetupError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - 看板不能因为单个请求崩掉
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"服务器内部错误：{type(e).__name__}"})

        def _read_json(self) -> dict[str, Any]:
            if self.headers.get(CSRF_HEADER) != "1":
                raise ApiError(HTTPStatus.FORBIDDEN, f"缺少 {CSRF_HEADER} 请求头")
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请求体必须是 JSON")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as e:
                raise ApiError(HTTPStatus.BAD_REQUEST, "Content-Length 无效") from e
            if length > MAX_BODY:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体过大")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ApiError(HTTPStatus.BAD_REQUEST, "请求体不是合法的 JSON") from e
            if not isinstance(body, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            return body

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._dispatch("HEAD")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


def make_server(board: Board, host: str = "127.0.0.1", port: int = 8780, allow_remote: bool = False) -> ThreadingHTTPServer:
    if not is_loopback(host) and not allow_remote:
        raise ValueError(f"看板没有登录功能，默认只允许监听本机地址。确实要监听 {host}，请加 --allow-remote")
    server = ThreadingHTTPServer((host, port), BaseHTTPRequestHandler)
    actual_port = server.server_address[1]
    allowed = None if allow_remote else {f"{h}:{actual_port}" for h in ("127.0.0.1", "localhost", "[::1]")}
    server.RequestHandlerClass = make_handler(Dashboard(board), allowed)
    server.daemon_threads = True
    return server
