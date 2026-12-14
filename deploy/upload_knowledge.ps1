param(
    [string]$Server,
    [switch]$BatchMode,
    [switch]$NoSaveServer
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$stateDirectory = Join-Path $repo 'local_state'
$serverFile = Join-Path $stateDirectory 'knowledge_upload_server.txt'
$rememberServer = $true
$bundle = $null

try {
    $sshOptions = @('-o', 'ConnectTimeout=20')
    if ($BatchMode) {
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $sshOptions += @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes')
    }
    if (-not $Server -and (Test-Path -LiteralPath $serverFile -PathType Leaf)) {
        $Server = [IO.File]::ReadAllText($serverFile).Trim()
        $rememberServer = -not $Server
    }
    if (-not $Server) {
        if ($BatchMode) { throw 'No SSH target configured.' }
        $Server = Read-Host 'Server public IP or user@host (default user: ubuntu)'
    }
    $Server = $Server.Trim()
    if ($Server -notmatch '^(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9.-]*$') {
        throw 'Enter a server IP or user@host, without a URL, port or spaces.'
    }
    if ($Server -notlike '*@*') { $Server = "ubuntu@$Server" }

    $python = Join-Path $repo '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Build the knowledge base on this PC first.' }

    $id = [guid]::NewGuid().ToString('N')
    $bundle = Join-Path ([IO.Path]::GetTempPath()) "rag-knowledge-$id.tar.gz"
    $remoteArchive = "/opt/sptaskrobot/.knowledge-upload-$id.tar.gz"
    $sources = Join-Path $repo 'feishu_sources.json'
    $index = Join-Path $repo 'chroma_db'
    $pointer = Join-Path $index 'feishu\active.json'
    $hashBefore = (Get-FileHash -LiteralPath $sources, $pointer).Hash -join ':'

    Write-Host '[1/4] Checking the local knowledge snapshot...'
    & $python -B (Join-Path $repo 'check_knowledge.py')
    if ($LASTEXITCODE -ne 0) { throw 'Local snapshot check failed. Nothing was uploaded.' }

    Write-Host '[2/4] Packing the source list and published index...'
    & tar.exe -czf $bundle -C $repo feishu_sources.json -C $index feishu
    if ($LASTEXITCODE -ne 0) { throw 'Could not pack the local snapshot. Stop any local build and retry.' }
    if ($hashBefore -ne ((Get-FileHash -LiteralPath $sources, $pointer).Hash -join ':')) {
        throw 'The local snapshot changed while packing. Wait until the build finishes and retry.'
    }

    Write-Host "[3/4] Uploading to $Server (SSH password may be requested)..."
    & scp.exe @sshOptions $bundle "${Server}:$remoteArchive"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed; the live index has not been changed.' }

    Write-Host '[4/4] Checking and switching the server snapshot (SSH password may be requested again)...'
    $script = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'apply_knowledge.sh')).Replace("`r`n", "`n")
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($script))
    $remoteCommand = "printf '%s' '$encoded' | base64 -d | /bin/bash -s -- '$remoteArchive'"
    & ssh.exe @sshOptions $Server $remoteCommand
    if ($LASTEXITCODE -ne 0) { throw 'The server did not confirm success. Read the output above before retrying.' }

    if ($rememberServer -and -not $NoSaveServer) {
        try {
            New-Item -ItemType Directory -Path $stateDirectory -Force | Out-Null
            [IO.File]::WriteAllText($serverFile, $Server + [Environment]::NewLine)
        } catch {
            Write-Warning "Upload succeeded, but the server address could not be saved to $serverFile."
        }
    }

    Write-Host 'Done. Send a Feishu question that should match the updated content.'
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($bundle -and (Test-Path -LiteralPath $bundle -PathType Leaf)) {
        Remove-Item -LiteralPath $bundle -ErrorAction SilentlyContinue
    }
}
