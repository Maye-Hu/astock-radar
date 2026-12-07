Option Explicit
Dim shell, fso, scriptDir, rootDir, pythonExe, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
rootDir = fso.GetParentFolderName(scriptDir)
pythonExe = rootDir & "\.venv\Scripts\python.exe"

cmd = """" & pythonExe & """ -m uvicorn app.main:app --host 127.0.0.1 --port 8765"
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = rootDir
shell.Run cmd, 0, False
