<#
.SYNOPSIS
Runs static isolation audit first and refuses to start OpenAlgo on any failure.
#>
param(
    [string]$OpenAlgoDir = "C:\trading\prism-openalgo",
    [string]$DataDir = $(if ($env:PRISM_DATA_DIR) { $env:PRISM_DATA_DIR } else { "C:\trading\prism-data" })
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$prismPy = Join-Path $DataDir "venv\Scripts\python.exe"
$env:PYTHONPATH = Join-Path $repoRoot "src"

$checkOut = & $prismPy -c "import json, sys; from prism.live.isolation import audit_openalgo; r = audit_openalgo(sys.argv[1]); print(json.dumps(r.to_dict())); sys.exit(0 if r.isolated else 1)" $OpenAlgoDir
if ($LASTEXITCODE -ne 0) {
    Write-Error "OpenAlgo isolation audit FAILED. Refusing to start. Details: $checkOut"
    exit 1
}

$venvPy = Join-Path $OpenAlgoDir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    throw "OpenAlgo .venv not found at $venvPy"
}

Write-Output "Isolation audit PASSED. Starting OpenAlgo from $OpenAlgoDir on loopback..."
Push-Location $OpenAlgoDir
try {
    # On Windows without eventlet/gevent/gunicorn, flask_socketio refuses debug=False
    # unless allow_unsafe_werkzeug=True is supplied. Wrap SocketIO.run in-process
    # without modifying OpenAlgo source files; debug stays strictly False and host loopback.
    $launcher = @'
import runpy
import flask_socketio

_orig_run = flask_socketio.SocketIO.run

def _loopback_run(self, app, host=None, port=None, debug=None, **kwargs):
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"Refusing non-loopback OpenAlgo bind: {host!r}")
    if debug:
        raise RuntimeError("Refusing Flask debug mode for sandbox OpenAlgo.")
    kwargs.setdefault("allow_unsafe_werkzeug", True)
    return _orig_run(self, app, host=host, port=port, debug=False, **kwargs)

flask_socketio.SocketIO.run = _loopback_run
runpy.run_path("app.py", run_name="__main__")
'@
    $launcher | & $venvPy -
} finally {
    Pop-Location
}
