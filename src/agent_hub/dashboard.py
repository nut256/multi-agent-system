"""本地看板的启动提示和同项目复用。"""
import http.client
import json
import os
import sys
import threading
import webbrowser
from pathlib import Path

from .onboarding import daemon_pid


def existing_port(hub: Path, requested: int) -> int | None:
    pid = daemon_pid(hub)
    if not pid:
        return None
    try:
        port = int((hub / f"dashboard-{pid}.port").read_text(encoding="ascii"))
    except (OSError, ValueError):
        port = requested  # 兼容没有记录端口的版本
    if not 0 < port <= 65535:
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/api/overview")
        response = conn.getresponse()
        if response.status == 200:
            info = json.loads(response.read(4 * 1024 * 1024))
            if isinstance(info, dict) and isinstance(info.get("db_path"), str):
                db = Path(info["db_path"])
                if db.is_absolute() and db.resolve() == (hub / "board.db").resolve():
                    return port
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


def _open(url: str) -> None:
    try:
        if webbrowser.open(url):
            return
    except Exception:
        pass
    print(f"无法自动打开浏览器，请手动访问 {url}", flush=True)


def show_dashboard(port: int, no_browser: bool, *, wait: bool = False) -> None:
    url = f"http://127.0.0.1:{port}/"
    print(f"看板：{url}", flush=True)
    if no_browser:
        return
    if sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        print("没有图形桌面，请手动打开上述地址。")
        return
    # 浏览器可能阻塞，不能让它阻止守护进程启动。
    opener = threading.Thread(target=_open, args=(url,), daemon=True)
    opener.start()
    if wait:
        opener.join(timeout=3)  # 复用已有看板时，当前 CLI 即将退出
