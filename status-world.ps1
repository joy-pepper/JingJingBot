<# 兼容入口，使用统一的 World 状态脚本。 #>
& (Join-Path $PSScriptRoot "status.ps1") -Details
exit $LASTEXITCODE
