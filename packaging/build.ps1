param(
    [Parameter(Mandatory)] [string]$MakeNsis,
    [string]$Python = 'python',
    [ValidatePattern('^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$')] [string]$Version = '0.1.0',
    [switch]$Pilot
)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
Push-Location -LiteralPath $root
try {
    & $Python -c "import struct, sys; assert sys.platform == 'win32' and struct.calcsize('P') == 8, 'Se requiere Python Windows x64'"
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo validar Python.' }
    $versionDir = New-Item -Path (Join-Path $root 'build/version') -ItemType Directory -Force
    $versionFile = Join-Path $versionDir.FullName 'app-version.txt'
    $icon = Join-Path $root 'mostrador/icono.ico'
    $logo = Join-Path $root 'mostrador/logo.png'
    Set-Content -LiteralPath $versionFile -Value $Version -Encoding Ascii
    & $Python -m PyInstaller --noconfirm --onedir --windowed --name Mostral `
        --icon $icon --add-data "${icon}:mostrador" --add-data "${logo}:mostrador" `
        --add-data "${versionFile}:mostrador" `
        --paths $root --distpath (Join-Path $root 'dist') `
        --workpath (Join-Path $root 'build') --specpath (Join-Path $root 'build') `
        (Join-Path $root 'mostrador/__main__.py')
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo empaquetar Mostral.' }

    $app = Join-Path $root 'dist/Mostral'
    $destination = Join-Path $root 'dist'
    $defines = @()
    if ($Pilot) {
        $destination = (New-Item -ItemType Directory -Path (Join-Path $destination 'piloto') -Force).FullName
        $defines += '/DPILOT_BUILD'
    }
    $out = Join-Path $destination "Mostral-$Version-windows-x64.exe"
    & $MakeNsis "/DAPP_VERSION=$Version" "/DAPP_DIR=$app" "/DOUTPUT_EXE=$out" "/DAPP_ICON=$icon" `
        @defines (Join-Path $PSScriptRoot 'mostrador.nsi')
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo generar el instalador.' }
    Get-FileHash -LiteralPath $out -Algorithm SHA256
} finally {
    Pop-Location
}
