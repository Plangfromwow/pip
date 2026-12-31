<#
.SYNOPSIS
    Thin PowerShell wrapper so freefall-windows-voice --live can launch
    whisper_listener.py via FREEFALL_VOICE_LISTENER without editing main.rs.
#>
param(
    [switch]$Check,
    [switch]$UseDictation
)

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pyScript = Join-Path $scriptDir "whisper_listener.py"
$pyArgs = @($pyScript)
if ($Check) {
    $pyArgs += "--check"
}
& python @pyArgs
exit $LASTEXITCODE
