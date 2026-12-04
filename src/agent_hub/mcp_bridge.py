"""沙箱里的 MCP 转发程序（issue #30 第 2 步）。

agent 在沙箱里把它当作 agent-hub 的 MCP 服务启动（stdio）。它经 srt 的 HTTP 代理（CONNECT）连到运行器在宿主机上
开的转发口，先发一行令牌，然后原样转发标准输入输出。真正的 MCP 服务在沙箱外运行，才能写黑板、代办 git。

环境变量：AGENT_HUB_RELAY（host:port）、AGENT_HUB_RELAY_TOKEN。代理地址取 HTTPS_PROXY / HTTP_PROXY；
有的 agent 启动 MCP 服务时不传这些变量，就从上级进程的环境里找（Linux 的 /proc）。没有代理时直接连（不在沙箱里时）。
"""

from __future__ import annotations

import base64
import os
import socket
import sys
import threading
import urllib.parse

PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


def _proxy_from_env(env: dict[str, str]) -> str | None:
    for key in PROXY_VARS:
        value = env.get(key, "")
        if value.startswith("http://"):
            return value
    return None


def _ancestor_env() -> dict[str, str]:
    """沿着上级进程找到第一个带代理设置的环境（agent 本身是在 srt 设置好的环境里启动的）。"""
    pid = os.getppid()
    for _ in range(16):
        try:
            raw = open(f"/proc/{pid}/environ", "rb").read()
            env = dict(item.split("=", 1) for item in raw.decode(errors="replace").split("\0") if "=" in item)
        except OSError:
            return {}
        if _proxy_from_env(env):
            return env
        try:
            stat = open(f"/proc/{pid}/stat").read()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return {}
        if pid <= 1:
            return {}
    return {}


def find_proxy() -> str | None:
    return _proxy_from_env(dict(os.environ)) or _proxy_from_env(_ancestor_env())


def connect(target: str, proxy: str | None, timeout: float = 15) -> socket.socket:
    host, port = target.rsplit(":", 1)
    if proxy is None:
        return socket.create_connection((host, int(port)), timeout=timeout)
    u = urllib.parse.urlparse(proxy)
    sock = socket.create_connection((u.hostname or "localhost", u.port or 80), timeout=timeout)
    headers = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
    if u.username:
        creds = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
        headers += f"Proxy-Authorization: Basic {base64.b64encode(creds.encode()).decode()}\r\n"
    sock.sendall((headers + "\r\n").encode())
    response = b""
    while b"\r\n\r\n" not in response:
        chunk = sock.recv(4096)
        if not chunk:
            break
        response += chunk
    status = response.split(b"\r\n", 1)[0].decode(errors="replace")
    if " 200 " not in status + " ":
        sock.close()
        raise ConnectionError(f"代理拒绝连接到 {target}：{status}")
    return sock


def main() -> int:
    target, token = os.environ.get("AGENT_HUB_RELAY"), os.environ.get("AGENT_HUB_RELAY_TOKEN")
    if not target or not token:
        print("agent-hub MCP 转发：缺少 AGENT_HUB_RELAY / AGENT_HUB_RELAY_TOKEN", file=sys.stderr)
        return 2
    try:
        sock = connect(target, find_proxy())
    except OSError as e:
        print(f"agent-hub MCP 转发：连不上 agent-hub（{target}）：{e}", file=sys.stderr)
        return 1
    sock.settimeout(None)
    sock.sendall(token.encode() + b"\n")
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer

    def upstream() -> None:
        try:
            while True:
                data = stdin.read1(65536)
                if not data:
                    break
                sock.sendall(data)
        except OSError:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    threading.Thread(target=upstream, daemon=True).start()
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            stdout.write(data)
            stdout.flush()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
