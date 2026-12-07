Option Explicit
Dim shell, fso, scriptDir, pythonExe, syncScript, cmd, exitCode

Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
Dim rootDir
rootDir = fso.GetParentFolderName(scriptDir)

pythonExe = rootDir & "\.venv\Scripts\python.exe"
syncScript = scriptDir & "\run_daily_sync.py"
cmd = """" & pythonExe & """ """ & syncScript & """"

Set shell = CreateObject("WScript.Shell")
exitCode = shell.Run(cmd, 0, True)
WScript.Quit exitCode
