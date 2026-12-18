<# 请求 World 正常退出，等待任务和模组完成清理。 #>
& (Join-Path $PSScriptRoot 'scripts/world-python.ps1') -m tools.instance stop
exit $LASTEXITCODE
