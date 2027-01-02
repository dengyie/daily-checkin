# Run daily checkin on Windows 9222 CDP
param(
    [string]$Only = "",
    [switch]$DryRun
)

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONWARNINGS = "ignore:urllib3"
$env:PYTHONPATH = "E:\project\daily-checkin"
$env:DAILY_CHECKIN_DB = "E:\project\daily-checkin\data\system.db"
$env:DAILY_CHECKIN_TASKS_DIR = "E:\project\daily-checkin\data\tasks"
$env:DAILY_CHECKIN_CREDENTIALS_FILE = "E:\project\daily-checkin\data\credentials.json"
$env:DAILY_CHECKIN_ACCOUNTS_FILE = "E:\project\daily-checkin\data\accounts.md"
$env:DAILY_CHECKIN_CREDENTIAL_BACKEND = "file"
$env:DAILY_CHECKIN_LOG_DIR = "E:\project\daily-checkin\data\logs"
# 2026-11-27: 晨批 CDP 冷连接瞬态(run81 exit=2, 3x25s 全超时, 实测冷连需 15s)
$env:CONNECT_TIMEOUT_S = "45.0"
$env:CONNECT_RETRIES = "4"

# Always refresh sync/concurrency/solver env vars + dispatch token from User scope
# so scheduled runs and shells with stale inherited env pick up the latest config.
foreach ($k in @(
    "DAILY_CHECKIN_DISPATCH_TOKEN", "DAILY_CHECKIN_SYNC_MODE", "DAILY_CHECKIN_NODE_NAME",
    "DAILY_CHECKIN_CONCURRENCY", "DAILY_CHECKIN_PANEL_AUTHORITY",
    "CAPTCHA_RUN_KEY", "CF_SOLVER_BASE", "CF_SOLVER_PROXY",
    "CF_SELF_MINT_PLAN", "CF_SELF_MINT_REPORT", "CF_SELF_MINT_ALLOW_RAW_HTML"
)) {
    $v = [Environment]::GetEnvironmentVariable($k, "User")
    if ($v) { [Environment]::SetEnvironmentVariable($k, $v, "Process") }
}
if (-not $env:DAILY_CHECKIN_DISPATCH_CALLBACK_URL) {
    $env:DAILY_CHECKIN_DISPATCH_CALLBACK_URL = "https://check-api.mangoqwq.com"
}
if (-not $env:DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT) {
    $env:DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT = "19780"
}

# Pin the interpreter with the installed runner dependencies; PATH may change.
$PythonExe = "E:\code\conda\python.exe"

Set-Location "E:\project\daily-checkin"

$argsList = @("stealth_checkin_runner.py", "--source", "cron", "--cdp", "9222")
if ($Only) {
    $argsList += @("--only", $Only)
}
if ($DryRun) {
    $argsList += @("--dry-run")
}

Write-Host "Starting Windows daily-checkin runner..." -ForegroundColor Cyan
& $PythonExe @argsList
$rc = $LASTEXITCODE

# SPA slow-render transient fallback (2026-11-20: relayfor/apikey.casa-2 failed
# in-budget then succeeded 10-20s later on manual rerun). On rc=1 wait 120s and
# retry only the #auto-fail-tagged rows once. Guards: skip when --only was given
# (runner's retry branch outranks --only, a targeted run must not fan out); skip
# when zero tagged rows (a no-op retry exits 0 and would mask the real failure).
if ($rc -eq 1) {
    $probeRc = 5
    if (-not $Only) {
        & $PythonExe "E:\project\daily-checkin\scripts\count-autofail-tags.py" 2>$null | Out-Null
        $probeRc = $LASTEXITCODE
    }
    if ($Only) {
        Write-Host "--only targeted run: skip auto-retry pass" -ForegroundColor Yellow
    }
    elseif ($probeRc -eq 0) {
        # probe exits 0 only when >=1 tagged row exists (prints count on stdout)
        Write-Host "batch had FAILures; scheduling --retry-auto-fail second pass in 120s..." -ForegroundColor Yellow
        Start-Sleep -Seconds 120
        $argsList = @("stealth_checkin_runner.py", "--source", "cron", "--cdp", "9222", "--retry-auto-fail")
        & $PythonExe @argsList
        $retryRc = $LASTEXITCODE
        Write-Host "second pass exit=$retryRc"
        if ($retryRc -eq 0) { $rc = 0 }
    }
    else {
        Write-Host "no #auto-fail tagged rows; skip auto-retry pass (first-pass rc=1 stands)" -ForegroundColor Yellow
    }
}

# 2026-11-06 多节点: 晨批结束后把本节点权威库原子同步到面板副本（保鲜），
# 使 win 站点的任务状态在 check.mangoqwq.com 统一清单中可见。失败不致命。
$env:DAILY_CHECKIN_SYNC_SSH_ALIAS = "tencent-lh"  # 2026-11-26 pxed 报废，面板迁 tencent-lh
$env:DAILY_CHECKIN_SYNC_REMOTE_PATH = "/opt/daily-checkin/data/system-win.db"
powershell -NoProfile -ExecutionPolicy Bypass -File "E:\project\daily-checkin\scripts\sync-db-to-panel.ps1"

exit $rc
