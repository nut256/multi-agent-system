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

if ($failures) { Write-Host "$failures 项失败"; exit 1 }
Write-Host '全部通过'
