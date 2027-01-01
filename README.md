<h1 align="center">
  <img src="assets/pip.svg" alt="Pip" width="100%">
</h1>

<p align="center"><strong>A little voice assistant for your Windows desktop.</strong></p>

<p align="center">
  <a href="#try-pip">Try Pip</a> ·
  <a href="docs/pip-profiles.md">Make it yours</a> ·
  <a href="#test-a-change">Run the checks</a> ·
  <a href="FREEFALL.md">Freefall guide</a>
</p>

> **“Hey Pip, run workflow next two pages.”**

Pip scrolls the page, checks that it moved, then scrolls again. If the first scroll does nothing, Pip stops there. You can see what it's doing in a small purple overlay.

Here’s the whole routine.

```toml
[workflows.chrome]
"next two pages" = ["scroll down", "scroll down"]
```

Pip can read the selected window, click controls, type into fields and hand a task to T3 Code. You choose what to call it, how it sounds and which app you mean when you say “my editor.” Those choices live in [your profile](docs/pip-profiles.md), so two people can share the same code and have very different assistants.

This is an independent Windows fork of [Freefall](https://github.com/walidboulanouar/freefall). Pip runs from source.

## Try Pip

Use PowerShell with Git, Python 3.12 or 3.13, current stable Rust with Cargo, and the Visual Studio C++ build tools with a Windows SDK. For spoken replies with the sample Edge voice, put FFmpeg on your PATH. You can also launch with `-NoVoice`.

### 1. Set up the checkout

```powershell
git clone --branch feat/pip https://github.com/Plangfromwow/pip.git
Set-Location pip
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[voice]" faster-whisper numpy edge-tts
```

### 2. Choose a name and an app

The [sample profile](pip.example.toml) answers to **Nova** and starts in Chrome. Change `name` to `"Pip"` to use the name at the top of this page. For Brave, change both `app = "chrome"` and `[workflows.chrome]` to use `brave`.

```powershell
if (-not (Test-Path -LiteralPath .\pip.local.toml)) {
    Copy-Item .\pip.example.toml .\pip.local.toml
}
notepad .\pip.local.toml
```

Save the file, then build and check the launcher. This runs without opening the microphone or controlling your desktop. No model key is needed for this check.

```powershell
.\run-freefall-full.ps1 -PipProfile .\pip.local.toml -Check
```

### 3. Give it a page to scroll

Open a long page in your chosen browser. Keep the page visible and the scroll point clear of other windows. With `OPENROUTER_API_KEY` in your environment or the ignored project `.env` file, Pip uses DeepSeek V4.1 Flash through OpenRouter and prefers the lowest-priced available route. Without that key, the launcher uses Gemini 3.5 Flash-Lite with `GEMINI_API_KEY` from your environment. The first live run downloads the Whisper `base.en` model.

**What leaves your computer?** Pip transcribes your microphone locally. Desktop requests and images of the selected window can go to the configured model provider. The Edge voice sends reply text to an online speech service. Keep credentials out of your profile.

```powershell
.\run-freefall-full.ps1 -PipProfile .\pip.local.toml
```

With the sample profile, say **“Hey Nova, run workflow next two pages.”** Watch the overlay, then say **“Sleep Nova.”** Sleep leaves the microphone listening for the wake phrase. Use **Ctrl+C** in the terminal to exit.

## Make it yours

| Say this with the sample wake name | What happens |
| --- | --- |
| “Hey Nova, switch to work browser.” | The sample alias selects an open Brave window. |
| “Scroll down in AI Studio.” | Pip checks window titles and can find a named inactive browser tab. If it asks which window, say part of the name. |
| “Click the refresh button.” | Pip looks for the control in the selected app. |
| “Remember desk color is sage.” | With [memory enabled](docs/pip-profiles.md#remember-a-personal-preference), Pip saves an explicit note locally. Try “Recall desk color” or “Forget desk color.” |
| “Send to T3, review the failing checkout test.” | With [a T3 project configured](docs/pip-profiles.md#send-a-task-to-t3), Pip previews the project and task. Say “confirm handoff” within 20 seconds to start a new thread. |

**Memory is off by default.** Notes are plaintext and separate from the profile. A T3 handoff sends only the dictated task. Pip leaves the screenshot, clipboard and history out of it. Keep your private copy in the Git-ignored `pip.local.toml` or outside the checkout.

## Test a change

The [Pip evals](evals/pip/README.md) check the actual actions and resulting state. Run the offline checks from the repository root with the Rust dependencies cached.

```powershell
.\scripts\check-pip.ps1 -Native
```

For a [live Windows check](docs/pip-profiles.md#check-voice-and-desktop-input-locally), use `python scripts/check_pip_live.py` with the Whisper model cached. It feeds synthesized speech through Pip and uses a disposable app to verify scrolling, typing and button presses. Add `--mic` to check that the microphone delivers audio buffers. The check discards those samples.

## Built on Freefall

The [Freefall guide](FREEFALL.md) covers the upstream apps, installers, architecture and command line. Use the source setup above for Pip.

Thanks to the Freefall contributors for the desktop and voice foundations. Their copyright and the [MIT license](LICENSE) are preserved here.
