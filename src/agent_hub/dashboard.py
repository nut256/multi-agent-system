"""本地看板的启动提示和同项目复用。"""
import http.client
import json
import os
import sys
import threading
import webbrowser
from pathlib import Path

from .onboarding import daemon_pid


NO_DAEMON = "no_daemon"  # 没有守护进程：可以新启动
RUNNING = "running"  # 本项目的看板在运行：直接复用
ABSENT = "absent"  # 守护进程在运行，确认没有本项目的看板
UNKNOWN = "unknown"  # 守护进程在运行，但看板超时或响应异常，暂时无法确认（不能引导用户停机）


def probe(hub: Path, requested: int) -> tuple[str, int | None]:
    """查看本项目是否已有看板在运行。返回 (状态, 端口)。"""
    pid = daemon_pid(hub)
    if not pid:
        return NO_DAEMON, None
    try:
        port = int((hub / f"dashboard-{pid}.port").read_text(encoding="ascii"))
        recorded = True
    except (OSError, ValueError):
        port, recorded = requested, False  # 兼容没有记录端口的版本
    if not 0 < port <= 65535:
        return ABSENT, None
    # 端口记录属于这个守护进程时，响应异常说明看板在但不正常；没有记录时探测的只是默认端口，
    # 那里的异常响应可能来自别的服务，按没有看板处理。
    abnormal = UNKNOWN if recorded else ABSENT
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/api/overview")
        response = conn.getresponse()
        if response.status != 200:
            return abnormal, port
        info = json.loads(response.read(4 * 1024 * 1024))
        if isinstance(info, dict) and isinstance(info.get("db_path"), str):
            db = Path(info["db_path"])
            if db.is_absolute() and db.resolve() == (hub / "board.db").resolve():
                return RUNNING, port
            return ABSENT, None  # 别的项目的看板
        return abnormal, port
    except TimeoutError:  # 看板可能只是暂时繁忙
        return UNKNOWN, port
    except ConnectionRefusedError:
        return ABSENT, None
    except (OSError, ValueError, http.client.HTTPException):
        return abnormal, port
    finally:
        conn.close()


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
