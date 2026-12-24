' Watchdog wrapper - silently calls logon-handoff.ps1
' Runs hidden: no console flash
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run "powershell.exe -ExecutionPolicy Bypass -WindowStyle Hidden -NoLogo -NonInteractive -File ""C:\Users\Lenovo\.claude\skills\wechat-claude-code\scripts\logon-handoff.ps1"" -NoSelfDispatch", 0, False
