<# 查看 World 运行状态和最近日志。 #>
param([switch]$Details)

$statusArgs = @('-m', 'tools.instance', 'status')
if ($Details) { $statusArgs += '--details' }
& (Join-Path $PSScriptRoot 'scripts/world-python.ps1') @statusArgs
exit $LASTEXITCODE
