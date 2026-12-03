<#
.SYNOPSIS
  在 WSL2 里启动 agent-hub（守护进程 + 网页看板），并在浏览器里打开看板。桌面快捷方式运行的就是这个脚本。

.DESCRIPTION
  - 第一次运行（或加 -Choose）时选择项目文件夹：可以是 WSL 里的文件夹（\\wsl$\...，推荐），也可以是 Windows 盘上的文件夹。
  - 同一个项目已经在运行时，直接打开看板；端口被别的项目占用时，换一个端口。
  - 守护进程运行在一个单独的窗口里，关闭窗口或运行“停止 agent-hub”快捷方式（-Stop）即可停止。

.EXAMPLE
  agent-hub.ps1                 # 启动上次的项目
  agent-hub.ps1 -Choose         # 重新选择项目
  agent-hub.ps1 -Project \\wsl$\Ubuntu\home\me\code\todo
  agent-hub.ps1 -Stop           # 停止上次的项目
#>
param(
    [string]$Project = '',
    [string]$Distro = '',
    [int]$Port = 0,
    [switch]$Choose,
    [switch]$Stop
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AgentHub.Common.ps1')

function Select-ProjectFolder {
    Add-Type -AssemblyName System.Windows.Forms
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = '选择要用 agent-hub 开发的项目文件夹（git 仓库）。推荐放在 WSL 里（\\wsl$\发行版\home\...），放在 Windows 盘上会较慢。'
    $dialog.ShowNewFolderButton = $true
    if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { return '' }
    return $dialog.SelectedPath
}

function Pause-AndExit([string]$Message, [int]$Code = 1) {
    Write-Host ''
    Write-Host $Message -ForegroundColor Yellow
    Read-Host '按回车键关闭' | Out-Null
    exit $Code
}

try {
    if (-not (Test-WslInstalled)) {
        Pause-AndExit '没有找到 WSL。请先运行 windows\install.ps1 安装（agent-hub 需要在 WSL2 里运行）。'
    }
    $config = Get-AgentHubConfig
    if (-not $Distro) { $Distro = [string]$config.distro }
    if (-not $Port) { $Port = [int]$config.port }

    if (-not $Project) {
        if ($Choose -or -not $config.lastProject) {
            $Project = Select-ProjectFolder
            if (-not $Project) { exit 0 }
        } else {
            $Project = [string]$config.lastProject
        }
    }
    $converted = ConvertTo-WslPath $Project
    if ($converted.Distro) { $Distro = $converted.Distro }
    if (-not $Distro) { $Distro = Get-DefaultWslDistro }
    if (-not $Distro) { Pause-AndExit '没有可用的 WSL 发行版。请先运行 windows\install.ps1。' }
    $linuxProject = $converted.Path
    $version = Get-WslVersion $Distro
    if ($version -eq 0) { Pause-AndExit "无法运行 WSL 发行版 $Distro。" }
    if ($version -eq 1) {
        Pause-AndExit "$Distro 是 WSL1，Claude Code 的沙箱需要 WSL2。请在 PowerShell 里运行：wsl --set-version $Distro 2"
    }

    $config.distro = $Distro
    $config.lastProject = $Project
    Save-AgentHubConfig $config

    if ($Stop) {
        Write-Host "停止 $linuxProject 的 agent-hub ……"
        $r = Invoke-Wsl -Distro $Distro -Arguments @('--cd', $linuxProject, '--', 'bash', '-lc', 'agent-hub down') -AllowFailure
        Write-Host $r.Output
        Start-Sleep -Seconds 2
        exit $r.Code
    }

    Write-Host "项目：$linuxProject（WSL：$Distro）"
    if (Test-WindowsDrivePath $linuxProject) {
        Write-Host '提醒：项目在 Windows 盘上，WSL2 访问较慢，agent 的文件操作和沙箱都会明显变慢。建议把项目放在 WSL 的 Linux 目录里。' -ForegroundColor Yellow
    }

    $check = Invoke-Wsl -Distro $Distro -Arguments @('--cd', $linuxProject, '--', 'bash', '-lc', 'command -v agent-hub >/dev/null || exit 3; test -f .agent-hub/board.db || exit 4; test -d .git || exit 5') -AllowFailure
    if ($check.Code -eq 3) { Pause-AndExit "WSL（$Distro）里没有安装 agent-hub。请先运行 windows\install.ps1。" }
    if ($check.Code -eq 5) {
        Pause-AndExit "$linuxProject 还不是 git 仓库。agent 用 git 分支协作，请先在这个文件夹里运行 git init 并做一次初始提交。"
    }
    if ($check.Code -eq 4) {
        $answer = Read-Host '这个项目还没有初始化 agent-hub。现在初始化吗？(Y/n)'
        if ($answer -and $answer -notmatch '^[Yy]') { exit 0 }
        $init = Invoke-Wsl -Distro $Distro -Arguments @('--cd', $linuxProject, '--', 'bash', '-lc', 'agent-hub init') -AllowFailure
        Write-Host $init.Output
        if ($init.Code -ne 0) { Pause-AndExit '初始化失败。' }
    } elseif ($check.Code -ne 0) {
        Pause-AndExit "无法打开 $linuxProject：$($check.Output)"
    }

    # 同一个项目已经在运行：直接打开看板；端口被别的项目占用：换一个端口
    $wanted = Get-ProjectDbPath $linuxProject
    $chosen = 0
    for ($p = $Port; $p -lt $Port + 10; $p++) {
        $running = Test-DashboardUp $p
        if ($running -eq $wanted) {
            Write-Host "agent-hub 已经在运行，打开看板：http://127.0.0.1:$p/"
            Start-Process "http://127.0.0.1:$p/"
            exit 0
        }
        if ($null -eq $running -and $chosen -eq 0 -and -not (Test-PortInUse $p)) { $chosen = $p }
    }
    if ($chosen -eq 0) { Pause-AndExit "端口 $Port 到 $($Port + 9) 都被占用了。" }

    # 路径只作为数据交给子进程，不拼入 CMD 或 PowerShell 代码。
    $launchJson = @{ distro = $Distro; project = $linuxProject; port = $chosen } | ConvertTo-Json -Compress
    $launchData = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($launchJson))
    $runner = @'
$launch = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__AGENT_HUB_LAUNCH_DATA__')) | ConvertFrom-Json
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::Title = 'agent-hub - ' + [string]$launch.project
$inner = 'agent-hub up --web --port ' + [string][int]$launch.port
& wsl.exe -d ([string]$launch.distro) --cd ([string]$launch.project) -- bash -lc $inner
Write-Host ''
Read-Host 'agent-hub 已停止，按回车键关闭窗口' | Out-Null
'@
    $runner = $runner.Replace('__AGENT_HUB_LAUNCH_DATA__', $launchData)
    $encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($runner))
    $runnerExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    Start-Process -FilePath $runnerExe -ArgumentList @('-NoProfile', '-EncodedCommand', $encoded) | Out-Null

    Write-Host "正在启动 agent-hub（端口 $chosen）……"
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 1
        if ((Test-DashboardUp $chosen) -eq $wanted) {
            Write-Host "已启动，打开看板：http://127.0.0.1:$chosen/"
            Start-Process "http://127.0.0.1:$chosen/"
            exit 0
        }
    }
    Pause-AndExit '60 秒内看板没有就绪。请查看 agent-hub 窗口里的错误信息。'
} catch {
    Pause-AndExit "出错了：$($_.Exception.Message)"
}

