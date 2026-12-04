"""测试用的假 srt：不做隔离，只记下收到的配置和控制通道里的更新，然后照常运行命令。

用法同 srt：fake_srt.py --settings <文件> --control-fd <fd> -- <命令>
FAKE_SRT_LOG  记录文件（每行一个 JSON：{"settings": …} 或 {"update": …}）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading


def main() -> int:
    args = sys.argv[1:]
    settings = args[args.index("--settings") + 1]
    fd = int(args[args.index("--control-fd") + 1])
    command = args[args.index("--") + 1:]
    log = os.environ.get("FAKE_SRT_LOG")

    def record(entry: dict) -> None:
        if log:
            with open(log, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    record({"settings": json.load(open(settings, encoding="utf-8")), "command": command})

    def control() -> None:
        with os.fdopen(fd, "rb") as f:
            for line in f:
                if line.strip():
                    record({"update": json.loads(line)})

    threading.Thread(target=control, daemon=True).start()
    return subprocess.call(command)


if __name__ == "__main__":
    sys.exit(main())
