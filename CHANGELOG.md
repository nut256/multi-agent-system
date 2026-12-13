# 更新日志

## v0.4.0（2026-12-13）

这一版解决 Ubuntu 首次安装测试（#42）里遇到的问题：接入 agent 时自动安装并验证 ACP 适配器，不再依赖运行时的 `npx` 下载；第三方账号改为用户自己登录；`agent-hub up --web` 启动后自动打开看板，重复启动复用同一项目正在运行的看板。

### 升级说明

- 升级前先 `agent-hub down` 停止守护进程。
- **`agent-hub login --method` 已移除，看板不再代为登录**。在运行 agent-hub 的机器上自己登录第三方账号（Claude Code 运行 `claude auth login`，Codex 运行 `codex login`），再用 `agent-hub login <名字>` 或看板的“重新检查”确认。API key 仍可用 `agent-hub login <名字> --api-key <变量名>` 存进系统钥匙串。
- 以前用 `npx` 接入的实例照旧按 `npx` 启动。想改用本地适配器，用同名、同角色重新接入一次即可（`agent-hub add-agent <名字> --role <角色> --agent <ID>`，或在看板的 Agent 管理里接入）。
- 本地适配器安装在 `~/.local/share/agent-hub/adapters`，相同版本跨项目、跨实例共用。首次接入需要访问 npm，Claude Code 的适配器解包后约 380 MiB。
- `agent-hub up --web` 现在会打开浏览器；服务器或 SSH 会话里加 `--no-browser`。Windows 快捷方式仍由宿主机打开浏览器。

### 变化

- **接入时自动安装并验证 ACP 适配器**（#48）：
  - 看板、`setup` 和 `add-agent` 接入清单里需要 npm 适配器的 agent 时，按锁定的精确版本安装到用户目录，显示下载和解包进度；先装在临时目录，ACP 握手（`initialize`）通过才保存实例，未登录也能完成握手。失败可以重试，原有实例配置不变。
  - 已缓存的版本握手失败时（例如内部依赖损坏）自动重新安装，新版本验证通过才替换缓存。
  - `uvx` 分发的 agent 用 uv 自己的缓存，接入时同样验证握手；原生 agent 和自定义命令保持原来的启动方式。
  - `agents scan` 和看板的“检查能否启动”在本机已有同版本适配器时用本地入口，和接入后保存的命令一致，离线时不会误报启动失败。
- **第三方账号由用户自行登录**（#48）：`agent-hub login` 和看板显示登录状态和登录命令（看板可复制），完成后重新检查。移除代登录的接口和终端窗口，保留 API key 存进系统钥匙串和登录状态探测。
- **启动看板时打开浏览器**（#47）：`agent-hub up --web` 打印实际地址并打开默认浏览器，支持 `--port 0` 和 `--no-browser`；没有图形桌面或打不开时给出地址。
  - 同一项目的看板已在运行时，重复执行直接打开它，沿用原有托管配置；守护进程单独运行（没开看板）时提示先 `agent-hub down`，不会打开随即失效的页面。
  - 看板暂时没有响应时提示稍后重试，不建议停止守护进程。
  - 端口被占用时提示可用 `--port 0`。

### 修复

- 新启动 `agent-hub up --web` 时崩溃（`NameError: show_dashboard`），由 #47 评审修复引入，合并前的安装回归测试发现（#49）。
- Windows 安装包里的 `README.txt` 改为现在的说法：agent 运行在 agent-hub 的沙箱（srt）里，原生 Windows 上没有，所以在 WSL2 里运行（以前写的是 Claude Code 自带的沙箱）（#46）。

### 发布前验证

在 Linux 上从 `main` 构建 wheel，装进全新的虚拟环境，家目录独立、环境变量清空，用真实的 npm 和 srt 0.0.83 验证：

- 安装包包含新模块和看板页面；`init`、`doctor`、`agents scan` 正常。
- 接入 Claude Code：从 npm 真实下载 `@agentclientprotocol/claude-agent-acp`（约 34 秒），握手通过，保存的启动命令指向本地适配器；第二个实例约 1 秒接入，不重复下载。
- 删掉适配器的一个内部依赖后再接入：自动重新安装并恢复，没有留下临时目录。
- 已有本地适配器时，`agents scan` 和 `--check` 都用本地入口。
- 未登录时 `login` 和 `doctor --check` 显示“未登录”和 `claude auth login`；看板的登录步骤显示登录命令和复制按钮，浏览器控制台没有错误。
- `up --web --port 0` 打印地址、打开一次浏览器、看板返回 200；运行中重复 `up --web`、加 `--no-browser`、没有图形桌面、不带 `--web` 四种情况都正确；守护进程单独运行时 `up --web` 给出提示且不打开浏览器；端口被占用时提示 `--port 0`；`down` 后端口记录删除。

没有验证：在看板里实际登录、在沙箱里运行完整的协作流程（沿用 v0.3.0 的验证）、Codex 的适配器下载、Windows 和 WSL 上的安装和快捷方式。已知：未登录的 Claude Code 实例，`agents scan --check` 仍显示“可以使用”（它按能否新建会话判断），和 `login` 的结果不一致。

## v0.3.0（2026-12-12）

这一版让 agent-hub 不再绑定任何 agent（#30）：所有 agent 都经 ACP 运行，差异只放在适配器里；所有 agent 都运行在 agent-hub 提供的统一沙箱（srt）里，网络默认禁止、按实例放行域名；新增用量和额度、登录（含系统钥匙串保存 API key），以及看板里的引导界面和 agent 管理。

### 升级说明

- 升级前先 `agent-hub down` 停止守护进程，并备份项目和 `.agent-hub/` 目录。
- 黑板会自动迁移（新增用量、额度、合并操作等表，实例增加 `instance_id`），旧数据保留。没有启动配置的旧实例会补写一份 Claude Code 配置；以前在 Claude Code 自带沙箱里运行的实例自动放行 `api.anthropic.com`。
- 在沙箱里运行需要 srt（`npm install -g @anthropic-ai/sandbox-runtime@0.0.83`）以及 bubblewrap、socat、ripgrep；`agent-hub doctor` 会检查。WSL 安装脚本会装好这些依赖。原生 Windows 上没有沙箱，请在 WSL2 里运行。
- `--allow-unsandboxed` 改名为 `--no-sandbox`；`policy.json` 里旧的 `roles` 不再使用。
- 新依赖：Python 包 `keyring`（保存 API key）。

### 修复（上线审查 #42）

- 原生 Windows 上创建任务工作区失败：核对 worktree 的 `.git` 指针时按路径比较，Git for Windows 写的正斜杠、盘符大小写、相对路径（`worktree.useRelativePaths`，两个方向）都不再被当成被改；确需恢复时在原文件上改写（Windows 上 `.git` 是隐藏文件）（#43）。
- `agent-hub start` 先检查平台和启动条件再生成命令；`--print` 只预览，不建临时目录、不写沙箱配置。原生 Windows 上实例临时目录放在系统临时目录，沙箱启动器直接说明没有沙箱（#43）。
- 结束进程树（#44）：Windows 上检查 `taskkill` 的结果（受限环境里它会立即失败）；结束不了时退回只结束直接子进程，等待都有上限，不再卡住；整棵树是否结束无法确认时如实报告。
  - 守护进程逐个实例清理，一个实例失败不影响其他实例；结束不了的进程在黑板上保留 pid 和失败状态，并通知人。
  - 运行超时后旧进程仍存活时，不收尾、不启动新一轮；关闭时不撤销验收领取；重启（包括连续多次）时上一次留下的进程还活着，这个实例在它退出前不调度。
  - `agent-hub down` 等待超时时报告 pid 并以非零状态退出，不再提示“已停止”。
- Windows CI 加跑工作区、提交队列、合并和 `.git` 指针的测试。
- agent 不再继承 `PYTHONSAFEPATH=1`：这个变量只是给沙箱外的 agent-hub 进程用的（#35 F01，它们都以 `-P` 启动），以前会经沙箱启动器传给 agent，agent 在项目里运行 `python -m pytest` 时找不到当前目录下的模块。启动配置里明确设置的保留。（发布前真机验证发现）

### 发布前验证

在 Linux 上用真实的 srt 0.0.83 和真实的 Claude Code（三个实例分别担任主 agent、执行 agent、验收 agent）验证：

- 真实沙箱测试 `test_real_sandbox_enforces_write_boundaries_and_relays_mcp` 实际运行并通过（沙箱测试 26 项全部通过）。
- 运行中增删放行域名：沙箱里的进程每秒访问一次 example.com，放行后下一次请求即返回 200，移除后立即被拒，不用重启。
- 完整流程跑通三个目标：主 agent 拆分 → 人审批 → 执行 agent 开发提交 → 验收 agent 验收 → 主 agent 按已审版本合并 → 人确认交付。其中一个目标经历了“验收标准无法检查 → 升级 → 主 agent 修改标准 → 第二轮提交 → 通过 → 合并”。15 轮全部在沙箱里运行，合并提交的第二个父提交就是验收通过的版本。
- 执行 agent 运行中停止守护进程：`down` 约 1 秒返回，没有遗留进程；重启后验收 agent 接着领取排队中的提交，流程继续。
- 用量按 agent 记录 token 和费用，三个实例正确归到同一个 Claude Pro 账号，并记下 5 小时和 7 天窗口。
- Windows 启动器在 WSL 里执行的命令（`init`、环境检查脚本、`up --web --port`、`down`）在 Linux 上按同样方式运行正常，新项目打开看板直接进入引导。

没有验证：两种不同 agent 混合协作（本机只有 Claude Code）、在看板里实际登录和把 key 存进系统钥匙串、额度用完后的等待和恢复、Windows 本机上的安装和启动。

### 变化

- **引导界面和 agent 管理**（#30 第 5 步）：
  - 项目还没有接入 agent 时，看板直接进入引导：环境检查 → 选择本机的 agent 并按角色接入 → 放行模型域名 → 登录 → 完成（守护进程没在运行时在后台启动，启动失败说明原因）。引导中途刷新页面会继续引导；用命令行配置过的项目不会进入引导。
  - 看板顶栏新增“Agent 管理”：增删实例、修改任务类型和分管分类、增删放行域名、登录或把 API key 存进系统钥匙串（key 只经过本机请求，不写进配置、日志，也不返回给页面）。
  - `agent-hub setup`：终端里走同样的步骤，给没有浏览器的环境用；`agent-hub remove-agent`：移除实例。看板、`setup` 和原有命令共用 `onboarding.py` 里的同一套函数（`add-agent`、`network`、`login --api-key`、`doctor` 都改为调用它）。
  - 守护进程（不指定名字时）跟随配置增减托管的实例：新接入的下一次检查就托管（无法启动的标为已暂停并通知），移除的停止托管，不用重启。
  - 移除实例：正在进行的工作（执行中、已提交、验收中）要先完成或取消；还没开始的任务退回类型池，负责的目标交给通用主 agent，历史记录保留；名字可以重新使用。
  - 放行域名校验格式；同一种 agent 重新接入时保留已存进钥匙串的 key。看板的登录检查不再占用看板的锁，检查期间其他页面照常刷新。
- **登录**（#30 第 4 步）：
  - `agent-hub login`：查看登录状态（优先用 ACP 的 `auth/status`，只显示账号名；不支持时按能否新建会话判断），按 agent 在 initialize 里给出的方式登录：agent 类型调用 `authenticate`；terminal 类型（声明了 `auth.terminal` 能力后 agent 才会给出）在终端里运行 agent 的启动命令加上方法的参数和环境变量；完成后自动重新检查。
  - API key：`--api-key` 存进系统钥匙串（`keyring`，新依赖），启动配置只记变量名；每一轮由运行器在沙箱外读出来交给 agent，不经过命令行参数、日志或配置文件；钥匙串里没有时这一轮记为“等待登录”。钥匙串不可用时报错，不退回明文。
  - 看板 agent 栏新增“登录”（等待登录时醒目显示）：选择登录方式，终端登录在新的终端窗口里运行 `agent-hub login`（WSL、macOS、Linux 桌面），由它自己读钥匙串，key 不出现在任何命令行参数里；打不开时给出命令。
  - 守护进程每轮启动前重读启动配置，运行中保存的 key 下一轮生效；配置了的 key 缺失时诊断显示未登录，和实际运行一致。
  - `doctor --check` 显示登录状态和账号名；等待登录的通知改为提示 `agent-hub login <名字>`。
  - 运行器接收标准的 `auth/status_update` 通知（账号标识）；`auth/status` 等不稳定的 ACP 方法显式打开。
  - 已用真实的 Claude Code 验证：状态“已登录（Claude Pro）”，列出“Claude 订阅”“Anthropic Console”两种终端登录方式。
- **用量和额度**（#30 第 3 步）：
  - ACP 运行器每轮结束时写出结构化结果（结束原因、退出码、本轮 token、会话费用、上下文占用、模型、额度信息、账号标识），守护进程记进黑板（新表 `usage_records`、`quotas`）；前台 `start` 和前台验收也记录。
  - `agent-hub usage`：按 agent / 任务 / 账号汇总 token 和费用（按币种分开，未报告的不估算），列出最近几轮明细和各账号的额度窗口；看板的 agent 卡片显示用量，新增“额度”一栏。
  - 额度按账号保存，同一账号的实例共用：任何实例报告某个窗口已用完，这个账号的所有实例都等到重置时间再启动，只通知一次；重启守护进程后仍然有效。适配器把各 agent 的额度格式整理成统一的窗口（Claude Code 的 `unifiedWindows`；公共格式 `agent-hub/rateLimit` 的 `windows`）。
  - 账号只保存不可逆的标识和套餐名，不保存邮箱。
  - 已用真实的 Claude Code 验证：token、费用（USD）、模型、5 小时和 7 天窗口的占用都能记下。
- **运行可靠性**（#35 F02–F06）：
  - 运行中修改放行域名：沙箱启动器每次都比较配置内容，不再按修改时间判断，启动期间或同一秒内的修改不会漏掉；控制通道失效时写进日志（F02）。
  - reviewer 心跳超时：按验收运行回收，提交重新排队、旧凭证失效，别的 reviewer 可以领取；记录的进程还在运行时不回收，避免重复派发（F03）。
  - 正常退出不等于处理完了：还没开始的指派任务、待拆分的目标、待合并和待指派的任务等只能由这个 agent 推进的事项还在时，有限续跑，仍没有进展就停下并通知人；等人决定的事项不续跑（F04）。
  - 角色提示词不再写死旧的“每条命令独立网络空间”“不能联网”等规则；每一轮的提示词附上按实际配置生成的运行环境（可写目录、放行的域名、是否在沙箱里）（F05）。
  - 合并不再全程持有数据库写锁：短事务登记合并操作（新表 `merge_ops`）→ 事务外执行 Git → 短事务收尾。合并期间这个任务的取消、修改、重开开发轮次等被拒绝，其他任务照常写入；同一仓库一次一个合并，后来的会等待；进程中断后按 Git 实际状态恢复；恢复者先原子地领取恢复权再碰 Git，过期的恢复快照不会撤销新开始的合并（F06）。
- **安全修复：沙箱外的进程不再从 agent 可写的目录导入模块**（#35 F01）。ACP 运行器、沙箱启动器和 MCP 服务在沙箱外运行，工作目录却是 agent 可写的目录（执行 agent 的工作区、验收运行目录）；`python -m` 默认把当前目录排在模块搜索路径最前面，agent 在里面放一个同名的 `agent_hub` 包，下一轮就会在沙箱外执行。现在这些进程都用 `python -P`（并设置 `PYTHONSAFEPATH=1`）启动，继承的 `PYTHONPATH` 只保留绝对路径（相对路径和空项会按工作目录解析、绕过 `-P`，一并清理）；旧项目里 MCP 配置没有 `-P` 的，转发口启动 MCP 服务时自动补上。新增回归测试：在工作区和验收运行目录里放同名包，运行一轮后确认没有被加载。
- **统一沙箱**（#30 第 2 步）：所有 agent 都运行在 agent-hub 提供的沙箱里，规则对每种 agent 都一样。
  - 用开源的 srt（Anthropic Sandbox Runtime，锁定 0.0.83）包住整个 agent 进程：Linux / WSL2 上是 bubblewrap，macOS 上是 sandbox-exec。不再使用 Claude Code 自带的沙箱和权限规则（Claude Code 的 settings 生成已删除）。
  - 写入边界按角色不变（执行 agent 只写自己的工作区、主 agent 只读、验收 agent 只写本次运行目录），另外可写临时目录、agent 自己的配置和登录目录、启动器缓存；`.git` 和 `.agent-hub/` 不可写。`~/.ssh` 等和**其他 agent 的登录文件**不可读。
  - 网络默认全部禁止，只放行用户为每个实例选择的域名：`add-agent --domains`、新命令 `agent-hub network <名字> [add/remove]`；`suggested` 展开为建议域名（只是选项，不会自动放行）。增删经 srt 的控制通道**立即同步**到运行中的实例，下一个连接就按新列表判断，不用重启；`policy apply` 同步共用域名。
  - agent-hub 的 MCP 服务留在沙箱外：每一轮在 127.0.0.1 上开一个随机端口和令牌的转发口，沙箱里的 agent 启动转发程序 `mcp_bridge`，经 srt 的代理连回来。
  - 沙箱里的授权请求一律允许（沙箱是边界）；`--no-sandbox`（原 `--allow-unsandboxed`）接入的实例无沙箱运行，授权请求一律拒绝。
  - `doctor` 检查 srt、bubblewrap、socat、ripgrep，并提示没有放行任何域名的实例；WSL 安装脚本安装这些依赖和 srt。
  - `policy.json` 简化为 `sandbox`、`network_allowed_domains`、`read_deny`；旧的 `roles`（Claude Code 的工具权限）不再使用。
  - 升级：已有的 Claude Code 实例自动放行 `api.anthropic.com`，保持能用。以前用 `--allow-unsandboxed` 接入的实例仍然无沙箱，重新接入即可改为沙箱运行。
  - 已在本机真实的 srt 里验证：工作区可写，项目根目录、`.agent-hub/`、`.git` 不可写，MCP 经转发口可用，运行中移除域名后新连接被拒绝；Claude Code 只放行 `api.anthropic.com` 即可在沙箱里调用模型。
- **核心不再绑定任何 agent**（#30 第 1 步）：
  - 每个实例都必须有明确的启动配置（`.agent-hub/launch/<名字>.json`），去掉“没有配置就是 Claude Code”的默认值；`init` 只建黑板，不再生成任何 agent，`add-agent` 必须用 `--agent` 或 `--command` 指定 agent。
  - agent 之间的差异移到适配器（`src/agent_hub/adapters/`）：通用适配器适用于大多数 agent；Claude Code 的锁定版本适配器、settings 文件、会话扩展、额度键和文字形式的额度提示都在它的适配器里。守护进程、前台 `start`、`doctor` 共用 `runtime.py` 的同一条路径。
  - 所有 agent 统一经 ACP 运行：删除 `AGENT_HUB_LAUNCHER`（直接运行 `claude -p`）和交互式启动 Claude Code；`AGENT_HUB_ACP_AGENT` 不再使用。`start` 对所有 agent 都是在前台运行一轮，验收 agent 进入前台验收循环。
  - `doctor` 只检查项目里实际接入的 agent：每个实例的启动命令，以及它的适配器声明的条件（例如 Node.js 版本）；没有接入 agent 时提示用 `agents scan --check` 查看。联网失败且没有缓存时，清单为空，不再内置 Claude Code。
  - 旧项目：第一次运行任何命令时，为没有启动配置的实例补写一份明确的 Claude Code 配置。
  - 修复 #29 测试中发现的两个问题：前台验收不再以交互方式启动 agent，不会因为新的进程组拿不到终端；未接入 agent 时 `doctor --check` 明确说明没有可检查的 agent。
  - 沙箱暂时仍是 Claude Code 自带的沙箱（由它的适配器生成配置），#30 第 2 步换成统一沙箱。
- **Claude Code 不再是必需的**：`agent-hub doctor` 按项目里实际配置的 agent 检查，有 Claude Code agent 时才要求 Claude Code、Node.js 22+ 和沙箱工具（bubblewrap、socat）；项目里的 agent 都不是 Claude Code 时不检查 Claude Code 的登录；还没有配置 agent 时只提醒。以前没装 Claude Code 时 `doctor` 总是失败，即使只用其他 agent（真机验证里用 DeepSeek Harness 时就是这样）。
- WSL 安装脚本里 Node.js 和 Claude Code 都可以跳过；README 说明只用其他 agent 时不需要 Claude 账号。

- `init --agent` 可为三个初始角色选择其他 ACP agent；`init` / `add-agent --command` 可离线接入自定义 ACP 命令。保留旧项目的 Claude 默认值，重复初始化不清除已保存的选择。
- 平台检查按实际启动实例的沙箱需求执行。纯 generic 项目不再继承 Claude 沙箱对原生 Windows 和 WSL1 的限制。
- `start` 支持 generic ACP agent 的前台单轮运行；reviewer 复用统一的领取和回收路径。generic 实例不生成 Claude 权限文件，`policy apply` 只处理 Claude 实例。
- `doctor` 检查实际命令（包括绝对路径和 uvx），`--check` 探测各实例自己的 ACP agent。Claude 直接 CLI 模式或自定义适配器不再无条件要求默认适配器的 Node.js 版本。
- 限额处理支持公共 ACP 扩展键、可配置的厂商通知键和结构化错误；Claude 文本解析只用于 Claude 实例，提示不再把其他 agent 称为 Claude。
- WSL 安装脚本的 Claude 沙箱依赖可以跳过。Windows CI 新增通用运行路径的回归测试。

## v0.2.0（2026-12-03）

这一版接入了其他 agent，并支持 Windows。守护进程改为通过 ACP 驱动 agent；可以扫描本机的 ACP agent 并选择接入；多个主 agent 可以按分类分管目标；Windows 上通过 WSL2 运行，有安装脚本和桌面快捷方式。发布页提供 Linux（Python 包）和 Windows（安装包）两种下载。

### 变化

- **守护进程改为通过 ACP（Agent Client Protocol）驱动 agent**（#14 第 1 步）：每一轮由 `agent_hub.acp_runner` 作为 ACP 客户端，经 Claude Code 的官方适配器 `@agentclientprotocol/claude-agent-acp`（版本锁定）运行，取代直接运行 `claude -p`。沙箱和权限白名单不变；会话固定在 `default` 权限模式、不允许跳过权限确认，需要授权的操作一律拒绝。超时先通过 ACP 取消本轮。用量上限从 ACP 的用量信息里识别。
- 新增环境变量 `AGENT_HUB_LAUNCHER`（`acp` / `claude`）和 `AGENT_HUB_ACP_AGENT`；设置 `AGENT_HUB_LAUNCHER=claude` 可退回原来的方式。
- 新增依赖：Python 包 `agent-client-protocol`；默认启动方式需要 Node.js（`npx`）。
- **本机扫描**（#14 第 2 步）：`agent-hub agents scan` 以 ACP 官方 agent 清单为候选，列出本机可接入的 agent 及其状态、启动方式、能否配置沙箱；`--check` 实际握手确认能否使用、是否已登录。`agent-hub add-agent --agent <ID>` 接入其他 ACP agent，每个 agent 的启动方式记在 `.agent-hub/launch/<名字>.json`。非 Claude Code 的 agent 没有 agent-hub 能配置的沙箱，接入时必须加 `--allow-unsandboxed`，接入后会持续提醒。
- **Windows 支持（WSL2）**（#13）：Claude Code 的沙箱只在 WSL2 里可用，agent-hub 和 agent 在 Windows 上运行在 WSL2 里。新增 `windows/install.ps1`（检查或安装 WSL2，在 WSL 里装好依赖、agent-hub 和 Claude Code，创建桌面快捷方式）和 `windows/agent-hub.ps1`（双击选择项目，在 WSL2 里启动守护进程和看板并打开浏览器；同一项目已在运行时直接打开，端口被占用时换端口；可停止）。项目可以放在 WSL 的 Linux 目录或 Windows 盘上（后者会提醒变慢）。
- 原生 Windows 和 WSL1 上 `agent-hub up` / `start` 明确拒绝并提示改用 WSL2；新增 `agent-hub doctor` 检查环境。
- 进程处理改为跨平台（`compat.py`）：存活检查不再使用 Windows 上会结束进程的 `os.kill(pid, 0)`；进程组、结束进程树、停止请求按平台实现；`agent-hub down` 改为写停止请求文件，不再依赖 POSIX 信号；启动命令先解析成完整路径（Windows 上的 `npx.cmd`）。
- 新增发布脚本 `scripts/build-release.sh`：从 tag 生成 Linux 的 wheel / sdist 和 Windows 安装包（`agent-hub-windows-v<版本>.zip`，带 `VERSION` 文件，`install.ps1` 据此在 WSL 里安装同一版本）。
- 新增 GitHub Actions：Linux 跑完整测试，Windows 跑跨平台模块测试和 PowerShell 脚本检查（5.1 和 7）。
- **多个主 agent 分管**（#15）：目标增加分类和负责的主 agent；主 agent 用 `--types` 配置分管的分类（不配置为通用主 agent）。新目标按分类交给分管的主 agent（同类选最空闲的），没有对应分类时交给通用主 agent。待办、留言、升级和合并只交给负责人，主 agent 只能修改自己负责的目标；新增 `transfer_goal` 工具、`agent-hub goal new -c` 和 `agent-hub goal assign`，看板可选分类和改派。`agent-hub init` / `add-agent` 会在黑板上登记（离线）agent，让还没启动的主 agent 也能被分派。
- 真机验证（DeepSeek Harness 以 generic 模式在 Ubuntu 上跑通完整流程）发现的问题：
  - 代码快照导出后去掉写权限：没有沙箱的 generic agent 以前可以改动快照。验收副本 `work/` 仍可写，清理和重新导出会先恢复权限。
  - 验收 agent 必须把实际运行的检查的原始输出存进 `output_dir`，否则 `pass` / `reject` 会被拒绝（`criteria_unclear` 不要求）；reviewer 索引新增 `evidence_files`。
  - Windows 安装脚本：没装 WSL 时 Windows 自带的 `wsl.exe` 入口仍然存在，改为用 `wsl --status` 判断；修复 Windows PowerShell 5.1 下 wsl 的报错被当成异常、安装脚本直接退出的问题，以及 wsl 提示乱码。
- agent 未登录或本轮进行中登录失效时，守护进程把它标为“等待登录”：不计入连续失败次数，只通知一次，每 5 分钟重试，登录后自动继续。

### 验证说明

- 发现 v0.1.0 发布前的实测把演示项目放在了 `/tmp/claude-<uid>/` 下，这个目录本身是 Claude Code 沙箱允许写入的临时目录，所以那次没有真正验证 worker 不能写项目根目录。这次的实测改在 `/var/tmp` 下进行。

## v0.1.0（2026-12-03）

第一个可发布版本：接入支持 MCP 的 agent（目前以 Claude Code 为主）后，按“主 agent 拆分 → 执行 agent 开发 → 验收 agent 验收 → 主 agent 合并”的流程协作，人只需要提交目标、审批拆分、确认交付。

### 功能

- **共享黑板**：目标、任务、要求、验收标准、提交、产出、验收记录、留言和事件都存在项目内的 SQLite（`.agent-hub/board.db`）。依赖未完成的任务自动阻塞；打回达到上限后升级给主 agent。
- **MCP 接入**：`agent-hub-mcp` 按角色（主 agent / 执行 agent / 验收 agent）暴露不同的工具，任何支持 stdio MCP 的 agent 都能接入。
- **提交队列和固定版本验收**（[方案](docs/submission-review-workflow.md)）：
  - 每次 `submit_task` 发布一个固定版本：完整 SHA、开发基线、`git archive` 导出的只读快照和提交清单，发布前不会被领取；支持 `request_id` 幂等重试。
  - 验收期间 worker 可以继续开发；还在排队的旧版本自动标记为已替代，正在验收的旧版本结论只留档并转给 worker。
  - 守护进程先领取再启动 reviewer，每次验收运行有独立目录和凭证，只能对绑定的版本提交结果；会话中断后版本自动退回队列，启动时自查并恢复中断的验收。
  - `merge_task(task_id, submission_id)` 按通过验收的确切 SHA 合并。
- **git 由 agent-hub 代办**：建工作区、提交、同步主分支、合并都在沙箱外完成；合并冲突自动撤销并退回执行 agent。
- **agent 安全配置**：沙箱（Linux 上用 bubblewrap，默认不能联网）+ 权限白名单（`dontAsk` 模式）。主 agent 只读，执行 agent 只能写自己的工作区，验收 agent 只能写本次验收运行的目录。策略在 `.agent-hub/policy.json` 中调整。
- **一键启动**：`agent-hub up` 守护进程有新待办才拉起 agent 处理一轮；没做完的续跑，异常退出按退避重启，连续失败暂停并通知人，遇到 Claude 用量上限等到重置时间再继续。
- **网页看板**：`agent-hub web`（或 `agent-hub up --web`）在一个页面里审批、看进度、看逐条验收证据、留言、管理 agent；默认只允许本机访问。
- **命令行**：`init`、`up` / `down` / `ps` / `queue` / `logs`、`status`、`goal`、`task`、`msg`、`events`、`policy`、`add-agent`、`set-types` 等。

### 升级说明

- 从开发中的旧版本升级：先 `agent-hub down` 停止守护进程和所有 agent，再更新代码，运行 `agent-hub policy apply`，然后重新 `agent-hub up`。旧守护进程和新代码不兼容。
- 打开旧数据库时自动迁移：旧提交标记为 `legacy`（没有快照），升级时还在验收的旧提交放回队列，执行中的任务保留开放的开发轮次。

### 已知限制

- **网页看板沿用当前版本**，界面和交互会在后续版本优化。
- 看板没有登录功能，只建议在本机使用；`--allow-remote` 会让任何能访问该地址的人都能操作。
- 领取凭证通过命令行参数传给 reviewer 的 MCP 服务，本机 `ps` 可见。
- 每次验收运行复制一份完整快照，运行目录暂不自动清理。
- 安全配置依赖 Claude Code 的沙箱，目前只在 Linux 上验证过；需要安装 `bubblewrap` 和 `socat`。
- agent 在 `dontAsk` 模式下运行，Claude Code 会拒绝部分复合 Bash 命令（例如子 shell、命令替换），agent 需要拆开重试；实测中 reviewer 因此没能把测试日志写进 `output/` 证据目录，但结论依据的是拆开后的实际运行结果。

### 验证

- 自动测试 100 个全部通过（规则测试 + 通过 MCP 客户端的端到端测试 + 假 claude 驱动的守护进程测试）。
- 发布前在演示项目里用真实 Claude Code 跑通完整流程：提交目标 → 主 agent 拆分 → 人审批 → worker 开发并发布固定版本 → reviewer 在快照副本里逐条验收通过 → 主 agent 按 SHA 合并 → 人确认交付，全程约 2 分钟，无失败重试。
