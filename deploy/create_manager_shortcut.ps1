$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$manager = Join-Path $PSScriptRoot 'robot_manager.py'
$python = Join-Path $repo '.venv\Scripts\pythonw.exe'

if (-not (Test-Path -LiteralPath $manager -PathType Leaf)) {
    throw 'The robot manager script was not found.'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $windowlessPython = Get-Command pythonw.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $windowlessPython) { throw 'Python was not found. Install Python with Tkinter first.' }
    $python = $windowlessPython[0].Source
}

# Use escapes so Windows PowerShell 5.1 also reads this file correctly without a BOM.
$name = [regex]::Unescape('\u673a\u5668\u4eba\u7ba1\u7406.lnk')
$path = Join-Path $repo $name
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($path)
$shortcut.TargetPath = $python
$shortcut.Arguments = '-B "' + $manager + '"'
$shortcut.WorkingDirectory = $repo
$shortcut.Description = 'Open the Feishu RAG Robot Manager'
$shortcut.Save()
Write-Output $path
