$ErrorActionPreference = 'Stop'
$control = Split-Path -Parent $MyInvocation.MyCommand.Path
$layout = Get-Content -LiteralPath (Join-Path $control 'update-layout.json') -Raw |
    ConvertFrom-Json
$pointer = Join-Path $control $layout.release_pointer
$release = (Get-Content -LiteralPath $pointer -Raw).Trim()
$python = Join-Path $release '.venv\Scripts\python.exe'
$app = Join-Path $release 'app.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
    -not (Test-Path -LiteralPath $app -PathType Leaf)) {
    throw 'Release Runtime or app.py is unavailable'
}

$checkoutSha = $null
if (Test-Path -LiteralPath (Join-Path $release '.git')) {
    $checkoutSha = (& git -C $release rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Release Git checkout is invalid' }
}
$exportedSha = $null
$metadata = Join-Path $release 'release-git.txt'
if (Test-Path -LiteralPath $metadata -PathType Leaf) {
    $exportedSha = ((Get-Content -LiteralPath $metadata -TotalCount 1).Trim())
}
if ($checkoutSha -and $exportedSha -and $checkoutSha -ne $exportedSha) {
    throw 'Release Git metadata mismatch'
}
$expectedCommit = if ($checkoutSha) { $checkoutSha } else { $exportedSha }
if (-not $expectedCommit -or $expectedCommit -notmatch '^[0-9a-f]{40}$') {
    throw 'Release SHA unavailable'
}

$pidFile = Join-Path $control $layout.pid_file
$attestation = Join-Path $control $layout.attestation
$port = if ($layout.port) { [int]$layout.port } else { 8501 }
if (Test-Path -LiteralPath $pidFile) {
    $existing = [int](Get-Content -LiteralPath $pidFile -Raw)
    if (Get-Process -Id $existing -ErrorAction SilentlyContinue) {
        throw "PAMS already running as PID $existing"
    }
    Remove-Item -LiteralPath $pidFile -Force
}
if (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $port `
        -State Listen -ErrorAction SilentlyContinue) {
    throw "Port $port is already in use"
}
$arguments = @(
    ('"{0}"' -f (Join-Path $control 'launch.py')), '--release', ('"{0}"' -f $release),
    '--expected-commit', $expectedCommit,
    '--config', ('"{0}"' -f $layout.production_env),
    '--port', $port,
    '--pid-file', ('"{0}"' -f $pidFile),
    '--attestation', ('"{0}"' -f $attestation)
)
$logDirectory = Join-Path $control 'logs'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$launcher = Start-Process -FilePath $python -ArgumentList $arguments `
    -WorkingDirectory $release -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDirectory 'production.out.log') `
    -RedirectStandardError (Join-Path $logDirectory 'production.err.log')
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    $listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $port `
        -State Listen -ErrorAction SilentlyContinue
    if ($listener) { break }
    if ($launcher.HasExited) { break }
    Start-Sleep -Milliseconds 250
}
if (-not $listener) {
    if (-not $launcher.HasExited) { Stop-Process -Id $launcher.Id -Force }
    throw 'Runtime listener was not published'
}
$runtimePid = [int]$listener.OwningProcess
Set-Content -LiteralPath $pidFile -Value $runtimePid -Encoding ascii
Write-Output "Started PAMS production runtime PID $runtimePid on http://127.0.0.1:$port"
