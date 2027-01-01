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
    [switch]$ConfirmPrompts,
    [switch]$VisualWindowDiscovery,
    [switch]$OneShot,
    [switch]$NoVoice,
    [string]$TtsBackend = "edge",
    [string]$TtsVoice = "",
    [string]$PipProfile = $env:PIP_PROFILE,
    [switch]$Rebuild,
    [switch]$Check,
    [switch]$Live,
    [string]$LiveProvider = "gemini-live:gemini-live-1"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

$previousGeminiBaseUrl = $env:FREEFALL_GEMINI_BASE_URL
$previousGeminiKey = $env:GEMINI_API_KEY
$previousOpenRouterKey = $env:OPENROUTER_API_KEY
$previousGoogleGeminiBaseUrl = $env:GOOGLE_GEMINI_BASE_URL
$previousOwnerToken = $env:FREEFALL_OWNER_TOKEN
$previousOwnerBrain = $env:FREEFALL_OWNER_BRAIN
$previousAllowDrive = $env:FREEFALL_ALLOW_DRIVE
$previousProfile = $env:PIP_PROFILE
$previousName = $env:FREEFALL_PIP_NAME
$previousVoice = $env:FREEFALL_PIP_VOICE
$previousBrainLog = $env:FREEFALL_BRAIN_LOG
$previousLiveProvider = $env:FREEFALL_LIVE_PROVIDER
$previousVoiceListener = $env:FREEFALL_VOICE_LISTENER
$previousWhisperModel = $env:FREEFALL_WHISPER_MODEL
$previousPythonPath = $env:PYTHONPATH
$previousMaxTurns = $env:FREEFALL_MAX_TURNS
$previousEscalateModel = $env:FREEFALL_ESCALATE_MODEL
$previousFastDrive = $env:FREEFALL_FAST_DRIVE
$previousUnbridled = $env:FREEFALL_UNBRIDLED
$previousGateProfile = $env:FREEFALL_GATE_PROFILE
$previousLogSessions = $env:FREEFALL_LOG_SESSIONS
$brainProc = $null
$brainLog = $null
$brainStdoutLog = $null

try {
$profileArgs = @()
if ($PipProfile) {
    $PipProfile = (Resolve-Path -LiteralPath $PipProfile).Path
    $profileArgs = @($PipProfile)
}
$prefs = & python (Join-Path $RepoRoot "pip_profile.py") @profileArgs
if ($LASTEXITCODE -ne 0) { throw "Invalid Pip profile" }
$prefs = $prefs | ConvertFrom-Json
$autoApp = -not $PSBoundParameters.ContainsKey("App") -and -not $Window -and $Mode -eq "background"
$fullScreenDrive = $Mode -eq "drive" -and -not $PSBoundParameters.ContainsKey("App") -and -not $Window
if (-not $PSBoundParameters.ContainsKey("App")) { $App = if ($fullScreenDrive) { "auto" } else { $prefs.app } }
$explicitAutoApproveFalse = $PSBoundParameters.ContainsKey("AutoApprove") -and -not $AutoApprove
if ($Mode -eq "drive" -and -not $ConfirmPrompts -and -not $explicitAutoApproveFalse) {
    $AutoApprove = $true
}
if ($prefs.tts_backend -and -not $PSBoundParameters.ContainsKey("TtsBackend")) {
    $TtsBackend = $prefs.tts_backend
}
$assistantName = $prefs.name
# Omit the override entirely so the client can choose the bound window's monitor.
$displayArgs = @()
$displayLabel = "auto"
if ($PSBoundParameters.ContainsKey("Display")) {
    $displayArgs = @("--display", "$Display")
    $displayLabel = "$Display"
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

function Read-DotEnvKey([string]$Name) {
    # Read just this key as literal data. Never source or expand the file.
    $path = Join-Path $RepoRoot ".env"
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $pattern = '^\s*(?:export\s+)?' + [regex]::Escape($Name) + '\s*=\s*(["'']?)([^\s#"''$]+)\1\s*(?:#.*)?$'
        foreach ($line in [IO.File]::ReadLines($path)) {
            if ($line -cmatch $pattern) {
                return $Matches[2]
            }
        }
    }
    return $null
}

function Get-EnvKey([string]$Name) {
    foreach ($scope in @("Process", "User", "Machine")) {
        $val = [Environment]::GetEnvironmentVariable($Name, $scope)
        if ($val -and $val.Trim()) { return $val.Trim() }
    }
    return $null
}

function Has-OpenRouterKey {
    if (Import-EnvKey "OPENROUTER_API_KEY") { return $true }
    $dotEnvVal = Read-DotEnvKey "OPENROUTER_API_KEY"
    if ($dotEnvVal) {
        $env:OPENROUTER_API_KEY = $dotEnvVal
        return $true
    }
    return $false
}

function Normalize-GeminiBase([string]$Url) {
    if (-not $Url) { return "" }
    $u = $Url.Trim().TrimEnd("/")
    if ($u -match "/v1beta$") { $u = $u.Substring(0, $u.Length - 7).TrimEnd("/") }
    return $u.ToLowerInvariant()
}

function Is-OfficialGeminiEndpoint([string]$Url) {
    return (-not $Url) -or ($Url -match '^https://generativelanguage\.googleapis\.com(/|$)')
}

function Has-GeminiKey([switch]$OfficialEndpoint) {
    if ($OfficialEndpoint) {
        # Google's official generativelanguage.googleapis.com endpoint rejects local proxy
        # tokens (e.g. CLIProxyAPI `sk-...` paired with GOOGLE_GEMINI_BASE_URL). Prefer a
        # real Google key from Process -> .env -> User/Machine.
        $procVal = [Environment]::GetEnvironmentVariable("GEMINI_API_KEY", "Process")
        if ($procVal -and $procVal.Trim() -and $procVal.Trim() -notmatch '^sk-') {
            $env:GEMINI_API_KEY = $procVal.Trim()
            return $true
        }
        $dotEnvVal = Read-DotEnvKey "GEMINI_API_KEY"
        if ($dotEnvVal -and $dotEnvVal -notmatch '^sk-') {
            $env:GEMINI_API_KEY = $dotEnvVal
            return $true
        }
        foreach ($scope in @("User", "Machine")) {
            $val = [Environment]::GetEnvironmentVariable("GEMINI_API_KEY", $scope)
            if ($val -and $val.Trim() -and $val.Trim() -notmatch '^sk-') {
                $env:GEMINI_API_KEY = $val.Trim()
                return $true
            }
        }
        return $false
    }

    if (Import-EnvKey "GEMINI_API_KEY") { return $true }
    $dotEnvVal = Read-DotEnvKey "GEMINI_API_KEY"
    if ($dotEnvVal) {
        $env:GEMINI_API_KEY = $dotEnvVal
        return $true
    }
    return $false
}

# Choose once at startup. Never retry a desktop frame with another provider.
if (-not $PSBoundParameters.ContainsKey("Provider") -and -not $Model -and (Has-OpenRouterKey)) {
    $Provider = "openrouter"
}
if (-not $Model) {
    $Model = switch ($Provider) {
        # anthropic/claude-haiku-5.5 is Freefall's #1 benchmarked OpenRouter vision planner
        # (87% success, 100% safety, 3.4s median) — much sharper at multi-step GUI & drawing than budget flash.
        "openrouter" { "anthropic/claude-haiku-5.5" }
        "gemini"     { "gemini-3.8-flash" }
        default      { "gemini-helium-low" }
    }
}
$ProviderSpec = "${Provider}:$Model"
if (-not $env:FREEFALL_ESCALATE_MODEL) {
    if ($Provider -eq "openrouter" -and $Model -eq "anthropic/claude-haiku-5.5") {
        $env:FREEFALL_ESCALATE_MODEL = "openrouter:anthropic/claude-sonnet-5.6"
    }
}
if (-not $Decider) {
    $Decider = if ($Provider -eq "gemini") {
        "split:structured:gemini:gemini-3.5-flash-lite|local"
    } else {
        "local"
    }
}

# Import User/Machine env vars into this process so child brain/voice processes inherit them.
[void](Import-EnvKey "GOOGLE_GEMINI_BASE_URL")
if ($Provider -eq "openrouter") { [void](Has-OpenRouterKey) }

# Bridge GOOGLE_GEMINI_BASE_URL (e.g. local proxy) into Freefall's FREEFALL_GEMINI_BASE_URL
# for non-Live runs. In -Live Gemini Duplex/Live mode, route straight to Google's official
# endpoint whenever FREEFALL_GEMINI_BASE_URL is unset or matches GOOGLE_GEMINI_BASE_URL
# (e.g. left over in the shell from an earlier non-Live run), because local REST proxies
# do not forward Live WebSockets and return HTTP 404.
$isGeminiLive = $Live -and ($LiveProvider -match '^gemini(?:-live|-duplex)?:')
if ($isGeminiLive) {
    $normFreefall = Normalize-GeminiBase $env:FREEFALL_GEMINI_BASE_URL
    $normGoogle = Normalize-GeminiBase $env:GOOGLE_GEMINI_BASE_URL
    if (-not $env:FREEFALL_GEMINI_BASE_URL -or ($normGoogle -and $normFreefall -eq $normGoogle)) {
        $env:FREEFALL_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
    }
}
elseif (-not $env:FREEFALL_GEMINI_BASE_URL -and $env:GOOGLE_GEMINI_BASE_URL) {
    $gBase = $env:GOOGLE_GEMINI_BASE_URL.TrimEnd("/")
    if ($gBase -notmatch "/v1beta$") { $gBase = "$gBase/v1beta" }
    $env:FREEFALL_GEMINI_BASE_URL = $gBase
}

$usingOfficialGemini = Is-OfficialGeminiEndpoint $env:FREEFALL_GEMINI_BASE_URL
if ($Provider -eq "gemini" -or $isGeminiLive) {
    [void](Has-GeminiKey -OfficialEndpoint:$usingOfficialGemini)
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
if (-not $env:FREEFALL_MAX_TURNS) {
    $env:FREEFALL_MAX_TURNS = if ($Mode -eq "drive" -or $Live) { "16" } else { "10" }
}
$env:PIP_TTS_BACKEND = $TtsBackend
if ($TtsVoice) { $env:PIP_GEMINI_VOICE = $TtsVoice }
$env:PYTHONPATH = Join-Path $RepoRoot "src"

$voiceSources = @(
    Get-ChildItem -Path (Join-Path $RepoRoot "clients\windows-voice\src") -Filter "*.rs" -Recurse -File
)
$voiceStale = -not (Test-Path $VoiceExe) -or [bool](
    $voiceSources | Where-Object { $_.LastWriteTimeUtc -gt (Get-Item $VoiceExe).LastWriteTimeUtc } | Select-Object -First 1
)
if ($Rebuild -or $prefs.memory -or $assistantName -ne "pip" -or $voiceStale) {
    Write-Host "Building freefall-windows-voice (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-voice"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\windows-voice\Cargo.toml")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$overlaySource = Join-Path $RepoRoot "clients\windows\src\bin\overlay_live.rs"
$clientSources = @(
    Get-ChildItem -Path (Join-Path $RepoRoot "clients\windows\src") -Filter "*.rs" -Recurse -File
    Get-ChildItem -Path (Join-Path $RepoRoot "clients\core\src") -Filter "*.rs" -Recurse -File
    Get-ChildItem -Path (Join-Path $RepoRoot "clients\protocol\src") -Filter "*.rs" -Recurse -File
)
$clientStale = -not (Test-Path $ClientExe) -or [bool](
    $clientSources | Where-Object { $_.LastWriteTimeUtc -gt (Get-Item $ClientExe).LastWriteTimeUtc } | Select-Object -First 1
)
$overlayStale = -not (Test-Path $OverlayExe) -or (
    (Get-Item $overlaySource).LastWriteTimeUtc -gt (Get-Item $OverlayExe).LastWriteTimeUtc
)
if ($Rebuild -or $prefs.workflows -or $clientStale -or $overlayStale) {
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
    $rerun = ".\run-freefall-full.ps1 -Provider $Provider -Model $Model -Port $Port"
    if (-not $autoApp) { $rerun += " -App $App" }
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
if ($Provider -eq "gemini" -and -not (Has-GeminiKey -OfficialEndpoint:$usingOfficialGemini)) {
    Write-Error "GEMINI_API_KEY is not set (or only a local proxy 'sk-...' key was found for the official Gemini endpoint)."
    exit 1
}
if ($isGeminiLive -and -not (Has-GeminiKey -OfficialEndpoint:$usingOfficialGemini)) {
    Write-Error "A direct Google GEMINI_API_KEY (not a local proxy 'sk-...' token) is required for -LiveProvider $LiveProvider. Put it in .env or `$env:GEMINI_API_KEY."
    exit 1
}

$livePrivateApp = $PSBoundParameters.ContainsKey("App") -and $App -and $App -notin @("auto", "screen", "all")
$liveEffectiveMode = if ($Live -and -not $livePrivateApp -and $Mode -eq "background") { "guide" } else { $Mode }
$sessionMode = if ($OneShot) { "one-shot" } else { "persistent warm --stdin" }
$providerLabel = if ($Provider -eq "agy") { "warm $ProviderSpec" } else { $ProviderSpec }
$windowNote = if ($Window) { ", window='$Window'" } else { "" }
$targetNote = if (($Live -and -not $livePrivateApp) -or $fullScreenDrive) { "auto-screen" } else { "--private $App$windowNote" }
Write-Host ""
Write-Host "=== Pip Fast Stack [faster-whisper ($WhisperModel) + $providerLabel + $targetNote] ===" -ForegroundColor Cyan
Write-Host "  Brain:   ws://127.0.0.1:$Port/v1/session (provider=$ProviderSpec, decider=$Decider)"
Write-Host "  Client:  $sessionMode ($liveEffectiveMode mode, Display $displayLabel$windowNote, release build, repaint=${RepaintMs}ms, lazy overlay)"
Write-Host "  Overlay: Target tag on the selected monitor"
Write-Host "  Voice:   $(if ($NoVoice) { 'OFF (-NoVoice)' } else { "ON (TTS=$TtsBackend)" })"
if ($Live) {
    Write-Host "  Live:    ON (provider=$LiveProvider, mic -> freefall-windows --stdin)" -ForegroundColor Yellow
    if ($liveEffectiveMode -eq "guide") {
        Write-Host "  Note:    Full-screen -Live starts in guide mode (watch/talk/draw/switch monitors); pass -Mode drive to click/type across screens, or -App <name> for background app actions." -ForegroundColor Yellow
    }
}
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

$logStamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmss") + "Z"
$logDir = Join-Path $RepoRoot ".scratch\pip-logs"
$brainLog = Join-Path $logDir "brain-$logStamp.log"
$brainStdoutLog = Join-Path $logDir "brain-$logStamp.stdout.log"
    if (Wait-TcpPort -TargetPort $Port -TimeoutMs 250) {
        throw "Port $Port already has a listener. Stop it or choose another port with -Port."
    }
    $runsDir = Join-Path $RepoRoot ".scratch\pip-runs"
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    New-Item -ItemType Directory -Force -Path $runsDir | Out-Null
    $env:FREEFALL_LOG_SESSIONS = "1"
    Write-Host "Starting Pip brain on port $Port (log: $brainLog)..."
    $brainArgs = @("-m", "freefall", "serve", "--provider", $ProviderSpec, "--decider", $Decider, "--port", "$Port", "--runs-dir", $runsDir)
    if ($Live) {
        $env:FREEFALL_LIVE_PROVIDER = $LiveProvider
    }
    if ($Mode -eq "drive" -or $Live) {
        # The brain and this launch's Windows client share owner credentials so
        # Live provider/fallback selection and Drive consent stay scoped to this launch.
        $ownerBytes = New-Object byte[] 32
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($ownerBytes) } finally { $rng.Dispose() }
        $env:FREEFALL_OWNER_TOKEN = [BitConverter]::ToString($ownerBytes).Replace('-', '').ToLowerInvariant()
        $env:FREEFALL_OWNER_BRAIN = "ws://127.0.0.1:$Port/v1/session"
    }
    if ($Mode -eq "drive") {
        $env:FREEFALL_ALLOW_DRIVE = "1"
        if (-not $ConfirmPrompts) {
            $env:FREEFALL_FAST_DRIVE = "1"
            $env:FREEFALL_UNBRIDLED = "1"
            $env:FREEFALL_GATE_PROFILE = "floor"
            Write-Host "  Drive:   UNBRIDLED full-access for this launch (gate floor, auto-approve; Esc twice or mouse/keyboard takeover stops)" -ForegroundColor Yellow
        }
        else {
            Write-Host "  Drive:   ENABLED for this launch (Esc twice to stop)" -ForegroundColor Yellow
        }
    }
    $brainProc = Start-Process -FilePath "python" -ArgumentList $brainArgs -WorkingDirectory $RepoRoot -PassThru -NoNewWindow -RedirectStandardOutput $brainStdoutLog -RedirectStandardError $brainLog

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
    $env:FREEFALL_BRAIN_LOG = $brainLog
    $voiceCmd = "`"$VoiceExe`" --live --emit-overlay --use-dictation"
    $bridgeCmd = "python -u `"$VoiceToBrainScript`" --app `"$App`" --port $Port --client-exe `"$ClientExe`" --repaint-ms $RepaintMs --max-edge $MaxEdge --mode $Mode --emit-overlay"
    $overlayCmd = "`"$OverlayExe`""
    if ($autoApp) { $bridgeCmd += " --auto-app" }
    elseif (-not $Window -and $Mode -eq "background" -and -not $OneShot) { $bridgeCmd += " --auto-window" }
    if (($VisualWindowDiscovery -or $prefs.visual_windows) -and -not $Window -and $Mode -eq "background" -and -not $OneShot) {
        $bridgeCmd += " --visual-window-discovery --vision-provider `"$ProviderSpec`""
    }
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

    if ($Live) {
        $pipLiveScript = Join-Path $RepoRoot "pip_live.py"
        $liveCmd = "python -u `"$pipLiveScript`" --port $Port --client-exe `"$ClientExe`" --repaint-ms $RepaintMs --max-edge $MaxEdge --mode $liveEffectiveMode --live-provider `"$LiveProvider`" --wake --emit-overlay"
        if ($livePrivateApp) {
            $liveCmd += " --app `"$App`""
        }
        if ($displayArgs.Count) { $liveCmd += " $($displayArgs -join ' ')" }
        if ($Window) { $liveCmd += " --window `"$Window`"" }
        if ($AutoApprove) { $liveCmd += " --auto-approve" }
        if ($NoVoice) { $liveCmd += " --no-voice" }
        # Use cmd.exe native OS pipe so stdout flushes line-by-line in real time.
        # Starts asleep (0 Gemini Live tokens) on the primary monitor; auto-finds windows across screens.
        cmd.exe /c "$voiceCmd | $liveCmd | $overlayCmd"
        exit $LASTEXITCODE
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
    if ($brainProc) {
        Write-Host "Brain log: $brainLog"
        Write-Host "Brain stdout: $brainStdoutLog"
    }
    $env:FREEFALL_GEMINI_BASE_URL = $previousGeminiBaseUrl
    $env:GEMINI_API_KEY = $previousGeminiKey
    $env:OPENROUTER_API_KEY = $previousOpenRouterKey
    $env:GOOGLE_GEMINI_BASE_URL = $previousGoogleGeminiBaseUrl
    $env:FREEFALL_OWNER_TOKEN = $previousOwnerToken
    $env:FREEFALL_OWNER_BRAIN = $previousOwnerBrain
    $env:FREEFALL_ALLOW_DRIVE = $previousAllowDrive
    $env:PIP_PROFILE = $previousProfile
    $env:FREEFALL_PIP_NAME = $previousName
    $env:FREEFALL_PIP_VOICE = $previousVoice
    $env:FREEFALL_BRAIN_LOG = $previousBrainLog
    $env:FREEFALL_LIVE_PROVIDER = $previousLiveProvider
    $env:FREEFALL_VOICE_LISTENER = $previousVoiceListener
    $env:FREEFALL_WHISPER_MODEL = $previousWhisperModel
    $env:PYTHONPATH = $previousPythonPath
    $env:FREEFALL_MAX_TURNS = $previousMaxTurns
    $env:FREEFALL_ESCALATE_MODEL = $previousEscalateModel
    $env:FREEFALL_FAST_DRIVE = $previousFastDrive
    $env:FREEFALL_UNBRIDLED = $previousUnbridled
    $env:FREEFALL_GATE_PROFILE = $previousGateProfile
    $env:FREEFALL_LOG_SESSIONS = $previousLogSessions
}
