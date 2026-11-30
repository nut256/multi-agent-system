# agent-hub：多 agent 协作工作环境

一个**不挑 agent 的协作层**：任何支持 MCP 的 agent（Claude Code 等）接入后，就能按“主 agent 指派 → 执行 agent 完成 → 验收 agent 验收”的流程协作。任务、要求、验收标准、产出、验收记录都放在共享黑板（SQLite）上。

设计见 [DESIGN.md](DESIGN.md)。

## 安装

需要 Python 3.11+。

```bash
python3 -m venv ~/.venvs/agent-hub
~/.venvs/agent-hub/bin/pip install -e ".[dev]"
```

> 虚拟环境放在家目录，是因为项目所在磁盘不支持符号链接。下面的命令假设已把 `~/.venvs/agent-hub/bin` 加入 PATH，或者用完整路径调用。

## 快速开始

**1. 在要开发的项目目录初始化**（这个目录需要是 git 仓库，且至少有一次提交）

```bash
cd ~/code/todo-app
agent-hub init
```

会生成 `.agent-hub/board.db`（黑板）和默认 3 个 agent 的 MCP 配置：

| 名字 | 角色 | 任务类型 |
|---|---|---|
| orchestrator | 主 agent | - |
| reviewer | 验收 agent | - |
| worker | 执行 agent | backend, frontend |

**2. 分别在 3 个终端启动 agent**，每个启动后对它说“开始工作”

```bash
claude --mcp-config .agent-hub/mcp/orchestrator.json
```

```bash
claude --mcp-config .agent-hub/mcp/worker.json
```

```bash
claude --mcp-config .agent-hub/mcp/reviewer.json
```

每个 agent 会从 MCP 服务收到自己角色的工作说明，并通过 `wait_for_work` 循环等待任务。

**3. 提交目标**

```bash
agent-hub goal new "待办清单应用" -d "后端提供 REST 接口（增删改查），前端列表页调用接口"
```

**4. 审批拆分**：主 agent 拆完任务后

```bash
agent-hub status
```

```bash
agent-hub goal show 1 -v
```

```bash
agent-hub goal approve 1
```

不满意就打回：`agent-hub goal reject 1 -m "前端再拆细一点"`

**5. 看进度**，全部完成后确认交付

```bash
agent-hub events -f
```

```bash
agent-hub goal accept 1
```

## 网页看板

上面的审批、看进度、留言，也可以在网页上完成：

```bash
agent-hub web
```

然后在浏览器打开 http://127.0.0.1:8780/ 。

- **顶栏**：需要你处理的事项（待审批拆分、待确认交付、已升级的任务、新留言），点一下就跳过去。
- **左栏**：所有目标和完成进度；可以新建目标。
- **中间**：目标详情和任务看板（草稿 / 排队 / 执行中 / 验收 / 需处理 / 完成），可以批准或打回拆分、确认交付、重新打开、取消。
- **任务详情**：点任务卡片打开，能看到要求、逐条验收标准的结果、每次提交的说明和产出、验收证据和留言，也可以在这里留言或取消任务。
- **右栏**：agent 状态（空闲 / 忙碌 / 离线，可以修改执行 agent 的任务类型）、给你的留言、实时事件流。

页面每 2 秒自动同步一次，不用手动刷新。

**安全说明**：看板没有登录功能，所以默认只允许本机访问（监听 127.0.0.1，并校验 Host 头和写请求的专用请求头）。确实要让其他机器访问，需要加 `--allow-remote`，这样任何能访问这个地址的人都能审批和取消任务。

## 人用的命令

| 命令 | 作用 |
|---|---|
| `agent-hub web [--port 8780]` | 启动网页看板 |
| `agent-hub status [--all]` | 需要你处理的事项、新留言（看过即标为已读，`--all` 连已读一起显示）、agent 状态、进度 |
| `agent-hub set-types worker backend,frontend,docs` | 修改执行 agent 的任务类型，立即生效，不用重启 |
| `agent-hub goal new/list/show/approve/reject/accept/reopen/cancel` | 目标管理与审批 |
| `agent-hub task list/show/cancel` | 查看任务详情（含提交、产出、逐条验收结果） |
| `agent-hub agents` | 已接入的 agent |
| `agent-hub msg "..." --task 3` / `--to worker` | 给 agent 留言 |
| `agent-hub events [-f]` | 事件流水 |
| `agent-hub add-agent be-2 --role worker --types backend` | 增加一个 agent，生成它的 MCP 配置 |

## 接入其他 agent

MCP 服务的启动命令（stdio）：

```bash
python -m agent_hub.server --db /path/to/.agent-hub/board.db --name be-2 --role worker --types backend
```

也可以用环境变量 `AGENT_HUB_DB`、`AGENT_NAME`、`AGENT_ROLE`、`AGENT_TYPES`。任何能配置 stdio MCP 服务的 agent 都可以接入。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_HUB_REQUIRE_PLAN_APPROVAL` | `true` | 拆分后是否需要人审批 |
| `AGENT_HUB_REQUIRE_DELIVERY_APPROVAL` | `true` | 全部完成后是否需要人确认交付 |
| `AGENT_HUB_MAX_REJECTS` | `3` | 打回上限，达到后升级给主 agent |
| `AGENT_HUB_HEARTBEAT_TIMEOUT` | `1800` | agent 多少秒没动静算离线，手上的任务会被收回 |

## 开发

```bash
~/.venvs/agent-hub/bin/python -m pytest -q
```

代码结构：

```
src/agent_hub/
  models.py      枚举与输入模型
  board.py       黑板：SQLite 存储 + 全部流转规则
  server.py      MCP 服务，按角色暴露工具
  cli.py         人用的命令行工具
  web.py         网页看板的服务端（标准库 http.server，JSON 接口）
  webui/         看板页面（原生 HTML/CSS/JS，无构建步骤）
  prompts/       各角色的工作说明（作为 MCP instructions 下发）
tests/           规则测试 + 通过 MCP 客户端的端到端测试
```
