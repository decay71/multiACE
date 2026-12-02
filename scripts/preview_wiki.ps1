# Preview the wiki (wiki/) locally, with live reload.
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
Write-Host "Open http://127.0.0.1:$Port/Home/"
$conf = Join-Path $work 'mkdocs.yml'
& $py (Join-Path $root 'scripts\wiki_conf.py') (Join-Path $root 'wiki') $conf
if ($LASTEXITCODE -ne 0) { throw 'could not build mkdocs.yml' }
& $py -m mkdocs serve -f $conf -a "127.0.0.1:$Port"
