# agent-hub：多 agent 协作工作环境

一个**不挑 agent 的协作层**：任何支持 MCP 的 agent（Claude Code 等）接入后，就能按“主 agent 指派 → 执行 agent 完成 → 验收 agent 验收”的流程协作。任务、要求、验收标准、产出、验收记录都放在共享黑板（SQLite）上。

设计见 [DESIGN.md](DESIGN.md)。提交和验收按[提交队列和固定版本验收方案](docs/submission-review-workflow.md)运行。版本变化见 [CHANGELOG.md](CHANGELOG.md)。

## 安装

Windows 的安装包和桌面快捷方式使用 WSL2。只使用支持原生 Windows 的 ACP agent 时，也可以直接用 Python 安装并运行命令行。

安装 agent-hub 只需要 Python 3.11+。运行哪些 agent 决定其他依赖：

- **Claude Code（默认的 agent）**：`agent-hub init` 生成的三个 agent 都是 Claude Code，需要安装并登录 Claude Code，以及 Node.js 22+（用 `npx` 运行 ACP 适配器）；Linux 上的沙箱还需要 `bubblewrap` 和 `socat`。
- **只用其他 agent**：不需要 Claude 账号。用 `agent-hub init --no-agents` 初始化，再按“接入其他 agent”扫描并接入；这些 agent 目前没有 agent-hub 能配置的沙箱。

`agent-hub doctor` 检查项目里每个实例的实际启动命令，包括绝对路径和 uvx 等启动器。只有 Claude 的默认 ACP 适配器要求 Node.js 22+；只有启用 Claude 沙箱时要求沙箱依赖。`--check` 会按各实例自己的命令和会话参数握手确认登录。

安装发布版本（当前为 v0.2.0）。可以从[发布页](https://github.com/nut256/multi-agent-system/releases/latest)下载 wheel 安装：

```bash
pip install agent_hub-0.2.0-py3-none-any.whl
```

或直接从 GitHub 安装：

```bash
pip install "git+https://github.com/nut256/multi-agent-system@v0.2.0"
```

在 Debian / Ubuntu 上也可以用 `windows/setup-wsl.sh` 一次装好依赖、Node.js、agent-hub 和 Claude Code：`bash windows/setup-wsl.sh v0.2.0`（它主要给 WSL2 用，普通 Linux 上同样可以运行）。

从源码安装（开发用）：

```bash
python3 -m venv ~/.venvs/agent-hub
~/.venvs/agent-hub/bin/pip install -e ".[dev]"
```

> 虚拟环境放在家目录，是因为项目所在磁盘不支持符号链接。下面的命令假设已把 `~/.venvs/agent-hub/bin` 加入 PATH，或者用完整路径调用。

## 在 Windows 上使用（WSL2）

Claude Code 的沙箱只在 Linux、macOS 和 WSL2 上可用。`up` 只检查本次选中实例的沙箱需求，`start` 只检查要启动的实例；需要 Claude 沙箱时，原生 Windows 和 WSL1 会被拒绝。以 `--allow-unsandboxed` 接入的其他 ACP agent 可以在其自身支持的平台运行。下面的安装包和快捷方式专门使用 WSL2。

**安装**：从[发布页](https://github.com/nut256/multi-agent-system/releases/latest)下载 `agent-hub-windows-v<版本>.zip` 并解压，右键 `install.ps1` 选“使用 PowerShell 运行”（或在 PowerShell 里运行 `powershell -ExecutionPolicy Bypass -File install.ps1`）。安装包会在 WSL 里安装同一版本的 agent-hub；从克隆的仓库运行 `windows\install.ps1` 时安装 `main`，可以用 `-Ref <标签>` 指定版本。它会：

1. 检查 WSL2：没有 WSL 时帮你运行 `wsl --install -d Ubuntu`（需要管理员权限和重启）；发行版是 WSL1 时帮你转换成 WSL2。
2. 在 WSL 里安装 git、Python，并按选择安装 Node.js 和 Claude 沙箱依赖（bubblewrap、socat；用 apt 时会要求输入 WSL 用户的密码）和 agent-hub（`~/.venvs/agent-hub`），没有 Claude Code 时询问是否用官方脚本安装（只用其他 agent 时可以跳过），最后运行 `agent-hub doctor` 检查环境。
3. 在桌面创建快捷方式：**agent-hub**（启动上次的项目）、**agent-hub（选择项目）**、**停止 agent-hub**。

使用 Claude Code 时，装好后在 WSL 里运行一次 `claude`，执行 `/login` 登录。

**使用**：双击桌面上的 agent-hub，第一次会让你选择项目文件夹（必须是 git 仓库）。它会在 WSL2 里启动守护进程和看板（单独的窗口，关闭窗口或双击“停止 agent-hub”即可停止），看板就绪后自动打开浏览器。同一个项目已经在运行时直接打开看板；端口被别的项目占用时自动换一个。

**项目放在哪里**：两种都可以。

- **WSL 的 Linux 目录（推荐）**：例如 `~/code/todo`，在 Windows 里通过 `\\wsl$\Ubuntu\home\你的用户名\code\todo` 访问，或用 VS Code 的 WSL 模式编辑。速度快，沙箱稳定。
- **Windows 盘**：例如 `C:\Users\你\code\todo`，在 WSL 里是 `/mnt/c/Users/你/code/todo`。用 Windows 工具更顺手，但 WSL2 访问 Windows 盘较慢，agent 的文件操作和沙箱都会明显变慢，agent-hub 会给出提醒。

`windows\agent-hub.cmd` 是不经过安装、直接双击启动的版本（参数同 `agent-hub.ps1`，例如 `agent-hub.cmd -Choose`）。在 WSL 里也可以照常用命令行（`agent-hub up --web` 等），`agent-hub doctor` 随时检查环境。

## 快速开始

**1. 在要开发的项目目录初始化**（这个目录需要是 git 仓库，且至少有一次提交）

```bash
cd ~/code/todo-app
agent-hub init
```

会生成 `.agent-hub/board.db`（黑板）、安全策略 `.agent-hub/policy.json`，以及默认 3 个 agent 的 MCP 配置和安全配置：

| 名字 | 角色 | 任务类型 |
|---|---|---|
| orchestrator | 主 agent | - |
| reviewer | 验收 agent | - |
| worker | 执行 agent | backend, frontend |

**2. 一键启动**

```bash
agent-hub up --web
```

守护进程会托管所有 agent，`--web` 同时启动网页看板（http://127.0.0.1:8780/）。agent 不会一直开着：**某个 agent 有新的待办时，守护进程才拉起它处理一轮**，处理完就退出，所以没有工作时不消耗 token。Claude 实例使用沙箱和权限白名单，其他 ACP agent 按接入时同意的无沙箱方式运行。

也可以不用守护进程，手动在 3 个终端里分别启动长期运行的 agent，方便直接观察和对话：

```bash
agent-hub start orchestrator
```

（`worker`、`reviewer` 同理。）不要同时用两种方式启动同一个 agent。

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

## 一键启动（守护进程）

`agent-hub up` 每 3 秒查看一次黑板，按下面的规则调度 agent：

| 规则 | 说明 |
|---|---|
| 有新事才拉起 | 出现新的待办或留言时，通过 ACP 拉起对应 agent 处理一轮（见下文“通过 ACP 驱动 agent”），处理完退出。一轮之后还留着的事项（例如主 agent 在等人决定）不会反复触发 |
| 没做完会续跑 | 正常退出但手上还有做到一半的任务，最多续跑 2 轮；仍没做完就给人留言 |
| 异常自动重启 | 启动失败、异常退出或单轮超时（默认 30 分钟）后按 10 秒、20 秒、40 秒……退避重试，最长 5 分钟；连续失败 5 次就暂停该 agent 并给人留言，其他 agent 继续工作 |
| 用量上限 | ACP 返回可识别的限额信息时不算失败，等到重置时间再拉起，只通知一次；Claude 的旧 CLI 提示仍兼容 |
| 保持在线 | 托管期间 agent 一直算在线，空闲时不会被判离线、收回任务 |
| reviewer 先领取再启动 | 有等待验收的版本时，守护进程先替 reviewer 领取一个版本、建好本次运行目录、生成只包含这个目录的配置，再启动会话；会话结束没有结果就撤销领取，版本退回队列。多个 reviewer 空闲时按入队顺序各领一条 |

| 命令 | 作用 |
|---|---|
| `agent-hub up [名字…] [--web] [--run-timeout 秒]` | 启动守护进程（默认托管全部 agent） |
| `agent-hub down` | 停止守护进程，并终止正在运行的 agent |
| `agent-hub ps` | 每个 agent 的进程状态：运行中 / 等待工作 / 等待重试 / 已暂停 |
| `agent-hub queue` | 验收队列：排队中和验收中的版本 |
| `agent-hub logs <名字> [-n 3]` | 最近几轮的输出（保存在 `.agent-hub/logs/<名字>/`，每个 agent 保留 50 轮） |

看板的 agent 栏也会显示进程状态和运行轮数。

### 通过 ACP 驱动 agent

守护进程用 [ACP（Agent Client Protocol）](https://agentclientprotocol.com) 和 agent 通信，不再直接运行 `claude -p`。每一轮由 `agent_hub.acp_runner` 作为 ACP 客户端完成：启动 agent → 新建会话（传入工作目录和 agent-hub 的 MCP 服务）→ 发送本轮提示词 → 按 agent 返回的结束原因判断成败。

- Claude Code 通过官方适配器 `@agentclientprotocol/claude-agent-acp`（版本锁定）运行，默认命令是 `npx -y @agentclientprotocol/claude-agent-acp@<版本>`，第一次运行时 npx 会下载它。适配器调用本机的 `claude`，登录状态和直接运行时一样。
- **安全配置不变**：agent-hub 生成的 settings 文件原样交给 Claude Code，沙箱和权限白名单照常生效。会话固定在 `default` 权限模式，不允许跳过权限确认；白名单里的工具和沙箱里的 Bash 自动放行，其余需要授权的操作由 agent-hub 一律拒绝，效果和 `dontAsk` 相同。agent-hub 不向 agent 提供终端和文件读写能力，命令都在 Claude Code 自己的沙箱里执行。
- 超时或 `agent-hub down` 时，先通过 ACP 取消本轮，宽限期后再结束整组进程。
- 日志（`agent-hub logs`）记录 agent 的回复、用到的工具、被拒绝的授权和本轮的结束原因。

`agent-hub start <名字>` 在前台运行该实例。Claude Code 保留直接对话界面；其他 ACP agent 处理当前一轮待办后退出，可以用 `--prompt` 指定本轮提示。reviewer 在前台循环领取，每次会话只处理一个固定提交，所有 agent 都使用同一条领取和回收路径。

需要退回 v0.1.0 的方式时，设置 `AGENT_HUB_LAUNCHER=claude`。

## 多个主 agent 分管

目标多了以后，一个主 agent 的上下文会越来越长。可以增加主 agent，按目标的分类分管：

```bash
agent-hub add-agent fe-lead --role orchestrator --types frontend,design
agent-hub add-agent be-lead --role orchestrator --types backend
agent-hub goal new "搜索页" -c frontend
```

- **分类**由你自定义：主 agent 用 `--types` 写它分管的分类（之后可以用 `set-types` 或看板修改），不写就是**通用主 agent**。默认的 `orchestrator` 是通用主 agent，所以只有一个主 agent 的项目不受影响。
- **分派规则**：新目标交给分管这个分类的主 agent；同一分类有多个时交给手上未完成目标最少的（在线的优先）。没选分类、或没有人分管这个分类时，交给通用主 agent；连通用主 agent 也没有时，交给最空闲的主 agent 并给你留言。
- **只处理自己的目标**：主 agent 只收到自己负责的目标的待办（拆分、升级、合并、无人可接的任务）和留言，也只能修改这些目标及其任务；守护进程只为负责人拉起。不属于任何目标的留言所有主 agent 都能看到。
- **转交和改派**：主 agent 发现目标不属于自己的分类时，可以用 `transfer_goal` 转交给另一个主 agent（要说明原因）；你可以用 `agent-hub goal assign` 或看板上的“改派”随时改派。
- 一个目标涉及多种工作时，由负责它的主 agent 牵头拆分，按需要给不同类型的执行 agent 建任务。
- reviewer 仍然自由领取验收，不分管。
- 升级前创建、还没有负责人的目标由通用主 agent 处理，第一次处理时认领。

## 提交队列和固定版本验收

worker 每次 `submit_task` 都会发布一个**固定版本**，reviewer 验收的是这个版本，而不是 worker 还在变化的工作区：

1. agent-hub 在沙箱外提交工作区，记下完整 SHA 和开发基线 SHA，用 `git archive` 导出快照到 `.agent-hub/submissions/T<任务>/S<提交>/code/`（没有 `.git`；文件和目录去掉写权限，没有沙箱的 agent 也不会误写），写提交清单，并保留引用 `refs/agent-hub-submission-<ID>` 防止提交被清理。
2. 准备好之后才在一个事务里发布：版本进入队列（`queued`），worker 本轮开发结束。
3. **验收期间 worker 可以继续开发**：再 `start_task` 开启下一轮，发布的新版本排进队列。同一任务里还在排队的旧版本记为“已被替代”，只验收最新的；正在验收的旧版本照常完成，结论只留档，并以留言转给 worker。
4. 守护进程先领取一个版本，再启动 reviewer。每次验收运行有自己的目录 `.worktrees/reviewers/<reviewer>/S<提交>/R<运行>/`：`work/` 是快照的副本（测试在这里跑），`output/` 放证据。Claude 沙箱限制 reviewer 只能写这个目录；所有 reviewer 的黑板工具都只允许对绑定的这个版本提交结果。实际运行的检查要把原始输出保存到 `output/`，否则 `pass` / `reject` 会被拒绝（`criteria_unclear` 除外）；reviewer 的索引会记下这些证据文件。
5. 主 agent 合并时要指定 `submission_id`：必须是任务最新的、已通过验收的版本，合并的是它确切的 SHA；worker 开着新的开发轮次时不能合并。

要求或验收标准被修改后，任务的要求版本会加一；按旧要求验收的结果只留档，不能用来确认新要求。代码快照最多保留 50 份，超出时删除最旧且不受保护的（排队、验收中、已通过未合并的受保护），被删的可以按 SHA 重新生成。worker 和 reviewer 的逐次索引在 `.agent-hub/history/` 下。

## agent 安全配置

Claude 适配器为 `start` 和 `up` 生成下面两层配置。其他 ACP agent 不生成或套用这些配置，`policy apply` 也只更新 Claude 实例。agent-hub 仍拒绝所有 ACP 授权请求，但这不能替代操作系统沙箱：

**1. 沙箱（系统级，Linux 上用 bubblewrap）**：所有 Bash 命令
- 执行 agent 从 `.worktrees/agents/<名字>/` 启动，只能写自己的目录及其下的任务工作区；项目根目录、其他 agent 的目录和黑板目录 `.agent-hub/` 不可写
- 主 agent 对项目只读；验收 agent 只能写本次验收运行的目录（`work/` 副本和 `output/`），配置按每次运行单独生成，写入确切路径
- `.git` 是只读的（git 写操作由 agent-hub 代办，见下文）
- 不能联网（可以在 `policy.json` 的 `network_allowed_domains` 里放行域名）
- 沙箱启动失败时直接拒绝运行，而不是无保护地运行

**2. 权限白名单（工具级）**：以 `dontAsk` 模式运行，不在白名单里的操作直接拒绝，不会弹窗卡住；也不允许切换到跳过权限确认的模式。

| | 主 agent | 执行 agent | 验收 agent |
|---|---|---|---|
| 黑板工具 | ✓ | ✓ | ✓ |
| 读文件、搜索 | ✓ | ✓ | ✓ |
| 编辑文件 | ✗ | 只限 `.worktrees/agents/<自己的名字>/` | ✗ |
| Bash（在沙箱里） | ✓ | ✓ | ✓ |
| WebFetch / WebSearch | ✗ | ✗ | ✗ |
| 读 `~/.ssh`、`~/.aws`、`.env` 等 | ✗ | ✗ | ✗ |

**git 由 agent-hub 代办**：沙箱里 `.git` 是只读的，agent 不能自己 commit。MCP 服务运行在沙箱外，负责：
- 执行 agent：`prepare_workspace`（建工作区 `.worktrees/agents/<名字>/task-<id>`）、`commit_work`、`sync_workspace`（同步主分支）；`submit_task` 会自动提交、导出快照并发布固定版本
- 主 agent：`merge_task(task_id, submission_id)` 把通过验收的版本按确切 SHA 合并到主分支并清理工作区。有冲突时自动撤销合并，把任务退回执行 agent（不计入打回次数）

取消目标后，其尚未合并的任务会从待合并队列移除，直接调用合并工具也会被拒绝。取消与合并共用数据库写锁；若合并已开始，取消会等待它完成，已进入主分支的代码不会自动回滚。

提交轮次独立递增，合并冲突退回或清零打回次数不会重置提交轮次。产出和验收记录按唯一提交 ID 关联。验收结果必须按原顺序填写标准原文；标准不同、遗漏或用其他标准重复填充都会被拒绝。

升级时，黑板会自动增加提交关联字段。旧轮次能够唯一定位提交的记录会自动关联；有歧义的记录在看板和命令行中单独显示为未关联的历史记录。

**调整策略**：编辑 `.agent-hub/policy.json`，例如允许访问 PyPI、给执行 agent 加一条规则：

```json
{
  "sandbox": true,
  "network_allowed_domains": ["pypi.org", "files.pythonhosted.org"],
  "roles": {
    "worker": {"allow": ["Bash(npm test *)"], "deny": []}
  }
}
```

然后运行 `agent-hub policy apply`，并重启 agent。

从旧版本升级时，先停止已有 agent 和守护进程，再运行 `agent-hub policy apply` 并重新启动。启动命令会重新生成安全配置；已有任务工作区在下一次 `prepare_workspace` 时迁入其执行 agent 的目录。改派任务时也会迁移对应的工作区。修改 worker 类型以黑板记录为准，重新接入或启动新一轮不会覆盖看板、`set-types` 保存的类型。

以上写入边界适用于 Claude 实例的默认沙箱策略和 `agent-hub start` / `up` 启动方式。自行扩大策略权限或关闭沙箱会改变隔离范围。这次路径调整尚未在真实 Linux Claude 沙箱中验证。

**注意事项**（实测得出）：
- Linux 需要安装 `bubblewrap` 和 `socat`
- 沙箱里每条命令有独立的网络空间：测试服务时要在同一条命令里启动服务、请求、再关掉；不要用括号把命令包成子 shell
- 不要在策略里写相对项目目录、带通配符的 `Read` 禁令（如 `Read(**/.env)`），沙箱会因此把整个项目目录盖住
- 不要写中间带通配符的编辑禁令或任何带通配符（`*`、`**`）的沙箱路径（如 `Edit(<目录>/**/.git)`、`<目录>/*/.git`）：bubblewrap 会把通配符当成真实文件名，沙箱无法启动，agent 的所有 Bash 命令都会失败。路径型规则只写 `Edit(...)`，它覆盖所有编辑工具
- 执行 agent 能写自己工作区里 worktree 的 `.git` 指针文件。agent-hub 每次在工作区执行 git 前都会按主仓库的登记信息核对它：内容被改就恢复（结果里会返回 `repaired_gitfiles`），被换成目录或符号链接就拒绝执行

## 网页看板

上面的审批、看进度、留言，也可以在网页上完成：

```bash
agent-hub web
```

然后在浏览器打开 http://127.0.0.1:8780/ 。

> 目前沿用最初的看板页面，界面和交互会在后续版本优化。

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
| `agent-hub start <名字> [--print]` | 按实例配置在前台启动；`--print` 只打印命令 |
| `agent-hub policy show` / `apply` | 查看安全策略 / 按策略重新生成各 agent 的安全配置 |
| `agent-hub web [--port 8780]` | 启动网页看板 |
| `agent-hub status [--all]` | 需要你处理的事项、新留言（看过即标为已读，`--all` 连已读一起显示）、agent 状态、进度 |
| `agent-hub set-types worker backend,frontend,docs` | 修改执行 agent 的任务类型，或主 agent 分管的分类（`-` 表示通用），立即生效，不用重启 |
| `agent-hub goal new/list/show/approve/reject/accept/reopen/cancel` | 目标管理与审批（`goal new -c <分类>` 指定分类） |
| `agent-hub goal assign 3 --to fe-lead` / `--category frontend` | 改派目标：指定负责的主 agent，或改分类后按规则重新分派 |
| `agent-hub task list/show/cancel` | 查看任务详情（含提交、产出、逐条验收结果） |
| `agent-hub doctor [--check]` | 按实例检查平台、实际启动命令和依赖；`--check` 按各自的 ACP 命令确认登录 |
| `agent-hub agents` | 已接入的 agent（含每个 agent 用的是哪种 ACP agent） |
| `agent-hub agents scan [--all] [--check]` | 列出本机可接入的 ACP agent（见下文“接入其他 agent”） |
| `agent-hub msg "..." --task 3` / `--to worker` | 给 agent 留言 |
| `agent-hub events [-f]` | 事件流水 |
| `agent-hub add-agent be-2 --role worker --types backend [--agent <ID>]` | 增加一个 agent，生成它的 MCP 配置；`--agent` 指定用哪种 ACP agent（默认 Claude Code） |

## 接入其他 agent

### 扫描本机，选择接入（ACP agent）

```bash
agent-hub agents scan
```

以 [ACP 官方 agent 清单](https://agentclientprotocol.com/registry) 为候选（缓存 24 小时，`--refresh` 重新获取；联网失败时用缓存），列出本机发现的 agent：是否已安装、有没有登录信息、用什么方式启动、agent-hub 能否为它配置沙箱、已经接入成哪些名字。`--all` 列出清单里的全部 agent。

“已安装”“登录信息”只是本机线索。加 `--check` 会实际启动每个可启动的 agent，握手并新建一个会话（不发送任务），确认能否使用、是否已登录。

选好后接入：

```bash
agent-hub add-agent be-2 --role worker --types backend --agent <ID>
```

- **启动方式**：Claude Code 用 agent-hub 锁定版本的适配器；原生支持 ACP 的 agent，本机已安装时直接用本机命令，没装时用清单里锁定版本的 `npx` / `uvx` 包；只有二进制下载的 agent，需要先自行安装（agent-hub 不替你下载执行文件）。启动方式记在 `.agent-hub/launch/<名字>.json`，没有这个文件的 agent 使用默认的 Claude Code。
- **沙箱**：目前只有 Claude Code 有 agent-hub 能配置的沙箱。接入其他 agent 必须加 `--allow-unsandboxed` 明确同意：agent-hub 无法限制它能写哪些文件、能否联网，只会拒绝它请求授权的操作。接入后 `agent-hub agents` 会标出“无沙箱”，`agent-hub up` 启动时也会提醒并给你留言。
- 所有 ACP agent 都可以用 `up` 托管或用 `start` 在前台运行。Claude 专属的 `claudeCode.options`、工具权限和 `default` 模式不会传给其他 agent。

### 初始化时选择 agent，或离线接入自定义命令

初始化三个角色时可以直接指定同一种 ACP agent：

```bash
agent-hub init --agent <ID> --allow-unsandboxed
```

没有列入清单的 agent 可以直接指定 ACP 命令，无需联网或修改清单：

```bash
agent-hub init --agent my-agent --command 'my-agent --acp' --allow-unsandboxed
agent-hub add-agent be-2 --role worker --types backend --agent my-agent --command 'my-agent --acp' --allow-unsandboxed
```

`--command` 也接受 JSON 字符串数组，适合包含空格和反斜杠的 Windows 路径。启动方式会保存到 `.agent-hub/launch/<名字>.json`。重复运行 `init` 不会清除已有实例的 agent 选择；显式指定 `--agent` 会更新初始三个实例。为兼容现有项目，不带选择参数的新 `init` 和缺少 launch 文件的旧实例仍默认使用 Claude Code。

自定义 launch 文件可增加 `session_meta`、`require_mode`、`rate_limit_meta_key`，分别指定会话扩展、必需的 ACP 权限模式和厂商限额通知的 `_meta` 键。agent 没有声明所要求的权限模式时，本轮不会发送任务。generic 实例不会使用 Claude 的权限文件；即使手动写入 `sandbox: true`，agent-hub 也不会把它当作已配置沙箱。

限额通知可使用公共键 `_meta["agent-hub/rateLimit"]`，值为 `{"status":"rejected","resetsAt":<Unix秒>}`，也支持 `retryAfter` 秒。结构化错误支持 `errorKind: "rate_limit"`、`rateLimit`，以及 429 错误码。其他无法识别的厂商格式按普通失败退避；可以用 `rate_limit_meta_key` 接入该 agent 的通知。只有 Claude 兼容路径解析旧 CLI 的英文限额提示。

### 直接接入 MCP 服务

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
| `AGENT_HUB_LAUNCHER` | `acp` | Claude 实例的托管方式：`acp` 或直接运行 `claude -p`；其他实例始终使用自己的 ACP 命令 |
| `AGENT_HUB_ACP_AGENT` | `npx -y @agentclientprotocol/claude-agent-acp@<版本>` | Claude ACP 适配器的启动命令（支持 JSON 数组）。切换到其他 agent 请用 `--agent` / `--command`，此变量保留 Claude 会话配置 |
| `AGENT_HUB_CLAUDE` | `claude` | Claude Code 可执行文件 |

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
  workspace.py   任务工作区：代替 agent 执行 git 写操作（建 worktree、提交、同步、合并）
  permissions.py 为 Claude 实例生成安全配置（沙箱 + 权限白名单）
  runtime.py     按实例配置处理启动命令、会话参数和权限配置
  supervisor.py  守护进程：按需拉起 agent、续跑、失败重启、记录进程状态；reviewer 先领取再启动
  acp_runner.py  通过 ACP 驱动 agent 运行一轮（守护进程每一轮启动一个）
  acp_agents.py  ACP agent 清单、本机检测、每个 agent 的启动方式
  compat.py      平台差异：进程存活检查、进程组、结束进程树、WSL 检测
  submissions.py 固定版本：快照、提交清单、历史索引、验收运行目录、快照上限
  web.py         网页看板的服务端（标准库 http.server，JSON 接口）
  webui/         看板页面（原生 HTML/CSS/JS，无构建步骤）
  prompts/       各角色的工作说明（作为 MCP instructions 下发）
tests/           规则测试 + 通过 MCP 客户端的端到端测试
windows/         Windows 安装脚本、启动脚本和快捷方式（agent-hub 运行在 WSL2 里）
scripts/         发布脚本
```

## 发布

在要发布的提交上更新 `src/agent_hub/__init__.py` 的版本号和 CHANGELOG，打 tag 后运行：

```bash
bash scripts/build-release.sh ~/.venvs/agent-hub/bin/python
```

`dist/` 下生成 Linux 的 wheel 和 sdist、Windows 安装包 `agent-hub-windows-v<版本>.zip` 和 `SHA256SUMS.txt`，上传到 GitHub Release。
