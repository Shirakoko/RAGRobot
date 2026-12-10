param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'stop', 'status')]
    [string]$Action,
    [string]$Server,
    [switch]$BatchMode,
    [switch]$TakeOver,
    [string]$StateFile
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$serverFile = Join-Path $repo 'local_state\knowledge_upload_server.txt'
$unit = 'sptaskrobot.service'

try {
    $sshOptions = @('-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=15')
    if ($BatchMode) {
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $sshOptions += @('-o', 'BatchMode=yes')
    }
    if (-not $Server -and (Test-Path -LiteralPath $serverFile -PathType Leaf)) {
        $Server = [IO.File]::ReadAllText($serverFile).Trim()
    }
    if (-not $Server) {
        if ($BatchMode) { throw 'No SSH target configured.' }
        $Server = Read-Host 'Server public IP or user@host (default user: ubuntu)'
    }
    $Server = $Server.Trim()
    if ($Server -notmatch '^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*$') {
        throw 'Enter a server IP or user@host, without a URL, port or spaces.'
    }
    if ($Server -notlike '*@*') { $Server = "ubuntu@$Server" }

    $show = "systemctl show --no-pager --property=LoadState,ActiveState,SubState $unit"
    $command = $show
    $expected = $null
    switch ($Action) {
        'start' {
            $helper = Join-Path $PSScriptRoot 'start_robot.py'
            $encoded = [Convert]::ToBase64String([IO.File]::ReadAllBytes($helper))
            $mode = if ($TakeOver) { 'takeover' } else { '' }
            $command = "printf '%s' '$encoded' | /usr/bin/base64 -d | /usr/bin/python3 -B - $mode"
            $expected = 'active'
        }
        'stop'  { $command = "sudo -n systemctl stop $unit && $show"; $expected = 'inactive' }
    }

    Write-Host "[$Action] $unit on $Server"
    $state = @(& ssh.exe @sshOptions $Server $command)
    $sshExit = $LASTEXITCODE
    foreach ($line in $state) { Write-Host $line }
    if ($StateFile -and $sshExit -ne 255 -and ($state -cmatch '^LoadState=\S+$')) {
        [IO.File]::WriteAllLines($StateFile, [string[]]$state)
    }
    if ($sshExit -eq 255) {
        throw 'SSH connection failed or was lost. Check the messages above and use status before retrying.'
    }
    if ($Action -eq 'status' -and $state -ccontains 'LoadState=not-found') {
        exit 0
    }
    if ($Action -eq 'start' -and $sshExit -eq 10) {
        # The normal start found a manual bot and did not stop it.
        exit 10
    }
    if ($sshExit -ne 0) {
        if ($Action -eq 'start') { throw 'The robot did not start. See the setup or startup error above.' }
        throw 'The remote command failed. Check that the service exists and that start/stop are allowed with sudo -n.'
    }
    if ($state -cnotcontains 'LoadState=loaded') {
        throw "$unit is not loaded. This script does not manage manually started bot processes."
    }
    if (-not ($state -cmatch '^ActiveState=\S+$')) {
        throw 'The server did not return a service state.'
    }
    if ($expected -and ($state -cnotcontains "ActiveState=$expected")) {
        throw "The service did not reach ActiveState=$expected. Check the state above and the Ubuntu service logs."
    }
    if ($Action -eq 'start' -and ($state -cnotcontains 'SubState=running')) {
        throw 'The service did not reach SubState=running.'
    }
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
