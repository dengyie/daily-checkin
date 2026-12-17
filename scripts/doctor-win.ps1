# Run daily-checkin Doctor self-check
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

foreach ($k in @("DAILY_CHECKIN_SYNC_MODE", "DAILY_CHECKIN_PANEL_AUTHORITY", "DAILY_CHECKIN_PANEL_URL", "DAILY_CHECKIN_DISPATCH_CALLBACK_URL", "DAILY_CHECKIN_DISPATCH_TOKEN", "DAILY_CHECKIN_NODE_NAME")) {
    if (-not [Environment]::GetEnvironmentVariable($k, "Process")) {
        $v = [Environment]::GetEnvironmentVariable($k, "User")
        if ($v) { [Environment]::SetEnvironmentVariable($k, $v, "Process") }
    }
}

$PythonExe = if (Test-Path "E:\code\conda\python.exe") { "E:\code\conda\python.exe" } else { "python" }
Set-Location "E:\project\daily-checkin"
& $PythonExe stealth_checkin_runner.py --doctor
