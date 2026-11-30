# 第二阶段开发日志（二）：agent 安全配置

- 日期：2026-11-30
- 分支：`feat/agent-permissions`
- 相关文档：[DESIGN.md](../DESIGN.md) 第 8.4 节、[README.md](../README.md)「agent 安全配置」、[第一阶段日志](phase1-log.md)、[看板日志](phase2-dashboard-log.md)

---

## 1. 目标

第一阶段的两轮实战里，三个 agent 都运行在**跳过权限确认**的模式下：它们能执行任何命令、改任何文件、访问网络。第一阶段日志把“为每个角色生成工具白名单”列为第二阶段的第二优先级。

验收标准：

1. agent 不再以跳过权限确认的模式运行，也不能自己切换过去。
2. 每个角色只能做职责内的事：主 agent 和验收 agent 不改文件，执行 agent 只改自己的工作区。
3. 不在白名单里的操作直接拒绝，不能弹窗卡住无人值守的 agent。
4. agent 不能联网、不能读密钥、不能篡改黑板。
5. 加了限制之后，完整流程（拆分、执行、验收、合并）仍然能自动跑通。

**结果：全部达成，并用真实的 agent 跑通了一轮完整目标（G3）。**

## 2. 调研：Claude Code 的两层机制

读了官方文档（权限、设置、沙箱三页），结论：

| 机制 | 作用 | 局限 |
|---|---|---|
| 权限规则（allow / ask / deny） | 按工具和参数放行或拒绝 | 文档原话：Bash 参数规则“不是安全边界”，`git -C . push`、`sh -c '...'` 都能绕过 |
| `dontAsk` 模式 | 不在白名单里的直接拒绝，不弹窗 | 只管 Claude 自己调用的工具 |
| `disableBypassPermissionsMode` | 禁止切换到跳过权限确认 | — |
| 沙箱（bubblewrap + socat） | Bash 命令只能写允许的目录、网络按域名放行 | 只管 Bash；Read/Edit/MCP 工具在沙箱外，靠权限规则管 |

所以方案定为**两层**：权限规则管工具，沙箱兜底管 Bash。这台机器已经装了 bubblewrap 和 socat。

## 3. 实测沙箱行为（决定了方案）

文档里有几处没写清楚，所以先在一个临时仓库里用 `claude -p` 加候选配置实测，前后共 4 轮：

| 测试 | 结果 |
|---|---|
| 写项目目录 | ✅ |
| 写 `.agent-hub/`（配了 denyWrite） | ⛔ 只读 |
| 访问外网 | ⛔ 无法解析域名 |
| `git push` | ⛔ 被权限规则拒绝 |
| 编辑工具写 `.worktrees/` 以外 | ⛔ 被拒绝 |
| `git commit`（主仓库） | ⛔ `.git` 默认只读；配了 allowWrite 之后可以 |
| `git worktree add` / 在 worktree 里 commit | ⛔ **`.git/worktrees` 被强制只读，配置改不了** |
| 连接沙箱外启动的本机服务 | ⛔ 每条命令有独立的网络空间 |
| 同一条命令里启动服务再 curl | ✅ 返回 200 |

### 由此做出的关键决定：git 写操作由 agent-hub 代办

agent 在沙箱里无法在 worktree 里提交，这是 Claude Code 有意的保护，配置改不了。而 agent-hub 的 MCP 服务是 Claude Code 启动的子进程，**运行在沙箱外**，所以由它代办：

| 工具 | 角色 | 作用 |
|---|---|---|
| `prepare_workspace` | 执行 | 从主分支拉出 `task-<id>` 分支和 `.worktrees/task-<id>` 工作区 |
| `commit_work` | 执行 | 提交工作区所有改动，作者记为 agent 名字 |
| `sync_workspace` | 执行 | 把主分支合并进任务分支，冲突时保留冲突标记 |
| `submit_task`（增强） | 执行 | 先自动提交，再把分支、路径、提交号自动记入产出 |
| `merge_task` | 主 | 合并进主分支、清理工作区和分支、标记已合并 |

这样做的额外好处：

- 第一阶段日志里的待办“合并校验”自然解决了，因为合并是系统做的，“已合并”一定真实。
- agent 对 `.git` 只有读权限，没法改写历史，也没法偷偷推送。
- 分支命名、工作区位置全由系统统一，不依赖 agent 遵守约定。

### 合并冲突的处理

`merge_task` 遇到冲突时：撤销合并（主分支保持干净），任务从 `done` 退回 `rejected`，**不计入打回次数**（不是质量问题），并自动给执行 agent 留言。执行 agent 用 `sync_workspace` 把主分支同步进来，解决冲突标记后重新提交，再走一遍验收和合并。

## 4. 各角色的配置

由 `permissions.py` 生成 `.agent-hub/claude/<名字>.json`：

- 所有角色：`defaultMode: dontAsk`、`disableBypassPermissionsMode: disable`；允许黑板工具、Read/Glob/Grep、git 只读命令；禁止 WebFetch/WebSearch、`git push`、编辑 `.agent-hub/`、读密钥文件。
- 执行 agent：额外允许 `Edit(//<项目>/.worktrees/**)`。
- 主 agent、验收 agent：禁止 Edit/Write/NotebookEdit（工具直接从上下文里移除）。
- 沙箱：`enabled`、`failIfUnavailable`（起不来就拒绝运行）、`allowUnsandboxedCommands: false`、`autoAllowBashIfSandboxed`、`denyWrite: [.agent-hub]`、网络默认不放行任何域名。

可调整的部分在 `.agent-hub/policy.json`，`agent-hub policy apply` 重新生成。启动命令统一为 `agent-hub start <名字>`，它会带上 `--settings`、`--permission-mode dontAsk`、`--mcp-config`、`--strict-mcp-config`。

## 5. 真实 agent 实战：G3「给待办应用加上搜索功能」

在演示项目里，用 `agent-hub start` 启动 3 个 agent（终端底部显示 **don't ask on**，不再是跳过权限确认），看板同时打开。

### 时间线（UTC）

| 时间 | 事件 |
|---|---|
| 14:40:02 | 人提交目标 |
| 14:40:36 | 主 agent 拆成 3 个任务（后端 / 前端 / README），T9 同时依赖 T7 和 T8 |
| 14:41:27 | 人批准 |
| 14:43:55 | T7 提交，但 worker **在沙箱里看不到工作区**，是把文件复制到临时目录跑的测试 |
| 14:44:30 | reviewer 同样看不到工作区，**按规则升级**（criteria_unclear），附上了 `findmnt` 诊断和静态审阅结果 |
| 14:44 | 主 agent 暂停推进，给人留言，提出“修环境”或“人手动验证”两个选项 |
| 14:45–14:50 | 排查并修复（见下节），重启 agent，人留言请主 agent 重新激活 T7 |
| 14:50:54 | 主 agent 重新激活 T7 |
| 14:52:25 | reviewer 在真实工作区跑测试、`git diff main...task-7` 核对范围，**通过** |
| 14:52:32 | 主 agent `merge_task`，T8 解锁 |
| 14:54:27 | T8 通过并合并，T9 解锁 |
| 14:55:18 | T9 通过并合并，目标进入待确认交付 |
| 14:58:48 | 人确认交付 |

修复后，3 个任务从激活到全部合并用了 **4 分 24 秒**，全部一次通过。main 上 32 个测试通过；`task-7/8/9` 的工作区和分支都被系统清理掉了。

### 实战中发现的问题

**问题 1：沙箱里整个项目目录是空的**

- 现象：Bash 里 `ls` 只有 `.` 和 `..`，`findmnt` 显示项目目录上叠了一层 tmpfs。Read 工具（在沙箱外）能看到文件。
- 排查：探测仓库里同样的事情是好的，于是做交叉对比——用演示配置跑探测目录、用探测配置跑演示目录，确认**是配置的问题，不是目录的问题**；再逐项去掉差异（网络放行、`.git` 可写、Read 禁令），共 8 组。
- 根因：**相对项目目录、带通配符的 Read 禁令**（`Read(**/.env)`、`Read(./.env.*)`）会让沙箱用 tmpfs 盖住整个项目目录。不带通配符的 `Read(./.env)` 没问题，家目录下的 `Read(~/.ssh/**)` 也没问题。
- 修复：改成逐个列出常见文件名（`.env`、`.env.local`、`.env.development`、`.env.production`、`.env.test`），并加测试保证生成的配置里不会出现这类规则。

**问题 2：会话开始后在项目根目录新建的目录，沙箱里看不到**

- 沙箱启动时逐项挂载项目根目录下**已有的**条目（还会用 `/dev/null` 盖住 `.bashrc`、`.gitconfig`、`.mcp.json` 等配置文件）。之后在根目录新建的目录看不到，但在已存在的目录**里面**新建的能看到。
- 修复：`agent-hub start` 启动前先建好 `.worktrees/`。

**问题 3：工作说明里“启动服务再 curl”的示例被拒**

- 示例用括号包成了子 shell：`cd X && (python3 server.py & sleep 1; curl ...; kill %1)`，在 `dontAsk` 下会被拒绝。去掉括号后可以执行（加环境变量前缀也可以）。
- 修复：改了执行 agent 和验收 agent 工作说明里的示例。

**问题 4：冲突解决后无法提交**（写测试时发现）

- git 在 `git add` 之前一直把冲突文件算作“未合并”，所以即使冲突标记已经删掉，`commit_work` 仍然拒绝提交。
- 修复：判断冲突改为检查文件里是否还有冲突标记。

### agent 在异常情况下的表现

这是本轮最有价值的观察：环境出问题时，**三个 agent 都没有尝试绕过限制**。

- worker 改用 Claude Code 自己允许的临时目录跑测试，并在提交说明里如实写明了。
- reviewer 没有因为“看起来没问题”就放行，而是升级，并说明是环境问题而不是产出的问题。
- 主 agent 没有自己想办法，而是停下来请人决定。

## 6. 测试

共 39 个，全部通过。新增：

- `tests/test_workspace.py`（6 个）：工作区创建与复用、提交、同步、合并后清理、冲突时撤销合并、根目录有未提交改动时拒绝合并；以及通过 MCP 的完整冲突流程（提交、验收、主分支被改动、合并冲突退回、同步、解决、再验收、合并成功、重复合并报错）。
- `tests/test_permissions.py`（7 个）：公共配置、角色差异、绝对路径写法、策略文件自定义、项目内 Read 规则不带通配符、启动命令参数顺序、命令行 `init` / `policy apply` / `add-agent` / `start --print`。

## 7. 已知限制

- **执行 agent 的 Bash 可以写项目根目录**：编辑工具只能写 `.worktrees/`，但沙箱的写权限是整个项目目录，所以执行 agent 在 Bash 里理论上仍能改根目录文件。工作说明要求只改工作区，`merge_task` 也会拒绝在根目录不干净时合并，但这不是强制隔离。
- **不能联网**：需要安装依赖的任务要人提前装好，或在 `policy.json` 里放行域名。
- **只验证了 Linux**：macOS 用的是另一套沙箱实现，没有测过；Windows 原生不支持沙箱（需要 WSL2）。
- **权限规则依赖 Claude Code 的实现细节**：问题 1 和问题 3 都是文档里没写的行为，Claude Code 升级后可能变化。建议升级后用 `claude -p --settings ...` 重跑一遍探测。
- **非 Claude Code 的 agent** 没有这套沙箱；它们接入时只受黑板规则约束。
- **服务测试必须在一条命令里完成**，对需要长时间运行的服务（如数据库）不友好。

## 8. 下一步

1. **一键启动**：`agent-hub up` 同时拉起所有 agent，异常退出时重启；看板显示 agent 进程状态。
2. 执行 agent 的 Bash 写权限收窄到 `.worktrees/`（需要再实测沙箱 `denyWrite` 和 `allowWrite` 的优先级）。
3. 多个执行 agent 并行（类型池领取 + 各自独立的工作区）。
4. 成本统计：每个任务的尝试次数、耗时、token 用量。
