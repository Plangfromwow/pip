param(
    [string]$App = "chrome",
    [ValidateSet("agy", "openrouter")]
    [string]$Provider = "agy",
    [string]$Model = "",
    [string]$WhisperModel = "base.en",
    [int]$Port = 8765,
    [int]$Display = 3,
    [int]$RepaintMs = 80,
    [int]$MaxEdge = 480,
    [switch]$ShowTokens,
    [switch]$AutoApprove,
    [switch]$OneShot,
    [switch]$Rebuild,
    [switch]$Check
)

$ErrorActionPreference = "Stop"
if (-not $Model) {
    $Model = if ($Provider -eq "openrouter") { "deepseek/deepseek-v4.1-flash-1214" } else { "gemini-helium-low" }
}
$ProviderSpec = "${Provider}:$Model"

function Has-OpenRouterKey {
    if ($env:OPENROUTER_API_KEY -and $env:OPENROUTER_API_KEY.Trim()) { return $true }
    foreach ($scope in @("User", "Machine")) {
        $val = [Environment]::GetEnvironmentVariable("OPENROUTER_API_KEY", $scope)
        if ($val -and $val.Trim()) { return $true }
    }
    return $false
}
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VoiceExe = Join-Path $RepoRoot "clients\target-voice\release\freefall-windows-voice.exe"
$ClientExe = Join-Path $RepoRoot "clients\target-win\release\freefall-windows.exe"
$OverlayExe = Join-Path $RepoRoot "clients\target-win\release\freefall-overlay-live.exe"
$WhisperPyScript = Join-Path $RepoRoot "clients\windows-voice\whisper_listener.py"
$VoiceToBrainScript = Join-Path $RepoRoot "voice_to_brain.py"

$env:FREEFALL_VOICE_LISTENER = $WhisperPyScript
$env:FREEFALL_WHISPER_MODEL = $WhisperModel
$env:FREEFALL_AGY_WARM = "1"
$env:FREEFALL_AGY_COMPACT_PROMPT = "1"
$env:FREEFALL_APP_RESPONSE_TIMEOUT_S = "0.5"
$env:PYTHONPATH = Join-Path $RepoRoot "src"

if ($Rebuild -or -not (Test-Path $VoiceExe)) {
    Write-Host "Building freefall-windows-voice (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-voice"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\windows-voice\Cargo.toml")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Rebuild -or -not (Test-Path $ClientExe) -or -not (Test-Path $OverlayExe)) {
    Write-Host "Building freefall-windows & freefall-overlay-live (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-win"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\Cargo.toml") -p freefall-windows --bin freefall-windows --bin freefall-overlay-live
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

function Ensure-AgyServer {
    $agyCmd = Get-Command agy -ErrorAction SilentlyContinue
    $agy = if ($agyCmd) { $agyCmd.Source } else { Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe" }
    if (-not (Test-Path $agy)) { return }
    try {
        $status = & $agy server status 2>&1 | Out-String
        if ($status -match "running" -and $status -notmatch "inactive") {
            return
        }
        Write-Host "Pre-warming shared agy server..."
        & $agy server start 2>&1 | Out-Null
    }
    catch {
        # Best effort: agy automatically falls back if server cannot start.
    }
}

function Wait-TcpPort([int]$TargetPort, [int]$TimeoutMs = 10000) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.ElapsedMilliseconds -lt $TimeoutMs) {
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $ar = $client.BeginConnect("127.0.0.1", $TargetPort, $null, $null)
            if ($ar.AsyncWaitHandle.WaitOne(150, $false) -and $client.Connected) {
                $client.EndConnect($ar)
                $client.Close()
                return $true
            }
            $client.Close()
        }
        catch {
        }
        Start-Sleep -Milliseconds 60
    }
    return $false
}

if ($Check) {
    Write-Host "=== 1/5 Checking faster-whisper listener ($WhisperModel) ==="
    & python -u $WhisperPyScript --check
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 2/5 Checking freefall-windows CLI (release) ==="
    & $ClientExe --help
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 3/5 Checking freefall-overlay-live (release, dry-run, display $Display) ==="
    & $OverlayExe --dry-run --display $Display
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 4/5 Checking voice_to_brain.py (dry-run) ==="
    $dryArgs = @($VoiceToBrainScript, "--dry-run", "--app", $App, "--port", "$Port", "--client-exe", $ClientExe, "--repaint-ms", "$RepaintMs", "--max-edge", "$MaxEdge")
    if ($ShowTokens) { $dryArgs += "--show-tokens" }
    if ($AutoApprove) { $dryArgs += "--auto-approve" }
    if ($OneShot) { $dryArgs += "--one-shot" }
    & python @dryArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 5/5 Running agy provider + voice unit tests ==="
    Push-Location $RepoRoot
    try {
        & python -m unittest tests/test_agy_provider.py tests/test_agy_voice_bridge.py tests/test_whisper_listener.py
        $testExit = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
    if ($testExit -ne 0) { exit $testExit }

    Write-Host ""
    if ($Provider -eq "openrouter" -and -not (Has-OpenRouterKey)) {
        Write-Host "Note: OPENROUTER_API_KEY is not set yet (set it before live run)." -ForegroundColor Yellow
    }
    Write-Host "Full stack check OK!" -ForegroundColor Green
    $rerun = ".\run-freefall-full.ps1 -App $App -Provider $Provider -Model $Model -Port $Port -Display $Display"
    if ($AutoApprove) { $rerun += " -AutoApprove" }
    Write-Host "Run: $rerun"
    exit 0
}

if ($Provider -eq "openrouter" -and -not (Has-OpenRouterKey)) {
    Write-Error "OPENROUTER_API_KEY is not set. Run: `$env:OPENROUTER_API_KEY = 'sk-or-...' (or setx OPENROUTER_API_KEY 'sk-or-...')"
    exit 1
}

$sessionMode = if ($OneShot) { "one-shot" } else { "persistent warm --stdin" }
$providerLabel = if ($Provider -eq "agy") { "warm $ProviderSpec" } else { $ProviderSpec }
Write-Host ""
Write-Host "=== Pip Fast Stack [faster-whisper ($WhisperModel) + $providerLabel + --private $App] ===" -ForegroundColor Cyan
Write-Host "  Brain:   ws://127.0.0.1:$Port/v1/session (provider=$ProviderSpec, decider=local)"
Write-Host "  Client:  $sessionMode (release build, repaint=${RepaintMs}ms, lazy overlay)"
Write-Host "  Overlay: StatusPill anchored to Display $Display"
Write-Host "  Wake:    'hey pip' / 'hi pip' / 'ok pip' / 'okay pip'"
Write-Host "  Sleep:   'go to sleep pip' / 'pip go to sleep' / 'sleep pip' (0 tokens while asleep)"
Write-Host "  Quit:    'exit' / 'stop' (or Ctrl+C in this window)"
if ($ShowTokens) {
    Write-Host "  Tokens:  ON (prints session command/token summary on sleep)" -ForegroundColor Yellow
}
if ($AutoApprove) {
    Write-Host "  Approve: ON (--auto-approve: confirm.request prompts are auto-approved!)" -ForegroundColor Yellow
}
else {
    Write-Host "  Approve: off (confirm.request prompts are denied by default; use -AutoApprove to opt in)"
}
Write-Host ""

if ($Provider -eq "agy") {
    Ensure-AgyServer
}

$brainProc = $null
try {
    Write-Host "Starting Pip brain on port $Port..."
    $brainArgs = @("-m", "freefall", "serve", "--provider", $ProviderSpec, "--decider", "local", "--port", "$Port")
    $brainProc = Start-Process -FilePath "python" -ArgumentList $brainArgs -WorkingDirectory $RepoRoot -PassThru -NoNewWindow

    if (-not (Wait-TcpPort -TargetPort $Port -TimeoutMs 10000)) {
        if ($brainProc.HasExited) {
            Write-Error "Freefall brain exited early with code $($brainProc.ExitCode)."
        } else {
            Write-Error "Freefall brain did not open port $Port within 10s."
        }
        exit 1
    }

    if ($brainProc.HasExited) {
        Write-Error "Freefall brain exited early with code $($brainProc.ExitCode)."
        exit 1
    }

    $voiceCmd = "`"$VoiceExe`" --live --emit-overlay --use-dictation"
    $bridgeCmd = "python -u `"$VoiceToBrainScript`" --app `"$App`" --port $Port --client-exe `"$ClientExe`" --repaint-ms $RepaintMs --max-edge $MaxEdge --emit-overlay"
    if ($ShowTokens) {
        $bridgeCmd += " --show-tokens"
    }
    if ($AutoApprove) {
        $bridgeCmd += " --auto-approve"
    }
    if ($OneShot) {
        $bridgeCmd += " --one-shot"
    }
    $overlayCmd = "`"$OverlayExe`" --display $Display"

    # Use cmd.exe native OS pipe so stdout flushes line-by-line in real time.
    cmd.exe /c "$voiceCmd | $bridgeCmd | $overlayCmd"
    exit $LASTEXITCODE
}
finally {
    if ($brainProc -and -not $brainProc.HasExited) {
        Write-Host ""
        Write-Host "Stopping Freefall brain (pid $($brainProc.Id))..."
        Stop-Process -Id $brainProc.Id -Force -ErrorAction SilentlyContinue
    }
}
