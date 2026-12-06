Option Explicit
Dim shell, rc
Set shell = CreateObject("WScript.Shell")
rc = shell.Run("powershell.exe -NoProfile -ExecutionPolicy Bypass -File ""E:\project\daily-checkin\scripts\run-checkin-win.ps1""", 0, True)
WScript.Quit rc
