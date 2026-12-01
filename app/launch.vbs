Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(appDir)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = root
cmd = """" & root & "\venv\Scripts\pythonw.exe"" """ & appDir & "\main.py"""
For Each a In WScript.Arguments
  cmd = cmd & " """ & a & """"
Next
sh.Run cmd, 1, False
