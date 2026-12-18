# PowerShell 入口共用虚拟环境及 UTF-8 运行设置。
$worldRoot = Split-Path -Parent $PSScriptRoot
$worldPython = Join-Path $worldRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $worldPython)) {
    Write-Error '找不到虚拟环境，请先运行 .\install.ps1。'
    exit 1
}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {}
Push-Location -LiteralPath $worldRoot
try {
    & $worldPython @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
