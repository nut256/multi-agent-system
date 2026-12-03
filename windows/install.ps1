<#
.SYNOPSIS
  在 Windows 上安装 agent-hub：检查 WSL2，在 WSL 里安装 agent-hub 和依赖，创建桌面快捷方式。

.DESCRIPTION
  agent-hub 和 agent 都运行在 WSL2 里，因为 Claude Code 的沙箱只在 WSL2 里可用（原生 Windows 上没有沙箱）。
  在解压或克隆下来的仓库里，右键这个文件选“使用 PowerShell 运行”，或在 PowerShell 里运行：
    powershell -ExecutionPolicy Bypass -File windows\install.ps1

.PARAMETER Distro
  使用哪个 WSL 发行版（默认使用 WSL 的默认发行版）。
.PARAMETER Ref
  安装 agent-hub 的哪个版本（git 标签或分支）。默认：发布包里 VERSION 文件写的版本；从仓库直接运行时为 main。
.PARAMETER NoShortcut
  不创建桌面快捷方式。
#>
param(
    [string]$Distro = '',
    [string]$Ref = '',
    [switch]$NoShortcut
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AgentHub.Common.ps1')

if (-not $Ref) {
    # 发布包（agent-hub-windows-<版本>.zip）里带 VERSION 文件，安装对应的版本
    $versionFile = Join-Path $PSScriptRoot 'VERSION'
    if (Test-Path -LiteralPath $versionFile) { $Ref = (Get-Content -LiteralPath $versionFile -Raw).Trim() }
    if (-not $Ref) { $Ref = 'main' }
}

function Confirm-Step([string]$Question) {
    $answer = Read-Host "$Question (Y/n)"
    return (-not $answer) -or ($answer -match '^[Yy]')
}

function Finish([string]$Message, [int]$Code = 0) {
    Write-Host ''
    Write-Host $Message
    Read-Host '按回车键关闭' | Out-Null
    exit $Code
}

function New-Shortcut([string]$Path, [string]$Arguments, [string]$Description) {
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut($Path)
    $lnk.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $script:AgentHubInstallDir 'agent-hub.ps1')`" $Arguments"
    $lnk.WorkingDirectory = $script:AgentHubInstallDir
    $lnk.Description = $Description
    $lnk.Save()
}

try {
    Write-Host "== agent-hub Windows 安装（版本 $Ref）=="
    Write-Host 'agent-hub 和 agent 运行在 WSL2 里（Claude Code 的沙箱只在 WSL2 里可用）。'

    # 1. WSL2
    if (-not (Test-WslInstalled)) {
        Write-Host ''
        Write-Host '没有找到 WSL。需要先安装 WSL2 和 Ubuntu（需要管理员权限，装完要重启电脑）。'
        if (Confirm-Step '现在安装吗？') {
            Start-Process -FilePath 'wsl.exe' -ArgumentList @('--install', '-d', 'Ubuntu') -Verb RunAs -Wait
            Finish '安装命令已运行。请重启电脑，打开 Ubuntu 完成首次设置（创建用户名和密码），然后重新运行这个脚本。'
        }
        Finish '请手动运行 wsl --install -d Ubuntu，重启后重新运行这个脚本。' 1
    }
    if (-not $Distro) { $Distro = Get-DefaultWslDistro }
    if (-not $Distro) {
        Write-Host '还没有 WSL 发行版。'
        if (Confirm-Step '现在安装 Ubuntu 吗？') {
            Start-Process -FilePath 'wsl.exe' -ArgumentList @('--install', '-d', 'Ubuntu') -Wait
            Finish '请打开 Ubuntu 完成首次设置（创建用户名和密码），然后重新运行这个脚本。'
        }
        Finish '请先安装一个 WSL 发行版（例如 wsl --install -d Ubuntu）。' 1
    }
    $version = Get-WslVersion $Distro
    if ($version -eq 0) { Finish "无法运行 WSL 发行版 $Distro，请先打开它完成首次设置。" 1 }
    if ($version -eq 1) {
        Write-Host "$Distro 是 WSL1，Claude Code 的沙箱需要 WSL2。"
        if (Confirm-Step "现在把 $Distro 转换成 WSL2 吗（需要几分钟）？") {
            & wsl.exe --set-version $Distro 2
            if ((Get-WslVersion $Distro) -ne 2) { Finish '转换失败，请检查 Windows 是否已启用“虚拟机平台”功能。' 1 }
        } else {
            Finish "请运行 wsl --set-version $Distro 2 后重新运行这个脚本。" 1
        }
    }
    Write-Host "使用 WSL2 发行版：$Distro"

    # 2. 在 WSL 里安装依赖和 agent-hub
    $setup = Join-Path $PSScriptRoot 'setup-wsl.sh'
    $linuxSetup = (ConvertTo-WslPath $setup).Path
    Write-Host ''
    Write-Host '在 WSL 里安装依赖和 agent-hub（可能会要求输入 WSL 用户的密码）……'
    # 去掉可能的 Windows 换行符再交给 bash
    & wsl.exe -d $Distro -- bash -c "sed 's/\r$//' '$linuxSetup' | bash -s -- '$Ref'"
    if ($LASTEXITCODE -ne 0) { Finish "WSL 里的安装没有完成（退出码 $LASTEXITCODE），请查看上面的信息。" 1 }

    # 3. 启动脚本和桌面快捷方式
    New-Item -ItemType Directory -Force -Path $script:AgentHubInstallDir | Out-Null
    foreach ($file in @('agent-hub.ps1', 'AgentHub.Common.ps1')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $script:AgentHubInstallDir -Force
    }
    $config = Get-AgentHubConfig
    $config.distro = $Distro
    Save-AgentHubConfig $config
    if (-not $NoShortcut) {
        $desktop = [Environment]::GetFolderPath('Desktop')
        New-Shortcut (Join-Path $desktop 'agent-hub.lnk') '' '在 WSL2 里启动 agent-hub 并打开看板'
        New-Shortcut (Join-Path $desktop 'agent-hub（选择项目）.lnk') '-Choose' '选择项目后启动 agent-hub'
        New-Shortcut (Join-Path $desktop '停止 agent-hub.lnk') '-Stop' '停止当前项目的 agent-hub'
        Write-Host '已在桌面创建快捷方式：agent-hub、agent-hub（选择项目）、停止 agent-hub。'
    }
    Finish '安装完成。双击桌面上的 agent-hub，选择项目文件夹（git 仓库）即可启动。'
} catch {
    Finish "安装出错：$($_.Exception.Message)" 1
}
