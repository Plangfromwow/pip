# freefall-windows-voice

Standalone zero-dependency prototype for Pip's Windows wake/sleep voice state machine (`"hey pip"` / `"go to sleep pip"`), overlay indicator mapping, and energy-based VAD.

## Run locally

```powershell
$env:CARGO_TARGET_DIR = "D:\source\repos\freefall\clients\target-voice"

# Verify the built-in Windows speech recognizer + grammars (does NOT open the mic)
powershell -NoProfile -ExecutionPolicy Bypass -File D:\source\repos\freefall\clients\windows-voice\listen_win.ps1 -Check

# Run unit tests
cargo test --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml

# Run the built-in CLI simulator
cargo run --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml

# Or feed your own transcript script (one utterance per line; # for comments)
cargo run --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml -- --script .\sample.txt
```

## Live microphone mode (offline, zero downloads)

Real mic listening uses the built-in `System.Speech.Recognition` stack (Windows PowerShell 5.1 / .NET Framework) via `listen_win.ps1` — no models to download, no network, no extra Rust crates. It needs an `en-US` speech recognizer (installed by default on most Windows machines; verify with `listen_win.ps1 -Check`).

```powershell
$env:CARGO_TARGET_DIR = "D:\source\repos\freefall\clients\target-voice"

# Human-friendly live output (wake phrase -> commands -> overlay actions)
cargo run --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml -- --live

# Machine-readable overlay protocol only on stdout (human status goes to stderr)
cargo run --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml -- --live --emit-overlay

# Optional: also load a low-weight DictationGrammar for free-form speech
cargo run --manifest-path D:\source\repos\freefall\clients\windows-voice\Cargo.toml -- --live --use-dictation
```

The binary spawns `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <listen_win.ps1>` (resolved from the crate directory / next to the exe; override with the `FREEFALL_VOICE_LISTENER` environment variable for testing) and feeds every `HEARD <text>` line into `VoiceController`.

### Recognized phrases (closed-vocabulary choices grammar)

- Wake: `hey pip`, `hi pip`, `ok pip`, `okay pip`
- Sleep: `go to sleep pip`, `pip go to sleep`, `sleep pip`
- Quick commands: `draw a circle` / `circle`, `draw a box` / `box`, `draw an arrow` / `arrow`, `highlight`, `clear` / `clear screen`, `open calculator`, `open notepad`, `scroll down`, `scroll up`, `stop`, `exit`

While awake, `circle`/`box`/`arrow`/`highlight`/`clear` map to overlay actions via `overlay_action_for_command()`; `exit` and `stop` end the live listener.

### Listener stdout protocol (`listen_win.ps1`)

| Line | Meaning |
| --- | --- |
| `READY <culture>` | Engine is listening on the default microphone |
| `LEVEL <0.00..1.00>` | Mic input level, throttled to ~10 Hz |
| `HEARD <text>` | Recognized phrase (confidence >= 0.45) |
| `ERROR <message>` | Startup or runtime failure (e.g. no microphone) |

### Overlay protocol (`--live --emit-overlay`, stdout only)

`STATE asleep` / `STATE awake` / `STATE listening` / `STATE heard <text>`, `LEVEL <0.00..1.00>`, `SHOW circle` / `SHOW box` / `SHOW arrow` / `SHOW highlight` / `SHOW clear`, `QUIT` (on the `exit`/`stop` command), and `ERROR <message>`.

## What's included

- **`VoiceController`** — `Asleep` / `Awake` / `Listening` state machine with wake/sleep phrases, inline command stripping (`"hey pip click save"` → `Command("click save")`), and duplicate/transition cooldown.
- **`OverlayIndicator`** — maps state to `Hidden`, `PulseAwake`, or `GlowListening` for the Windows overlay.
- **`EnergyVad` + `rms_level`** — lightweight RMS threshold + hangover detector (also used in `--live` mode to drive `Awake` ↔ `Listening` from the mic level).
- **`overlay_action_for_command` / `is_quit_command`** — map quick commands to overlay `SHOW` actions and quit phrases.
- **`listen_win.ps1`** — offline Windows microphone listener built on `System.Speech.Recognition`.

## Going further later (optional)

For open-ended dictation beyond the fixed phrase list, swap in a local model such as `whisper-rs` (`whisper.cpp` tiny/base) or `sherpa-onnx` keyword spotting behind the same `VoiceController::process_transcript` entry point. All audio stays on-device.
