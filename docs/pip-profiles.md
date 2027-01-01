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

The launcher checks for `OPENROUTER_API_KEY` in the process, user and machine environments, then in the ignored project `.env` file. With a key, the default planner is `deepseek/deepseek-v4.1-flash-1214:floor`. OpenRouter prioritizes cheaper endpoints. Latency and prices can vary. Without an OpenRouter key, the default is Gemini 3.5 Flash-Lite with `GEMINI_API_KEY` from the environment. Pip chooses at startup and never retries a request with a different planner provider. To pin a provider, use `-Provider gemini` or `-Provider openrouter`. To try Qwen, use `-Provider openrouter -Model qwen/qwen3.5-flash-02-23`.

```powershell
.\run-freefall-full.ps1 -PipProfile .\pip.local.toml
```

Try “Hey Nova, switch to work browser”, then “click refresh” and “sleep Nova”. The app must already be open. An alias selects a process. Existing window selection, focus, privacy and approval checks still apply. The first launch with a custom name needs the Rust build tools to update the voice listener.

## Check voice and desktop input locally

On an unlocked Windows desktop, run this optional check with the Rust dependencies and Whisper `base.en` model already cached. Allow about a minute after the initial build. Leave the test window unobstructed and avoid using the mouse or keyboard during the check.

```powershell
python scripts/check_pip_live.py --mic
```

The microphone check opens the default input briefly and discards every buffer. Omit `--mic` to skip it. Windows synthesizes test speech silently. Pip transcribes it locally and the check replays the recognized commands through the voice bridge with temporary memory and a scripted planner. A disposable window reports the scrolls, typed text and button press. The check also verifies that Pip stops the workflow when the page stops moving. It never opens your profile or submits a T3 task.

For a real background scroll, keep the intended page visible. Windows refuses the action if another window covers the scroll point. At the end of a page, Pip stops when it cannot see movement.

## Preferences

| Key | Meaning |
| --- | --- |
| `name` | One spoken name of 2–24 English letters. Replaces Pip in wake and sleep phrases. The overlay keeps the product branding. |
| `app` | Initial Windows process name without the .exe suffix. Defaults to chrome. |
| `[aliases]` | Spoken names mapped to process names. Use “switch to work browser” for the example. Omit leading “my” and “the” and trailing “app” or “window” in these keys. |
| `tts_backend`, `tts_voice` | Existing Pip voice backend and optional voice ID for that backend. Use the launcher's -NoVoice for silence. |
| `memory.enabled` | Off by default. Accept explicit local notes and show replies on the overlay. |
| `memory.path` | Optional absolute local JSON path. Leave unset to isolate notes by profile path. |
| `visual_windows` | Off by default. Opt in to bounded per-window visual previews as a fallback for ambiguous or descriptive window requests in background mode. |
| `[workflows.chrome]` | Each key names a spoken workflow and its value lists desktop tasks in order. Use the actual process stem for each app. |
| `t3.project` | Existing absolute directory inside a T3 project. Required for dictated tasks. |
| `t3.model`, `t3.effort` | Gemini models use Antigravity, GPT models use Codex and openrouter/ models use OpenCode. Choose a supported effort from low, medium or high. Default is Gemini Helium at medium. |
| `t3.send_reports` | Off by default. Allows the separate “report that” command to submit diagnostic information to T3 in the Freefall checkout. |

Select a file with -PipProfile, --profile on the Python bridge, or the PIP_PROFILE environment variable. Explicit file arguments take precedence. Explicit launcher app and voice flags override preferences. Without a file the default wake name is Pip. Unknown keys fail validation. The profile cannot enable drive mode or auto-approval. Keep API keys in the existing provider environment settings.

## Remember a personal preference

Set `enabled = true` in the profile's `[memory]` section and restart. Using the sample wake name, try these in order.

1. “Hey Nova, remember desk color is sage.”
2. “Recall desk color.”
3. “Forget desk color.”

Pip writes only explicit notes. The bridge displays the answer locally and excludes the request and reply from its diagnostic buffer, TTS, the desktop planner and T3. Memory does not automatically modify the planner's prompts. Malformed memory requests stay local even with memory disabled. A dry run leaves storage untouched.

**Storage is plaintext.** Use this for preferences. Keep passwords, financial details and other secrets out of it. Credential filtering is best effort. On Windows the default file is under `%LOCALAPPDATA%\Freefall\Pip\memory`, named by a hash of the resolved profile path. Moving a profile changes the default store. Turning memory off leaves the file intact. If you specify a path, use a private directory outside the checkout and avoid sharing a store between concurrent sessions.

## Automatic app selection on Windows

In background mode, try “In Notepad, find lunch” or “Scroll down in AI Studio.” Pip checks app names, aliases and visible window titles locally. Use `-App brave` to keep the search within Brave. Use `-Window` to pin a title.

When a named browser destination has no matching window title, Pip looks for a matching tab through Windows UI Automation. It checks the tab strips of eligible browser windows on the selected displays and skips web page content. The browser must expose the tab and support verified selection. If Pip cannot verify a unique match, it asks for more detail. Try “AI Studio” or “the image generator one.” A partial name is enough when it distinguishes the target.

Pip keeps one unsent desktop request for up to 30 seconds while you clarify. It continues once the client is ready. Say “cancel” to discard it. Commands already sent to a client are never replayed automatically. Follow-ups like “refresh this” stay in the selected window and use its current tab. If you change tabs manually, name the desired tab again.

The selected app's content can still reach your configured provider. Pip animates its own pointer in background mode and leaves your Windows cursor alone.

## Visual window discovery (opt-in)

When local window titles and UI Automation tabs cannot uniquely match a descriptive request (for example “use the Brave window with the red error” or “the AI Studio one with the image generator”), Pip can fall back to small per-window previews.

Enable it explicitly in your profile (`visual_windows = true`) or with `-VisualWindowDiscovery` on `run-freefall-full.ps1` (or `--visual-window-discovery --vision-provider <spec>` on `voice_to_brain.py`). It stays off by default, never replaces unambiguous local title or tab routing, and only runs in persistent background mode without `-Window`.

- **Consent:** Even when enabled, Pip asks before sending multiple window previews to your configured vision provider unless you explicitly pass `--visual-window-consent` for that launch. Consent resets when Pip goes to sleep or quits, or when you say “deny” or “cancel”.
- **Direct per-window previews:** Uses `Windows.Graphics.Capture` directly on each eligible visible window of the requested app and display scope (capped at 6 windows, max 384 px edge, max 96 KiB JPEG by default). Never captures the full desktop, moves your pointer, or takes focus.
- **Privacy & redaction:** Respects Windows capture consent, `WDA_EXCLUDEFROMCAPTURE`, password-manager skips, unreadable-process skips, and vault masking both before and after readback. Window previews are held in memory only—never written to disk and never printed to logs.
- **Untrusted screen data:** Window titles and text inside thumbnails are fenced as untrusted data. The model must return strict JSON selecting a sent candidate ID or abstaining; Pip re-checks the live HWND, process start time, app executable, capture affinity, and display scope before binding.
- **Configured provider only:** Reuses Pip's configured vision provider (e.g. OpenRouter `deepseek/deepseek-v4.1-flash-1214:floor` or Gemini) and never silently retries on another provider. If the provider does not support images, times out, fails, is cancelled, or is uncertain, Pip fails safely and asks for part of the window or tab name.
- **Limitations:** A window preview shows only that window's active tab/page; keep using normal spoken tab names for inactive tabs via UI Automation. If more than 6 eligible windows are open, only the first 6 in z-order are inspected and Pip reports uncertainty if none clearly match.

## Run a workflow in one app

With Chrome selected and a scrollable page open, say “run workflow next two pages”. The example runs two scrolls. If the first scroll reaches a page that does not visibly move, Pip stops. The workflow name may have a different definition under another app's process stem. Pip never switches apps to find a match.

Use up to 64 named workflows per profile with 1–12 single-line steps of at most 500 characters each. Steps are desktop requests and can reach the configured provider. Avoid secrets. The parser rejects client control lines, app switches, nested workflows, memory, reports and T3 handoffs. The same confirmation rules as individual desktop tasks apply.

Workflows require the persistent client. Each step uses the same app binding and must receive fresh evidence for that request. Screen movement can verify scrolling, a read-back can verify typing, and a planner task needs a positive post-action check. Shortcuts that only acknowledge dispatch can leave the first action applied and stop the workflow. Check the app before retrying. Cancelling, sleeping, changing targets or losing the client drops remaining steps. The launcher builds the current Windows client when the profile contains workflows.

## Send a task to T3

1. Configure t3.project and a model available in your T3 installation. Pip looks for the T3 CLI on PATH, in T3CODE_CLI_PATH, or under your home directory in .t3/bin.
2. Say “Hey Nova, send to T3: review the failing checkout test”. Check the project and text in the overlay.
3. Say “confirm handoff” within 20 seconds. “Cancel” discards the preview. A desktop “allow” does not authorize a handoff. Sleep, a target switch or a new desktop confirmation clears it.

Confirmation starts a **new thread** in that project. Only the dictated task goes to standard input. Pip does not attach a screenshot, clipboard, profile or event history. Include the context you want T3 to use. T3 can act in the selected project using its own permissions. CLI acceptance says the request was submitted. Check T3 for the task result.

“Report that” writes a diagnostic bundle under `.scratch/pip-reports/`. This command previously attempted T3 automatically. Sending is now opt-in and uses this checkout, independent of t3.project. Reports omit asleep speech and redact recognized credentials, but can contain recent awake speech, window titles and file paths. Treat bundles as private and review them before sharing.
