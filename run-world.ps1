<# 前台运行 World，沿用异常退出后重启的行为；-Once 只运行一次。 #>
param(
    [switch]$Once,
    [switch]$NoChannels,
    [string]$Trace = $(if ($env:TRACE) { $env:TRACE } else { 'all' }),
    [int]$ReasoningChars = 0
)

$startArgs = @('-m', 'tools.instance', 'start', '--trace', $Trace,
               '--reasoning-chars', $ReasoningChars)
if (-not $Once) { $startArgs += '--restart' }
if ($NoChannels) { $startArgs += '--no-channels' }
& (Join-Path $PSScriptRoot 'scripts/world-python.ps1') @startArgs
exit $LASTEXITCODE
