param(
    [string]$App = "chrome",
    [string]$Window = "",
    [ValidateSet("agy", "openrouter", "gemini")]
    [string]$Provider = "gemini",
    [string]$Model = "",
    [string]$Decider = "",
    [string]$WhisperModel = "base.en",
    [int]$Port = 8765,
    [ValidateRange(1, 2147483647)]
    [int]$Display,
    [int]$RepaintMs = 80,
    [int]$MaxEdge = 1280,
    [ValidateSet("background", "drive")]
    [string]$Mode = "background",
    [switch]$ShowTokens,
    [switch]$AutoApprove,
    [switch]$OneShot,
    [switch]$NoVoice,
    [string]$TtsBackend = "edge",
    [string]$TtsVoice = "",
    [string]$PipProfile = $env:PIP_PROFILE,
    [switch]$Rebuild,
    [switch]$Check
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$profileArgs = @()
if ($PipProfile) {
    $PipProfile = (Resolve-Path -LiteralPath $PipProfile).Path
    $profileArgs = @($PipProfile)
}
$prefs = & python (Join-Path $RepoRoot "pip_profile.py") @profileArgs
if ($LASTEXITCODE -ne 0) { throw "Invalid Pip profile" }
$prefs = $prefs | ConvertFrom-Json
if (-not $PSBoundParameters.ContainsKey("App")) { $App = $prefs.app }
if ($prefs.tts_backend -and -not $PSBoundParameters.ContainsKey("TtsBackend")) {
    $TtsBackend = $prefs.tts_backend
}
$assistantName = $prefs.name
if (-not $Model) {
    $Model = switch ($Provider) {
        "openrouter" { "deepseek/deepseek-v4.1-flash-1214" }
        "gemini"     { "gemini-2.5-flash" }
        default      { "gemini-helium-low" }
    }
}
$ProviderSpec = "${Provider}:$Model"
# Omit the override entirely so the client can choose the bound window's monitor.
$displayArgs = @()
$displayLabel = "auto"
if ($PSBoundParameters.ContainsKey("Display")) {
    $displayArgs = @("--display", "$Display")
    $displayLabel = "$Display"
}
if (-not $Decider) {
    $Decider = if ($Provider -eq "gemini") {
        "split:structured:gemini:gemini-3.5-flash-lite|local"
    } else {
        "local"
    }
}

function Import-EnvKey([string]$Name) {
    $val = [Environment]::GetEnvironmentVariable($Name, "Process")
    if ($val -and $val.Trim()) { return $true }
    foreach ($scope in @("User", "Machine")) {
        $val = [Environment]::GetEnvironmentVariable($Name, $scope)
        if ($val -and $val.Trim()) {
            [Environment]::SetEnvironmentVariable($Name, $val.Trim(), "Process")
            return $true
        }
    }
    return $false
}

function Has-OpenRouterKey { return Import-EnvKey "OPENROUTER_API_KEY" }
function Has-GeminiKey     { return Import-EnvKey "GEMINI_API_KEY" }

# Import User/Machine env vars into this process so child brain/voice processes inherit them.
[void](Import-EnvKey "GOOGLE_GEMINI_BASE_URL")
if ($Provider -eq "gemini") { [void](Import-EnvKey "GEMINI_API_KEY") }
if ($Provider -eq "openrouter") { [void](Import-EnvKey "OPENROUTER_API_KEY") }

# Bridge GOOGLE_GEMINI_BASE_URL (e.g. local proxy) into Freefall's FREEFALL_GEMINI_BASE_URL.
if (-not $env:FREEFALL_GEMINI_BASE_URL -and $env:GOOGLE_GEMINI_BASE_URL) {
    $gBase = $env:GOOGLE_GEMINI_BASE_URL.TrimEnd("/")
    if ($gBase -notmatch "/v1beta$") { $gBase = "$gBase/v1beta" }
    $env:FREEFALL_GEMINI_BASE_URL = $gBase
}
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
if (-not $env:FREEFALL_MAX_TURNS) { $env:FREEFALL_MAX_TURNS = "10" }
$env:PIP_TTS_BACKEND = $TtsBackend
if ($TtsVoice) { $env:PIP_GEMINI_VOICE = $TtsVoice }
$env:PYTHONPATH = Join-Path $RepoRoot "src"

if ($Rebuild -or $prefs.memory -or $assistantName -ne "pip" -or -not (Test-Path $VoiceExe)) {
    Write-Host "Building freefall-windows-voice (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-voice"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\windows-voice\Cargo.toml")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Rebuild -or $prefs.workflows -or -not (Test-Path $ClientExe) -or -not (Test-Path $OverlayExe)) {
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

    Write-Host "=== 3/5 Checking freefall-overlay-live (release, dry-run, display $displayLabel) ==="
    & $OverlayExe --dry-run @displayArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 4/5 Checking voice_to_brain.py (dry-run) ==="
    $dryArgs = @($VoiceToBrainScript, "--dry-run", "--app", $App, "--port", "$Port", "--client-exe", $ClientExe, "--repaint-ms", "$RepaintMs", "--max-edge", "$MaxEdge", "--mode", $Mode) + $displayArgs
    if ($PipProfile) { $dryArgs += @("--profile", $PipProfile) }
    if ($Window) { $dryArgs += @("--window", $Window) }
    if ($ShowTokens) { $dryArgs += "--show-tokens" }
    if ($AutoApprove) { $dryArgs += "--auto-approve" }
    if ($OneShot) { $dryArgs += "--one-shot" }
    if ($NoVoice) { $dryArgs += "--no-voice" }
    & python @dryArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 4b/5 Checking pip_voice.py (silent info) ==="
    & python (Join-Path $RepoRoot "pip_voice.py") --info
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "=== 5/5 Running agy provider + voice + confirm + actions unit tests ==="
    Push-Location $RepoRoot
    try {
        & python -m unittest tests/test_agy_provider.py tests/test_agy_voice_bridge.py tests/test_voice_to_brain.py tests/test_whisper_listener.py tests/test_pip_confirm.py tests/test_pip_win_actions.py tests/test_pip_voice.py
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
    $rerun = ".\run-freefall-full.ps1 -App $App -Provider $Provider -Model $Model -Port $Port"
    if ($PipProfile) { $rerun += " -PipProfile '$($PipProfile.Replace("'", "''"))'" }
    if ($displayArgs.Count) { $rerun += " -Display $Display" }
    if ($Window) { $rerun += " -Window `"$Window`"" }
    if ($AutoApprove) { $rerun += " -AutoApprove" }
    Write-Host "Run: $rerun"
    exit 0
}

if ($Provider -eq "openrouter" -and -not (Has-OpenRouterKey)) {
    Write-Error "OPENROUTER_API_KEY is not set. Run: `$env:OPENROUTER_API_KEY = 'sk-or-...' (or setx OPENROUTER_API_KEY 'sk-or-...')"
    exit 1
}
if ($Provider -eq "gemini" -and -not (Has-GeminiKey)) {
    Write-Error "GEMINI_API_KEY is not set."
    exit 1
}

$sessionMode = if ($OneShot) { "one-shot" } else { "persistent warm --stdin" }
$providerLabel = if ($Provider -eq "agy") { "warm $ProviderSpec" } else { $ProviderSpec }
$windowNote = if ($Window) { ", window='$Window'" } else { "" }
Write-Host ""
Write-Host "=== Pip Fast Stack [faster-whisper ($WhisperModel) + $providerLabel + --private $App$windowNote] ===" -ForegroundColor Cyan
Write-Host "  Brain:   ws://127.0.0.1:$Port/v1/session (provider=$ProviderSpec, decider=$Decider)"
Write-Host "  Client:  $sessionMode ($Mode mode, Display $displayLabel$windowNote, release build, repaint=${RepaintMs}ms, lazy overlay)"
Write-Host "  Overlay: Target tag on the selected monitor"
Write-Host "  Voice:   $(if ($NoVoice) { 'OFF (-NoVoice)' } else { "ON (TTS=$TtsBackend)" })"
Write-Host "  Wake:    'hey $assistantName' / 'hi $assistantName' / 'ok $assistantName' / 'okay $assistantName'"
Write-Host "  Sleep:   'sleep $assistantName' (0 tokens while asleep)"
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
$previousOwnerToken = $env:FREEFALL_OWNER_TOKEN
$previousOwnerBrain = $env:FREEFALL_OWNER_BRAIN
$previousAllowDrive = $env:FREEFALL_ALLOW_DRIVE
$previousProfile = $env:PIP_PROFILE
$previousName = $env:FREEFALL_PIP_NAME
$previousVoice = $env:FREEFALL_PIP_VOICE
try {
    if (Wait-TcpPort -TargetPort $Port -TimeoutMs 250) {
        throw "Port $Port already has a listener. Stop it or choose another port with -Port."
    }
    Write-Host "Starting Pip brain on port $Port..."
    $brainArgs = @("-m", "freefall", "serve", "--provider", $ProviderSpec, "--decider", $Decider, "--port", "$Port")
    if ($Mode -eq "drive") {
        # The brain and the voice bridge's Windows client inherit this launch's owner credentials.
        $ownerBytes = New-Object byte[] 32
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($ownerBytes) } finally { $rng.Dispose() }
        $env:FREEFALL_OWNER_TOKEN = [BitConverter]::ToString($ownerBytes).Replace('-', '').ToLowerInvariant()
        $env:FREEFALL_OWNER_BRAIN = "ws://127.0.0.1:$Port/v1/session"
        $env:FREEFALL_ALLOW_DRIVE = "1"
        Write-Host "  Drive:   ENABLED for this launch (Esc twice to stop)" -ForegroundColor Yellow
    }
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

    $env:PIP_PROFILE = $PipProfile
    $env:FREEFALL_PIP_NAME = $assistantName
    $env:FREEFALL_PIP_VOICE = $TtsVoice
    $voiceCmd = "`"$VoiceExe`" --live --emit-overlay --use-dictation"
    $bridgeCmd = "python -u `"$VoiceToBrainScript`" --app `"$App`" --port $Port --client-exe `"$ClientExe`" --repaint-ms $RepaintMs --max-edge $MaxEdge --mode $Mode --emit-overlay"
    $overlayCmd = "`"$OverlayExe`""
    if ($displayArgs.Count) {
        $bridgeCmd += " $($displayArgs -join ' ')"
        $overlayCmd += " $($displayArgs -join ' ')"
    }
    if ($Window) {
        $bridgeCmd += " --window `"$Window`""
    }
    if ($ShowTokens) {
        $bridgeCmd += " --show-tokens"
    }
    if ($AutoApprove) {
        $bridgeCmd += " --auto-approve"
    }
    if ($OneShot) {
        $bridgeCmd += " --one-shot"
    }
    if ($NoVoice) {
        $bridgeCmd += " --no-voice"
    }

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
    $env:FREEFALL_OWNER_TOKEN = $previousOwnerToken
    $env:FREEFALL_OWNER_BRAIN = $previousOwnerBrain
    $env:FREEFALL_ALLOW_DRIVE = $previousAllowDrive
    $env:PIP_PROFILE = $previousProfile
    $env:FREEFALL_PIP_NAME = $previousName
    $env:FREEFALL_PIP_VOICE = $previousVoice
}
