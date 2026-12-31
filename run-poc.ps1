param(
    [switch]$ShowTokens,
    [switch]$UseDictation,
    [switch]$Whisper,
    [switch]$SystemSpeech,
    [switch]$Check,
    [switch]$Agy,
    [switch]$Rebuild,
    [string]$Model = "gemini-helium-low",
    [string]$WhisperModel = "base.en"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VoiceExe = Join-Path $RepoRoot "clients\target-voice\release\freefall-windows-voice.exe"
$OverlayExe = Join-Path $RepoRoot "clients\target-win\release\freefall-overlay-live.exe"
$SystemListenScript = Join-Path $RepoRoot "clients\windows-voice\listen_win.ps1"
$WhisperWrapperScript = Join-Path $RepoRoot "clients\windows-voice\listen_whisper.ps1"
$WhisperPyScript = Join-Path $RepoRoot "clients\windows-voice\whisper_listener.py"
$BridgeScript = Join-Path $RepoRoot "agy_voice_bridge.py"

$UseWhisper = [bool]($Whisper -or ($Agy -and -not $SystemSpeech))
if ($SystemSpeech) {
    $UseWhisper = $false
}
$BackendName = if ($UseWhisper) { "faster-whisper ($WhisperModel)" } else { "Windows System.Speech" }

$env:FREEFALL_AGY_WARM = "1"
$env:FREEFALL_WHISPER_MODEL = $WhisperModel

if ($UseWhisper) {
    $env:FREEFALL_VOICE_LISTENER = $WhisperPyScript
} else {
    Remove-Item Env:\FREEFALL_VOICE_LISTENER -ErrorAction SilentlyContinue
}

if ($Rebuild -or -not (Test-Path $VoiceExe)) {
    Write-Host "Building freefall-windows-voice (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-voice"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\windows-voice\Cargo.toml")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Rebuild -or -not (Test-Path $OverlayExe)) {
    Write-Host "Building freefall-overlay-live (release)..."
    $env:CARGO_TARGET_DIR = Join-Path $RepoRoot "clients\target-win"
    cargo build --release --manifest-path (Join-Path $RepoRoot "clients\Cargo.toml") -p freefall-windows --bin freefall-overlay-live
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Check) {
    if ($UseWhisper) {
        Write-Host "=== Checking faster-whisper listener ==="
        & python $WhisperPyScript --check
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Write-Host "=== Checking Windows Speech ==="
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $SystemListenScript -Check
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "=== Checking Live Overlay (dry-run) ==="
    & $OverlayExe --dry-run
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    if ($Agy) {
        Write-Host "=== Checking Agy Voice Bridge (dry-run, model $Model) ==="
        & python $BridgeScript --dry-run --model $Model
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    if ($Agy) {
        $flag = if ($SystemSpeech) { " -SystemSpeech" } else { "" }
        Write-Host "POC ready ($BackendName)! Run .\run-poc.ps1 -Agy$flag -Model $Model to start live voice + Agy + overlay (add -ShowTokens to show usage)."
    } else {
        $flag = if ($UseWhisper) { " -Whisper" } else { "" }
        Write-Host "POC ready ($BackendName)! Run .\run-poc.ps1$flag to start live voice + overlay."
    }
    exit 0
}

if ($Agy) {
    $agyCmd = Get-Command agy -ErrorAction SilentlyContinue
    $agy = if ($agyCmd) { $agyCmd.Source } else { Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe" }
    if (Test-Path $agy) {
        try {
            $status = & $agy server status 2>&1 | Out-String
            if ($status -notmatch "running" -or $status -match "inactive") {
                & $agy server start 2>&1 | Out-Null
            }
        } catch {}
    }

    Write-Host ""
    Write-Host "=== Pip Voice [$BackendName] + warm Agy ($Model) + Overlay POC ===" -ForegroundColor Cyan
    Write-Host "  Wake:    'hey pip' / 'hi pip' / 'ok pip' / 'okay pip'"
    Write-Host "  Draw:    'draw a circle' / 'draw a box' / 'draw an arrow' / 'highlight' / 'clear' (handled offline)"
    Write-Host "  Ask:     anything else is sent to warm agy ($Model) for a SHOW command + short reply"
    Write-Host "  Sleep:   'go to sleep pip' / 'pip go to sleep' / 'sleep pip'"
    Write-Host "  Quit:    'exit' / 'stop'  (or Ctrl+C in this window)"
    if ($ShowTokens) {
        Write-Host "  Tokens:  ON (overlay shows per-session tokens; summary on sleep)" -ForegroundColor Yellow
    }
    Write-Host ""

    $voiceCmd = "`"$VoiceExe`" --live --emit-overlay"
    if (-not $UseWhisper) {
        $voiceCmd += " --use-dictation"
    }
    $bridgeCmd = "python -u `"$BridgeScript`" --model `"$Model`""
    if ($ShowTokens) {
        $bridgeCmd += " --show-tokens"
    }
    $overlayCmd = "`"$OverlayExe`""
    # Use cmd.exe native OS pipe so every process flushes line-by-line in real time.
    cmd.exe /c "$voiceCmd | $bridgeCmd | $overlayCmd"
    exit $LASTEXITCODE
}

Write-Host ""
Write-Host "=== Pip Voice [$BackendName] + Overlay POC ===" -ForegroundColor Cyan
Write-Host "  Wake:    'hey pip' / 'hi pip' / 'ok pip' / 'okay pip'"
Write-Host "  Draw:    'draw a circle' / 'draw a box' / 'draw an arrow' / 'highlight' / 'clear'"
Write-Host "  Sleep:   'go to sleep pip' / 'pip go to sleep' / 'sleep pip'"
Write-Host "  Quit:    'exit' / 'stop'  (or Ctrl+C in this window)"
if ($ShowTokens) {
    Write-Host "  Tokens:  ON (this offline mic+overlay POC uses 0 tokens)" -ForegroundColor Yellow
}
Write-Host ""

$voiceCmd = "`"$VoiceExe`" --live --emit-overlay"
if ($UseDictation -and -not $UseWhisper) {
    $voiceCmd += " --use-dictation"
}
$overlayCmd = "`"$OverlayExe`""
# Use cmd.exe native OS pipe so PowerShell 5.1 does not buffer stdout before starting the overlay.
cmd.exe /c "$voiceCmd | $overlayCmd"
if ($ShowTokens) {
    Write-Host ""
    Write-Host "Session: 0 tokens (0 in / 0 out), `$0.0000, 0 model calls (offline speech)" -ForegroundColor Yellow
}
