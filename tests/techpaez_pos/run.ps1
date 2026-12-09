param(
    [string]$Python = 'python',
    [string]$ArcaSource = '.local/arca-most25-source',
    [string]$DysSource = '.local/dys-most25-source',
    [ValidateRange(1, 10)][int]$Runs = 2,
    [switch]$Prices
)
$ErrorActionPreference = 'Stop'
$env:MOST26_ARCA_SOURCE = (Resolve-Path -LiteralPath $ArcaSource).Path.Replace('\', '/')
$env:MOST26_DYS_SOURCE = (Resolve-Path -LiteralPath $DysSource).Path.Replace('\', '/')
$qa = @('compose','--env-file','NUL','-p','mostral-pos26-qa','-f','tests/techpaez_pos/compose.yml')
$testFile = if ($Prices) { 'prices.py' } else { 'run.py' }
$task = if ($Prices) { 'MOST-27' } else { 'MOST-26' }
$logs = New-Item -ItemType Directory -Force -Path ".local/$($task.ToLowerInvariant())"
foreach ($run in 1..$Runs) {
    docker @qa down
    if ($LASTEXITCODE) { throw "No se pudo retirar el ensayo anterior de $task" }
    try {
        docker @qa up -d --pull never --no-build
        if ($LASTEXITCODE) { throw 'No se pudo iniciar la instancia descartable' }
        $ready = $false
        foreach ($attempt in 1..25) {
            try {
                $arca = Invoke-RestMethod 'http://127.0.0.1:18826/health' -TimeoutSec 2
                $dys = Invoke-WebRequest 'http://127.0.0.1:18827/' -TimeoutSec 2
                if ($arca.environment -eq 'test' -and $arca.integrations -eq 'mock' -and $dys.StatusCode -eq 200) {
                    $ready = $true
                    break
                }
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
        if (-not $ready) {
            docker @qa logs --tail 25 arca dys
            throw 'Los servicios ficticios no están disponibles'
        }
        $log = Join-Path $logs.FullName "corrida-$run.log"
        & $Python -X utf8 "tests/techpaez_pos/$testFile" *> $log
        $result = $LASTEXITCODE
        Get-Content -LiteralPath $log
        if ($result) { throw "Falló la corrida $run de $task con código $result" }
    } finally {
        docker @qa down
    }
}
