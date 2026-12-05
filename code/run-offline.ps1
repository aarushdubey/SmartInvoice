param(
    [ValidateSet('serve','test','batch')][string]$Mode = 'serve',
    [string]$Output = 'artifacts/generated',
    [int]$Port = 8080
)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) {
        $systemPython = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($systemPython) {
            & $systemPython.Source -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 11) and sys.maxsize > 2**32 else 1)'
        }
        if ($systemPython -and $LASTEXITCODE -eq 0) {
            & $systemPython.Source -m venv .venv
        }
        else {
            py -3.11 -m venv .venv
        }
        if ($LASTEXITCODE) { throw 'Install Python 3.11 x64 before the event.' }
    }
    & $python -m pip install --quiet --disable-pip-version-check --no-index --find-links code/vendor/linux --find-links code/vendor/windows -r code/requirements.txt
    if ($LASTEXITCODE) { throw 'Offline dependency installation failed.' }
    $env:PYTHONPATH = (Join-Path (Get-Location) 'code/src')
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if ($Mode -eq 'test') { & $python -m pytest -q -p no:cacheprovider }
    elseif ($Mode -eq 'batch') { & $python -m smartinvoice --batch $Output }
    else { & $python -m smartinvoice --port $Port }
    if ($LASTEXITCODE) { throw "SmartInvoice exited with code $LASTEXITCODE." }
    if ($Mode -eq 'batch') { Write-Host "Batch files saved to $((Resolve-Path -LiteralPath $Output).Path)" }
}
finally { Pop-Location }
