param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Check','Update','Status','Rollback')]
    [string]$Action,
    [string]$Repo,
    [string]$Control,
    [string]$Uv
)
$arguments = @((Join-Path $PSScriptRoot 'production_update.py'), $Action)
if ($Repo) { $arguments += @('--repo', $Repo) }
if ($Control) { $arguments += @('--control', $Control) }
if ($Uv) { $arguments += @('--uv', $Uv) }
if ($env:PAMS_TOOL_PYTHON) {
    & $env:PAMS_TOOL_PYTHON @arguments
} else {
    & py -3.12 @arguments
}
exit $LASTEXITCODE
