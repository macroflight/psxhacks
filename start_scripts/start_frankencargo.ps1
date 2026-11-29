param(
    # The sim's own router port: startsim_slave.ps1 passes the slave
    # router's. Without it (restart_frankencargo.ps1 run by hand) the slave
    # router's too: frankencargo runs on slave sims only.
    [int]$Port = 0
)

. "$PSScriptRoot\common.ps1"

$Host.UI.RawUI.WindowTitle = "FrankenCARGO"

$repo = Resolve-AddonRepo $FrankencargoRepo
$env:PYTHONPATH = $repo

if ($Port -eq 0) { $Port = $FrankenrouterSlavePort }

# --psx-port-override forces this sim's router port, regardless of any
# --psx-port set in $FrankencargoOptions.
Invoke-WindowPosition "frankencargo"
& $PsxhacksPython "$repo\frankencargo.py" @FrankencargoOptions "--psx-port-override=$Port"
