Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
appPy = fso.BuildPath(appDir, "app.py")

localPyw = fso.BuildPath(appDir, ".venv\Scripts\pythonw.exe")

If fso.FileExists(localPyw) Then
    pyw = localPyw
Else
    pyw = "pythonw.exe"
End If

sh.CurrentDirectory = appDir
sh.Run """" & pyw & """ """ & appPy & """", 0, False
