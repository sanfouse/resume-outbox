$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Install Python 3.12 and retry." }
}
& $python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is None)"
if ($LASTEXITCODE -ne 0) {
    & $python -m ensurepip
    if ($LASTEXITCODE -ne 0) { throw "Could not install pip in the virtual environment." }
}
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
& $python -m uvicorn app.web:app --host 127.0.0.1 --port 8080 --workers 1 --no-access-log
exit $LASTEXITCODE
