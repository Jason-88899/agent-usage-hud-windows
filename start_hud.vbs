Option Explicit

Dim shell, fso, baseDir, pyExe, mainPy, args, i, cmd
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyExe = fso.BuildPath(baseDir, ".venv\Scripts\pythonw.exe")
If Not fso.FileExists(pyExe) Then
    pyExe = fso.BuildPath(baseDir, ".venv\Scripts\python.exe")
End If
If Not fso.FileExists(pyExe) Then
    pyExe = "pythonw.exe"
End If

mainPy = fso.BuildPath(baseDir, "main.py")
args = ""
For i = 0 To WScript.Arguments.Count - 1
    args = args & " """ & WScript.Arguments(i) & """"
Next

cmd = """" & pyExe & """ """ & mainPy & """" & args
shell.CurrentDirectory = baseDir
shell.Run cmd, 0, False
