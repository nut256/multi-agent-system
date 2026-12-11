# 多 Agent 协作工作环境 · 设计文档（草稿 v0.1）

提交和验收按[提交队列和固定版本验收方案](docs/submission-review-workflow.md)运行（见第 8.6 节）。

后续运行可靠性、模块职责和分阶段验收见[运行可靠性与架构改进方案](docs/runtime-architecture-improvement-plan.md)（阶段 A 已实施，阶段 B–D 为提案）。

## 1. 目标

做一个**通用的多 agent 协作层**：任何支持 MCP 的 agent（Claude Code、Codex、自写 agent 等）接入后即可参与协作，无需按某个框架改写 agent。

核心理念：
- **共享黑板**：任务、要求、验收标准、产出、消息都放在黑板上，是唯一事实来源。
- **主 agent 指派**：由主 agent 拆分并指派任务，不由执行 agent 自由抢单。
- **独立验收**：由专门的验收 agent 按验收标准检查产出。

## 2. 角色

| 角色 | 职责 | 不做什么 |
|---|---|---|
| 人（用户） | 提交目标；审批任务拆分；审批最终交付；处理升级 | 不需要盯每一步 |
| 主 agent（Orchestrator） | 拆分任务、写要求与验收标准、按能力指派、处理打回超限的升级 | 不亲自执行任务 |
| 执行 agent（Worker） | 按类型（前端/后端/测试/文档…）领受指派的任务，完成并提交产出 | 不自行验收、不改验收标准 |
| 验收 agent（Reviewer） | 只依据任务要求、验收标准和实际产出进行验收（尽量真实运行/检查） | 不采信执行 agent 的自述；不修改产出 |

## 3. 任务生命周期

```
draft ──(人审批拆分)──> assigned ──> in_progress ──> submitted ──> reviewing ──> done
                                         ▲                            │
                                         └──── rejected (≤3 次) ◀─────┘
                                                      │ 超过 3 次
                                                      ▼
                                                  escalated ──> 主 agent 重新拆分 / 通知人
```

状态说明：
- `draft`：主 agent 已创建，等待人审批（可配置为跳过）。
- `assigned`：已指派给某个 agent，或指派给某个类型池（见 5.2）。
- `in_progress`：执行 agent 已开始。
- `submitted`：执行 agent 提交产出。
- `reviewing`：验收 agent 正在验收。
- `rejected`：验收不通过，附带具体原因，退回执行 agent。
- `escalated`：返工次数超限，或验收 agent 认为验收标准不可检查。
- `done`：验收通过。
- `blocked`：依赖的任务未完成（自动状态）。

## 4. 人工把关点（默认）

1. **任务拆分后**：主 agent 拆完一批任务，人过目后才进入指派。
2. **最终交付前**：所有任务 done 后，人确认整体结果。
3. **升级时**：任务 escalated 后通知人。

中间的指派、执行、验收、返工由 agent 自动完成。各把关点可在配置中开关。

## 5. 黑板数据模型

### 5.1 Agent（能力卡）
| 字段 | 说明 |
|---|---|
| id | 唯一标识 |
| name | 显示名 |
| role | orchestrator / worker / reviewer |
| types | 能处理的任务类型，如 `["frontend"]` |
| description | 擅长什么（自由文本，供主 agent 参考） |
| status | idle / busy / offline |
| last_seen | 最近心跳时间 |

### 5.2 Task（任务）
| 字段 | 说明 |
|---|---|
| id | 唯一标识 |
| parent_id | 所属目标/父任务 |
| title | 标题 |
| type | 任务类型（frontend / backend / test / docs …） |
| description | 任务要求 |
| acceptance_criteria | 验收标准列表，**每条必须可检查** |
| assignee | 指派给的具体 agent id；为空时由 `type` 对应的类型池中空闲 agent 领取 |
| depends_on | 依赖的任务 id 列表 |
| status | 见第 3 节 |
| reject_count | 已打回次数 |
| max_rejects | 打回上限，默认 3 |
| created_by / timestamps | 审计信息 |

> `assignee` 留空 + 指定 `type` 的方式，为以后"同类型多 agent 并行"预留，默认仍是主 agent 指派具体 agent。

### 5.3 Artifact（产出）
任务的交付物：文件路径、代码 diff、运行结果、链接等，关联到 task。

### 5.4 Review（验收记录）
| 字段 | 说明 |
|---|---|
| task_id | 关联任务 |
| reviewer_id | 验收 agent |
| verdict | pass / reject / criteria_unclear |
| per_criterion | 每条验收标准的结果与证据 |
| comments | 打回原因 / 修改建议 |

### 5.5 Message / Event
- Message：agent 之间或 agent 与人之间的留言，挂在任务下。
- Event：所有状态变更的流水日志，用于看板展示与追溯。

## 6. MCP 工具（按角色）

所有 agent 通过同一个 MCP 服务接入，服务按 agent 的角色限制可用工具。

**通用**
- `register_agent(name, role, types, description)` → 返回 agent id
- `heartbeat()`
- `get_my_tasks()`
- `get_task(task_id)` → 任务详情 + 产出 + 验收记录 + 消息
- `post_message(task_id, content)`

**主 agent**
- `create_task(...)` / `update_task(...)`
- `list_agents(type?, status?)`
- `assign_task(task_id, agent_id | type)`
- `list_tasks(filter)`
- `handle_escalation(task_id, action)`

**执行 agent**
- `start_task(task_id)`
- `submit_task(task_id, artifacts, notes)`

**验收 agent**
- `get_review_queue()`
- `submit_review(task_id, verdict, per_criterion, comments)`

**人（通过看板或 CLI）**
- 审批拆分、审批交付、处理升级、随时留言或干预

## 7. 规则

- 验收标准不可检查时，验收 agent 返回 `criteria_unclear`，任务退回主 agent 修改，不计入打回次数。
- 打回超过 `max_rejects` 自动升级。
- 有未完成的依赖时，任务不可开始（`blocked`）。
- agent 心跳超时，其 in_progress 任务退回 `assigned`，由主 agent 重新指派。
- 执行 agent 不能验收自己的任务。

## 8. 分阶段计划

1. **MVP**：MCP 服务 + SQLite 黑板 + 上述工具；用 3 个 Claude Code 实例（主 / 执行 / 验收）跑通一个完整任务。
2. **看板**：网页看板，展示任务状态、事件流、验收记录，支持人工审批与干预。
3. **扩展**：同类型多 agent 并行、A2A 协议接入远程 agent、权限与认证、成本统计。

## 8.1 MVP 实现与上文的差异

- **注册方式**：agent 不调用 `register_agent` 工具，而是在 MCP 服务启动参数里声明名字、角色、类型，服务启动时自动登记；每个 agent 只能看到自己角色的工具。
- **新增“目标”（Goal）**：人提交目标，主 agent 拆成任务。人工把关点挂在目标上：`plan_review`（审批拆分）、`awaiting_acceptance`（确认交付）。
- **新增工具**：`wait_for_work` / `check_inbox`（按角色返回待办事项，实现轮询）、`start_review`（领取验收，防止两个验收 agent 同时验收一个任务）、`reactivate_task`（处理完升级后重新放回队列）、`mark_merged`（主 agent 合并分支后标记）。
- **依赖只能指向更早创建的任务**，从而避免循环依赖。
- **角色工作说明**作为 MCP 服务的 instructions 下发，agent 接入后自动获得。

## 8.2 第一次实战后的修正（2026-11-30）

- **依赖按“落地”判断**：有代码产出（branch / worktree / commit）的任务，要验收通过**并且** `mark_merged` 之后，依赖它的任务才解锁；目标也要所有完成的任务都合并后才进入 `awaiting_acceptance`。没有代码产出的任务（如调研）验收通过即算落地。
- **类型提示**：`create_task` / `update_task` / `assign_task` / `submit_plan` 返回 `warnings`，提示没有（在线的）agent 能处理该类型；人在 `status`、`goal show` 中也能看到。
- **修改任务类型无需重启**：`agent-hub set-types`，写数据库并同步 MCP 配置文件。
- **人的留言已读标记**：`status` 只显示新留言，看过即标为已读。
- **分支命名**改为 `task-<id>`（sshfs 上带斜杠的分支名无法创建）。

## 8.3 第二阶段：网页看板

- `agent-hub web` 启动，服务端只用标准库（`http.server`），页面是原生 HTML/CSS/JS，不增加依赖、没有构建步骤。
- 服务端只调用黑板层，页面上的操作和命令行走同一套规则，操作人记为 `human`。
- 实时性：页面每 2 秒按事件 ID 增量拉取事件（`/api/events?after=`），有新事件才刷新数据。
- 安全：默认只监听本机；校验 Host 头防 DNS 重绑定；写请求必须是 JSON 并带 `X-Agent-Hub` 头，防跨站伪造；内容只用 `textContent` 渲染，并设置严格的 CSP（不允许行内脚本和样式）。
- 接口：`GET /api/overview`、`/api/goals/<id>`、`/api/tasks/<id>`、`/api/events`、`/api/inbox`；`POST /api/goals`、`/api/goals/<id>/{approve,reject,accept,reopen,cancel}`、`/api/tasks/<id>/cancel`、`/api/messages`、`/api/inbox/read`、`/api/agents/<name>/types`。

## 8.4 第二阶段：agent 安全配置

- 每个 agent 用 `agent-hub start` 启动，带上生成的 `--settings`（`.agent-hub/claude/<名字>.json`）、`--permission-mode dontAsk` 和 `--strict-mcp-config`。
- 两层防护：Claude Code 沙箱（Bash 只能写项目目录、不能联网、不能写 `.agent-hub/`、`.git` 只读）+ 按角色的权限白名单（不在白名单里的直接拒绝，禁止切换到跳过权限确认）。
- **git 写操作由 agent-hub 代办**（`workspace.py`）：沙箱会强制把 `.git/worktrees` 设为只读，agent 无法在 worktree 里提交。MCP 服务在沙箱外运行，新增工具 `prepare_workspace`、`commit_work`、`sync_workspace`（执行 agent）和 `merge_task`（主 agent）。合并由系统完成，“已合并”标记因此一定真实。
- 合并冲突：`merge_task` 撤销合并，任务从 done 退回 rejected（`return_for_rework`，不计入打回次数），执行 agent 用 `sync_workspace` 把主分支同步进来、解决冲突后重新提交。
- 可调整部分在 `.agent-hub/policy.json`（沙箱开关、放行域名、各角色额外的 allow/deny），`agent-hub policy apply` 重新生成。
- 实测约束和排查过程见 [docs/phase2-permissions-log.md](docs/phase2-permissions-log.md)。

## 8.5 第二阶段：一键启动

- `agent-hub up` 启动守护进程（`supervisor.py`），托管所有已配置的 agent。
- **按需拉起，而不是常驻**：常驻的 agent 每次 `wait_for_work` 超时都会醒来一次，空闲时也在消耗 token。守护进程改为自己轮询黑板（`Board.peek_work()`，只读、不标已读），有新待办时才用 `claude -p` 拉起一轮“单轮模式”会话（MCP 服务加 `--mode cycle`，角色说明随之改为“处理完当前待办就结束”）。
- 待办指纹：每个待办事项生成一个包含状态的键。一轮正常结束时，开始时看到的键记为“已看过”；只有出现新键才再次拉起，避免主 agent 在等人决定时被反复拉起。
- 未完成续跑、失败指数退避、连续失败暂停、单轮超时，都会给人留言。
- 进程状态写入新表 `agent_runtime`（看板和 `agent-hub ps` 读取），守护进程超过 30 秒没更新时视为未托管。
- 遇到 Claude 用量上限时不计入失败，按提示里的重置时间等待后再拉起。
- 实战记录见 [docs/phase2-supervisor-log.md](docs/phase2-supervisor-log.md)。
- 同一项目只能有一个守护进程（`.agent-hub/supervisor.pid`）。

## 8.6 第三阶段：提交队列和固定版本验收

- 详细方案见 [docs/submission-review-workflow.md](docs/submission-review-workflow.md)，实现记录见 [docs/phase3-submission-queue-log.md](docs/phase3-submission-queue-log.md)。
- 排队单位从“待验收的任务”改为“任务的一次提交”。提交有自己的调度状态（preparing / queued / reviewing / passed / rejected / criteria_unclear / superseded / cancelled / failed，升级前的旧提交为 legacy）。
- 任务增加 `dev_open`（开发轮次是否开放）、`req_version`（要求版本）、`latest_submission_id`、`merged_submission_id`、`merged_sha`；新表 `review_runs` 记录每次验收运行（领取凭证、运行目录、结论）。
- 发布分两步：先登记 preparing（不可领取），在锁外提交、导出快照，再在事务里发布。
- 验收运行由守护进程先领取再启动；reviewer 的 MCP 服务绑定一次运行（`--run-id`、`--run-token`），只能对这个版本提交结果。
- 合并按通过验收的确切 SHA 进行，并与发布、取消共用写锁。

## 9. 技术栈

- 语言：**Python 3.11+**
- MCP 服务：官方 Python SDK（`mcp` 包，FastMCP 写法）
- 黑板存储：SQLite（标准库 `sqlite3`，后续可换 PostgreSQL）
- 数据模型与校验：Pydantic
- 环境与依赖管理：venv + pip（本机未装 uv；pyproject.toml 也兼容 uv）
- 测试：pytest
- 看板（第二阶段）：标准库 http.server + 原生 HTML/CSS/JS（见 8.3）

## 10. 待定问题

- [x] 技术栈：Python（见第 9 节）
- [x] **agent 启动**：MVP 阶段由人手动启动（如 3 个 Claude Code 实例分别担任主 / 执行 / 验收）；自动拉起留到后续阶段。
- [x] **产出共享**：所有 agent 共用同一项目目录，每个任务一个 git 分支（如 `task-<id>`，不带斜杠以兼容 sshfs 等文件系统）；验收通过后由主 agent 合并。Artifact 记录分支名与提交号。
- [x] **新任务通知**：MVP 用轮询，agent 定期调用 `get_my_tasks` / `get_review_queue`；推送通知留到后续阶段。
- [x] **第一个验证任务**：小型待办清单应用，拆为后端任务（REST 接口）和前端任务（依赖后端）。用来验证指派、依赖、验收、打回四个环节。
