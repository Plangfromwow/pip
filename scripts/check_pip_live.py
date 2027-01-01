"""Opt-in Windows check of Pip with silent SAPI speech and a private Win32 fixture.

Requires cached Cargo dependencies, the base.en model and an interactive session.
Only --mic opens the hardware input. Its samples are discarded, never decoded.
"""

import argparse
import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WIN = ROOT / "clients/target-win/release"
VOICE = ROOT / "clients/target-voice/release/freefall-windows-voice.exe"
PHRASES = (
    "Hey Pip, remember my favorite color is green.",
    "Recall my favorite color.",
    "Forget my favorite color.",
    "Run workflow next two pages.",
    "Fill in the name and press the button.",
    "Go to sleep Pip.",
)


def build():
    cargo = ["cargo", "build", "--offline", "--locked", "--release", "--manifest-path"]
    subprocess.run(
        [*cargo, "clients/windows-voice/Cargo.toml", "--target-dir", "clients/target-voice"], cwd=ROOT, check=True
    )
    subprocess.run(
        [
            *cargo,
            "clients/Cargo.toml",
            "--target-dir",
            "clients/target-win",
            "-p",
            "freefall-windows",
            "--bin",
            "freefall-windows",
            "--bin",
            "freefall-fixture",
        ],
        cwd=ROOT,
        check=True,
    )


def check_mic():
    import sounddevice as sd

    active = threading.Event()
    with sd.InputStream(samplerate=16000, channels=1, dtype="float32", blocksize=800, callback=lambda *_: active.set()):
        if not active.wait(3):
            raise RuntimeError("No microphone callback")
    print("PASS microphone opened and delivered buffers (discarded)")


def synthesize(folder):
    # Never select the speaker output, even when synthesis fails.
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            r"""
        $ErrorActionPreference = "Stop"
        Add-Type -AssemblyName System.Speech
        $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000,
          [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
          [System.Speech.AudioFormat.AudioChannel]::Mono)
        $i = 0
        foreach ($phrase in ($env:PIP_TEST_PHRASES | ConvertFrom-Json)) {
            $s = [System.Speech.Synthesis.SpeechSynthesizer]::new()
            try {
                $s.SetOutputToWaveFile((Join-Path $PWD "$i.wav"), $format)
                $s.Speak($phrase)
            } finally { $s.Dispose() }
            $i++
        }
    """,
        ],
        cwd=folder,
        env={**os.environ, "PIP_TEST_PHRASES": json.dumps(PHRASES)},
        check=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def listen(folder):
    """Run the normal listener in the Rust voice child's Python process."""
    import numpy as np
    import sounddevice as sd
    import whisper_listener as listener

    def attach(event):
        nonlocal stopped
        stopped = event

    stopped = None
    decoded = threading.Event()
    emit = listener.emit

    def observe(line):
        emit(line)
        if line.startswith("HEARD "):
            decoded.set()
        elif line.startswith("ERROR ") and stopped is not None:
            stopped.set()

    @contextmanager
    def stream(*, samplerate, channels, blocksize, dtype, callback):
        def feed():
            try:
                for i in range(len(PHRASES)):
                    with wave.open(str(folder / f"{i}.wav"), "rb") as f:
                        if (f.getframerate(), f.getnchannels(), f.getsampwidth()) != (samplerate, channels, 2):
                            raise ValueError("Unexpected SAPI audio format")
                        samples = np.frombuffer(f.readframes(f.getnframes()), "<i2").astype(dtype) / 32768
                    samples = np.pad(samples, (samplerate // 4, samplerate))
                    decoded.clear()
                    for offset in range(0, len(samples), blocksize):
                        chunk = samples[offset : offset + blocksize, None]
                        callback(chunk, len(chunk), None, None)
                        # Preserve the live wake/sleep debounce and VAD timing.
                        time.sleep(len(chunk) / samplerate)
                    if not decoded.wait(15):
                        raise TimeoutError(f"Missing transcript for phrase {i + 1}")
            finally:
                stopped.set()

        worker = threading.Thread(target=feed, daemon=True)
        worker.start()
        yield

    # The fixed input ends after the final transcription instead of waiting for stdin.
    with (
        patch.object(sd, "InputStream", stream),
        patch.object(listener, "emit", observe),
        patch.object(listener, "_start_stdin_watcher", attach),
    ):
        return listener.main()


def speech_events(folder, env):
    synthesize(folder)
    shim = folder / "listener.py"
    shim.write_text(
        "from pathlib import Path\nfrom check_pip_live import listen\n"
        "raise SystemExit(listen(Path(__file__).parent))\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [VOICE, "--live", "--emit-overlay", "--use-dictation"],
        cwd=ROOT,
        env={
            **env,
            "FREEFALL_VOICE_LISTENER": str(shim),
            "FREEFALL_WHISPER_MODEL": "base.en",
            "FREEFALL_PIP_NAME": "pip",
            "HF_HUB_OFFLINE": "1",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("STATE ")]
    if result.returncode:
        raise RuntimeError(result.stderr[-1000:])
    heard = [line.removeprefix("STATE heard ") for line in lines if line.startswith("STATE heard ")]

    def words(items):
        return [re.findall(r"\w+", text.lower()) for text in items]

    # Never forward arbitrary recognizer output into a live desktop session.
    if (
        words(heard) != words(PHRASES)
        or not {"STATE listening", "STATE awake"}.issubset(lines)
        or lines[-1] != "STATE asleep"
    ):
        raise RuntimeError(f"Unexpected synthetic voice sequence: {lines}")
    print("PASS local Whisper and native wake/sleep on synthetic speech")
    return lines


@contextmanager
def child(args, env):
    proc = subprocess.Popen(
        args,
        cwd=ROOT,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    output = queue.Queue()

    def read():
        for line in proc.stdout:
            output.put(line.rstrip())
        output.put(None)

    threading.Thread(target=read, daemon=True).start()
    try:
        yield proc, output
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except (BrokenPipeError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        proc.stdout.close()


def expect(output, prefix, timeout=20):
    deadline = time.monotonic() + timeout
    last = []
    while True:
        try:
            line = output.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            break
        if line.startswith(prefix):
            return line
        last.append(line)
        if line in {"STATE heard failed", "STATE awake unverified", "STATE awake done"}:
            break
    raise RuntimeError(f"Expected {prefix}, saw {last[-5:]}")


def desktop(folder, env, lines):
    # Unique process stem prevents binding to any pre-existing instance.
    name = "piptest" + uuid.uuid4().hex[:12]
    exe = folder / f"{name}.exe"
    shutil.copyfile(WIN / "freefall-fixture.exe", exe)
    memory = folder / "memory.json"
    profile = folder / "test.toml"
    profile.write_text(
        f'app = "{name}"\n[memory]\nenabled = true\npath = {json.dumps(str(memory))}\n'
        f'[workflows.{name}]\n"next two pages" = ["scroll down", "scroll down"]\n',
        encoding="utf-8",
    )
    # The fixture's public field and button are UI Automation elements 1 and 3.
    # Instant scrolls bypass this planner. The name must reach the app on press.
    script = folder / "planner.txt"
    script.write_text('type #1 "test name"\npress #3\ndone "typed and pressed"\n', encoding="utf-8")
    env = {**env, "HOME": str(folder), "USERPROFILE": str(folder), "FREEFALL_FAKE_SCRIPT_FILE": str(script)}
    server = [
        sys.executable,
        "clients/scripts/fake_brain.py",
        "--provider",
        "fake:scripted",
        "--data-dir",
        folder / "data",
    ]
    foreground = ctypes.windll.user32.GetForegroundWindow
    foreground.restype = ctypes.c_void_p
    before = foreground()
    with child(server, env) as (_, brain), child([exe, "--pages"], env) as (fixture, pages):
        port = str(int(expect(brain, "PORT ").split()[1]))
        expect(pages, f"ready pid={fixture.pid}")
        if foreground() != before:
            raise RuntimeError("Foreground changed at fixture startup")
        cmd = [
            sys.executable,
            "voice_to_brain.py",
            "--no-voice",
            "--emit-overlay",
            "--profile",
            profile,
            "--client-exe",
            WIN / "freefall-windows.exe",
            "--port",
            port,
            "--mode",
            "background",
        ]
        with child(cmd, env) as (bridge, replies):

            def send(line):
                bridge.stdin.write(line + "\n")
                bridge.stdin.flush()

            n = 0
            for line in lines:
                send(line)
                if not line.startswith("STATE heard "):
                    continue
                n += 1
                if n <= 3:
                    reply = expect(replies, "BUBBLE ")
                    expected = ("BUBBLE Remembered.", "BUBBLE green", "BUBBLE Forgotten.")[n - 1]
                    stored = json.loads(memory.read_text(encoding="utf-8"))["memories"]
                    if reply != expected or stored != ({} if n == 3 else {"my favorite color": "green"}):
                        raise RuntimeError(f"Memory mismatch at {n}: {reply}, {stored}")
                    if n == 3:
                        print("PASS remember, recall and forget in temporary memory")
                if n == 4:
                    expect(replies, "STATE awake done")
                    if [pages.get(timeout=3) for _ in range(2)] != ["page=1", "page=2"]:
                        raise RuntimeError("Expected exactly two downward scrolls")
                    print("PASS two verified background scrolls")
                    send(line)
                    expect(replies, "BUBBLE Workflow stopped. Step 1 ")
                    expect(replies, "STATE heard failed")
                    if pages.get(timeout=3) != "page=2":
                        raise RuntimeError("Expected a blocked scroll at the end")
                    print("PASS workflow stopped at the end of the page")
                if n == 5:
                    expect(replies, "STATE awake done")
                    if pages.get(timeout=3) != "pressed name=test name":
                        raise RuntimeError("Unexpected input or missing text on button press")
                    print("PASS fixture confirmed typing and button press")
            expect(replies, "STATE asleep")
            send("QUIT")
            if bridge.wait(timeout=10) != 0 or not pages.empty() or foreground() != before:
                raise RuntimeError("Unexpected input, bridge failure or changed foreground")
            print("PASS no extra input, foreground preserved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mic", action="store_true", help="also check the default input without storing audio")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Requires Windows and an interactive desktop")
    build()
    if args.mic:
        check_mic()
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "FREEFALL_")) and not k.endswith("_API_KEY")
    }
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / d) for d in ("src", "scripts", "clients/windows-voice"))
    with tempfile.TemporaryDirectory(prefix="pip-live-") as temp:
        folder = Path(temp)
        desktop(folder, env, speech_events(folder, env))


if __name__ == "__main__":
    main()
