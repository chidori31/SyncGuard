$ErrorActionPreference = 'Stop'
$password = [Guid]::NewGuid().ToString('N')
$container = docker run -d -e "POSTGRES_PASSWORD=$password" -p 127.0.0.1::5432 postgres:17-alpine
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL startup failed' }
$previous = $env:TEST_DATABASE_URL
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    for ($i = 0; $i -lt 60; $i++) {
        docker exec $container pg_isready -h 127.0.0.1 -U postgres -q
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 1
    }
    if ($LASTEXITCODE -ne 0) { throw 'Database unavailable' }
    $address = docker port $container 5432/tcp
    if ($address -notmatch '^127\.0\.0\.1:\d+$') { throw 'Invalid loopback binding' }
    $env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:$password@$address/postgres"
    python -m pytest -v backend/tests/test_intake.py -k 'backpressure or rolling_window or worker_recovery or dead_delivery'
    if ($LASTEXITCODE -ne 0) { throw 'Intake demo failed' }
} finally {
    $env:TEST_DATABASE_URL = $previous
    Pop-Location
    docker rm -fv $container | Out-Null
}
