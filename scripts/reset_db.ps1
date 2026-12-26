# scripts/reset_db.ps1
# Windows twin of scripts/reset_db.sh (decision D-38): drop and rebuild the development database
# inside the docker compose service db, so no psql is needed on the host. Never run it during a
# measured run. Then it creates the DATA_DIR folders and writes the capacity profile with
# scripts\capacity.py, which connects with DATABASE_URL. Before anything else it stops unless
# DATABASE_URL names the database DB_NAME (default orch), decision D-46.
# Usage, from any folder: powershell -ExecutionPolicy Bypass -File scripts\reset_db.ps1 [-Demo]
# Without -Demo the database holds no account: the server shows a setup code at its start and its first
# administrator claims it. -Demo adds db\demo.sql (four accounts whose passwords are in the repository,
# two lab sessions, problem 12) and copies seed_data\problems; never use it on a server for students.
param([switch]$Demo)
$ErrorActionPreference = 'Stop'
$OutputEncoding = New-Object System.Text.UTF8Encoding $false  # pipe the SQL to psql as UTF-8
$db = if ($env:DB_NAME) { $env:DB_NAME } else { 'orch' }
$data = if ($env:DATA_DIR) { $env:DATA_DIR } else { '.\data' }
$capacityProfile = if ($env:CAPACITY_PROFILE) { $env:CAPACITY_PROFILE } else { 's0' }

function Invoke-Psql {
    param([string]$Database, [string]$File, [string[]]$Commands = @())
    $arguments = @('compose', 'exec', '-T', '-e', 'PGOPTIONS=-c client_min_messages=warning', 'db',
                   'psql', '-U', 'postgres', '-d', $Database, '-v', 'ON_ERROR_STOP=1', '-q')
    foreach ($command in $Commands) { $arguments += @('-c', $command) }
    if ($File) { Get-Content -Raw -Encoding UTF8 $File | docker @arguments }
    else { docker @arguments }
    if ($LASTEXITCODE -ne 0) { throw "psql failed on database $Database ($File $Commands), exit code $LASTEXITCODE" }
}

function Wait-Database {
    # A new volume runs initdb first, and the entrypoint's temporary server listens on a socket
    # only, so pg_isready over TCP waits for the real server.
    $ErrorActionPreference = 'Continue'  # docker writes to stderr while the service starts
    $deadline = (Get-Date).AddSeconds(60)
    $said = $false
    while ($true) {
        docker compose exec -T db pg_isready -q -h 127.0.0.1 -U postgres 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) { return }
        if ((Get-Date) -gt $deadline) {
            throw 'PostgreSQL is not ready after 60 s: run "docker compose up -d db", then check "docker compose logs db".'
        }
        if (-not $said) { Write-Output 'Waiting for PostgreSQL to accept connections...'; $said = $true }
        Start-Sleep -Milliseconds 500
    }
}

function Invoke-Capacity {
    param([string[]]$Arguments)
    # capacity.py writes its errors to stderr. Under Stop, PowerShell 5.1 turns a redirected stderr
    # line into a terminating error, so the exit code decides instead.
    $ErrorActionPreference = 'Continue'
    $python = if (Test-Path .venv\Scripts\python.exe) { '.venv\Scripts\python.exe' } else { 'python' }
    & $python -m scripts.capacity @Arguments
    if ($LASTEXITCODE -ne 0) { throw "scripts\capacity.py $Arguments failed, exit code $LASTEXITCODE" }
}

Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    Invoke-Capacity '--check-database', $db  # D-46: stop first unless DATABASE_URL names $db
    Wait-Database
    Invoke-Psql -Database postgres -File db\roles.sql
    Invoke-Psql -Database postgres -Commands "DROP DATABASE IF EXISTS $db WITH (FORCE)", "CREATE DATABASE $db"
    Invoke-Psql -Database $db -File db\schema.sql
    Invoke-Psql -Database $db -File db\seed.sql
    if ($Demo) { Invoke-Psql -Database $db -File db\demo.sql }
    $files = if ($Demo) { 'db\schema.sql, db\seed.sql and db\demo.sql' } else { 'db\schema.sql and db\seed.sql' }
    Write-Output "Database $db rebuilt from db\roles.sql, $files."
    # spool: uploads waiting for submit(), on the same drive as payloads so the move is a rename (D-90);
    # it keeps the NTFS permissions of DATA_DIR (reset_db.sh makes it 700 on Linux)
    foreach ($folder in 'problems', 'payloads', 'runs', 'logs', 'spool') {
        New-Item -ItemType Directory -Force -Path (Join-Path $data $folder) | Out-Null
    }
    if ($Demo) {
        Copy-Item -Path seed_data\problems\* -Destination (Join-Path $data 'problems') -Recurse -Force
        Write-Output "Data folders ready under $data, with the problems of seed_data\problems."
    }
    else { Write-Output "Data folders ready under $data." }
    Invoke-Capacity '--profile', $capacityProfile
}
finally {
    Pop-Location
}
