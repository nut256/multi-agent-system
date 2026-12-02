# 第三阶段开发日志（一）：提交队列和固定版本验收

- 日期：2026-12-01 至 2026-12-02
- 方案：[docs/submission-review-workflow.md](submission-review-workflow.md)（PR #9）
- 分支：`feat/submission-queue`
- 上一阶段：[第二阶段总结](phase2-summary.md)、[审查修复与测试](phase2-review-fixes-log.md)

本文记录两部分工作：对方案文档（PR #9）的审查和补充，以及按方案改造项目的实现、测试和实测。

---

## 1. 方案审查（PR #9）

PR #9 只提交了方案文档，说明为什么要把“按任务排队、在 worker 工作区里验收”改为“按提交排队、验收固定版本”。

### 1.1 核对

- 文档里的相对链接都有效。
- 对“现有实现”的描述与代码一致：任务在验收中时 worker 不能再次提交；只能领取 `submitted` 的任务；守护进程按“任务 + 轮次”判断 reviewer 的待办；reviewer 对整个项目只读。

### 1.2 审查意见与决定

| 来源 | 内容 | 结果 |
|---|---|---|
| 审查建议 | **领取必须由守护进程在启动 reviewer 之前完成**：沙箱路径不能带通配符（第二阶段两次实测），每次运行的可写目录不同，必须先知道是哪次运行才能生成配置 | 写入方案第 2 节第 6 步 |
| 审查建议 | **测试在每次运行的副本里跑**：很多测试会在代码目录写文件，快照只读，直接跑会失败 | 写入第 5 节（`R<运行>/work/`） |
| 审查建议 | **快照用 `git archive` 导出，不用 detached worktree**：避免 `.git/worktrees` 登记累积和 `.git` 指针风险 | 写入第 2、5 节 |
| 审查建议 | **守护进程调度配套修改**：指纹按提交 ID、按入队顺序派发、续跑改为撤销领取后重试 | 写入第 8 节 |
| 人的决定 | **旧版本的审查意见要转给 worker** | 写入第 4 节 |
| 人的决定 | **代码快照上限 50 份**（排队、验收中、已通过未合并的受保护） | 写入第 5 节 |

方案文档前后共 3 个提交（原稿 + 两次补充），验收场景从 7 项增加到 13 项。

## 2. 实现

### 2.1 数据模型

| 记录 | 新增 |
|---|---|
| `submissions` | `status`、`sha`、`base_sha`、`req_version`、`requirements`（发布时的要求和标准快照）、`snapshot_path`、`superseded_by`、`published_at`、`request_id`、`reviewer` |
| `tasks` | `dev_open`（开发轮次是否开放）、`req_version`、`latest_submission_id`、`merged_submission_id`、`merged_sha` |
| `review_runs`（新表） | 每次验收运行：提交、reviewer、领取凭证、状态（running / finished / abandoned）、运行目录、结论 |
| `reviews` | `run_id` |

提交状态：`preparing`、`queued`、`reviewing`、`passed`、`rejected`、`criteria_unclear`、`superseded`、`cancelled`、`failed`，以及升级前旧提交的 `legacy`。

旧数据库打开时自动加列：旧提交标为 `legacy`（没有快照，不冒充新版本）；升级时还在等待验收的旧提交放回队列。

### 2.2 流程

**发布（worker 的 `submit_task`）分两步**，文件操作不占数据库写锁：

1. `begin_submission`：登记一条 `preparing` 提交，记下当时的要求和标准、要求版本、可选的 `request_id`（幂等）。
2. 锁外：agent-hub 提交工作区，取完整 SHA 和开发基线（与主分支的共同祖先），`git archive` 导出快照，写提交清单和 worker 索引，保留引用。
3. `publish_submission`：一个事务里置为 `queued`，记为任务的最新版本，关闭开发轮次；同一任务还在排队的旧版本记为 `superseded`，正在验收的旧版本只记下替代关系。中途失败记为 `failed`。

**验收期间继续开发**：任务状态由“开发轮次 + 最新版本的状态”决定。worker 在 `submitted`、`reviewing`，甚至“已通过未合并”时都可以 `start_task` 开新一轮；合并要求没有开放的开发轮次。

**验收**：守护进程 `claim_submission`（按入队顺序，事务内生成运行 ID 和凭证）→ `prepare_run`（建运行目录，复制快照到 `work/`）→ `write_run_settings`（只含这个目录的确切路径）→ 启动 reviewer（MCP 服务带 `--run-id`、`--run-token`）。reviewer 的工具只剩 `get_review_assignment` 和 `submit_review`，只能对绑定的版本提交结果。会话结束没有结果：`abandon_run`，版本退回队列（已被替代的记为 `superseded`，已取消的记为 `cancelled`），计入失败次数。

**结果的归属**：只有“仍是最新版本 + 要求版本一致 + 任务在流程中”时结论才改变任务状态；否则只留档，并给 worker 留言（提交 ID、完整 SHA、替代它的版本、未通过的标准和证据、意见）。

**合并**：`merge_task(task_id, submission_id)` 核对版本属于该任务、已通过、仍是最新、要求版本匹配、没有开放的开发轮次、目标未取消；按这个版本的确切 SHA 合并，记录 `merged_submission_id` 和合并提交 SHA，才解锁依赖。合并期间持有写锁，同时发生的发布和开新轮次会等合并结束，然后被拒绝。

**快照上限**：每次发布后清理，超过 50 份删最旧且不受保护的快照目录（清单、索引、引用保留，可按 SHA 重新生成）；受保护的超过上限时给人留言，只在数量增加时提醒。

### 2.3 文件

| 文件 | 改动 |
|---|---|
| `board.py` | 提交生命周期、领取与运行、结果归属、要求版本、取消联动、合并核对、迁移 |
| `workspace.py` | 完整 SHA、开发基线、`git archive` 导出、保留引用、按 SHA 合并 |
| `submissions.py`（新） | 快照、提交清单、历史索引、验收运行目录、快照上限 |
| `server.py` | 两步发布、reviewer 绑定运行、`merge_task` 需要 `submission_id` |
| `supervisor.py` | reviewer 先领取再启动、运行结束撤销领取、清理本次运行的配置 |
| `permissions.py` | 按运行生成 reviewer 配置 |
| `cli.py` | `agent-hub queue`；`agent-hub start reviewer` 改为前台“领取 → 运行 → 下一个”的循环；`task show` 显示版本状态和 SHA |
| 角色说明 | reviewer 改为绑定单个版本；worker 增加版本与队列说明；主 agent 合并要指定版本 |
| 看板 | 提交显示状态、SHA、替代和合并关系；新事件的中文名称 |

共改动 18 个文件，约 +980 / −180 行。

## 3. 测试

**自动测试：99 个全部通过**（改造前 81 个）。原有测试只有 4 个需要跟着接口调整（reviewer 不再自己 `start_review`、`merge_task` 要带 `submission_id`）。新增 `tests/test_submission_queue.py` 18 个，对应方案第 8 节的场景：

| 场景 | 测试 |
|---|---|
| 1 | 验收 S1 期间 worker 发布 S2：S1 的快照、运行副本、要求都不变 |
| 2 | 等待版本被替代、跨任务按入队顺序；**6 个连接并发领取 3 条待办，各不相同** |
| 3、8 | S1 结果晚于 S2：不完成任务、不计入打回次数，worker 收到带 ID 和 SHA 的留言（通过、打回两种） |
| 4 | 开发轮次开放时不能合并；旧版本失去合并资格；**任务分支被移动后，合并的仍是通过验收的 SHA**；合并持锁期间开新轮次被挡住并拒绝 |
| 5 | `preparing` 不可领取；`request_id` 幂等、重复发布无副作用；发布失败；reviewer 重启后用新运行 ID，旧进程迟到的结果和伪造凭证都被拒绝 |
| 7 | 用旧表结构建库：旧提交为 `legacy` 且没有快照，验收中的旧提交放回队列可领取；重复打开不报错 |
| 9 | 上限 3 时删最旧且不受保护的；被删的按 SHA 重新生成；受保护的超限只提醒一次 |
| 10 | 守护进程先领取再启动：配置只含本次运行目录、无通配符，会话在运行目录启动；没有结果时退回队列、清理配置；启动失败退回队列；reviewer 不能代表别人的运行提交 |
| 11、12 | 在 `work/` 里写文件后快照不变，下一次运行拿到干净副本；快照没有 `.git`，项目根目录能用只读 git 看改动 |
| 13 | 两个 reviewer 各领不同版本；没有结果时退回队列并换新运行 ID，连续 2 次后暂停并通知人 |
| — | worker 通过 MCP 提交：生成完整 SHA、基线、快照、清单、worker 索引，产出里记的是完整 SHA |

**测试中发现并修复的问题**：领取凭证用 `secrets.compare_digest` 比较字符串，传入含非 ASCII 字符的凭证会抛 `TypeError`，而不是返回“凭证不对”。改为按字节比较。

## 4. 真实环境实测（场景 6）

在桌面上（sshfs 挂载）建临时仓库，按实际流程发布一个版本、领取、准备运行目录、生成配置，然后用真实的 Claude Code 从运行目录启动。

### 4.1 发现的问题：sshfs 上建不了保留引用

```
fatal: update_ref failed for ref 'refs/agent-hub/submissions/1': couldn't set …
```

单元测试跑在本地 `/tmp`，没有发现。排查：

| 尝试 | 结果 |
|---|---|
| `git update-ref refs/agent-hub/submissions/9` | 失败 |
| 先 `mkdir -p` 建好目录再写 | 失败 |
| Python `os.replace` 直接写引用文件 | `Operation not permitted` |
| 在新建目录里重命名（单独文件 / 有其他文件 / 有子目录） | 都失败，等待 60 秒也不行 |
| `refs/agent-hub-submission-9`（直接放在已有的 `refs/` 下） | 成功，`gc` 后仍在，可删除 |

结论：这块 sshfs 上，**在新建的目录里重命名文件会失败**——与第一阶段 `task/1` 分支建不出来同源。修复：

- 保留引用改为 `refs/agent-hub-submission-<ID>`（不出现在 `git branch` / `git tag` 里，默认不推送）。
- 提交清单和索引的“先写临时文件再改名”失败时改为直接写入；快照目录改名失败时直接导出到目标目录。

### 4.2 reviewer 本次运行的沙箱

| 操作 | 结果 |
|---|---|
| 在 `work/` 副本里运行代码、写文件 | ✅ |
| 往 `output/` 写证据 | ✅ |
| 在项目根目录 `git diff <基线>..<提交>` | ✅（看到 `v0 → v1`） |
| 写项目根目录、快照、worker 工作区、`.agent-hub` | ⛔ 只读文件系统 |
| `git commit` | ⛔ 只读文件系统 |

沙箱外核对：快照、项目根目录、worker 工作区的内容都没有变化。

## 5. 已知限制

- **还没有在演示项目里用真实 agent 跑完整流程**（守护进程派发、reviewer 绑定运行、验收期间发布新版本）。机制已由自动测试和真实沙箱分别验证。
- 领取凭证通过命令行参数传给 MCP 服务，本机其他用户用 `ps` 能看到。目前只适合本机单人使用。
- 每次运行都复制一份完整快照到 `work/`，大项目会占较多空间和时间；运行目录目前不会自动清理。
- `Board()` 打开时的迁移仍会申请写锁；合并期间持有写锁的问题（第二阶段已知限制）依然存在。
- 快照上限只限制 `code/` 目录；清单、索引、验收运行目录和保留引用的保留期限还没有规定。
- 合并冲突退回后，worker 要先 `start_task` 再 `sync_workspace`，工作说明已写明，但还没有实测。

## 6. 启动自查补充（2026-12-02）

审查发现，原代码只在正常停止、启动失败和回收已退出的 reviewer 时调用 `abandon_run`。守护进程被强制结束或机器重启后，内存中的运行记录丢失，数据库中的 `review_runs.running` 和 `submissions.reviewing` 不会自动恢复。

本次补充：

- `agent-hub up` 在重置进程状态和开始派发之前自查本次托管的 reviewer；`agent-hub start reviewer` 使用同一个自查函数。
- 领取时记录所属进程 PID，启动 Claude 后记录子进程 PID。启动自查先检查全部遗留运行的进程；发现仍存活的关联进程时停止本次启动，提示 PID，不杀进程、不重置领取。PID 被其他进程复用时也会保守地停止启动，需要人工核对。
- 确认关联进程已退出后，复用 `abandon_run` 撤销旧运行：有效提交退回 `queued`，已取消或被替代的提交分别归入对应状态；旧运行不能再提交结果，下一次领取会生成新运行 ID 和凭证。
- 恢复后更新 reviewer 历史索引，删除旧运行配置，在终端显示恢复数量，并给人留言。已经完成的验收记录不参与恢复。
- 同一个 reviewer 已有 `running` 运行时不能再次领取，避免同时启动的入口给同一个 reviewer 派发两个版本。

升级前的运行没有新增的进程字段，自查会兼容读取 `agent_runtime.pid`。旧手动会话没有留下进程信息，升级前仍须先停止所有旧会话；自查不能据此确认未记录的进程是否存活。自查只处理验收运行，不恢复未完成的 `preparing` 发布。

数据库结构迁移由打开 `Board()` 时自动执行，不要求任务全部完成。停止守护进程并不会清除数据库里的执行中状态；如果升级安排在所有任务完成后，执行中任务的 `dev_open` 迁移问题就不会触发。本次按要求只补启动自查，没有修改这项迁移逻辑，也没有处理提交请求的幂等问题。

验证：仅做 Python 语法解析和改动范围检查，未新增或运行回归测试。第 3、4 节的测试和沙箱记录来自原实现，不代表本次自查补丁已经通过运行验证。

