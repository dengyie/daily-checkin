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

# In v2 events mode, sync incrementally via HTTP outbox + delta pull and never
# overwrite the single authoritative panel DB with scp.
if ($env:DAILY_CHECKIN_SYNC_MODE -eq "events") {
    $SyncPy = if (Test-Path "E:\code\conda\python.exe") { "E:\code\conda\python.exe" } else { "python" }
    & $SyncPy -m checkin_core.sync_protocol
    exit $LASTEXITCODE
}

$LocalSnap = Join-Path ([System.IO.Path]::GetTempPath()) ("sync-panel-snap-$PID-" + [System.Guid]::NewGuid().ToString("N") + ".db")
try {
    # Flush WAL and take a consistent SQLite online backup snapshot before scp.
    $py = Get-Command python -ErrorAction SilentlyContinue
    $snapReady = $false
    if ($py) {
        $env:SYNC_SRC = $Db
        $env:SYNC_DST = $LocalSnap
        & python -c "import os, sqlite3; s=sqlite3.connect(os.environ['SYNC_SRC'], timeout=10); s.execute('PRAGMA wal_checkpoint(TRUNCATE)'); d=sqlite3.connect(os.environ['SYNC_DST']); s.backup(d); d.close(); s.close()" 2>$null
        if ($LASTEXITCODE -eq 0 -and (Test-Path $LocalSnap)) { $snapReady = $true }
    }
    if (-not $snapReady) {
        Copy-Item -Path $Db -Destination $LocalSnap -Force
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
