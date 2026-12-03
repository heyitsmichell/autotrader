# Copies the trader from this PC to the Oracle Cloud server.
#
# First time (code + database + settings):
#   powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@<PUBLIC_IP>
#
# Research results only (Backtests tab data; no restart):
#   powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@<PUBLIC_IP> -Research
#
# Later, to send code changes only (the server keeps its own database, .env and Webull login):
#   powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@<PUBLIC_IP> -CodeOnly
#
# The full copy refuses to run while the bot is running on this PC (the database must be
# closed) or when the server already has a database (so it never overwrites the server's live data).

param(
    [Parameter(Mandatory = $true)][string]$Server,
    [switch]$CodeOnly,
    # Research results only (reports, trials registry, leaderboards, summaries under data/experiments
    # and data/backtests). Code-only pushes skip data/, so without this the Backtests tab on the server
    # goes stale. No restart: the API reads these files on each request.
    [switch]$Research,
    [string]$Key = "$env:USERPROFILE\.ssh\oracle_trader.key",
    # A second instance on the same server (e.g. the live account): folder under ~ and systemd unit.
    # Only -CodeOnly is allowed for it (see the guard below).
    [string]$RemoteDir = "trader",
    [string]$Service = "ai-trader"
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$SshOpts = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new")

function Invoke-Remote([string]$Cmd) {
    & ssh @SshOpts $Server $Cmd
    if ($LASTEXITCODE -ne 0) { throw "Command on the server failed: $Cmd" }
}

if ($RemoteDir -ne "trader" -and -not $CodeOnly) {
    throw "A non-default instance only accepts -CodeOnly (never copies this PC's .env, data or conf)"
}
if ($RemoteDir -notmatch '^[A-Za-z0-9._-]+$' -or $Service -notmatch '^[A-Za-z0-9._@-]+$') {
    throw "RemoteDir and Service may only contain letters, digits and . _ - (@ for Service)"
}
if (-not (Test-Path $Key)) { throw "SSH key not found: $Key (see deploy\oracle\README.md)" }
if (-not (Test-Path (Join-Path $Root "web\out\index.html"))) {
    throw "web\out is missing. Build the dashboard first: cd web; npm run build"
}

if (-not $CodeOnly -and -not $Research) {
    # The database must not be copied while the bot has it open.
    $lockFile = Join-Path $Root "data\trader.lock"
    if (Test-Path $lockFile) {
        $botPid = ((Get-Content $lockFile -Raw).Trim() -split ":")[0]
        $proc = if ($botPid -match '^\d+$') { Get-Process -Id ([int]$botPid) -ErrorAction SilentlyContinue }
        if ($proc -and $proc.ProcessName -like "python*") {
            throw "The bot is still running on this PC (PID $botPid). Run Stop_Trader.bat first."
        }
    }
    if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) {
        throw "Something is still listening on port 8000. Run Stop_Trader.bat first."
    }
    # Fail closed: if ssh itself fails we cannot know the server is empty.
    $probe = & ssh @SshOpts $Server "for p in data/trader.db .env conf; do if [ -e ~/$RemoteDir/`$p ]; then echo EXISTS:`$p; fi; done; echo PROBE_DONE"
    if ($LASTEXITCODE -ne 0) { throw "Could not check the server (ssh exit $LASTEXITCODE); refusing a full push." }
    if (-not ($probe -contains "PROBE_DONE")) { throw "Server check gave no result; refusing a full push." }
    if ($probe -match "^EXISTS:") {
        throw "The server already has data ($(($probe | Where-Object { $_ -like 'EXISTS:*' }) -join ', ')). Use -CodeOnly so its live data is not overwritten."
    }
}

if ($Research) {
    $files = Get-ChildItem -Path (Join-Path $Root "data/experiments"), (Join-Path $Root "data/backtests") -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { ($_.Name -like "*.md" -or $_.Name -eq "trials_registry.csv" -or $_.Name -like "*leaderboard*.csv" -or
                        $_.Name -like "summary*.json" -or $_.Name -eq "results.json") -and
                       $_.FullName -notmatch '[\\/]_cache[\\/]' -and $_.Name -notmatch "backup" } |
        ForEach-Object { "./" + ($_.FullName.Substring($Root.Length + 1) -replace "\\", "/") }
    if (-not $files) { throw "No research files found under data/experiments or data/backtests" }
    $list = Join-Path $env:TEMP "trader_research_files.txt"
    [IO.File]::WriteAllLines($list, [string[]]$files)
    $archive = Join-Path $env:TEMP "trader_research.tgz"
    if (Test-Path $archive) { Remove-Item $archive -Force }
    & tar.exe -czf $archive -C $Root -T $list
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }
    Write-Host ("Research files: {0}, archive {1:N0} KB" -f $files.Count, ((Get-Item $archive).Length / 1KB))
    try {
        & scp @SshOpts $archive "${Server}:trader_research.tgz"
        if ($LASTEXITCODE -ne 0) { throw "Upload failed" }
        Invoke-Remote "mkdir -p ~/$RemoteDir && tar -xzf ~/trader_research.tgz -C ~/$RemoteDir && rm ~/trader_research.tgz && echo 'Research results synced (no restart needed).'"
    } finally {
        Remove-Item $archive, $list -Force -ErrorAction SilentlyContinue
    }
    return
}

# Allowlist: tracked files (git ls-files) + the built dashboard web/out (untracked). Anything else
# (data/, conf/, .env*, *.key, PC_BOT_DISABLED, logs, caches) is never packed by accident.
# A full first-time push additionally sends data/, conf/ and .env (the DB and settings), minus lock/token.
$list = Join-Path $env:TEMP "trader_push_files.txt"
$files = @(& git -C $Root ls-files)
if ($LASTEXITCODE -ne 0) { throw "git ls-files failed" }
$files += @(Get-ChildItem -Path (Join-Path $Root "web/out") -Recurse -File |
    ForEach-Object { $_.FullName.Substring($Root.Length + 1) -replace "\\", "/" })
if (-not $CodeOnly) {
    $files += @(Get-ChildItem -Path (Join-Path $Root "data"), (Join-Path $Root "conf") -Recurse -File -ErrorAction SilentlyContinue |
        ForEach-Object { $_.FullName.Substring($Root.Length + 1) -replace "\\", "/" })
    if (Test-Path (Join-Path $Root ".env")) { $files += ".env" }
}
$files = $files | Where-Object {
    ($_ -notmatch '\.key$') -and ($_ -ne "PC_BOT_DISABLED") -and
    ($_ -notmatch '^data/(trader\.lock|api_token)$') -and ($_ -notmatch '__pycache__') -and
    ($CodeOnly -eq $false -or ($_ -notmatch '^(data|conf)/' -and $_ -notmatch '^\.env')) -and
    (Test-Path (Join-Path $Root $_))      # skip tracked-but-deleted files
} | Sort-Object -Unique
[IO.File]::WriteAllLines($list, [string[]]$files)

$archive = Join-Path $env:TEMP "trader_push.tgz"
if (Test-Path $archive) { Remove-Item $archive -Force }

Write-Host "Packing $(if ($CodeOnly) { 'code' } else { 'code, database and settings' }) ($($files.Count) files)..."
& tar.exe -czf $archive -C $Root -T $list
if ($LASTEXITCODE -ne 0) { throw "tar failed" }
Remove-Item $list -Force -ErrorAction SilentlyContinue
Write-Host ("Archive: {0:N0} MB" -f ((Get-Item $archive).Length / 1MB))

try {
    Write-Host "Uploading to $Server..."
    & scp @SshOpts $archive "${Server}:trader_push.tgz"
    if ($LASTEXITCODE -ne 0) { throw "Upload failed" }

    Write-Host "Unpacking on the server..."
    Invoke-Remote ("mkdir -p ~/$RemoteDir && tar -xzf ~/trader_push.tgz -C ~/$RemoteDir && rm ~/trader_push.tgz" +
        " && find ~/$RemoteDir -name '*.sh' -not -path '*/.venv/*' -exec sed -i 's/\r$//' {} +" +
        " && if [ -f ~/$RemoteDir/.env ]; then sed -i 's/\r$//' ~/$RemoteDir/.env && chmod 600 ~/$RemoteDir/.env; fi")

    if ($CodeOnly) {
        # Back up the live DB first; abort (no restart) if the backup fails.
        Invoke-Remote ("cd ~/$RemoteDir && if [ -f data/trader.db ] && [ -x .venv/bin/python ]; then .venv/bin/python scripts/backup_db.py data/trader.db --keep 10 || exit 1; fi")
        Invoke-Remote ("cd ~/$RemoteDir && if [ ! -x .venv/bin/python ]; then echo 'Not set up yet: run  bash deploy/oracle/server_setup.sh  on the server.'; exit 0; fi" +
            " && .venv/bin/python -m pip install -q pip==26.3" +
            " && .venv/bin/python -m pip install -q -r requirements.txt -c requirements.lock" +
            " && if systemctl --user is-active --quiet $Service; then systemctl --user restart $Service && echo 'Bot restarted with the new code.';" +
            " else echo 'Bot is not running; start it with: systemctl --user start $Service'; fi")
    } else {
        Write-Host ""
        Write-Host "Done. Next, on the server (ssh -i $Key $Server):"
        Write-Host "  cd ~/$RemoteDir && bash deploy/oracle/server_setup.sh   (only if not done before)"
        Write-Host "  ./auth.sh && systemctl --user start $Service"
    }
} finally {
    Remove-Item $archive -Force -ErrorAction SilentlyContinue
}
