# AgentHub.Common.ps1 里纯函数的测试。不依赖 Pester，Windows PowerShell 5.1 和 PowerShell 7 都能运行：
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows\tests\Common.Tests.ps1
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\AgentHub.Common.ps1')

$failures = 0
function Check([string]$Name, $Actual, $Expected) {
    if ("$Actual" -ceq "$Expected") {
        Write-Host "ok   $Name"
    } else {
        Write-Host "FAIL $Name：期望 [$Expected]，实际 [$Actual]"
        $script:failures++
    }
}

$r = ConvertTo-WslPath '\\wsl$\Ubuntu\home\me\code\todo'
Check 'wsl$ 共享路径' $r.Path '/home/me/code/todo'
Check 'wsl$ 共享路径的发行版' $r.Distro 'Ubuntu'
$r = ConvertTo-WslPath '\\wsl.localhost\Ubuntu-24.04\home\me\项目\'
Check 'wsl.localhost 路径（中文、末尾斜杠）' $r.Path '/home/me/项目'
Check 'wsl.localhost 路径的发行版' $r.Distro 'Ubuntu-24.04'
Check 'wsl$ 根目录' (ConvertTo-WslPath '\\wsl$\Ubuntu').Path '/'
Check 'Windows 盘路径' (ConvertTo-WslPath 'C:\Users\ly\Desktop\my app').Path '/mnt/c/Users/ly/Desktop/my app'
Check 'Windows 盘根目录' (ConvertTo-WslPath 'D:\').Path '/mnt/d'
Check '带引号的路径' (ConvertTo-WslPath '"E:\code\x"').Path '/mnt/e/code/x'
Check 'Linux 路径原样保留' (ConvertTo-WslPath '/home/me/code/').Path '/home/me/code'
$threw = $false
try { ConvertTo-WslPath 'relative\path' | Out-Null } catch { $threw = $true }
Check '无法识别的路径会报错' $threw $true

Check '/mnt/c 是 Windows 盘' (Test-WindowsDrivePath '/mnt/c/Users/x') $true
Check '/mnt/d 根目录是 Windows 盘' (Test-WindowsDrivePath '/mnt/d') $true
Check 'Linux 目录不是 Windows 盘' (Test-WindowsDrivePath '/home/me/code') $false
Check '/mnt/wsl 不是 Windows 盘' (Test-WindowsDrivePath '/mnt/wsl/x') $false
Check '数据库路径' (Get-ProjectDbPath '/home/me/code/todo/') '/home/me/code/todo/.agent-hub/board.db'

# 端口检测（#26）：别的程序占用的端口不能当成空闲
$listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, 0)
$listener.Start()
$busyPort = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
Check '被占用的端口' (Test-PortInUse $busyPort) $true
Check '不是 agent-hub 的服务没有看板数据' ($null -eq (Test-DashboardUp $busyPort)) $true
$listener.Stop()
Check '释放后的端口（Windows 连接已关闭的端口会重试约 2 秒）' (Test-PortInUse $busyPort) $false
$anyListener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Any, 0)
$anyListener.Start()
$anyPort = ([System.Net.IPEndPoint]$anyListener.LocalEndpoint).Port
Check '监听在 0.0.0.0 上的端口' (Test-PortInUse $anyPort) $true
$anyListener.Stop()

# 启动窗口的命令（#24）：路径只作为数据，脚本能解析，数据能原样还原
$nasty = '/home/me/a&b "c" ''d'' $(rm -rf ~)/项目'
$encoded = New-AgentHubLaunchCommand -Distro 'Ubuntu-24.04' -Project $nasty -Port 8781
$runnerText = [System.Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($encoded))
$errors = $null
[System.Management.Automation.Language.Parser]::ParseInput($runnerText, [ref]$null, [ref]$errors) | Out-Null
Check '启动命令能解析' ($errors.Count) 0
Check '路径没有出现在脚本代码里' ($runnerText.Contains('rm -rf')) $false
$data = [regex]::Match($runnerText, "FromBase64String\('([^']+)'\)").Groups[1].Value
$launch = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($data)) | ConvertFrom-Json
Check '项目路径原样还原' $launch.project $nasty
Check '发行版原样还原' $launch.distro 'Ubuntu-24.04'
Check '端口原样还原' $launch.port 8781

if ($failures) { Write-Host "$failures 项失败"; exit 1 }
Write-Host '全部通过'
