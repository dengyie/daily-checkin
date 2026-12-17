# Per-node authoritative-DB sync: Windows executor -> panel replica (atomic).
# Windows twin of scripts/sync-db-to-panel-mac.sh — uploads to a temp name and the
# panel host renames it into place, so panel readers never see a torn DB.
# Env (set by launch-dispatch-agent-win.ps1 / deployment):
#   DAILY_CHECKIN_DB                local authoritative DB
#   DAILY_CHECKIN_SYNC_SSH_ALIAS    panel ssh alias (default tencent-lh; pxed 已报废)
#   DAILY_CHECKIN_SYNC_REMOTE_PATH  replica path (default system-win.db)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"

$Db          = $env:DAILY_CHECKIN_DB
$SshAlias    = if ($env:DAILY_CHECKIN_SYNC_SSH_ALIAS) { $env:DAILY_CHECKIN_SYNC_SSH_ALIAS } else { "tencent-lh" }
$RemotePath  = if ($env:DAILY_CHECKIN_SYNC_REMOTE_PATH) { $env:DAILY_CHECKIN_SYNC_REMOTE_PATH } else { "/opt/daily-checkin/data/system-win.db" }
$RemoteDir   = ($RemotePath -replace '/[^/]+$', '')
$RemoteTmp   = "$RemoteDir/.system.db.incoming.$PID"

if (-not $Db -or -not (Test-Path $Db)) {
    Write-Host "sync-db-to-panel: DAILY_CHECKIN_DB not set or missing, skip"
    exit 0
}

# Hydrate unset User-scope v2 env vars for manual / interactive PowerShell invocations.
foreach ($k in @("DAILY_CHECKIN_SYNC_MODE", "DAILY_CHECKIN_PANEL_AUTHORITY", "DAILY_CHECKIN_DISPATCH_TOKEN", "DAILY_CHECKIN_NODE_NAME", "DAILY_CHECKIN_DISPATCH_CALLBACK_URL", "DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT")) {
    if (-not [Environment]::GetEnvironmentVariable($k, "Process")) {
        $v = [Environment]::GetEnvironmentVariable($k, "User")
        if ($v) { [Environment]::SetEnvironmentVariable($k, $v, "Process") }
    }
}

$SyncModeNorm = if ($env:DAILY_CHECKIN_SYNC_MODE) { $env:DAILY_CHECKIN_SYNC_MODE.Trim().ToLowerInvariant() } else { "legacy_scp" }
$PanelAuthNorm = if ($env:DAILY_CHECKIN_PANEL_AUTHORITY) { $env:DAILY_CHECKIN_PANEL_AUTHORITY.Trim().ToLowerInvariant() } else { "replica" }
$SyncPy = if (Test-Path "E:\code\conda\python.exe") { "E:\code\conda\python.exe" } else { "python" }
$RepoRoot = Split-Path $PSScriptRoot -Parent

# In v2 events mode, sync incrementally via HTTP outbox + delta pull and never
# overwrite the single authoritative panel DB with scp.
if ($SyncModeNorm -eq "events") {
    Push-Location $RepoRoot
    try {
        & $SyncPy -m checkin_core.sync_protocol
        exit $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
}

if ($PanelAuthNorm -eq "single_db") {
    Write-Host "sync-db-to-panel: refusing legacy scp overwrite when DAILY_CHECKIN_PANEL_AUTHORITY=single_db"
    exit 2
}

$LocalSnap = Join-Path ([System.IO.Path]::GetTempPath()) ("sync-panel-snap-$PID-" + [System.Guid]::NewGuid().ToString("N") + ".db")
try {
    # Flush WAL and take a consistent SQLite online backup snapshot before scp.
    $snapReady = $false
    $env:SYNC_SRC = $Db
    $env:SYNC_DST = $LocalSnap
    & $SyncPy -c "import os, sqlite3; s=sqlite3.connect(os.environ['SYNC_SRC'], timeout=10); s.execute('PRAGMA wal_checkpoint(TRUNCATE)'); d=sqlite3.connect(os.environ['SYNC_DST']); s.backup(d); d.close(); s.close()" 2>$null
    if ($LASTEXITCODE -eq 0 -and (Test-Path $LocalSnap)) { $snapReady = $true }
    if (-not $snapReady) {
        Write-Host "sync-db-to-panel: sqlite online backup failed, refusing raw WAL copy"
        exit 1
    }

    scp -q -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no $LocalSnap "${SshAlias}:${RemoteTmp}"
    if ($LASTEXITCODE -ne 0) { Write-Host "sync-db-to-panel: scp failed"; exit 1 }

    ssh -q -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no $SshAlias "mv ${RemoteTmp} ${RemotePath}"
    if ($LASTEXITCODE -ne 0) {
        ssh -q -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no $SshAlias "rm -f ${RemoteTmp}" 2>$null | Out-Null
        Write-Host "sync-db-to-panel: remote mv failed"
        exit 1
    }

    Write-Host "sync-db-to-panel: ok -> ${SshAlias}:${RemotePath}"
    exit 0
}
finally {
    Remove-Item -Path $LocalSnap -Force -ErrorAction SilentlyContinue
}
