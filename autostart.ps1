<#
  登录 Windows 后自动启动机器人（任务计划程序）。
  用法:
    .\autostart.ps1            注册开机（登录）自启
    .\autostart.ps1 -Remove    取消自启
    .\autostart.ps1 -Status    查看是否已注册
#>
param(
    [switch]$Remove,
    [switch]$Status
)

$ErrorActionPreference = "Stop"
$Root = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$TaskName = "QQBot-DeepSeek"

if ($Status) {
    $out = schtasks /Query /TN $TaskName 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "已注册自启任务：$TaskName" -ForegroundColor Green
        schtasks /Query /TN $TaskName /FO LIST /V | Select-String -Pattern "任务名|状态|下次运行时间|Task To Run|要运行的任务"
    } else {
        Write-Host "未注册自启任务：$TaskName" -ForegroundColor Yellow
    }
    exit 0
}

if ($Remove) {
    schtasks /Delete /TN $TaskName /F | Out-Null
    Write-Host "已取消自启任务：$TaskName" -ForegroundColor Green
    exit 0
}

$script = Join-Path $Root "run-world.ps1"
$action = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
schtasks /Create /TN $TaskName /SC ONLOGON /RL LIMITED /TR $action /F | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "注册失败。可以试试用管理员身份运行，或改用“启动”文件夹方式。" -ForegroundColor Red
    exit 1
}
Write-Host "已注册登录自启：$TaskName" -ForegroundColor Green
Write-Host "日志在 logs\world.log；取消用 .\autostart.ps1 -Remove"