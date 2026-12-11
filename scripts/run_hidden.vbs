' Zero-flash hidden launcher for Windows Scheduled Tasks (runs target .cmd/.exe with SW_HIDE and preserves exit code).
Option Explicit

Dim shell, args, i, target, cmdLine, rc
Set args = WScript.Arguments
If args.Count < 1 Then
  WScript.Quit 2
End If

target = args(0)
cmdLine = """" & target & """"
For i = 1 To args.Count - 1
  cmdLine = cmdLine & " """ & Replace(args(i), """", """""") & """"
Next

Set shell = CreateObject("WScript.Shell")
If LCase(Right(target, 4)) = ".cmd" Or LCase(Right(target, 4)) = ".bat" Then
  rc = shell.Run("cmd.exe /d /c """ & cmdLine & """", 0, True)
Else
  rc = shell.Run(cmdLine, 0, True)
End If
WScript.Quit rc
