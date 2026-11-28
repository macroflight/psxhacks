param(
    # The sim's own router port: startsim_master.ps1 passes the master
    # router's, startsim_slave.ps1 the slave router's.
    [int]$Port = 0
)

. "$PSScriptRoot\common.ps1"

$Host.UI.RawUI.WindowTitle = "FrankenCARGO"

$repo = Resolve-AddonRepo $FrankencargoRepo
$env:PYTHONPATH = $repo

if ($Port -eq 0) { $Port = $FrankenrouterMasterPort }

# --psx-port-override forces this sim's router port, regardless of any
# --psx-port set in $FrankencargoOptions.
Invoke-WindowPosition "frankencargo"
& $PsxhacksPython "$repo\frankencargo.py" @FrankencargoOptions "--psx-port-override=$Port"
