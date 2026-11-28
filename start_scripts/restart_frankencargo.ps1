param(
    [int]$Port = 0
)

. "$PSScriptRoot\stop_frankencargo.ps1"
. "$PSScriptRoot\start_frankencargo.ps1" -Port $Port
