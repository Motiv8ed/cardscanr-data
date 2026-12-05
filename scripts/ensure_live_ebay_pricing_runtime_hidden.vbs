' Hidden launcher for Task Scheduler — no visible console window.
' CardScanR live eBay ensure (worker + scheduler). Does not change pricing behavior.
Option Explicit
Dim sh, fso, ps1, cmd, exitCode
Set fso = CreateObject("Scripting.FileSystemObject")
ps1 = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "ensure_live_ebay_pricing_runtime.ps1")
If Not fso.FileExists(ps1) Then WScript.Quit 2
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & ps1 & """ -Component both"
' Wait=True so Task Scheduler tracks completion and IgnoreNew can block overlap.
exitCode = sh.Run(cmd, 0, True)
WScript.Quit exitCode
