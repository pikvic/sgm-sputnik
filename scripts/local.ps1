param(
    [ValidateSet('up', 'stop', 'status', 'logs', 'test')]
    [string]$Action = 'up',
    [switch]$Build
)

$ErrorActionPreference = 'Stop'
$sourceDirectory = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $sourceDirectory '.env.local'
$savedEnvironment = @{}

function Set-LocalEnvironment([string]$Name, [string]$Value) {
    if (-not $savedEnvironment.ContainsKey($Name)) {
        $savedEnvironment[$Name] = [Environment]::GetEnvironmentVariable($Name, 'Process')
    }
    [Environment]::SetEnvironmentVariable($Name, $Value, 'Process')
}

Push-Location $sourceDirectory
try {
    if (-not (Test-Path -LiteralPath $configPath)) {
        if ($Action -ne 'up') { throw 'Run scripts/local.ps1 up first.' }
        $randomBytes = New-Object byte[] 32
        $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $generator.GetBytes($randomBytes) } finally { $generator.Dispose() }
        $password = -join ($randomBytes | ForEach-Object { $_.ToString('x2') })
        $config = Get-Content -LiteralPath 'example.env' -Raw
        $config = $config.Replace('POSTGRES_PASSWORD=replace-with-a-long-random-password', "POSTGRES_PASSWORD=$password")
        $config = $config.Replace('SPUTNIK_PORT=18080', 'SPUTNIK_PORT=18089')
        # A session may require multiple native model calls per user message.
        $config = $config.Replace('AI_SESSION_REQUESTS=30', 'AI_SESSION_REQUESTS=100')
        $config = $config.Replace('AI_IP_DAILY_REQUESTS=40', 'AI_IP_DAILY_REQUESTS=150')
        $config = $config.Replace("GEOCODER_USER_AGENT=`r`n", "GEOCODER_USER_AGENT=Sputnik/1.0 (https://sputnik.geologyscience.ru/)`r`n")
        $config = $config.Replace("GEOCODER_USER_AGENT=`n", "GEOCODER_USER_AGENT=Sputnik/1.0 (https://sputnik.geologyscience.ru/)`n")
        [IO.File]::WriteAllText($configPath, $config, (New-Object Text.UTF8Encoding($false)))
    }
    # Keep launch-shell overrides and another project's database out of this stack.
    foreach ($line in Get-Content -LiteralPath $configPath) {
        if ($line -match '^([A-Z][A-Z0-9_]*)=(.*)$') {
            Set-LocalEnvironment $Matches[1] $Matches[2].Trim()
        }
    }
    Set-LocalEnvironment 'DATABASE_URL' ''
    Set-LocalEnvironment 'SPUTNIK_BIND_HOST' '127.0.0.1'
    Set-LocalEnvironment 'APP_URL' "http://127.0.0.1:$env:SPUTNIK_PORT"
    $modelKey = ''
    if ($Action -eq 'up') {
        $modelKey = [Environment]::GetEnvironmentVariable('DEEPSEEK_KEY', 'User')
        if ([string]::IsNullOrWhiteSpace($modelKey)) {
            $modelKey = $savedEnvironment['AI_API_KEY']
            if ([string]::IsNullOrWhiteSpace($modelKey)) { $modelKey = $env:DEEPSEEK_KEY }
        }
        if ([string]::IsNullOrWhiteSpace($modelKey)) {
            throw 'Set the current user DEEPSEEK_KEY before starting the local stand.'
        }
    }
    Set-LocalEnvironment 'AI_API_KEY' $modelKey
    $composeArguments = @('compose', '--env-file', '.env.local', '-p', 'sputnik-local', '-f', 'compose.yaml', '-f', 'compose.local.yaml')
    if ($Action -eq 'test') {
        # A separate database keeps fixture TRUNCATE and the running worker apart.
        $databaseExists = & docker @composeArguments exec -T db psql -U sputnik -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='sputnik_tests'"
        if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect the local test database.' }
        if (($databaseExists -join '').Trim() -ne '1') {
            & docker @composeArguments exec -T db createdb -U sputnik sputnik_tests
            if ($LASTEXITCODE -ne 0) { throw 'Cannot create the isolated test database.' }
        }
        & docker @composeArguments run --rm --no-deps -v "${sourceDirectory}/tests:/tests:ro" -e DATABASE_URL=dbname=sputnik_tests -e SPUTNIK_TEST_DATABASE=1 -e AI_API_KEY=fixture-key -e AI_BASE_URL=http://127.0.0.1:9 sputnik python -m unittest discover -s /tests -v
        if ($LASTEXITCODE -ne 0) { throw 'Python/PostgreSQL checks failed.' }
        foreach ($suite in @('guided-store', 'guided-scenes', 'guided-package', 'place-search', 'mode-state')) {
            & node "tests/$suite.test.cjs"
            if ($LASTEXITCODE -ne 0) { throw "JavaScript checks failed: $suite" }
        }
        return
    }
    switch ($Action) {
        'up' {
            $composeArguments += @('up', '-d', '--wait')
            if ($Build) { $composeArguments += '--build' }
        }
        'stop' { $composeArguments += 'stop' }
        'status' { $composeArguments += 'ps' }
        'logs' { $composeArguments += @('logs', '--tail', '80', 'sputnik', 'worker') }
    }
    & docker @composeArguments
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose exited with code $LASTEXITCODE." }
    if ($Action -eq 'up') { Write-Output "Sputnik: $env:APP_URL/#assistant" }
}
finally {
    foreach ($name in $savedEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], 'Process')
    }
    Pop-Location
}
