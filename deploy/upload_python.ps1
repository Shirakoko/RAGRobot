param(
    [string]$Server,
    [switch]$CheckOnly,
    [switch]$BatchMode
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$helper = Join-Path $PSScriptRoot 'apply_python.py'
$bundle = $null

try {
    $sshOptions = @('-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=15')
    if ($BatchMode) {
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        $sshOptions += @('-o', 'BatchMode=yes')
    }
    $python = Join-Path $repo '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'The local .venv is missing. Set up the robot locally before uploading.'
    }

    $listed = @(git.exe -c core.quotePath=false -C $repo ls-files -t --cached --others --exclude-standard -- bot.py config.py build_knowledge.py check_knowledge.py rag/ utils/ document_actions/)
    if ($LASTEXITCODE -ne 0) { throw 'Could not list the local Python files with Git.' }
    $sourcePattern = '^(?:bot\.py|config\.py|build_knowledge\.py|check_knowledge\.py|(?:rag|utils|document_actions)/(?:[A-Za-z_][A-Za-z_0-9]*/)*[A-Za-z_][A-Za-z_0-9]*\.py)$'
    $files = @(foreach ($entry in $listed) {
        $file = $entry.Substring(2)
        if ($file -cnotmatch $sourcePattern) { continue }
        # A sparse checkout must not be mistaken for a full source snapshot.
        if ($entry.StartsWith('S ')) { throw "Cannot mirror a partial checkout: $file is marked skip-worktree." }
        if (Test-Path -LiteralPath (Join-Path $repo $file) -PathType Leaf) { $file }
    })
    $files = @($files | Sort-Object -Unique -CaseSensitive)
    if (-not $files.Count) { throw 'No eligible Python files were found.' }

    $id = [guid]::NewGuid().ToString('N')
    $bundle = Join-Path ([IO.Path]::GetTempPath()) "rag-python-$id.tar.gz"
    Write-Host '[1/3] Packing and checking the local Python files...'
    & tar.exe -czf $bundle -C $repo @files
    if ($LASTEXITCODE -ne 0) { throw 'Could not pack the Python files.' }
    & $python -B $helper --check $bundle
    if ($LASTEXITCODE -ne 0) { throw 'Local Python check failed. Nothing was uploaded.' }
    if ($CheckOnly) { exit 0 }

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

    $remoteBundle = "/opt/sptaskrobot/.python-upload-$id.tar.gz"
    Write-Host "[2/3] Staging the code on $Server..."
    & scp.exe @sshOptions $bundle "${Server}:$remoteBundle"
    if ($LASTEXITCODE -ne 0) { throw 'Archive upload failed. Live code has not been changed.' }

    Write-Host '[3/3] Checking the cloud bot is stopped, then backing up and mirroring the code...'
    $encoded = [Convert]::ToBase64String([IO.File]::ReadAllBytes($helper))
    $command = "printf '%s' '$encoded' | base64 -d | /opt/sptaskrobot/.venv/bin/python -B - --apply '$remoteBundle'"
    & ssh.exe @sshOptions $Server $command
    if ($LASTEXITCODE -ne 0) { throw 'The server did not confirm the code update. Read the output above before retrying.' }
    Write-Host 'Done. This script did not start the bot. Start it from Ubuntu when ready.'
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($bundle -and (Test-Path -LiteralPath $bundle -PathType Leaf)) {
        Remove-Item -LiteralPath $bundle -ErrorAction SilentlyContinue
    }
}
