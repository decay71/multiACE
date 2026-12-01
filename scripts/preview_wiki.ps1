# Preview the docs site (wiki/ + mkdocs.yml) locally, with live reload.
# Usage: scripts\preview_wiki.ps1 [-Port 8000]
# The venv lives in a temp folder, so nothing is written to the repo.
param([int]$Port = 8000)

$root = Split-Path -Parent $PSScriptRoot
$work = Join-Path $env:TEMP 'multiace-wiki-preview'
$py = Join-Path $work 'venv\Scripts\python.exe'

if (-not (Test-Path $py)) {
    if (Get-Command py -ErrorAction SilentlyContinue) { py -3 -m venv (Join-Path $work 'venv') }
    else { python -m venv (Join-Path $work 'venv') }
}

# Reinstall only when the pinned versions change.
$req = Join-Path $root 'scripts\wiki-requirements.txt'
$stamp = Join-Path $work 'installed.txt'
if (-not (Test-Path $stamp) -or (Get-Content $req -Raw) -ne (Get-Content $stamp -Raw)) {
    & $py -m pip install --quiet -r $req
    if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
    Copy-Item $req $stamp
}

$env:NO_MKDOCS_2_WARNING = '1'
Write-Host "Open http://127.0.0.1:$Port/multiACE/"
Push-Location $root
try { & $py -m mkdocs serve -a "127.0.0.1:$Port" } finally { Pop-Location }
