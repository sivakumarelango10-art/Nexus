' Starts a console program with no window, waits for it and returns its exit code.
'
' Usage (Task Scheduler action):
'   wscript.exe //B //Nologo run_hidden.vbs <program> [arguments...]
'
' Why: on Windows 11 with the default terminal set to "Let Windows decide", a console program
' that Task Scheduler starts in the signed-in session is handed to Windows Terminal, which opens
' a visible window even for `powershell.exe -WindowStyle Hidden`. Closing that window sends
' CTRL_CLOSE_EVENT and the task ends with 0xC000013A (the sign-in health check after the real
' restarts of 2026-12-07 and 2026-12-08, docs/operations/REAL_REBOOT_VERIFICATION.md).
' A program started hidden (SW_HIDE) gets a console without a window and is not handed to
' Windows Terminal (measured). `conhost.exe --headless` also hides it but always returns 0, so the
' task's Last Run Result would no longer mean anything; this launcher passes the code through.
'
' Exit code: the program's own, or 126 if the program could not be started.
Option Explicit
Dim shell, cmd, i, code
If WScript.Arguments.Count = 0 Then WScript.Quit 126
cmd = ""
For i = 0 To WScript.Arguments.Count - 1
    cmd = cmd & " " & Quote(WScript.Arguments(i))
Next
Set shell = CreateObject("WScript.Shell")
On Error Resume Next
code = shell.Run(Mid(cmd, 2), 0, True)
If Err.Number <> 0 Then WScript.Quit 126
On Error GoTo 0
WScript.Quit code

' One argument quoted for CommandLineToArgvW: backslashes before a quote are doubled, quotes
' are escaped with a backslash, and trailing backslashes are doubled before the closing quote.
Function Quote(arg)
    Dim out, ch, slashes, j
    If Len(arg) > 0 And InStr(arg, " ") = 0 And InStr(arg, vbTab) = 0 And InStr(arg, """") = 0 Then
        Quote = arg
        Exit Function
    End If
    out = """"
    slashes = 0
    For j = 1 To Len(arg)
        ch = Mid(arg, j, 1)
        If ch = "\" Then
            slashes = slashes + 1
        ElseIf ch = """" Then
            out = out & String(slashes * 2 + 1, "\") & """"
            slashes = 0
        Else
            out = out & String(slashes, "\") & ch
            slashes = 0
        End If
    Next
    Quote = out & String(slashes * 2, "\") & """"
End Function
