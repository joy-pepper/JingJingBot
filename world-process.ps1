# 读取运行锁持有者发布的 PID，再核对进程确实使用 World 入口。
function Get-WorldProcess {
    param([string]$Root)
    $pidFile = Join-Path $Root "data\world.pid"
    if (-not (Test-Path -LiteralPath $pidFile)) { return }
    $recordedPid = (Get-Content -LiteralPath $pidFile -Raw -ErrorAction SilentlyContinue)
    $worldPid = 0
    if (-not [int]::TryParse($recordedPid, [ref]$worldPid) -or $worldPid -le 0) { return }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $worldPid" -ErrorAction SilentlyContinue
    if ($process -and $process.CommandLine -match '(?i)\s-m\s+world\.runtime(?:\s|$)') {
        return $process
    }
}
