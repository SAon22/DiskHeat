<#
.SYNOPSIS
    Rebuild dist\DiskLens.exe (standalone, no console) and the "DiskLens" Desktop shortcut.

.DESCRIPTION
    Everything stays inside this project folder:
      .build-venv\   private Python environment with PyInstaller + Pillow (created on first run)
      build\         PyInstaller work files and generated .spec
      dist\          DiskLens.exe  <- the standalone executable
    Your global Python installation is not modified.

.EXAMPLE
    .\build.ps1                 # tests + build + shortcut
    .\build.ps1 -SkipTests      # faster rebuild
    .\build.ps1 -RegenerateIcon # redraw disklens\assets\disklens.ico first
    .\build.ps1 -NoShortcut     # don't touch the Desktop
#>
param(
    [switch]$SkipTests,
    [switch]$RegenerateIcon,
    [switch]$NoShortcut
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location $root

function Invoke-Step([string]$what, [scriptblock]$cmd) {
    Write-Host "==> $what" -ForegroundColor Cyan
    & $cmd
    if ($LASTEXITCODE) { throw "$what failed (exit code $LASTEXITCODE)" }
}

$venv = Join-Path $root '.build-venv'
$py = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $py)) {
    Invoke-Step 'Creating build environment (.build-venv)' { python -m venv $venv }
}
Invoke-Step 'Installing build tools' {
    & $py -m pip install --disable-pip-version-check -q -r (Join-Path $root 'packaging\requirements-build.txt')
}

$ico = Join-Path $root 'disklens\assets\disklens.ico'
if ($RegenerateIcon -or -not (Test-Path $ico)) {
    Invoke-Step 'Generating icon' { & $py (Join-Path $root 'packaging\make_icon.py') }
}

if (-not $SkipTests) {
    Invoke-Step 'Running tests' { & $py -m unittest discover -s tests -t . -q }
}

Invoke-Step 'Building dist\DiskLens.exe' {
    & $py -m PyInstaller --noconfirm --clean --log-level WARN `
        --onefile --windowed --name DiskLens `
        --icon $ico `
        --add-data "$ico;disklens\assets" `
        --paths $root `
        --distpath (Join-Path $root 'dist') `
        --workpath (Join-Path $root 'build') `
        --specpath (Join-Path $root 'build') `
        (Join-Path $root 'packaging\launch.py')
}
$exe = Join-Path $root 'dist\DiskLens.exe'
if (-not (Test-Path $exe)) { throw "Build finished but $exe is missing" }
$mb = '{0:N1}' -f ((Get-Item $exe).Length / 1MB)
Write-Host "Built $exe ($mb MB)" -ForegroundColor Green

if (-not $NoShortcut) {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $lnk = Join-Path $desktop 'DiskLens.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($lnk)
    $sc.TargetPath = $exe
    $sc.WorkingDirectory = Split-Path $exe
    $sc.IconLocation = "$exe,0"
    $sc.Description = 'DiskLens - disk space analyzer'
    $sc.Save()
    Write-Host "Shortcut: $lnk" -ForegroundColor Green
}
