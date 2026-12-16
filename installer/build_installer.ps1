<#
  Builds dist\StudyAssistant-Setup-<version>.msi — the file to double-click on
  another computer.

    powershell -ExecutionPolicy Bypass -File installer\build_installer.ps1 -Version 1.1.0

  Steps: PyInstaller bundle → add ffmpeg.exe + default_config.yaml → WiX MSI.
  Needs: the project's .venv (with pyinstaller), ffmpeg (full build, for
  subtitle burn-in) on PATH or in FFMPEG_CMD, and the .NET SDK (the WiX
  toolset is installed automatically as a .NET global tool on first use).
#>
param([string]$Version = "1.1.0")
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
$dist = Join-Path $root "dist\StudyAssistant"

Write-Host "== 1/3  Bundling the app (PyInstaller) ==" -ForegroundColor Cyan
# "python -m PyInstaller", not pyinstaller.exe: pip's .exe launchers hard-code
# the venv's original location and break silently if the project is moved.
& "$root\.venv\Scripts\python.exe" -m PyInstaller --noconfirm --log-level WARN StudyAssistant.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

Write-Host "== 2/3  Adding ffmpeg and default settings ==" -ForegroundColor Cyan
$ff = $env:FFMPEG_CMD
if (-not $ff) {
    # Prefer the real binary over WinGet's link (a link would copy as a stub).
    $ff = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Gyan.FFmpeg*\*\bin\ffmpeg.exe" `
            -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $ff) { $ff = (Get-Command ffmpeg -ErrorAction Stop).Source }
Copy-Item $ff (Join-Path $dist "ffmpeg.exe") -Force
Copy-Item "$root\installer\default_config.yaml" $dist -Force
# A config.yaml beside the exe would switch the app to "portable" mode
# (data next to the exe) — which can't work inside Program Files.
Remove-Item (Join-Path $dist "config.yaml") -ErrorAction SilentlyContinue

Write-Host "== 3/3  Building the MSI (WiX) ==" -ForegroundColor Cyan
$env:DOTNET_ROLL_FORWARD = "Major"   # WiX 5 targets .NET 6; newer runtimes are fine
if (-not (Get-Command wix -ErrorAction SilentlyContinue)) {
    dotnet tool install --global wix --version 5.0.2
    $env:PATH += ";$env:USERPROFILE\.dotnet\tools"
}
wix extension add -g WixToolset.UI.wixext/5.0.2 | Out-Null
wix extension add -g WixToolset.Util.wixext/5.0.2 | Out-Null
$msi = Join-Path $root "dist\StudyAssistant-Setup-$Version.msi"
wix build "$root\installer\StudyAssistant.wxs" -arch x64 `
    -ext WixToolset.UI.wixext -ext WixToolset.Util.wixext `
    -d Version=$Version -d "DistDir=$dist" `
    -d "IconFile=$root\assets\icon.ico" -d "LicenseRtf=$root\installer\license.rtf" `
    -o $msi
if ($LASTEXITCODE -ne 0) { throw "WiX build failed" }
Write-Host ("Done: {0}  ({1:N0} MB)" -f $msi, ((Get-Item $msi).Length / 1MB)) -ForegroundColor Green
