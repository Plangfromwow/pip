# One offline check for the Pip source checkout. No live client, T3, audio or model calls.
[CmdletBinding()]
param(
    [ValidateRange(1, 1000)]
    [int]$Repeat = 1,
    [switch]$Native
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $root
try {
    & python scripts/pip_eval.py --validate
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & python scripts/pip_eval.py --suite smoke --mode replay --check
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & python scripts/pip_eval.py --probe --repeat $Repeat --check
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    if ($Native) {
        & cargo test --quiet --offline --locked --manifest-path clients/windows-voice/Cargo.toml --target-dir clients/target-voice --lib
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & cargo test --quiet --offline --locked --manifest-path clients/Cargo.toml --target-dir clients/target-core -p freefall-client-core --test session_fake
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & cargo test --quiet --offline --locked --manifest-path clients/Cargo.toml --target-dir clients/target-core -p freefall-client-core --lib workflow
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & cargo test --quiet --offline --locked --manifest-path clients/Cargo.toml --target-dir clients/target-win -p freefall-windows --lib -- winlist:: background:: win::capture::
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}
finally {
    Pop-Location
}
