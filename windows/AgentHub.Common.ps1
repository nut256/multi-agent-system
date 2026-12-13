# agent-hub 的 Windows 脚本共用的函数（issue #13）。兼容 Windows PowerShell 5.1 和 PowerShell 7。
# agent-hub 和 agent 都运行在 WSL2 里（agent 的沙箱只在 WSL2 里可用），这里只负责在 Windows 一侧调用 WSL。

Set-StrictMode -Version 2.0

$script:AgentHubConfigDir = Join-Path $env:APPDATA 'agent-hub'
$script:AgentHubConfigFile = Join-Path $script:AgentHubConfigDir 'config.json'
$script:AgentHubInstallDir = Join-Path $env:LOCALAPPDATA 'agent-hub'

function Get-AgentHubConfig {
    $config = @{ distro = ''; lastProject = ''; port = 8780 }
    if (Test-Path -LiteralPath $script:AgentHubConfigFile) {
        $saved = Get-Content -LiteralPath $script:AgentHubConfigFile -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($key in @('distro', 'lastProject', 'port')) {
            if ($saved.PSObject.Properties.Name -contains $key -and $null -ne $saved.$key -and "$($saved.$key)" -ne '') {
                $config[$key] = $saved.$key
            }
        }
    }
    return $config
}

function Save-AgentHubConfig([hashtable]$Config) {
    New-Item -ItemType Directory -Force -Path $script:AgentHubConfigDir | Out-Null
    $json = $Config | ConvertTo-Json
    [System.IO.File]::WriteAllText($script:AgentHubConfigFile, $json, (New-Object System.Text.UTF8Encoding($false)))
}

function ConvertTo-WslPath {
    <#
    把用户选的项目路径换成 WSL 里的路径。返回 @{ Path = Linux 路径; Distro = 路径里指定的发行版（没有则为空） }。
    支持：Linux 路径（/home/...）、WSL 共享路径（\\wsl$\Ubuntu\... 或 \\wsl.localhost\Ubuntu\...）、
    Windows 盘符路径（C:\... -> /mnt/c/...，假定 WSL 使用默认的 /mnt 挂载点）。
    #>
    param([Parameter(Mandatory = $true)][string]$Path)
    $p = $Path.Trim().Trim('"')
    if ($p.StartsWith('/')) {
        return @{ Path = $p.TrimEnd('/'); Distro = '' }
    }
    if ($p -match '^\\\\(wsl\$|wsl\.localhost)\\([^\\]+)(\\.*)?$') {
        $rest = $Matches[3]
        if (-not $rest) { $rest = '\' }
        $linux = ($rest -replace '\\', '/').TrimEnd('/')
        if ($linux -eq '') { $linux = '/' }
        return @{ Path = $linux; Distro = $Matches[2] }
    }
    if ($p -match '^([A-Za-z]):(\\.*)?$') {
        $drive = $Matches[1].ToLower()
        $rest = $Matches[2]
        if (-not $rest) { $rest = '' }
        $linux = ('/mnt/' + $drive + ($rest -replace '\\', '/')).TrimEnd('/')
        return @{ Path = $linux; Distro = '' }
    }
    throw "无法识别的路径：$Path（请选择本地磁盘上的文件夹，或 \\wsl$\ 下的 WSL 文件夹）"
}

function Test-WindowsDrivePath([string]$LinuxPath) {
    # WSL 访问 Windows 盘（/mnt/c/...）较慢，agent 的文件操作和沙箱都会明显变慢
    return $LinuxPath -match '^/mnt/[a-zA-Z](/|$)'
}

$script:WslExe = 'wsl.exe'  # 测试时换成假的 wsl

function Invoke-Wsl {
    <# 在 WSL 里运行命令并返回输出（按 UTF-8 解码）。 #>
    param([string]$Distro, [string[]]$Arguments, [switch]$AllowFailure)
    $argsList = @()
    if ($Distro) { $argsList += @('-d', $Distro) }
    $argsList += $Arguments
    $previous = [Console]::OutputEncoding
    $previousUtf8 = $env:WSL_UTF8
    # 调用方常设 $ErrorActionPreference = 'Stop'：Windows PowerShell 5.1 会把原生命令的 stderr 当成错误直接抛出，
    # 退出码就轮不到这里处理了（真机复现：没装 WSL 时安装脚本在这里崩溃）。只在这个函数里改回 Continue。
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    try {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $env:WSL_UTF8 = '1'  # wsl.exe 自己的提示默认是 UTF-16LE，按 UTF-8 解码会乱码
        $output = & $script:WslExe @argsList 2>&1
        $code = $LASTEXITCODE
    } finally {
        [Console]::OutputEncoding = $previous
        $env:WSL_UTF8 = $previousUtf8
    }
    $text = ($output | ForEach-Object { "$_" }) -join "`n"
    if ($code -ne 0 -and -not $AllowFailure) {
        throw "WSL 命令失败（退出码 $code）：wsl $($argsList -join ' ')`n$text"
    }
    return @{ Code = $code; Output = $text.Trim() }
}

function Test-WslInstalled {
    # Windows 自带 wsl.exe 入口，即使 WSL 子系统没有安装也存在；没安装时 wsl --status 返回非零（真机上是 50）
    if (-not (Get-Command $script:WslExe -ErrorAction SilentlyContinue)) { return $false }
    return (Invoke-Wsl -Distro '' -Arguments @('--status') -AllowFailure).Code -eq 0
}

function Get-DefaultWslDistro {
    $r = Invoke-Wsl -Distro '' -Arguments @('--', 'sh', '-c', 'printf %s "$WSL_DISTRO_NAME"') -AllowFailure
    if ($r.Code -ne 0) { return '' }
    return $r.Output
}

function Get-WslVersion([string]$Distro) {
    <# 2：WSL2；1：WSL1；0：无法运行。 #>
    $r = Invoke-Wsl -Distro $Distro -Arguments @('--', 'uname', '-r') -AllowFailure
    if ($r.Code -ne 0) { return 0 }
    if ($r.Output -match '(?i)microsoft-standard|wsl2') { return 2 }
    return 1
}

function Test-PortInUse([int]$Port) {
    # 端口是否被任何程序占用（不只是 agent-hub 的看板；#26）。
    # 先尝试在 127.0.0.1 上独占绑定（只绑定不监听，不会触发防火墙提示）：绑定失败就是被占用。
    # 不能只靠连接超时判断：Windows 连接已关闭的本机端口时会重试约 2 秒才返回“拒绝连接”。
    $socket = New-Object System.Net.Sockets.Socket(
        [System.Net.Sockets.AddressFamily]::InterNetwork,
        [System.Net.Sockets.SocketType]::Stream,
        [System.Net.Sockets.ProtocolType]::Tcp)
    try {
        $socket.ExclusiveAddressUse = $true
        $socket.Bind((New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Loopback, $Port)))
    } catch {
        return $true
    } finally {
        $socket.Close()
    }
    # 能绑定 127.0.0.1 时，仍可能有程序监听在其他地址（例如 0.0.0.0）：再连一次，连得上就算占用
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $connect = $client.ConnectAsync('127.0.0.1', $Port)
        if (-not $connect.Wait(3000)) { return $true }  # 3 秒还没有结果：保守地当作占用
        return $client.Connected
    } catch {
        return $false  # 拒绝连接：空闲
    } finally {
        $client.Close()
    }
}

function Test-DashboardUp([int]$Port) {
    <# 看板是否在这个端口运行；在运行时返回它的数据库路径（用来判断是不是同一个项目），否则返回 $null。 #>
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/api/overview"
        $data = $resp.Content | ConvertFrom-Json
        return [string]$data.db_path
    } catch {
        return $null
    }
}

function Get-ProjectDbPath([string]$LinuxProject) {
    return ($LinuxProject.TrimEnd('/') + '/.agent-hub/board.db')
}

function New-AgentHubLaunchCommand {
    <#
    生成在单独窗口里运行守护进程的 PowerShell 命令（供 powershell.exe -EncodedCommand 使用）。
    发行版、项目路径和端口编码成数据放进脚本，不拼进任何 shell 代码，路径里有 & " ' 等字符也不会被当成命令（#24）。
    #>
    param([string]$Distro, [string]$Project, [int]$Port)
    $launchJson = @{ distro = $Distro; project = $Project; port = $Port } | ConvertTo-Json -Compress
    $launchData = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($launchJson))
    $runner = @'
$launch = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__AGENT_HUB_LAUNCH_DATA__')) | ConvertFrom-Json
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::Title = 'agent-hub - ' + [string]$launch.project
$inner = 'agent-hub up --web --no-browser --port ' + [string][int]$launch.port
& wsl.exe -d ([string]$launch.distro) --cd ([string]$launch.project) -- bash -lc $inner
Write-Host ''
Read-Host 'agent-hub 已停止，按回车键关闭窗口' | Out-Null
'@
    $runner = $runner.Replace('__AGENT_HUB_LAUNCH_DATA__', $launchData)
    return [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($runner))
}
