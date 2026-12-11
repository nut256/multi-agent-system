# 运行可靠性与架构改进方案

状态：阶段 A 的 F01–F06 已实施（2026-12-11，[#36](https://github.com/nut256/multi-agent-system/pull/36) 修复 F01，[#37](https://github.com/nut256/multi-agent-system/pull/37) 修复 F02–F06）；阶段 B–D 仍是提案。第 2 节保留发现问题时的记录，阶段 A 中“真实沙箱作业必须实际执行”一项仍待解决（见 [#34](https://github.com/nut256/multi-agent-system/issues/34)）。

核对日期：2026-12-11。代码基线：`c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b`（main，已合并 #32）。
此前审查的是 #32 的 `ecd33e3`；两者的文件内容一致，差异为合并提交。
关联：[#30 agent 中立架构](https://github.com/nut256/multi-agent-system/issues/30)、[#32 统一沙箱](https://github.com/nut256/multi-agent-system/pull/32)、[固定版本验收方案](submission-review-workflow.md)。

## 1. 目标与范围

继续保留 Python 单体、SQLite 黑板和现有角色分工，优先把运行、配置和恢复流程收拢到明确的模块接口。

值得保留的设计：

- 所有 agent 统一通过 ACP 运行，厂商差异放在适配器及资料中。
- Goal、Task、Submission、ReviewRun 分别表达目标、任务、固定版本和一次验收。
- reviewer 在固定 SHA 的快照副本中验收；旧版本结果留档，不覆盖新版本结论。
- 按已通过验收的确切 SHA 合并，合并落地后再解锁依赖。
- 由守护进程按需启动一轮工作，保留人工审批、升级和交付确认。

本次 PR 只记录方案，并在 DESIGN.md 中增加入口。下文的运行修复、模型迁移和界面功能由后续 PR 实施。

## 2. 当前问题与证据

表中的“最小复现”是针对源代码方法的隔离验证，不是完整集成测试，也不代表真实 agent 已复现相同结果。验收标准均为后续实施要求。

| 编号 | 性质 | 现象与影响 | 验证依据 |
|---|---|---|---|
| F01 | #32 新增运行路径的问题 | 沙箱外 MCP 继承 worker 的可写工作目录，使用 `python -m agent_hub.server` 时可能加载该目录内的同名包 | 最小复现确认宿主机子进程选择了可写目录中的测试模块 |
| F02 | #32 域名同步的时序问题 | 启动期间的配置更新可能被监视线程当成时间基线，未发送给 srt | 控制启动时序后，文件已移除域名，初始运行配置仍保留域名，控制通道没有更新 |
| F03 | 现有状态回收逻辑的问题 | reviewer 心跳超时后，Task 回到 submitted，但 Submission 和 ReviewRun 仍占用中 | 实际 Board/SQLite 状态方法的最小复现中，第二位 reviewer 无法领取 |
| F04 | 现有调度逻辑的问题 | worker 退出码为 0，却没有开始 assigned 任务时，待办被记为已看过，后续不再自动拉起 | 实际 Supervisor 方法的隔离复现中，连续两次调度均未启动新一轮 |
| F05 | #32 配套说明未同步 | 角色提示词仍描述每条 Bash 命令各有网络空间，并一概声称不能联网、括号子 shell 会被旧权限规则拒绝 | 静态核对提示词和新的进程级沙箱运行方式 |
| F06 | 当前合并设计的并发限制 | Git 合并期间持有 SQLite 写事务，无关任务的写入也会等待；慢操作可能超过写锁等待时间 | 缩短第二连接的锁等待后，在合并上下文内得到 database is locked，退出上下文后写入成功 |

### F01：固定沙箱外 MCP 的启动环境

位置：[McpRelay._handle](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/acp_runner.py#L192)；
工作目录来自 [Supervisor.agent_cwd](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/supervisor.py#L220)。

复现条件：运行器位于 worker 可写目录；在该目录放置用于测试的同名 Python 包，再建立一次有效 MCP 转发连接。子进程会按当前目录的 Python 导入规则选择模块。

建议：从可信目录启动宿主机 MCP，固定受信任的包来源，明确处理当前目录、PYTHONPATH 和解释器启动选项。选择隔离参数前验证普通安装、开发安装和入口脚本的行为。

验收：可写工作目录中的同名包或启动文件不会被宿主机加载，正常 MCP 调用仍能完成。测试只在临时目录写入标记文件。

### F02：消除启动期间的域名更新遗漏

位置：[sandbox.launch/watch](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/sandbox.py#L239)。

复现步骤：

1. 读取初始配置并生成本轮 live 配置。
2. 在启动监视线程之前修改实例放行列表。
3. 监视线程把更新后的 mtime 作为 last，后续没有再次修改时就不会发送更新。

建议：将读取内容与版本观测配对，并在开始监视时重新核对配置；只有成功读取和处理后才更新观测版本。控制通道失败必须暴露为运行状态。

验收：覆盖启动前、启动中、运行中增删域名和暂时读取失败；最终应用版本与保存版本一致。沿用 #32 的约定：移除域名限制后续连接，已有长连接不主动断开。

### F03：按 ReviewRun 统一回收

位置：[Board.sweep_stale](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/board.py#L672)；
现有恢复入口：[Board.abandon_run](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/board.py#L1360)。

复现步骤：发布一个版本、由 qa 领取，推进时钟使 qa 心跳超时，再尝试让 qa2 领取。当前结果为：

```text
Task.status = submitted
Submission.status = reviewing
ReviewRun.status = running
qa2 的领取结果 = None
```

建议：所有回收入口复用一套状态迁移，同时处理取消、被新版本替代和重新排队。心跳超时不直接证明旧进程已经退出，需结合进程身份或运行租约判断，防止重复验收。

验收：旧运行被确认失效后，有效提交可以重新领取；旧凭证不能提交结果；仍存活的旧运行不会被派发第二份；已取消或被替代的提交不重新排队。

### F04：以业务进展判断是否续跑

位置：[Supervisor._finish](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/supervisor.py#L309)、
[Supervisor._maybe_launch](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/supervisor.py#L424)。

复现条件：本轮开始看到 assigned 任务，agent 正常结束但未调用 start_task。当前实现把该指纹加入 seen_keys；任务既没有新指纹，也不属于 unfinished，因而持续等待。

建议：区分进程正常退出与待办已经处理。对仍可执行、没有业务进展的待办有限续跑；达到上限后留下明确状态和人工提醒。主 agent 等审批等合理等待场景继续保持按需启动。

验收：覆盖未开始任务、开始但未提交、提交完成、等待人工决定四种结果；重启后保留必要的重试和等待状态，避免无限重试或无提示停滞。

### F05：从实际配置生成环境说明

位置：[worker 提示词](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/prompts/worker.md#L36)、
[reviewer 提示词](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/prompts/reviewer.md#L32)。

建议：保留角色职责模板，将可写目录、网络放行范围、工具能力和运行限制作为本轮上下文注入。描述以实际配置为准，避免复制某个 agent 的工具名称或旧的 Bash 沙箱限制。

验收：同时验证禁止联网、只放行模型服务、额外放行依赖源、显式无沙箱等配置；提示词与本轮实际规则一致。

### F06：缩短数据库事务，同时保留合并互斥

位置：[Board.merging_task](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/board.py#L325)、
[MCP merge_task](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/server.py#L221)、
[Workspace.merge](https://github.com/nut256/multi-agent-system/blob/c518a5ad6b9ae53ffdbd67b1b1e43ec605d9bd5b/src/agent_hub/workspace.py#L361)。

当前数据库写锁覆盖 Git 调用，保证了合并与取消、发布互斥，但也阻塞无关任务写入。直接释放写锁会重新引入版本检查与合并之间的竞争。

建议的流程：

1. 短事务登记持久化合并操作，记录任务、Submission、要求版本、目标 SHA 和基线状态。
2. 在数据库事务外执行 Git；同一仓库的合并由仓库级操作锁串行化。
3. 短事务核对操作所有权和版本，写入结果，再解锁依赖。
4. 重启后对照 Git 实际状态恢复；已合并但尚未落库的操作可以补记，清理失败单独重试。

实施时需明确：合并已占用期间，相关任务的发布、重开开发轮次和取消如何被拒绝或延后。这个约束不能只保存在进程内存中。

验收：慢合并不阻塞无关任务写入；并发发布、取消和合并不会越过操作约束；在 Git 执行前、执行后和结果落库前中断都可恢复。

## 3. 建议的模块分工

下面是目标职责，不要求一次完成文件搬迁。先把调用顺序、状态约束和恢复逻辑封装起来，再按需要拆文件。

| 模块 | 对外负责 | 内部承担 |
|---|---|---|
| Workflow | 发布版本、领取验收、完成验收、合并版本 | 调用 Board、Workspace、SubmissionStore；统一证据检查、操作互斥、幂等与恢复 |
| Board | 状态查询和短事务迁移 | 业务约束、SQL、版本核对；迁移逐步改为显式版本管理 |
| ExecutionManager | 启动、停止、查询一次运行 | 前台与托管共用的准备、ACP、沙箱、MCP 转发、进程清理和结果落盘 |
| Supervisor | 决定何时启动下一轮 | 待办选择、并发限制、退避、无进展判断、登录与额度等待 |
| 实例配置模块 | 读写和校验 AgentInstance | 配置版本、生效范围、旧格式导入；生成 MCP 和沙箱配置 |
| agent 资料与 Adapter | 查询资料、解决特定 agent 的差异 | 扫描线索、启动、登录、配置路径、模型域名和协议扩展 |
| CLI / Web / MCP | 输入转换和结果展示 | 调用共同应用接口，保持所有入口的业务规则一致 |

```mermaid
flowchart TD
    UI["CLI / Web / MCP"] --> WF["Workflow"]
    UI --> CFG["实例配置模块"]
    WF --> B["Board：状态与短事务"]
    WF --> FS["Workspace / SubmissionStore"]
    S["Supervisor：调度"] --> E["ExecutionManager：一轮运行"]
    UI --> E
    CFG --> E
    E --> ACP["ACP / 沙箱 / agent Adapter"]
    E --> B
```

### 运行记录和配置的关系

保留现有业务模型，建议补充以下运行与配置概念；名称和字段在实施 PR 中确定：

- AgentProfile：某种 agent 的资料和能力，区分扫描线索、握手结果和真实运行验证。
- AgentInstance：项目内具名实例的角色、类型、启动配置、放行域名和认证配置引用。
- ExecutionRun：任意角色的一次实际运行，持久化实例、上下文、配置版本、状态、时间、进程身份和结束原因。
- RunResult：结构化运行结果，区分完成、失败、取消、等待登录、等待额度；业务进展另行核对。
- ReviewRun 继续表达一次验收领取，关联到实际执行它的 ExecutionRun。

认证配置引用不能包含明文凭据，凭据存储沿用 #30 的系统钥匙串方向。共享账号的实例应能归到同一个额度来源。

MCP JSON 和沙箱 JSON 作为生成产物；项目实例配置保留一个权威来源。具体选用数据库还是版本化配置文件，在迁移 PR 中确定，避免继续从命令行参数反向解析角色和类型。

配置修改需区分“已保存”和“已应用”，并明确生效点：域名按当前热更新约定处理，启动命令和角色等修改在下一轮或显式重启时应用。

### 结构化结果、用量和诊断

当前运行器收到结构化协议消息，守护进程仍从日志尾部识别登录和限额。建议把 RunResult 作为调度依据，文本日志用于排查，结果文件采用版本化格式并原子写入。

记录标准用量消息和可用的厂商额度数据，按实例、运行、任务查询。没有额度信息时展示未知；多个实例共享账号时，调度需考虑共享额度和并发。

优先显示：等待原因、队列等待时间、运行失败和重试次数、返工次数、完成率、每个已验收任务的消耗。计费信息缺失时不估算为确定费用。

## 4. 实施顺序和验收

与 #30 的关系：第 1、2 步已经形成统一运行路径和沙箱实现，本方案补齐运行可靠性及恢复约束；用量、登录和引导继续作为后续功能。下表可按依赖拆为多个小 PR。

| 阶段 | 内容 | 进入下一阶段前的验收 |
|---|---|---|
| A：修复与验证 | F01–F05；补齐真实 srt 检查 | 关键时序和状态回归测试通过；专用真实沙箱作业必须实际执行，环境不可用时报告失败；普通开发环境可以明确跳过 |
| B：统一运行和配置 | ExecutionRun、RunResult、共用执行模块、AgentInstance 校验与迁移 | start/up 共用生命周期；进程中断、退出、清理、登录及额度等待可追踪；旧项目配置和待办可恢复 |
| C：收拢业务操作 | Workflow、持久化操作记录、F06 合并流程 | 发布、快照、合并的中断可恢复；各入口规则一致；相关操作互斥，无关写入继续工作 |
| D：完成用户流程与混合协作 | 登录、实例管理、引导；用量展示和共享额度调度 | 扫描 → 选择 agent → 安排角色 → 配置域名 → 检查登录 → 启动；至少两种真实 agent 跑通完整协作 |

阶段 B 的配置接口是引导界面的前置条件：用户在看板完成配置后，守护进程应能发现并应用实例变更，不依赖人工修改多份文件。运行中的实例应按明确规则结束当前轮次或等待下一轮。

真实混合协作验收至少包括：拆分和人工审批、开发、固定版本发布、一次打回及返工、验收通过、按 SHA 合并、确认交付。还需覆盖服务启动与接口测试、缺少依赖、登录失效、用量不足和中断恢复。

## 5. 证据与验证限制

- 已核对当前 main 与审查基线文件内容一致。
- 已重跑隔离最小复现：MCP 当前目录导入、启动窗口内的网络更新、验收掉线回收、正常退出无进展、合并上下文的 SQLite 写锁。
- MCP 与监视器复现提取了源代码定义，并控制工作目录或启动时序；监视器使用替身进程，没有运行真实 srt。
- Board/SQLite 复现使用实际状态迁移方法，输入模型校验使用替身；Supervisor 复现替代了进程启动。这些结果须在实施 PR 中固化为仓库回归测试。
- 本次未运行完整仓库测试套件，未运行真实 agent 的混合协作验收。
- [当前 main 的 CI](https://github.com/nut256/multi-agent-system/actions/runs/48249158685) 中，核对的 Linux Python 3.11 作业为 190 passed、1 skipped、3 subtests passed。真实 srt 测试因 apply-seccomp 用户命名空间权限错误跳过。
- [#33](https://github.com/nut256/multi-agent-system/pull/33) 尝试调整 CI 环境，当前已关闭且未合并；真实沙箱验收仍需补齐。该记录不预设最终环境修复方式。

本方案的完成标准是：每次运行有记录，每个跨数据库与文件系统的操作可恢复，配置有明确来源及生效状态；真实混合 agent 协作和关键故障路径有可复查的验证证据。
