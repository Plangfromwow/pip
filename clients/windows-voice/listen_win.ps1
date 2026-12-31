<#
.SYNOPSIS
    Pip Windows live microphone listener (offline, zero downloads).

.DESCRIPTION
    Uses the built-in .NET System.Speech.Recognition SpeechRecognitionEngine
    (Windows PowerShell 5.1 / .NET Framework) to listen on the default
    microphone and recognize Pip's wake / sleep / quick demo phrases.

    Stdout protocol (one line per message, flushed immediately, UTF-8):
        READY <culture>          engine is listening on the default mic
        LEVEL <0.00..1.00>       mic input level, throttled to ~10 Hz
        HEARD <text>             recognized phrase with confidence >= MinConfidence
        ERROR <message>          startup or runtime failure

    The script keeps running until stdin closes, "quit"/"exit" is written to
    stdin, or Ctrl+C is pressed.

    -Check verifies that System.Speech.Recognition and the recognizer for the
    requested culture load and that the grammars build, WITHOUT opening the
    microphone, then prints:
        CHECK_OK culture=<name> grammars=ok

.PARAMETER Check
    Verification mode. Does not touch the microphone.

.PARAMETER UseDictation
    Also load a low-weight DictationGrammar for free-form speech. Off by
    default so the wake / sleep / command choices grammar stays accurate.

.PARAMETER Culture
    Speech recognizer culture. Defaults to "en-US".

.PARAMETER MinConfidence
    Minimum recognizer confidence (0..1) before a result is printed as HEARD.
    Defaults to 0.45.

.PARAMETER LevelIntervalMs
    Minimum milliseconds between LEVEL lines. Defaults to 100 (~10 Hz).

.PARAMETER EndSilenceMs
    Milliseconds of silence before ending a recognized phrase. Defaults to 1200.

.PARAMETER EndSilenceAmbiguousMs
    Milliseconds of silence before ending an ambiguous phrase. Defaults to 1500.
#>
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$UseDictation,
    [string]$Culture = "en-US",
    [double]$MinConfidence = 0.45,
    [int]$LevelIntervalMs = 100,
    [int]$EndSilenceMs = 1200,
    [int]$EndSilenceAmbiguousMs = 1500
)

$ErrorActionPreference = "Stop"

# Emit UTF-8 to a redirected stdout so the Rust parent can decode it reliably.
try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {
}

# All phrases recognized by the choices grammar. Keep in sync with the
# wake/sleep phrases in src/lib.rs and the command mapping in
# overlay_action_for_command().
$Phrases = @(
    # Wake phrases
    "hey pip",
    "hi pip",
    "ok pip",
    "okay pip",
    # Sleep phrases
    "go to sleep pip",
    "pip go to sleep",
    "sleep pip",
    # Quick demo commands
    "draw a circle",
    "circle",
    "draw a box",
    "box",
    "draw an arrow",
    "arrow",
    "highlight",
    "clear",
    "clear screen",
    "stop",
    "exit",
    "open calculator",
    "open notepad",
    "scroll down",
    "scroll up"
)

function Write-ProtocolLine {
    param([string]$Line)
    [Console]::Out.WriteLine($Line)
    [Console]::Out.Flush()
}

function New-FreefallEngine {
    param(
        [string]$CultureName,
        [bool]$WithDictation
    )

    Add-Type -AssemblyName System.Speech

    $cultureInfo = [System.Globalization.CultureInfo]::GetCultureInfo($CultureName)
    $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($cultureInfo)
    # Wait longer during natural pauses so one sentence is not split into two calls.
    $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds($EndSilenceMs)
    $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromMilliseconds($EndSilenceAmbiguousMs)
    $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(10)
    $engine.BabbleTimeout = [TimeSpan]::FromSeconds(0)

    # High-accuracy closed-vocabulary grammar: one of the known phrases.
    $choices = New-Object System.Speech.Recognition.Choices
    foreach ($phrase in $Phrases) {
        [void]$choices.Add($phrase)
    }

    $builder = New-Object System.Speech.Recognition.GrammarBuilder
    $builder.Culture = $cultureInfo
    [void]$builder.Append($choices)

    $grammar = New-Object System.Speech.Recognition.Grammar($builder)
    $grammar.Name = "freefall-commands"
    [void]$engine.LoadGrammar($grammar)

    if ($WithDictation) {
        # Low weight so dictation competes with, but does not drown out, the
        # wake / sleep / command choices above.
        $dictation = New-Object System.Speech.Recognition.DictationGrammar
        $dictation.Name = "freefall-dictation"
        $dictation.Weight = 0.25
        [void]$engine.LoadGrammar($dictation)
    }

    return $engine
}

# ---------------------------------------------------------------------------
# Check mode: load the recognizer and grammars only. Never opens the mic.
# ---------------------------------------------------------------------------
if ($Check) {
    $exitCode = 1
    $engine = $null
    try {
        $engine = New-FreefallEngine -CultureName $Culture -WithDictation ([bool]$UseDictation)
        $recognizerCulture = $engine.RecognizerInfo.Culture.Name
        Write-ProtocolLine ("CHECK_OK culture={0} grammars=ok" -f $recognizerCulture)
        $exitCode = 0
    } catch {
        Write-ProtocolLine ("ERROR " + $_.Exception.Message)
    } finally {
        if ($null -ne $engine) {
            try { $engine.Dispose() } catch { }
        }
    }
    exit $exitCode
}

# ---------------------------------------------------------------------------
# Live mode: listen on the default microphone until stdin closes / Ctrl+C.
# ---------------------------------------------------------------------------
$engine = $null
$recognizedId = "FreefallSpeechRecognized"
$levelId = "FreefallAudioLevel"
$exitCode = 0

try {
    $engine = New-FreefallEngine -CultureName $Culture -WithDictation ([bool]$UseDictation)

    # This is the only call that touches the microphone.
    $engine.SetInputToDefaultAudioDevice()
    $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(400)
    $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromMilliseconds(650)

    # Register WITHOUT -Action: the main loop below pumps Wait-Event and
    # handles the events directly, which avoids the ~200 ms action-job lag and
    # keeps LEVEL updates at a real ~10 Hz.
    $null = Register-ObjectEvent -InputObject $engine -EventName SpeechRecognized -SourceIdentifier $recognizedId
    $null = Register-ObjectEvent -InputObject $engine -EventName AudioLevelUpdated -SourceIdentifier $levelId

    $engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
    Write-ProtocolLine ("READY " + $engine.RecognizerInfo.Culture.Name)

    $invariant = [System.Globalization.CultureInfo]::InvariantCulture
    $lastLevelTicks = [long]0
    $minLevelIntervalTicks = [long]($LevelIntervalMs * [TimeSpan]::TicksPerMillisecond)

    # Non-blocking stdin watcher. NOTE: [Console]::In.ReadLineAsync() must NOT be
    # used here - a pending async read on Console.In stalls Wait-Event in
    # Windows PowerShell 5.1. A raw BeginRead on the stdin stream does not.
    $stdinStream = $null
    $stdinBuffer = New-Object byte[] 256
    $stdinPending = ""
    $stdinRead = $null
    try {
        $stdinStream = [Console]::OpenStandardInput()
        $stdinRead = $stdinStream.BeginRead($stdinBuffer, 0, $stdinBuffer.Length, $null, $null)
    } catch {
        $stdinRead = $null
    }

    $running = $true

    while ($running) {
        # Wait up to 20 ms for the next engine event (returns immediately when
        # one is queued) so stdin can be polled without busy-spinning.
        $ev = Wait-Event -Timeout 0.02
        if ($null -ne $ev) {
            $sourceId = $ev.SourceIdentifier

            if ($sourceId -eq $recognizedId) {
                $result = $ev.SourceEventArgs.Result
                if ($null -ne $result -and $result.Confidence -ge $MinConfidence) {
                    $text = $result.Text
                    if (-not [string]::IsNullOrWhiteSpace($text)) {
                        Write-ProtocolLine ("HEARD " + $text.Trim())
                    }
                }
            } elseif ($sourceId -eq $levelId) {
                $nowTicks = [DateTime]::UtcNow.Ticks
                if (($nowTicks - $lastLevelTicks) -ge $minLevelIntervalTicks) {
                    $lastLevelTicks = $nowTicks
                    $rawLevel = [int]$ev.SourceEventArgs.AudioLevel
                    $clamped = [Math]::Max(0, [Math]::Min(100, $rawLevel)) / 100.0
                    Write-ProtocolLine ("LEVEL " + $clamped.ToString("0.00", $invariant))
                }
            }

            Remove-Event -EventIdentifier $ev.EventIdentifier
        }

        # Exit cleanly when stdin closes (parent exited) or sends quit/exit.
        if ($null -ne $stdinRead -and $stdinRead.IsCompleted) {
            $bytesRead = 0
            try {
                $bytesRead = $stdinStream.EndRead($stdinRead)
            } catch {
                $bytesRead = 0
            }
            if ($bytesRead -le 0) {
                # EOF: the parent process closed our stdin pipe.
                $running = $false
            } else {
                $stdinPending += [System.Text.Encoding]::UTF8.GetString($stdinBuffer, 0, $bytesRead)
                if ($stdinPending -match '(?i)(^|\r?\n)\s*(q|quit|exit)\s*(\r?\n|$)') {
                    $running = $false
                } else {
                    # Keep only a short tail so partial input cannot grow forever.
                    if ($stdinPending.Length -gt 64) {
                        $stdinPending = $stdinPending.Substring($stdinPending.Length - 64)
                    }
                    $stdinRead = $stdinStream.BeginRead($stdinBuffer, 0, $stdinBuffer.Length, $null, $null)
                }
            }
        }
    }
} catch {
    Write-ProtocolLine ("ERROR " + $_.Exception.Message)
    $exitCode = 1
} finally {
    if ($null -ne $engine) {
        try { $engine.RecognizeAsyncCancel() } catch { }
    }
    foreach ($id in @($recognizedId, $levelId)) {
        try { Unregister-Event -SourceIdentifier $id -ErrorAction SilentlyContinue } catch { }
        try { Remove-Event -SourceIdentifier $id -ErrorAction SilentlyContinue } catch { }
    }
    if ($null -ne $engine) {
        try { $engine.Dispose() } catch { }
    }
}

exit $exitCode
