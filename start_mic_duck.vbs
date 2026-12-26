' MicDuck launcher: start the tray app hidden (no console window).
' Keep this file ASCII only. WSH reads .vbs in the system ANSI code page,
' so non-ASCII text here would be garbled.
Option Explicit
Dim shell
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = "F:\Projects\mic-duck"
shell.Run """F:\Projects\mic-duck\.venv\Scripts\pythonw.exe"" ""F:\Projects\mic-duck\main.py""", 0, False
