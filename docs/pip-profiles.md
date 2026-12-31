# Your Pip on Windows

These preferences apply to the source checkout's Windows voice stack. Each person can use a separate file. Changing profiles requires restarting the stack.

## First launch

From the repository root in PowerShell, make your private copy once.

```powershell
if (-not (Test-Path -LiteralPath .\pip.local.toml)) {
    Copy-Item -LiteralPath .\pip.example.toml -Destination .\pip.local.toml
}
```

Edit the copy. The example wakes to “Hey Nova” and starts on Chrome. Check the settings without launching a microphone, voice, desktop client, or T3.

```powershell
python pip_profile.py .\pip.local.toml
python voice_to_brain.py --profile .\pip.local.toml --dry-run
```

For a live session with the existing Windows stack, run the launcher. This starts the microphone and the configured brain. The selected app's screen can be sent to the brain provider. Background mode is the default.

```powershell
.\run-freefall-full.ps1 -PipProfile .\pip.local.toml
```

Try “Hey Nova, switch to work browser”, then “click refresh” and “sleep Nova”. The app must already be open. An alias selects a process. Existing window selection, focus, privacy and approval checks still apply. The first launch with a custom name needs the Rust build tools to update the voice listener.

## Preferences

| Key | Meaning |
| --- | --- |
| `name` | One spoken name of 2–24 English letters. Replaces Pip in wake and sleep phrases. The overlay keeps the product branding. |
| `app` | Initial Windows process name without the .exe suffix. Defaults to chrome. |
| `[aliases]` | Spoken names mapped to process names. Use “switch to work browser” for the example. Omit leading “my” and “the” and trailing “app” or “window” in these keys. |
| `tts_backend`, `tts_voice` | Existing Pip voice backend and optional voice ID for that backend. Use the launcher's -NoVoice for silence. |
| `t3.project` | Existing absolute directory inside a T3 project. Required for dictated tasks. |
| `t3.model`, `t3.effort` | Gemini models use Antigravity, GPT models use Codex and openrouter/ models use OpenCode. Choose a supported effort from low, medium or high. Default is Gemini Helium at medium. |
| `t3.send_reports` | Off by default. Allows the separate “report that” command to submit diagnostic information to T3 in the Freefall checkout. |

Select a file with -PipProfile, --profile on the Python bridge, or the PIP_PROFILE environment variable. Explicit file arguments take precedence. Explicit launcher app and voice flags override preferences. Without a file the default wake name is Pip. Unknown keys fail validation. The profile cannot enable drive mode or auto-approval. Keep API keys in the existing provider environment settings.

## Send a task to T3

1. Configure t3.project and a model available in your T3 installation. Pip looks for the T3 CLI on PATH, in T3CODE_CLI_PATH, or under your home directory in .t3/bin.
2. Say “Hey Nova, send to T3: review the failing checkout test”. Check the project and text in the overlay.
3. Say “confirm handoff” within 20 seconds. “Cancel” discards the preview. A desktop “allow” does not authorize a handoff. Sleep, a target switch or a new desktop confirmation clears it.

Confirmation starts a **new thread** in that project. Only the dictated task goes to standard input. Pip does not attach a screenshot, clipboard, profile or event history. Include the context you want T3 to use. T3 can act in the selected project using its own permissions. CLI acceptance says the request was submitted. Check T3 for the task result.

“Report that” writes a diagnostic bundle under `.scratch/pip-reports/`. This command previously attempted T3 automatically. Sending is now opt-in and uses this checkout, independent of t3.project. Reports omit asleep speech and redact recognized credentials, but can contain recent awake speech, window titles and file paths. Treat bundles as private and review them before sharing.
