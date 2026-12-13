# agent-hub：多 agent 协作工作环境

一个**不挑 agent 的协作层**：系统里没有预设或默认的 agent，本机任何支持 ACP 的 agent（Claude Code、Codex、Gemini CLI、DeepSeek Harness 等）都可以接入，按“主 agent 指派 → 执行 agent 完成 → 验收 agent 验收”的流程协作。任务、要求、验收标准、产出、验收记录都放在共享黑板（SQLite）上。

设计见 [DESIGN.md](DESIGN.md)。提交和验收按[提交队列和固定版本验收方案](docs/submission-review-workflow.md)运行。版本变化见 [CHANGELOG.md](CHANGELOG.md)。

## 安装

Windows 的安装包和桌面快捷方式使用 WSL2。只使用支持原生 Windows 的 ACP agent 时，也可以直接用 Python 安装并运行命令行。

安装 agent-hub 只需要 Python 3.11+。agent-hub 不预装、不预设任何 agent：你在本机装好并登录要用的 agent，再接入项目（见“快速开始”）。每种 agent 自己需要的东西（例如某个 ACP 适配器需要 Node.js 22+）由 `agent-hub doctor` 按项目里实际接入的 agent 检查；用到沙箱时，Linux 还需要 `bubblewrap` 和 `socat`。

安装发布版本（当前为 v0.3.0）。可以从[发布页](https://github.com/nut256/multi-agent-system/releases/latest)下载 wheel 安装：

```bash
pip install agent_hub-0.3.0-py3-none-any.whl
```

或直接从 GitHub 安装：

```bash
pip install "git+https://github.com/nut256/multi-agent-system@v0.3.0"
```

在 Debian / Ubuntu 上也可以用 `windows/setup-wsl.sh` 一次装好依赖、Node.js 和 agent-hub：`bash windows/setup-wsl.sh v0.3.0`（它主要给 WSL2 用，普通 Linux 上同样可以运行）。

从源码安装（开发用）：

```bash
python3 -m venv ~/.venvs/agent-hub
~/.venvs/agent-hub/bin/pip install -e ".[dev]"
```

> 虚拟环境放在家目录，是因为项目所在磁盘不支持符号链接。下面的命令假设已把 `~/.venvs/agent-hub/bin` 加入 PATH，或者用完整路径调用。

## 在 Windows 上使用（WSL2）

agent 的沙箱只在 Linux、macOS 和 WSL2 上可用。`up` 只检查本次选中实例的沙箱需求，`start` 只检查要启动的实例；需要沙箱的实例在原生 Windows 和 WSL1 上会被拒绝。以 `--no-sandbox` 接入的 agent 可以在它自己支持的平台上运行。下面的安装包和快捷方式使用 WSL2。

**安装**：从[发布页](https://github.com/nut256/multi-agent-system/releases/latest)下载 `agent-hub-windows-v<版本>.zip` 并解压，右键 `install.ps1` 选“使用 PowerShell 运行”（或在 PowerShell 里运行 `powershell -ExecutionPolicy Bypass -File install.ps1`）。安装包会在 WSL 里安装同一版本的 agent-hub；从克隆的仓库运行 `windows\install.ps1` 时安装 `main`，可以用 `-Ref <标签>` 指定版本。它会：

1. 检查 WSL2：没有 WSL 时帮你运行 `wsl --install -d Ubuntu`（需要管理员权限和重启）；发行版是 WSL1 时帮你转换成 WSL2。
2. 在 WSL 里安装 git、Python、沙箱依赖（bubblewrap、socat、ripgrep；用 apt 时会要求输入 WSL 用户的密码）、Node.js 和沙箱 srt，以及 agent-hub（`~/.venvs/agent-hub`），最后运行 `agent-hub doctor` 检查环境。不安装任何 agent。
3. 在桌面创建快捷方式：**agent-hub**（启动上次的项目）、**agent-hub（选择项目）**、**停止 agent-hub**。

装好后，在 WSL 里安装你要用的 agent。第一次双击 agent-hub 打开看板时会进入引导界面：检查环境、选择本机的 agent 并安排角色、放行模型服务、登录，全程不需要命令行（见下文“引导配置和 agent 管理”）。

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

会生成 `.agent-hub/board.db`（黑板）和安全策略 `.agent-hub/policy.json`，不接入任何 agent。

**2. 接入 agent，安排角色**

运行 `agent-hub up --web` 会打印本机地址并尝试打开默认浏览器。重复执行会打开同一项目正在运行的看板，沿用原有托管配置。其他项目占用端口时可加 `--port 0` 自动选择空闲端口。在服务器或 SSH 会话里建议加 `--no-browser`。Windows 快捷方式由宿主机打开浏览器。

最简单的方式是引导：运行 `agent-hub up --web` 打开看板，还没有接入 agent 时会进入引导界面，一步步选择 agent、安排角色、放行域名、登录；没有浏览器的环境用 `agent-hub setup`，步骤相同（见“引导配置和 agent 管理”）。

也可以直接用命令。先看本机有哪些可接入的 agent、是否已登录：

```bash
agent-hub agents scan --check
```

再按角色接入。至少需要一个主 agent、一个执行 agent 和一个验收 agent；同一种 agent 可以接入多个实例，不同角色也可以用不同的 agent：

```bash
agent-hub add-agent lead --role orchestrator --agent <ID> --domains <模型服务域名>
```

```bash
agent-hub add-agent dev --role worker --types backend,frontend --agent <ID>
```

```bash
agent-hub add-agent qa --role reviewer --agent <ID>
```

`<ID>` 是 `agents scan` 列出的 ID。agent 都在沙箱里运行，网络默认全部禁止：用 `--domains` 或之后的 `agent-hub network <名字> add <域名>` 放行它的模型服务（`agents scan` 和 `add-agent` 会列出建议的域名，由你决定放行哪些）。接入后用 `agent-hub doctor --check` 确认每个 agent 都能启动、已登录。

**3. 一键启动**

```bash
agent-hub up --web
```

守护进程会托管所有 agent，`--web` 同时启动网页看板（http://127.0.0.1:8780/）。agent 不会一直开着：**某个 agent 有新的待办时，守护进程才拉起它处理一轮**，处理完就退出，所以没有工作时不消耗 token。

也可以不用守护进程，在前台运行某一个 agent 的一轮，方便直接观察输出：

```bash
agent-hub start lead
```

不要同时用两种方式运行同一个 agent。

**4. 提交目标**

```bash
agent-hub goal new "待办清单应用" -d "后端提供 REST 接口（增删改查），前端列表页调用接口"
```

**5. 审批拆分**：主 agent 拆完任务后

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

**6. 看进度**，全部完成后确认交付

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
| 有新事才拉起 | 出现新的待办或留言时，通过 ACP 拉起对应 agent 处理一轮（见下文“通过 ACP 驱动 agent”），处理完退出。等人决定的事项（待审批、待确认交付）不会反复触发 |
| 没有进展会续跑 | 正常退出不等于处理完了：只能由这个 agent 推进的事项还在（做到一半或还没开始的任务、待拆分的目标、待合并的任务等），最多续跑 2 轮；仍没有进展就停下并给人留言 |
| 异常自动重启 | 启动失败、异常退出或单轮超时（默认 30 分钟）后按 10 秒、20 秒、40 秒……退避重试，最长 5 分钟；连续失败 5 次就暂停该 agent 并给人留言，其他 agent 继续工作 |
| 用量上限 | agent 通过 ACP 报告额度用完时不算失败，等到重置时间再拉起，只通知一次（额度信息的格式见“接入 agent”） |
| 保持在线 | 托管期间 agent 一直算在线，空闲时不会被判离线、收回任务 |
| reviewer 先领取再启动 | 有等待验收的版本时，守护进程先替 reviewer 领取一个版本、建好本次运行目录、生成只包含这个目录的配置，再启动会话；会话结束没有结果就撤销领取，版本退回队列。多个 reviewer 空闲时按入队顺序各领一条。reviewer 心跳超时、记录的进程也已不在时，它的验收运行被撤销，版本重新排队（被替代或已取消的不再排队） |

| 命令 | 作用 |
|---|---|
| `agent-hub up [名字…] [--web] [--run-timeout 秒]` | 启动守护进程（默认托管全部 agent） |
| `agent-hub down` | 停止守护进程，并终止正在运行的 agent |
| `agent-hub ps` | 每个 agent 的进程状态：运行中 / 等待工作 / 等待重试 / 已暂停 |
| `agent-hub queue` | 验收队列：排队中和验收中的版本 |
| `agent-hub logs <名字> [-n 3]` | 最近几轮的输出（保存在 `.agent-hub/logs/<名字>/`，每个 agent 保留 50 轮） |

看板的 agent 栏也会显示进程状态和运行轮数。

### 通过 ACP 驱动 agent

所有 agent 都通过 [ACP（Agent Client Protocol）](https://agentclientprotocol.com) 运行。每一轮由 `agent_hub.acp_runner` 作为 ACP 客户端完成：按实例的启动配置启动 agent → 新建会话（传入工作目录和 agent-hub 的 MCP 服务）→ 发送本轮提示词 → 按 agent 返回的结束原因判断成败。

- 每个实例的启动方式记在 `.agent-hub/launch/<名字>.json`，每个实例都必须有；系统里没有默认的 agent 或默认的启动命令。
- agent 之间的差异只放在适配器里（`src/agent_hub/adapters/`）：大多数 agent 用通用适配器，不需要任何额外配置；需要额外步骤的 agent（例如 Claude Code 要经锁定版本的官方适配器运行、需要自己的 settings 文件）在适配器里处理，核心代码不认识任何具体的 agent。
- 需要授权的操作由 agent-hub 一律拒绝，效果和 `dontAsk` 相同；agent-hub 不向 agent 提供终端和文件读写能力。
- 超时或 `agent-hub down` 时，先通过 ACP 取消本轮，宽限期后再结束整组进程。
- 日志（`agent-hub logs`）记录 agent 的回复、用到的工具、被拒绝的授权和本轮的结束原因。

`agent-hub start <名字>` 在前台运行该实例的一轮（可以用 `--prompt` 替换本轮提示词），和守护进程走同一条路径。验收 agent 在前台循环领取，每次会话只处理一个固定提交。

从旧版本升级：以前没有启动配置的实例默认是 Claude Code。第一次运行任何命令时，agent-hub 会为它们补写一份明确的 Claude Code 启动配置，之后只按配置运行。`AGENT_HUB_LAUNCHER`（直接运行 `claude -p`）和 `AGENT_HUB_ACP_AGENT` 已不再使用，要改启动命令请编辑启动配置的 `command`，或用 `add-agent --command` 重新接入。

## 登录

```bash
agent-hub login --all                       # 所有实例的登录状态
agent-hub login dev                         # 查看状态；没登录时按 agent 给出的方式登录
agent-hub login dev --method <ID>           # 指定登录方式
agent-hub login dev --api-key ANTHROPIC_API_KEY   # 把 API key 存进系统钥匙串（输入时不显示）
agent-hub login dev --remove-key ANTHROPIC_API_KEY
```

登录方式以 agent 自己通过 ACP 给出的为准，agent-hub 不写死任何 agent：
- **agent 自己处理**（例如打开浏览器）：agent-hub 交给它，等它完成。
- **在终端里登录**：运行 agent 的启动命令加上它给出的参数（例如 Claude Code 的“Claude 订阅”“Anthropic Console”两种方式），在当前终端里完成；看板上点“登录”时，在新的终端窗口里运行 `agent-hub login 名字 --method ID`（WSL 里打开 Windows 控制台窗口；打不开时给出这条命令）。
- **API key**：存进系统钥匙串（Windows 凭据管理器、macOS 钥匙串、Linux 的 Secret Service），启动配置只记下环境变量名；每一轮由运行器在沙箱外读出来交给 agent，不写进黑板、日志、配置文件或命令行参数；守护进程运行中保存的 key 下一轮就会用上。配置了的 key 不在钥匙串里时，即使 agent 自己有别的凭据，也显示为未登录（这一轮不会启动）。钥匙串不可用时直接报错，不会存成明文。WSL 里没有 Secret Service 时，可以自行安装 `keyring-wincred` 存进 Windows 凭据管理器。

登录状态优先用 agent 的 `auth/status`（显示账号名，不显示邮箱）；agent 不支持时按能否新建会话判断。`agent-hub doctor --check` 也会检查。运行中登录失效时，守护进程把它标为“等待登录”，留言提示运行 `agent-hub login <名字>`，看板的 agent 栏会显示醒目的“登录”按钮；登录后自动继续。登录命令在沙箱外运行（它要打开浏览器、写 agent 自己的凭据）。

## 用量和额度

每一轮结束后，agent-hub 记下 agent 经 ACP 报告的用量：本轮的 token 数（输入、输出、推理、缓存读写）、会话累计费用、上下文占用和模型。数据都来自 agent 自己；agent 没有报告的项记为未知，不估算。

```bash
agent-hub usage                 # 按 agent 汇总，以及各账号的额度窗口
agent-hub usage --by task       # 按任务（只涉及一个任务的轮次归到那个任务）
agent-hub usage --by account    # 按账号
agent-hub usage --runs          # 最近几轮的明细；--days 7 只看最近 7 天
```

看板的 agent 卡片显示每个 agent 的用量和费用，“额度”一栏显示每个账号的额度窗口（例如 Claude 的 5 小时、7 天窗口）的占用和重置时间。

**额度**：agent 报告的额度信息（Claude Code 的 `_claude/rateLimit`，或公共的 `agent-hub/rateLimit`，见“接入 agent”）按账号保存。同一个账号的多个实例共用一份额度：任何一个实例报告某个窗口已用完，这个账号的所有实例都等到重置时间再启动，只通知一次；额度记在黑板上，重启守护进程也一样。agent 没有报告额度时显示“未知”，只在它真的因为额度结束一轮后才等待。

**账号**：agent 报告的账号信息只保存一个不可逆的标识（用来判断哪些实例共用额度）和套餐名，不保存邮箱。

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
4. 守护进程先领取一个版本，再启动 reviewer。每次验收运行有自己的目录 `.worktrees/reviewers/<reviewer>/S<提交>/R<运行>/`：`work/` 是快照的副本（测试在这里跑），`output/` 放证据。有沙箱的 reviewer 只能写这个目录；所有 reviewer 的黑板工具都只允许对绑定的这个版本提交结果。实际运行的检查要把原始输出保存到 `output/`，否则 `pass` / `reject` 会被拒绝（`criteria_unclear` 除外）；reviewer 的索引会记下这些证据文件。
5. 主 agent 合并时要指定 `submission_id`：必须是任务最新的、已通过验收的版本，合并的是它确切的 SHA；worker 开着新的开发轮次时不能合并。

要求或验收标准被修改后，任务的要求版本会加一；按旧要求验收的结果只留档，不能用来确认新要求。代码快照最多保留 50 份，超出时删除最旧且不受保护的（排队、验收中、已通过未合并的受保护），被删的可以按 SHA 重新生成。worker 和 reviewer 的逐次索引在 `.agent-hub/history/` 下。

## agent 安全配置

所有 agent 都运行在 agent-hub 统一提供的沙箱里，规则对每种 agent 都一样。沙箱用开源的 [srt（Anthropic Sandbox Runtime）](https://github.com/anthropic-experimental/sandbox-runtime)包住**整个 agent 进程**（它的编辑工具、命令和所有子进程）：Linux / WSL2 上用 bubblewrap，macOS 上用 sandbox-exec，网络经 srt 的代理按域名放行。原生 Windows 不支持，请用 WSL2。

**写入**（按角色，和以前一样）：
- 执行 agent 只能写自己的目录 `.worktrees/agents/<名字>/`（任务工作区在里面）
- 主 agent 对项目只读
- 验收 agent 只能写本次验收运行的目录（`work/` 副本和 `output/`），配置按每次运行单独生成
- 所有角色还可以写：本实例的临时目录、agent 自己的配置和登录目录（例如 Claude Code 的 `~/.claude`；接入时可以用 `--home` 补充）、启动器的缓存（npx 的 `~/.npm` 等）
- 项目的 `.git` 和 `.agent-hub/` 一律不可写

**读取**：`~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.config/gh`、`~/.netrc`、项目里的 `.env` 等不可读；**其他 agent 的登录文件**也不可读（例如 Codex 实例读不到 Claude Code 的登录信息）。

**网络**：默认全部禁止，只放行你为这个实例选择的域名：

```bash
agent-hub network dev                       # 查看放行的域名，以及这个 agent 的建议域名
agent-hub network dev add api.anthropic.com # 放行；add suggested 放行全部建议域名
agent-hub network dev remove api.anthropic.com
```

接入时也可以直接指定：`add-agent ... --domains api.anthropic.com`（或 `--domains suggested`）。增加和移除都会**立即同步**到正在运行的实例：下一个连接就按新的列表判断，不用重启。移除后，已经建立的长连接不会被中断，新的连接会被拒绝。所有实例共用的域名（例如 PyPI）写在 `policy.json` 的 `network_allowed_domains`，改完运行 `agent-hub policy apply`。建议域名只是给你的选项：目前只有 Claude Code 的（`api.anthropic.com`）经过实测，其他 agent 的建议请按它的文档确认。

**授权请求**：沙箱就是边界，所以 agent 在沙箱里请求授权的操作一律允许。用 `--no-sandbox` 接入的实例没有沙箱，授权请求一律拒绝（agent-hub 无法限制它的文件和网络访问，只在 agent 不能在沙箱里运行时使用）。

**agent-hub 的 MCP 服务在沙箱外**：它要写黑板、代办 git。每一轮运行器在 127.0.0.1 上开一个只给这一轮用的转发口（随机端口和令牌），沙箱里的 agent 启动的是一个转发程序，经 srt 的代理连回来。

**需要安装**：srt（`npm install -g @anthropic-ai/sandbox-runtime@0.0.83`，需要 Node.js；也可以用 `AGENT_HUB_SRT` 指定命令），Linux 上还要 `bubblewrap`、`socat`、`ripgrep`。`agent-hub doctor` 会检查这些，并提示没有放行任何域名的实例。沙箱启动失败时直接拒绝运行，而不是无保护地运行。Ubuntu 24.04 等默认限制非特权用户命名空间的系统上，bubblewrap 可能需要放开这个限制（见 srt 的说明）。

**git 由 agent-hub 代办**：沙箱里 `.git` 是只读的，agent 不能自己 commit。MCP 服务运行在沙箱外，负责：
- 执行 agent：`prepare_workspace`（建工作区 `.worktrees/agents/<名字>/task-<id>`）、`commit_work`、`sync_workspace`（同步主分支）；`submit_task` 会自动提交、导出快照并发布固定版本
- 主 agent：`merge_task(task_id, submission_id)` 把通过验收的版本按确切 SHA 合并到主分支并清理工作区。有冲突时自动撤销合并，把任务退回执行 agent（不计入打回次数）

取消目标后，其尚未合并的任务会从待合并队列移除，直接调用合并工具也会被拒绝。合并时数据库只在开始和结束时各用一次短事务，Git 合并在事务外执行：其他任务的写入不受影响；合并进行中，这个任务的取消、修改、重开开发轮次等操作会被拒绝（合并结束后再试），同一个仓库一次只合并一个。执行合并的进程中断时，下一次合并之前和守护进程启动时按 Git 的实际状态收尾：已经进入主分支的补记为已合并，没有进入的释放、可以重试，合并做了一半的先撤销。已进入主分支的代码不会因为取消而回滚。

提交轮次独立递增，合并冲突退回或清零打回次数不会重置提交轮次。产出和验收记录按唯一提交 ID 关联。验收结果必须按原顺序填写标准原文；标准不同、遗漏或用其他标准重复填充都会被拒绝。

升级时，黑板会自动增加提交关联字段。旧轮次能够唯一定位提交的记录会自动关联；有歧义的记录在看板和命令行中单独显示为未关联的历史记录。

**调整策略**：编辑 `.agent-hub/policy.json`：

```json
{
  "sandbox": true,
  "network_allowed_domains": ["pypi.org", "files.pythonhosted.org"],
  "read_deny": ["~/private"]
}
```

然后运行 `agent-hub policy apply`：共用的放行域名立即同步到运行中的实例，其他修改从下一轮起生效。`"sandbox": false` 会让所有实例无沙箱运行，只在排查问题时使用。

从旧版本升级：以前的沙箱是 Claude Code 自带的，只限制它执行的命令，agent 本身访问模型服务不受限制；现在整个进程受限。升级时，已有的 Claude Code 实例会自动放行 `api.anthropic.com`，保持能用；`policy.json` 里旧的 `roles` 规则（Claude Code 的工具权限）不再使用。以前用 `--allow-unsandboxed` 接入的实例仍然无沙箱运行，重新 `add-agent`（不加 `--no-sandbox`）就会改为在沙箱里运行。已有任务工作区在下一次 `prepare_workspace` 时迁入其执行 agent 的目录；改派任务时也会迁移对应的工作区。修改 worker 类型以黑板记录为准，重新接入或启动新一轮不会覆盖看板、`set-types` 保存的类型。

**注意事项**：
- srt 要直接运行（`srt` 命令或 `AGENT_HUB_SRT`），不能经 `npx` 运行：npx 不会把控制通道交给 srt，域名就无法在运行中同步
- Linux 上沙箱的写入路径只接受确切路径（不支持通配符）；`--home` 补充的目录要先存在
- 执行 agent 能写自己工作区里 worktree 的 `.git` 指针文件。agent-hub 每次在工作区执行 git 前都会按主仓库的登记信息核对它：内容被改就恢复（结果里会返回 `repaired_gitfiles`），被换成目录或符号链接就拒绝执行
- 已知问题：Claude Code 的登录令牌过期时，在沙箱里没能自动刷新（在沙箱外运行一次 `claude` 刷新后恢复）；#30 第 4 步（登录）会处理

## 引导配置和 agent 管理

项目还没有接入 agent 时，打开看板（`agent-hub up --web`，或在 Windows 上双击 agent-hub）会直接进入引导界面：

1. **环境检查**：`doctor` 的结果，缺什么给出安装说明（Python、Git、沙箱依赖等，不包括任何特定 agent）。
2. **选择 agent，安排角色**：列出本机扫描到的 agent（是否已安装、能否在沙箱里运行，可以实际启动检查）；按角色接入实例：主 agent（可以有多个，各自分管一些分类）、执行 agent（任务类型）、验收 agent。同一种 agent 可以开多个实例，不同角色可以用不同的 agent；清单里没有的 agent 填 ACP 启动命令。
3. **放行域名**：agent 在沙箱里只能连接放行的域名。点选建议的域名或自己填，增删立即同步给运行中的 agent。
4. **登录**：逐个检查登录状态，用 agent 自己给出的方式登录，或把 API key 存进系统钥匙串（只经过本机的请求，不写进配置文件、日志，也不返回给页面）。
5. **完成**：守护进程没有在运行时在后台启动它（启动失败会说明原因，日志在 `.agent-hub/logs/daemon.log`）。

之后随时可以点看板顶栏的 **Agent 管理**：增删实例、修改任务类型和分管分类、改放行域名、重新登录。守护进程会**自动跟上**这里的增删，不用重启（`agent-hub up` 不指定名字时托管全部实例并跟随配置；指定了名字的只托管那几个）。

移除实例时，它正在进行的工作（执行中、已提交、验收中）要先完成或取消；还没开始的任务退回类型池，它负责的目标交给通用主 agent，历史记录保留。命令行：`agent-hub remove-agent <名字>`。

`agent-hub setup` 在终端里走同样的步骤（还没初始化的目录会先初始化），后端和看板共用同一套函数。用命令行接入过 agent 的项目不会再进入引导。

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
- **Agent 管理**（顶栏）：增删 agent、改角色和任务类型、放行域名、登录（见“引导配置和 agent 管理”）。

页面每 2 秒自动同步一次，不用手动刷新。

**安全说明**：看板没有登录功能，所以默认只允许本机访问（监听 127.0.0.1，并校验 Host 头和写请求的专用请求头）。确实要让其他机器访问，需要加 `--allow-remote`，这样任何能访问这个地址的人都能审批和取消任务。

## 人用的命令

| 命令 | 作用 |
|---|---|
| `agent-hub start <名字> [--print] [--prompt …]` | 在前台运行实例的一轮（验收 agent 进入前台验收循环）；`--print` 只打印命令 |
| `agent-hub policy show` / `apply` | 查看安全策略 / 按策略更新各实例的沙箱配置（共用域名立即生效） |
| `agent-hub network <名字> [add/remove 域名…]` | 查看、增加、移除实例在沙箱里放行的域名（运行中的实例立即同步） |
| `agent-hub web [--port 8780]` | 启动网页看板 |
| `agent-hub status [--all]` | 需要你处理的事项、新留言（看过即标为已读，`--all` 连已读一起显示）、agent 状态、进度 |
| `agent-hub set-types worker backend,frontend,docs` | 修改执行 agent 的任务类型，或主 agent 分管的分类（`-` 表示通用），立即生效，不用重启 |
| `agent-hub goal new/list/show/approve/reject/accept/reopen/cancel` | 目标管理与审批（`goal new -c <分类>` 指定分类） |
| `agent-hub goal assign 3 --to fe-lead` / `--category frontend` | 改派目标：指定负责的主 agent，或改分类后按规则重新分派 |
| `agent-hub task list/show/cancel` | 查看任务详情（含提交、产出、逐条验收结果） |
| `agent-hub doctor [--check]` | 按实例检查平台、实际启动命令和依赖；`--check` 按各自的 ACP 命令确认登录 |
| `agent-hub agents` | 已接入的 agent（含每个 agent 用的是哪种 ACP agent） |
| `agent-hub agents scan [--all] [--check]` | 列出本机可接入的 ACP agent（见下文“接入 agent”） |
| `agent-hub msg "..." --task 3` / `--to worker` | 给 agent 留言 |
| `agent-hub login [名字] [--all] [--method ID] [--api-key ENV]` | 登录状态；按 agent 给出的方式登录；API key 存进系统钥匙串 |
| `agent-hub usage [--by agent/task/account] [--days N] [--runs]` | 用量和费用，以及各账号的额度窗口 |
| `agent-hub events [-f]` | 事件流水 |
| `agent-hub add-agent be-2 --role worker --types backend --agent <ID>` | 接入一个 agent 实例并指定角色；必须用 `--agent` 或 `--command` 指定用哪个 agent（没有默认值） |
| `agent-hub remove-agent be-2` | 移除一个实例（进行中的工作要先完成或取消；运行中的守护进程自动停止托管） |
| `agent-hub setup` | 引导配置：环境检查、选择 agent 和角色、放行域名、登录（和看板的引导界面相同） |

## 接入 agent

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

- **启动方式**：原生支持 ACP 的 agent，本机已安装时直接用本机命令，没装时用清单里锁定版本的 `npx` / `uvx` 包；只有二进制下载的 agent，需要先自行安装（agent-hub 不替你下载执行文件）。需要特殊处理的 agent 由它的适配器决定启动方式（例如 Claude Code 经 agent-hub 锁定版本的官方 ACP 适配器运行）。启动方式记在 `.agent-hub/launch/<名字>.json`。
- **沙箱**：所有 agent 默认在 agent-hub 的沙箱里运行（见“agent 安全配置”）。接入后用 `agent-hub network <名字>` 放行它的模型服务域名。只有不能在沙箱里运行的 agent 才用 `--no-sandbox`，`agent-hub agents` 会标出“无沙箱”，`agent-hub up` 启动时也会提醒并给你留言。
- 所有 agent 都可以用 `up` 托管或用 `start` 在前台运行。某个 agent 专属的配置（会话扩展、权限模式等）只由它的适配器提供，不会传给其他 agent。
- 同名实例再次 `add-agent` 会改为新的配置；改用另一种 agent 时，原来那种 agent 专属的文件会被清理。

### 接入清单里没有的 agent

没有列入 ACP 清单的 agent 可以直接指定 ACP 启动命令，无需联网或修改清单：

```bash
agent-hub add-agent be-2 --role worker --types backend --agent my-agent --command 'my-agent --acp' --domains api.example.com --home ~/.my-agent
```

`--command` 也接受 JSON 字符串数组，适合包含空格和反斜杠的 Windows 路径。`--agent` 在这里只是给这种 agent 起的 ID；ID 对应某个适配器时（例如 `claude-acp`），会用那个适配器，可以借此换掉它的启动命令。

启动配置可增加 `session_meta`、`require_mode`、`rate_limit_meta_key`，分别指定会话扩展、必需的 ACP 权限模式和额度信息在 `_meta` 里的键。agent 没有声明所要求的权限模式时，本轮不会发送任务。启动配置里的 `allowed_domains` 是放行的域名，`home_paths` 是补充的可写目录，`sandbox: false` 表示无沙箱运行。

**额度信息**：agent 可以在 `usage_update` 的 `_meta["agent-hub/rateLimit"]` 里报告额度，值为 `{"status":"rejected","resetsAt":<Unix秒>}`，也支持 `retryAfter` 秒；带 `windows`（列表，或 `{名字: {utilization, resetsAt, status}}`）时按窗口显示占用；结构化错误支持 `errorKind: "rate_limit"`、`rateLimit`，以及 429 错误码。用其他键报告的 agent，用 `rate_limit_meta_key` 指定。只在输出文字里给出额度的 agent，由它的适配器识别。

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
| `AGENT_HUB_ACP_REGISTRY` | ACP 官方清单 | 另一个清单地址或本地文件（离线环境、测试用） |
| `AGENT_HUB_SRT` | PATH 上的 `srt` | 沙箱 srt 的启动命令（支持 JSON 数组） |
| `AGENT_HUB_CLAUDE` | `claude` | Claude Code 适配器使用的 `claude` 可执行文件 |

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
  permissions.py 安全策略（policy.json）
  sandbox.py     统一沙箱：按角色生成 srt 配置；沙箱启动器（运行中同步放行的域名）
  mcp_bridge.py  沙箱里的 MCP 转发程序（经 srt 的代理连到沙箱外的 MCP 服务）
  runtime.py     运行一个实例：按启动配置和适配器生成 ACP 运行命令（守护进程、start、doctor 共用）
  adapters/      agent 适配器：通用适配器，以及需要额外步骤的 agent（目前是 Claude Code）
  supervisor.py  守护进程：按需拉起 agent、续跑、失败重启、记录进程状态；reviewer 先领取再启动
  merging.py     按固定版本合并：短事务登记和收尾，Git 合并在事务外执行，中断后恢复
  auth.py        登录：登录状态、agent 自己的登录方式、终端登录、API key 存进系统钥匙串
  onboarding.py  引导配置和 agent 管理：接入、移除、放行域名、API key、环境检查（看板和 setup 共用）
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
