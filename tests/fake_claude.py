"""测试用的假 claude：记录调用参数，按环境变量决定退出码、运行时长，以及对黑板做什么。

FAKE_CLAUDE_LOG     记录调用的文件（每次一行 JSON）
FAKE_CLAUDE_EXIT    退出码（默认 0）
FAKE_CLAUDE_SLEEP   运行秒数（默认 0）
FAKE_CLAUDE_ACTION  对黑板的动作：submit_first（执行 agent 开始并提交第一个任务）
"""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> None:
    args = sys.argv[1:]
    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"args": args, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
    action = os.environ.get("FAKE_CLAUDE_ACTION", "")
    if action == "submit_first":
        mcp = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["agent-hub"]["args"]
        db, name = mcp[mcp.index("--db") + 1], mcp[mcp.index("--name") + 1]
        from agent_hub.board import Board

        board = Board(db)
        task = board.inbox(name)["my_tasks"][0]
        if task["status"] != "in_progress":
            board.start_task(name, task["id"])
        board.submit_task(name, task["id"], "假 agent 提交")
    time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", "0")))
    print(os.environ.get("FAKE_CLAUDE_OUTPUT", "fake claude done"))
    sys.exit(int(os.environ.get("FAKE_CLAUDE_EXIT", "0")))


if __name__ == "__main__":
    main()
