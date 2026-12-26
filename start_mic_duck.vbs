' MicDuck launcher: start the tray app hidden (no console window).
' Keep this file ASCII only. WSH reads .vbs in the system ANSI code page,
' so non-ASCII text here would be garbled.
Option Explicit
Dim fso, shell, baseDir, pythonExe, mainPy
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonExe = baseDir & "\.venv\Scripts\pythonw.exe"
mainPy = baseDir & "\main.py"
shell.CurrentDirectory = baseDir
shell.Run """" & pythonExe & """ """ & mainPy & """", 0, False
