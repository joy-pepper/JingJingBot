<# 创建虚拟环境、安装依赖并生成缺失的本机配置。 #>
[CmdletBinding()]
param(
    [string]$Mirror,
    [switch]$ConfigOnly,
    [ValidateSet('voice', 'voice-local', 'vectors', 'qq', 'live')][string[]]$With,
    [switch]$AllFeatures,
    [switch]$Pip
)

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {}
$installArgs = @('-m', 'tools.bootstrap')
if ($Mirror) { $installArgs += @('--mirror', $Mirror) }
if ($ConfigOnly) { $installArgs += '--config-only' }
if ($AllFeatures) { $installArgs += '--all-features' }
if ($Pip) { $installArgs += '--pip' }
foreach ($feature in $With) { $installArgs += @('--with', $feature) }

Push-Location -LiteralPath $PSScriptRoot
try {
    $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($uv -and -not $Pip) {
        $uvPython = & $uv.Source python find --no-project '>=3.9' 2>$null
        if ($LASTEXITCODE -eq 0 -and $uvPython) {
            & $uvPython @installArgs
        } else {
            & $uv.Source run --no-project --python 3.12 -- python @installArgs
        }
        exit $LASTEXITCODE
    }

    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
        & $venvPython @installArgs
        exit $LASTEXITCODE
    }
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        & $launcher.Source -3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' *> $null
        if ($LASTEXITCODE -eq 0) {
            & $launcher.Source -3 @installArgs
            exit $LASTEXITCODE
        }
    }
    $launcher = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $launcher) {
        Write-Error '找不到 Python 3.9+。请安装 uv 或 Python 后重新运行。uv 安装指南 https://docs.astral.sh/uv/getting-started/installation/'
        exit 1
    }
    & $launcher.Source @installArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
