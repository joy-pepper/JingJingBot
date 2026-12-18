<# 自检本机配置；用 -Online 验证模型与已启用的 QQ 凭据。 #>
param([switch]$Online, [switch]$ModelOnly)

$checkArgs = @('-m', 'tools.check')
if ($Online) { $checkArgs += '--online' }
if ($ModelOnly) { $checkArgs += '--model-only' }
& (Join-Path $PSScriptRoot 'scripts/world-python.ps1') @checkArgs
exit $LASTEXITCODE
