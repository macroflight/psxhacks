. "$PSScriptRoot\common.ps1"

$Host.UI.RawUI.WindowTitle = "Stop FrankenCARGO"
KillPythonScript "frankencargo.py"
