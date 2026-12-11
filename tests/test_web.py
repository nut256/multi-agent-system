"""网页看板的接口与安全校验。"""

from __future__ import annotations

import http.client
import json
import threading

import pytest

from agent_hub.board import Board
from agent_hub.web import make_server


@pytest.fixture
def web(tmp_path):
    board = Board(tmp_path / "b.db")
    board.register_agent("boss", "orchestrator")
    board.register_agent("w", "worker", ["backend"])
    board.register_agent("rev", "reviewer")
    server = make_server(board, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def request(method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        hdrs = {"Host": host or f"127.0.0.1:{port}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.update({"Content-Type": "application/json", "X-Agent-Hub": "1"})
        hdrs.update(headers or {})
        conn.request(method, path, body=data, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        ctype = res.getheader("Content-Type", "")
        payload = json.loads(raw) if ctype.startswith("application/json") else raw.decode()
        return res.status, payload, res

    yield board, request
    server.shutdown()
    server.server_close()
    board.close()


def test_static_pages_and_security_headers(web):
    _, req = web
    status, body, res = req("GET", "/")
    assert status == 200 and "agent-hub 看板" in body
    assert "default-src 'self'" in res.getheader("Content-Security-Policy")
    assert res.getheader("X-Frame-Options") == "DENY"
    for path in ("/static/app.js", "/static/style.css"):
        assert req("GET", path)[0] == 200
    assert req("GET", "/static/../web.py")[0] == 404
    assert req("GET", "/nope")[0] == 404


def test_rejects_foreign_host_and_csrf(web):
    _, req = web
    assert req("GET", "/api/overview", host="evil.example:80")[0] == 403  # DNS 重绑定
    status, body, _ = req("POST", "/api/goals", {"title": "x"}, headers={"X-Agent-Hub": "0"})
    assert status == 403 and "X-Agent-Hub" in body["error"]
    status, _, _ = req("POST", "/api/goals", {"title": "x"}, headers={"Content-Type": "text/plain"})
    assert status == 415
    assert req("PUT", "/api/goals")[0] == 405


def test_refuses_remote_bind_without_flag(tmp_path):
    with pytest.raises(ValueError, match="allow-remote"):
        make_server(Board(tmp_path / "b.db"), "0.0.0.0", 0)


def test_full_flow_through_api(web):
    board, req = web
    status, g, _ = req("POST", "/api/goals", {"title": "待办应用", "description": "前后端"})
    assert status == 200 and g["status"] == "open"
    gid = g["id"]

    status, body, _ = req("POST", "/api/goals", {"title": "  "})
    assert status == 400 and "title" in body["error"]

    board.create_task("boss", gid, "后端", "backend", "", ["测试通过"])
    board.create_task("boss", gid, "文档", "docs", "", ["README 存在"])
    board.submit_plan(gid, "boss")

    ov = req("GET", "/api/overview")[1]
    assert ov["attention"]["plan_review"][0]["id"] == gid
    assert any("docs" in w for w in ov["attention"]["plan_review"][0]["warnings"])
    assert {a["name"] for a in ov["agents"]} == {"boss", "w", "rev"}

    goal = req("GET", f"/api/goals/{gid}")[1]
    assert [bool(t["warnings"]) for t in goal["tasks"]] == [False, True]

    status, body, _ = req("POST", f"/api/goals/{gid}/reject", {"message": ""})
    assert status == 400
    assert req("POST", f"/api/goals/{gid}/approve", {})[1]["status"] == "active"
    status, body, _ = req("POST", f"/api/goals/{gid}/approve", {})
    assert status == 400 and "plan_review" in body["error"]  # 规则错误原样返回

    tid = goal["tasks"][1]["id"]
    assert req("POST", "/api/agents/w/types", {"types": ["backend", "docs"]})[1]["types"] == ["backend", "docs"]
    assert req("GET", f"/api/tasks/{tid}")[1]["warnings"] == []
    assert req("POST", "/api/agents/w/types", {"types": "docs"})[0] == 400

    m = req("POST", "/api/messages", {"content": "加个分页", "task_id": tid})[1]
    assert m["author"] == "human" and m["goal_id"] == gid
    assert req("POST", f"/api/tasks/{tid}/cancel", {"message": "不要了"})[1]["status"] == "cancelled"


def test_inbox_and_events(web):
    board, req = web
    board.post_message("boss", "请决定方案", recipient="human")
    assert req("GET", "/api/overview")[1]["attention"]["unread_messages"] == 1
    inbox = req("GET", "/api/inbox")[1]["messages"]
    assert inbox[0]["unread"] and inbox[0]["content"] == "请决定方案"
    assert req("GET", "/api/overview")[1]["attention"]["unread_messages"] == 1  # 查看不算已读
    req("POST", "/api/inbox/read", {})
    assert req("GET", "/api/overview")[1]["attention"]["unread_messages"] == 0

    first = req("GET", "/api/events?limit=2")[1]
    assert len(first["events"]) == 2 and first["events"][-1]["id"] == first["last_event_id"]
    board.create_goal("新目标")
    later = req("GET", f"/api/events?after={first['last_event_id']}")[1]
    assert [e["kind"] for e in later["events"]] == ["goal_created"]
    assert req("GET", "/api/events?after=abc")[0] == 400


def test_webui_never_passes_a_string_as_style():
    """h() 用 CSSOM 设置样式（Object.assign(el.style, v)），传字符串会抛错、整个看板显示“连不上看板服务”。"""
    import re
    from pathlib import Path

    app = (Path(__file__).resolve().parents[1] / "src" / "agent_hub" / "webui" / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"style:\s*[`'\"]", app), "style 要传对象，例如 { width: '50%' }"
