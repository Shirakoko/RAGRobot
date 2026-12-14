param(
    [string]$Server,
    [switch]$CheckOnly,
    [switch]$Rollback,
    [switch]$BatchMode,
    [string]$Snapshot
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$stage = $null
$temporarySnapshot = $null
$sshOptions = @('-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=20')
if ($BatchMode) { $sshOptions += @('-o', 'BatchMode=yes') }

try {
    if ($Rollback -and $CheckOnly) { throw 'Use either -Rollback or -CheckOnly.' }
    if (-not $Rollback) {
        if ($Snapshot) {
            if (-not (Test-Path -LiteralPath $Snapshot -PathType Leaf)) { throw 'Diagnostic snapshot was not found.' }
            $Snapshot = (Resolve-Path -LiteralPath $Snapshot).Path
        }
        $python = Join-Path $repo '.venv\Scripts\python.exe'
        Push-Location -LiteralPath $repo
        try {
            if ($Snapshot) {
                & $python -B -m rag.diagnostic_index check --input $Snapshot
                if ($LASTEXITCODE -ne 0) { throw 'Invalid local snapshot. Nothing was uploaded.' }
            } else {
                $temporarySnapshot = Join-Path ([IO.Path]::GetTempPath()) "rag-diagnostic-$([guid]::NewGuid().ToString('N')).json"
                Write-Host 'Scanning the task editor source directory as it is now...'
                & $python -B -m rag.diagnostic_index build --output $temporarySnapshot
                if ($LASTEXITCODE -ne 0) { throw 'Cannot index the source directory. Nothing was uploaded.' }
                $Snapshot = $temporarySnapshot
            }
        } finally {
            Pop-Location
        }
        if ($CheckOnly) { exit 0 }
    }

    $serverFile = Join-Path $repo 'local_state\knowledge_upload_server.txt'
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

    $arguments = 'rollback'
    if (-not $Rollback) {
        $id = [guid]::NewGuid().ToString('N')
        $digest = (Get-FileHash -LiteralPath $Snapshot -Algorithm SHA256).Hash.ToLowerInvariant()
        $remoteStage = "/opt/sptaskrobot/.diagnostic-upload-$id"
        & ssh.exe @sshOptions $Server "umask 077 && mkdir -m 700 -- '$remoteStage'"
        if ($LASTEXITCODE -ne 0) { throw 'Could not create a private staging directory.' }
        $stage = $remoteStage
        & scp.exe @sshOptions $Snapshot "${Server}:$stage/snapshot.json"
        if ($LASTEXITCODE -ne 0) { throw 'Upload failed. The live snapshot was not changed.' }
        $arguments = "publish '$id' '$digest'"
    }

    $script = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'apply_diagnostics.sh')).Replace("`r`n", "`n")
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($script))
    & ssh.exe @sshOptions $Server "printf '%s' '$encoded' | base64 -d | /bin/bash -s -- $arguments"
    if ($LASTEXITCODE -ne 0) { throw 'The server did not confirm the diagnostic snapshot switch.' }
    $stage = $null
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($temporarySnapshot -and (Test-Path -LiteralPath $temporarySnapshot -PathType Leaf)) {
        Remove-Item -LiteralPath $temporarySnapshot -ErrorAction SilentlyContinue
    }
    if ($stage) {
        # Only clean this invocation's confirmed UUID staging directory.
        & ssh.exe @sshOptions $Server "if test -d '$stage' && ! test -L '$stage'; then rm -f -- '$stage/snapshot.json'; rmdir -- '$stage'; fi"
    }
}
