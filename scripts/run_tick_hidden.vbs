' Run a command with a hidden window (no flashing console window).
' Usage: wscript.exe //B //Nologo run_tick_hidden.vbs <exe> <workdir> [args...]
Option Explicit

Dim sh, exePath, workDir, cmd, i
Set sh = CreateObject("WScript.Shell")

If WScript.Arguments.Count < 2 Then
    WScript.Quit 2
End If

exePath = WScript.Arguments(0)
workDir = WScript.Arguments(1)
cmd = Chr(34) & exePath & Chr(34)
For i = 2 To WScript.Arguments.Count - 1
    cmd = cmd & " " & WScript.Arguments(i)
Next

sh.CurrentDirectory = workDir
' 0 = hidden window, True = wait for exit and return its exit code
WScript.Quit sh.Run(cmd, 0, True)
