$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppPath = Join-Path $ProjectRoot "app.py"
$VenvActivate = Join-Path $ProjectRoot ".venv\Scripts\Activate.ps1"
$Port = 8501

if (-not (Test-Path $AppPath)) {
    throw "Cannot find app.py at $AppPath"
}

$listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
foreach ($listener in $listeners) {
    $pidToStop = $listener.OwningProcess
    if ($pidToStop -and $pidToStop -ne $PID) {
        $proc = Get-Process -Id $pidToStop -ErrorAction SilentlyContinue
        if ($proc) {
            Write-Host "Stopping existing process on port ${Port}: $($proc.ProcessName) (PID $pidToStop)"
            Stop-Process -Id $pidToStop -Force
        }
    }
}

Set-Location $ProjectRoot

if (Test-Path $VenvActivate) {
    . $VenvActivate
} else {
    Write-Warning "Virtual environment activation script not found at $VenvActivate. Using the current Python environment."
}

Write-Host "Starting Swing-Trade Agent from $AppPath on http://localhost:${Port}"
python -m streamlit run $AppPath --server.port $Port --server.address localhost
