#!/usr/bin/env python3
"""Stream microphone audio into freefall-windows --stdin for Live mode.

Protocol with ``freefall-windows --stdin`` (one line each, flushed):

- stdin:  ``LIVE_START <provider> [speak]``, ``AUDIO <base64>``, ``LIVE_STOP``, ``QUIT``
- stdout: ``READY``, ``LIVE_STATE``, ``LIVE_TRANSCRIPT``, ``LIVE_ACTIVITY``,
  ``OVERLAY_*``, ``say: <text>``

Audio chunks are raw PCM16LE mono at 24000 Hz (100 ms = 2400 samples = 4800 bytes).
The microphone is opened lazily, only in the live runner, so ``--dry-run`` and
the pure helper functions work offline and headless without an audio device.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TextIO

_REPO_ROOT = Path(__file__).resolve().parent
_RELEASE_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "release" / "freefall-windows.exe"
_DEBUG_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "debug" / "freefall-windows.exe"
DEFAULT_CLIENT_EXE = _RELEASE_CLIENT_EXE if _RELEASE_CLIENT_EXE.is_file() else _DEBUG_CLIENT_EXE
DEFAULT_APP = "chrome"
DEFAULT_PORT = 8765
DEFAULT_REPAINT_MS = 500
DEFAULT_MAX_EDGE = 1280
DEFAULT_MODE = "background"
DEFAULT_LIVE_PROVIDER = "gemini-duplex:gemini-live-duplex-1"

LIVE_SAMPLE_RATE = 24000
LIVE_CHANNELS = 1
LIVE_BLOCKSIZE = 2400
LIVE_CHUNK_BYTES = LIVE_BLOCKSIZE * 2

_LIVE_SUMMARY_MARKER = "live summary: "

_OVERLAY_PREFIXES = (
    ("OVERLAY_POINTER ", "POINTER "),
    ("OVERLAY_CLICK ", "CLICK "),
    ("OVERLAY_SAY ", "SAY "),
    ("OVERLAY_MONITOR ", "MONITOR "),
    ("OVERLAY_DRAW ", "DRAW "),
    ("OVERLAY_SHOW ", "SHOW "),
    ("OVERLAY_CONFIRM ", "CONFIRM "),
    ("OVERLAY_USAGE ", "USAGE "),
)


def encode_audio_chunk(pcm_bytes: bytes) -> str:
    """Return the ``AUDIO <base64>`` stdin line for one raw PCM16LE chunk."""
    return "AUDIO " + base64.b64encode(bytes(pcm_bytes)).decode("ascii")


def parse_live_summary(log_text: str) -> dict[str, Any] | None:
    """Extract the last ``live summary: {json}`` object from brain log text."""
    summary: dict[str, Any] | None = None
    for line in (log_text or "").splitlines():
        idx = line.find(_LIVE_SUMMARY_MARKER)
        if idx < 0:
            continue
        payload = line[idx + len(_LIVE_SUMMARY_MARKER) :].strip()
        try:
            parsed = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            summary = parsed
    return summary


def format_live_summary(summary: Mapping[str, Any]) -> str:
    """Format a live summary JSON object as a clear cost report."""
    usage = summary.get("usage")
    if not isinstance(usage, Mapping):
        usage = {}
    usage_keys = ("in_text", "in_audio", "in_image", "out_text", "out_audio")
    usage_text = " ".join(f"{key}={usage.get(key, 0)}" for key in usage_keys)
    try:
        cost = float(summary.get("cost_usd", 0.0))
    except (TypeError, ValueError):
        cost = 0.0
    lines = [
        "Live cost summary:",
        f"  provider: {summary.get('provider', 'unknown')}",
        f"  audio_s: {summary.get('audio_s', 0)}",
        f"  frames_sent: {summary.get('frames_sent', 0)}",
        f"  tool_calls: {summary.get('tool_calls', 0)}",
        f"  usage: {usage_text}",
        f"  cost_usd: ${cost:.5f}",
    ]
    return "\n".join(lines)


def translate_overlay_line(line: str) -> str | None:
    """Translate a client OVERLAY_* line into a freefall-overlay-live verb."""
    line = line.rstrip("\r\n")
    if line == "OVERLAY_DRAW_CLEAR":
        return "DRAW_CLEAR"
    if line == "OVERLAY_CONFIRM_CLEAR":
        return "CONFIRM_CLEAR"
    if line.startswith("OVERLAY_CONFIRM_CLEAR "):
        payload = line[len("OVERLAY_CONFIRM_CLEAR ") :].strip()
        return f"CONFIRM_CLEAR {payload}" if payload else "CONFIRM_CLEAR"
    for src_prefix, dst_prefix in _OVERLAY_PREFIXES:
        if line.startswith(src_prefix):
            payload = line[len(src_prefix) :].strip()
            if payload:
                return f"{dst_prefix}{payload}"
            return None
    return None


def build_live_start_line(provider: str, *, speak: bool = True) -> str:
    """Return ``LIVE_START <provider>`` plus `` speak`` when audio output is requested."""
    line = f"LIVE_START {provider}"
    if speak:
        line += " speak"
    return line


def build_client_command(
    client_exe: Path | str,
    *,
    port: int = DEFAULT_PORT,
    app: str | None = None,
    auto_approve: bool = False,
    repaint_ms: int = DEFAULT_REPAINT_MS,
    max_edge: int | None = DEFAULT_MAX_EDGE,
    mode: str = DEFAULT_MODE,
    display: int | None = None,
    window: str | None = None,
    seconds: int = 120,
) -> list[str]:
    """Build the persistent warm ``freefall-windows --stdin`` invocation.

    When ``app`` is None/empty (or ``"auto"``/``"screen"``), omits ``--private``
    so capture starts on the primary monitor only (single-monitor targeted capture)
    and can auto-switch monitors via ``FIND_WINDOW <query>``.
    """
    private_app = (
        app.strip()
        if app and app.strip().lower() not in ("auto", "screen", "all")
        else None
    )
    # freefall-windows rejects `--mode background` without `--private APP`;
    # fall back to `guide` for full-screen auto-window mode unless `drive` was requested.
    effective_mode = "guide" if (mode == "background" and private_app is None) else mode
    cmd = [
        str(client_exe),
        "--brain",
        f"ws://127.0.0.1:{port}/v1/session",
        "--mode",
        effective_mode,
    ]
    if private_app is not None:
        cmd.extend(["--private", private_app])
    cmd.extend([
        "--stdin",
        "--seconds",
        str(seconds),
        "--repaint-ms",
        str(repaint_ms),
        "--yes",
    ])
    if display is not None:
        cmd.extend(["--display", str(display)])
    if window is not None and private_app is not None:
        cmd.extend(["--window", window])
    if max_edge is not None:
        cmd.extend(["--max-edge", str(max_edge)])
    if auto_approve:
        cmd.append("--auto-approve")
    return cmd


def _open_microphone(on_chunk: Callable[[bytes], None]) -> Any:
    """Open the default microphone as raw PCM16LE mono at 24 kHz (lazy import)."""
    import sounddevice as sd

    def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
        try:
            on_chunk(bytes(indata))
        except Exception:
            pass

    stream = sd.RawInputStream(
        samplerate=LIVE_SAMPLE_RATE,
        channels=LIVE_CHANNELS,
        dtype="int16",
        blocksize=LIVE_BLOCKSIZE,
        callback=callback,
    )
    stream.start()
    return stream


class _SpeakerStream:
    """Thread-safe 24 kHz PCM16LE mono speaker output with instant barge-in flush."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
        self._closed = False
        self._lock = threading.Lock()
        self._worker = threading.Thread(target=self._run, name="pip-live-speaker", daemon=True)
        self._worker.start()

    def write(self, pcm: bytes) -> None:
        if not pcm or self._closed:
            return
        try:
            self._queue.put_nowait(bytes(pcm))
        except queue.Full:
            pass

    def flush(self) -> None:
        with self._lock:
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

    def _run(self) -> None:
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            try:
                self._stream.write(chunk)
            except Exception:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.flush()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        for method in ("stop", "close"):
            try:
                getattr(self._stream, method)()
            except Exception:
                pass


def _open_speaker() -> _SpeakerStream:
    """Open the default speaker as raw PCM16LE mono at 24 kHz (lazy import)."""
    import sounddevice as sd

    stream = sd.RawOutputStream(
        samplerate=LIVE_SAMPLE_RATE,
        channels=LIVE_CHANNELS,
        dtype="int16",
    )
    stream.start()
    return _SpeakerStream(stream)


_WAKE_RE = re.compile(
    r"^\s*(?:hey|hi|ok|okay|yo|wake\s+up)\s+pip\b",
    re.IGNORECASE,
)
_SLEEP_RE = re.compile(
    r"^\s*(?:sleep|go\s+to\s+sleep)\s+pip\b|^\s*pip[\s,]+(?:go\s+to\s+)?sleep\b",
    re.IGNORECASE,
)


_FIND_TARGET_RE = re.compile(
    r"\b(?:find|look\s+at|switch\s+to|go\s+to|focus|check|open|in|on)\s+(?:the\s+|my\s+)?([a-z0-9][a-z0-9 ._+-]{1,32}?)(?:[.,?!]|$|\s+(?:tab|window|app|screen|monitor|please|for\s+me|right\s+now))",
    re.IGNORECASE,
)
_KNOWN_WINDOW_HINTS = (
    "excalidraw",
    "t3 code",
    "visual studio",
    "ai studio",
    "brave",
    "chrome",
    "firefox",
    "edge",
    "discord",
    "spotify",
    "vscode",
    "notepad",
    "terminal",
    "powershell",
    "explorer",
    "slack",
    "steam",
    "obsidian",
    "notion",
    "figma",
    "youtube",
    "paint",
    "t3",
)


def extract_window_query(text: str) -> str | None:
    """Best-effort window/app hint from a spoken user transcript."""
    low = (text or "").lower()
    if not low:
        return None
    for hint in _KNOWN_WINDOW_HINTS:
        if len(hint) <= 3:
            if re.search(rf"\b{re.escape(hint)}\b", low):
                return hint
        elif hint in low:
            return hint
    match = _FIND_TARGET_RE.search(text)
    if match:
        candidate = match.group(1).strip()
        if candidate.lower() not in ("it", "that", "this", "there", "here", "screen", "monitor", "pip"):
            return candidate
    return None


def is_wake_phrase(text: str) -> bool:
    """Return True if a transcript wakes Pip."""
    return bool(_WAKE_RE.search(text or ""))


def is_sleep_phrase(text: str) -> bool:
    """Return True if a transcript puts Pip back to sleep."""
    return bool(_SLEEP_RE.search(text or ""))


class LiveRunner:
    """Drive one ``freefall-windows --stdin`` process in Live mode."""

    def __init__(
        self,
        *,
        cmd: list[str],
        live_provider: str = DEFAULT_LIVE_PROVIDER,
        speak: bool = True,
        wake_gated: bool = False,
        emit_overlay: bool = False,
        no_voice: bool = False,
        out: TextIO | None = None,
        err: TextIO | None = None,
        stdin: Iterable[str] | None = None,
        env: Mapping[str, str] | None = None,
        popen: Callable[..., Any] | None = None,
        open_mic: Callable[[Callable[[bytes], None]], Any] | None = None,
        open_speaker: Callable[[], Any] | None = None,
        ready_timeout_s: float = 15.0,
        stop_wait_s: float = 3.0,
        idle_sleep_s: float = 60.0,
    ) -> None:
        self._cmd = cmd
        self.live_provider = live_provider
        self.speak = speak
        self.wake_gated = wake_gated
        self.emit_overlay = emit_overlay
        self.no_voice = no_voice
        self._out = sys.stdout if out is None else out
        self._err = sys.stderr if err is None else err
        self._stdin = stdin
        self._env = env
        self._popen = popen or subprocess.Popen
        self._open_mic = open_mic or _open_microphone
        self._open_speaker = open_speaker or _open_speaker
        self._ready_timeout_s = ready_timeout_s
        self._stop_wait_s = stop_wait_s
        self._idle_sleep_s = max(0.0, float(idle_sleep_s))
        self._last_activity_at = time.monotonic()

        self._proc: Any = None
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stdin_lock = threading.Lock()
        self._ready_event = threading.Event()
        self._live_off_event = threading.Event()
        self._stop_event = threading.Event()
        self._stopping = False
        self._stopping_live = False
        self._started_live = False
        self._live_on = False
        self._awake = not wake_gated
        self._live_start_failed = False
        self._overlay_say_seen = False
        self._native_voice_seen = False
        self._mic: Any = None
        self._speaker: Any = None
        self._mic_failed = False
        self._voice: Any = None

    # --------------------------------------------------------------- logging
    def _log(self, msg: str) -> None:
        self._err.write(msg + "\n")
        self._err.flush()

    # ------------------------------------------------------------ process io
    def _proc_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _write(self, line: str) -> bool:
        with self._stdin_lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return False
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                return False
            try:
                stdin.write(line + "\n")
                stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def _read_stdout(self) -> None:
        proc = self._proc
        stdout = getattr(proc, "stdout", None) if proc is not None else None
        if stdout is None:
            self._queue.put(None)
            return
        try:
            for raw in stdout:
                self._queue.put(raw)
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def _emit_overlay(self, line: str) -> None:
        if self.emit_overlay:
            self._out.write(line + "\n")
            self._out.flush()

    def _begin_live_session(self) -> None:
        if self._started_live or self._stopping or not self._ready_event.is_set():
            return
        self._started_live = True
        self._stopping_live = False
        self._live_off_event.clear()
        self._overlay_say_seen = False
        self._native_voice_seen = False
        self._last_activity_at = time.monotonic()
        self._log(f"[live] starting stream ({self.live_provider}, speak={self.speak})")
        if self.wake_gated:
            self._emit_overlay("STATE awake")
        self._write(build_live_start_line(self.live_provider, speak=self.speak))
        if self.speak:
            self._ensure_speaker()
        self._start_mic()

    def _end_live_session(self, *, wait: bool = True) -> None:
        self._stop_mic()
        self._flush_speaker()
        was_live = self._started_live
        self._started_live = False
        self._live_on = False
        if was_live and self._proc_alive():
            self._stopping_live = True
            self._write("LIVE_STOP")
            if wait:
                self._pump_until(
                    lambda: self._live_off_event.is_set() or not self._proc_alive(),
                    self._stop_wait_s,
                )
            self._stopping_live = False
            self._report_cost()
        if self.wake_gated and not self._stopping:
            self._emit_overlay("STATE asleep")
            self._log("[live] asleep (0 Gemini Live tokens while asleep)")

    def _watch_stdin(self) -> None:
        try:
            for raw in self._stdin or ():
                line = raw.strip()
                if not line:
                    continue
                low = line.lower()
                if low in ("quit", "exit"):
                    self._stop_event.set()
                    return
                if not self.wake_gated:
                    continue
                if low == "state awake":
                    self._queue.put("__WAKE__")
                elif low == "state asleep":
                    self._queue.put("__SLEEP__")
                elif low.startswith("state heard "):
                    spoken = line[len("state heard ") :].strip()
                    if is_sleep_phrase(spoken):
                        self._queue.put("__SLEEP__")
                    elif is_wake_phrase(spoken):
                        self._queue.put("__WAKE__")
                elif line.upper().startswith("HEARD "):
                    spoken = line[6:].strip()
                    if is_sleep_phrase(spoken):
                        self._queue.put("__SLEEP__")
                    elif is_wake_phrase(spoken):
                        self._queue.put("__WAKE__")
        except Exception:
            pass
        # EOF on the control stream also ends the session gracefully.
        self._stop_event.set()

    # -------------------------------------------------------------- handlers
    def _handle_line(self, raw: str) -> None:
        line = raw.rstrip("\r\n")
        if not line:
            return
        if line == "__WAKE__":
            self._awake = True
            self._begin_live_session()
            return
        if line == "__SLEEP__":
            self._awake = False
            self._end_live_session(wait=True)
            return
        if line == "READY":
            self._log("[live] client ready")
            self._ready_event.set()
            if self._awake:
                self._begin_live_session()
            else:
                self._log("[live] asleep — waiting for wake word ('wake up pip' / 'hey pip', 0 tokens)")
                self._emit_overlay("STATE asleep")
            return
        if line.startswith("VOICE_OUT "):
            self._last_activity_at = time.monotonic()
            if self.speak and not self._stopping:
                try:
                    pcm = base64.b64decode(line[len("VOICE_OUT ") :].strip())
                except (ValueError, TypeError):
                    pcm = b""
                if pcm:
                    self._native_voice_seen = True
                    speaker = self._ensure_speaker()
                    if speaker is not None:
                        speaker.write(pcm)
            return
        if line.startswith("LIVE_STATE "):
            self._handle_live_state(line)
            return
        if line.startswith("LIVE_TRANSCRIPT "):
            self._last_activity_at = time.monotonic()
            self._handle_transcript(line)
            return
        if line.startswith("LIVE_ACTIVITY "):
            self._last_activity_at = time.monotonic()
            rest = line[len("LIVE_ACTIVITY ") :]
            self._log(f"[live] activity: {rest}")
            if rest.startswith("agent ") and "interrupted=true" in rest:
                self._flush_speaker()
            elif self.emit_overlay and self._live_on and rest.startswith("user "):
                if "active=true" in rest:
                    self._emit_overlay("STATE listening")
                elif "active=false" in rest:
                    self._emit_overlay("STATE awake")
            return
        if line.startswith("OVERLAY_"):
            self._last_activity_at = time.monotonic()
            if line.startswith("OVERLAY_SAY "):
                self._overlay_say_seen = True
            if self.emit_overlay:
                translated = translate_overlay_line(line)
                if translated is not None:
                    self._out.write(translated + "\n")
                    self._out.flush()
                else:
                    self._log(f"[live] {line}")
            else:
                self._log(f"[live] {line}")
            return
        if line.startswith("say:"):
            self._last_activity_at = time.monotonic()
            text = line[4:].strip()
            self._log(line)
            if (
                text
                and not self.no_voice
                and not self._overlay_say_seen
                and not self._native_voice_seen
                and not self._stopping
            ):
                self._speak(text)
            return
        self._log(f"[live] {line}")

    def _handle_live_state(self, line: str) -> None:
        rest = line[len("LIVE_STATE ") :]
        on_match = re.search(r"(?:^|\s)on=(true|false)(?:\s|$)", rest)
        provider_match = re.search(r"(?:^|\s)provider=(\S+)", rest)
        error_match = re.search(r"(?:^|\s)error=(.*)$", rest)
        on = None if on_match is None else on_match.group(1) == "true"
        provider = provider_match.group(1) if provider_match else ""
        error = error_match.group(1).strip() if error_match else ""
        detail = f"on={str(on).lower()}" if on is not None else rest
        if provider:
            detail += f" provider={provider}"
        if error:
            detail += f" error={error}"
        self._log(f"[live] state: {detail}")
        if on is True:
            self._live_on = True
            self._live_off_event.clear()
        elif on is False:
            self._live_off_event.set()
            if not self._stopping and not self._stopping_live:
                if not self._live_on:
                    self._live_start_failed = True
                if not self.wake_gated:
                    self._stop_event.set()
                else:
                    was_started = self._started_live
                    self._stop_mic()
                    self._flush_speaker()
                    self._started_live = False
                    self._live_on = False
                    if was_started:
                        self._report_cost()
                        self._emit_overlay("STATE asleep")

    def _handle_transcript(self, line: str) -> None:
        rest = line[len("LIVE_TRANSCRIPT ") :]
        parts = rest.split(" ", 2)
        if len(parts) == 3:
            role, kind, text = parts
            label = "final" if kind == "final" else kind
            self._log(f"[live] {role} ({label}): {text}")
            if role == "user" and kind == "final" and self._started_live:
                if self.wake_gated and is_sleep_phrase(text):
                    self._awake = False
                    self._end_live_session(wait=True)
                    return
                query = extract_window_query(text)
                # Full-screen Drive resolves the destination in the brain. FIND_WINDOW
                # would race it and prefer a duplicate on the primary monitor.
                full_drive = "--private" not in self._cmd and "--mode" in self._cmd and (
                    self._cmd[self._cmd.index("--mode") + 1] == "drive"
                )
                if query and not full_drive:
                    self._write(f"FIND_WINDOW {query}")
            elif role == "agent" and kind == "final" and self.emit_overlay and text.strip():
                self._emit_overlay(f"SAY {text.strip()}")
        else:
            self._log(f"[live] {line}")

    # ------------------------------------------------------------- mic/voice
    def _start_mic(self) -> None:
        try:
            self._mic = self._open_mic(self._on_audio)
        except Exception as exc:
            self._mic_failed = True
            self._log(f"[live] microphone unavailable: {exc}")
            self._stop_event.set()

    def _stop_mic(self) -> None:
        mic = self._mic
        self._mic = None
        if mic is None:
            return
        for method in ("stop", "close"):
            try:
                getattr(mic, method)()
            except Exception:
                pass

    def _ensure_speaker(self) -> Any:
        if self._speaker is None and self.speak:
            try:
                self._speaker = self._open_speaker()
            except Exception as exc:
                self._log(f"[live] speaker unavailable: {exc}")
                self._speaker = False
        return self._speaker if self._speaker else None

    def _flush_speaker(self) -> None:
        speaker = self._speaker
        if speaker and hasattr(speaker, "flush"):
            try:
                speaker.flush()
            except Exception:
                pass

    def _close_speaker(self) -> None:
        speaker = self._speaker
        self._speaker = None
        if speaker and hasattr(speaker, "close"):
            try:
                speaker.close()
            except Exception:
                pass

    def _on_audio(self, pcm: bytes) -> None:
        if self._stopping or self._stop_event.is_set() or not self._started_live or not pcm:
            return
        self._write(encode_audio_chunk(pcm))

    def _speak(self, text: str) -> None:
        if self._voice is None:
            try:
                from pip_voice import PipVoice

                self._voice = PipVoice(
                    backend=os.environ.get("PIP_TTS_BACKEND") or None,
                    voice_id=os.environ.get("FREEFALL_PIP_VOICE") or None,
                    on_error=self._log,
                )
            except Exception as exc:
                self._log(f"[live] voice unavailable: {exc}")
                self.no_voice = True
                return
        try:
            self._voice.speak(text, interrupt=True)
        except Exception as exc:
            self._log(f"[live] voice error: {exc}")

    def _close_voice(self) -> None:
        voice = self._voice
        self._voice = None
        if voice is None:
            return
        try:
            voice.stop()
        except Exception:
            pass
        try:
            voice.close()
        except Exception:
            pass

    # --------------------------------------------------------------- shutdown
    def _pump_until(self, predicate: Callable[[], bool], timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if predicate():
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return predicate()
            try:
                line = self._queue.get(timeout=min(0.05, left))
            except queue.Empty:
                continue
            if line is None:
                return predicate()
            self._handle_line(line)

    def _report_cost(self) -> None:
        env = self._env if self._env is not None else os.environ
        log_path = env.get("FREEFALL_BRAIN_LOG")
        if not log_path:
            self._log("[live] cost summary unavailable: FREEFALL_BRAIN_LOG is not set")
            return
        try:
            text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._log(f"[live] cost summary unavailable: cannot read {log_path}: {exc}")
            return
        summary = parse_live_summary(text)
        if summary is None:
            self._log(f"[live] cost summary unavailable: no 'live summary' line in {log_path}")
            return
        self._log(format_live_summary(summary))

    def _shutdown(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._stop_mic()
        proc = self._proc
        if self._started_live and self._proc_alive():
            self._write("LIVE_STOP")
            self._pump_until(
                lambda: self._live_off_event.is_set() or not self._proc_alive(),
                self._stop_wait_s,
            )
            self._report_cost()
        if self._proc_alive():
            self._write("QUIT")
        if proc is not None:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and self._proc_alive():
                self._pump_until(
                    lambda: not self._proc_alive(),
                    min(0.1, max(0.0, deadline - time.monotonic())),
                )
        if not self._started_live and not self.wake_gated:
            # Non-wake callers still expect the summary even if live already stopped.
            pass
        if proc is not None:
            if self._proc_alive():
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                stdin = getattr(proc, "stdin", None)
                if stdin is not None:
                    stdin.close()
            except Exception:
                pass
            try:
                stdout = getattr(proc, "stdout", None)
                if stdout is not None:
                    stdout.close()
            except Exception:
                pass
        self._close_speaker()
        self._close_voice()

    # ------------------------------------------------------------------- run
    def run(self) -> int:
        try:
            self._proc = self._popen(
                self._cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            self._log(f"[live] failed to start client: {exc}")
            return 1
        threading.Thread(target=self._read_stdout, name="pip-live-stdout", daemon=True).start()
        if self._stdin is not None:
            threading.Thread(target=self._watch_stdin, name="pip-live-stdin", daemon=True).start()

        exit_code = 0
        try:
            deadline = time.monotonic() + self._ready_timeout_s
            while not self._stop_event.is_set():
                if not self._ready_event.is_set() and time.monotonic() >= deadline:
                    self._log("[live] timed out waiting for client READY")
                    exit_code = 1
                    break
                try:
                    line = self._queue.get(timeout=0.1)
                except queue.Empty:
                    if (
                        self.wake_gated
                        and self._started_live
                        and self._live_on
                        and self._idle_sleep_s > 0.0
                        and (time.monotonic() - self._last_activity_at) >= self._idle_sleep_s
                    ):
                        self._log(
                            f"[live] idle for {self._idle_sleep_s:.0f}s — auto-sleeping (0 tokens; say 'hey pip' to wake)"
                        )
                        self._awake = False
                        self._end_live_session(wait=True)
                    if self._proc.poll() is not None and self._queue.empty():
                        if not self._ready_event.is_set():
                            self._log("[live] client exited before READY")
                            exit_code = 1
                        break
                    continue
                if line is None:
                    if not self._ready_event.is_set():
                        self._log("[live] client exited before READY")
                        exit_code = 1
                    break
                self._handle_line(line)
                if self._live_start_failed:
                    exit_code = 1
                    break
        except KeyboardInterrupt:
            self._log("[live] interrupted")
        finally:
            self._shutdown()
        if self._mic_failed:
            exit_code = 1
        return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stream microphone audio into freefall-windows --stdin for Live mode.",
    )
    parser.add_argument("--app", default=None, help="Optional app name for --private (omit to start on the primary monitor and auto-find windows across screens)")
    parser.add_argument("--window", default=None, help="Bind only the single window whose title contains this text")
    parser.add_argument("--display", type=int, default=None, help="Pin screen capture to Windows display number N")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Local Freefall brain WebSocket port (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--client-exe",
        type=Path,
        default=DEFAULT_CLIENT_EXE,
        help=f"Path to freefall-windows.exe (default: {DEFAULT_CLIENT_EXE})",
    )
    parser.add_argument("--repaint-ms", type=int, default=DEFAULT_REPAINT_MS, help=f"Post-action capture delay in ms (default: {DEFAULT_REPAINT_MS})")
    parser.add_argument("--max-edge", type=int, default=DEFAULT_MAX_EDGE, help=f"Max encoded frame edge in px (default: {DEFAULT_MAX_EDGE})")
    parser.add_argument(
        "--mode",
        choices=("background", "drive", "guide", "dry-run"),
        default=DEFAULT_MODE,
        help=f"Client input mode (default: {DEFAULT_MODE}; full-screen mode without --app uses guide unless drive is set)",
    )
    parser.add_argument(
        "--live-provider",
        default=DEFAULT_LIVE_PROVIDER,
        help=f"Live provider spec sent with LIVE_START (default: {DEFAULT_LIVE_PROVIDER})",
    )
    parser.add_argument("--auto-approve", action="store_true", help="Forward --auto-approve to freefall-windows.exe")
    parser.add_argument("--no-voice", action="store_true", help="Disable TTS voice output (and audio output request)")
    parser.add_argument(
        "--wake",
        action="store_true",
        help="Start asleep (0 tokens) and only send LIVE_START when woken via STATE awake / 'wake up pip' / 'hey pip'",
    )
    parser.add_argument(
        "--idle-sleep-s",
        type=float,
        default=60.0,
        help="Seconds of inactivity before wake-gated Live auto-sleeps back to 0 tokens (0 disables; default: 60)",
    )
    parser.add_argument(
        "--emit-overlay",
        action="store_true",
        help="Forward OVERLAY_* lines to stdout as freefall-overlay-live verbs (logs go to stderr)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the exact freefall-windows command and live provider without opening mic, window or websocket",
    )
    return parser


def _configure_stdio() -> None:
    for stream, kwargs in (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        (sys.stdout, {"encoding": "utf-8", "errors": "replace", "line_buffering": True}),
        (sys.stderr, {"encoding": "utf-8", "errors": "replace", "line_buffering": True}),
    ):
        try:
            stream.reconfigure(**kwargs)
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = build_client_command(
        args.client_exe,
        port=args.port,
        app=args.app,
        auto_approve=args.auto_approve,
        repaint_ms=args.repaint_ms,
        max_edge=args.max_edge,
        mode=args.mode,
        display=args.display,
        window=args.window,
    )
    speak = not args.no_voice
    if args.dry_run:
        print("[dry-run] pip_live: no mic, no window, no websocket")
        print("[dry-run] client command: " + subprocess.list2cmdline(cmd))
        print(f"[dry-run] live provider: {args.live_provider}")
        print(f"[dry-run] live start line: {build_live_start_line(args.live_provider, speak=speak)}")
        log_path = os.environ.get("FREEFALL_BRAIN_LOG")
        if log_path:
            readable = os.access(log_path, os.R_OK) and os.path.isfile(log_path)
            status = "readable" if readable else "set but not readable yet"
            print(f"[dry-run] FREEFALL_BRAIN_LOG: {log_path} ({status})")
        else:
            print("[dry-run] FREEFALL_BRAIN_LOG: not set")
        print("[dry-run] pip_live: OK")
        return 0
    runner = LiveRunner(
        cmd=cmd,
        live_provider=args.live_provider,
        speak=speak,
        wake_gated=args.wake,
        emit_overlay=args.emit_overlay,
        no_voice=args.no_voice,
        idle_sleep_s=args.idle_sleep_s,
        stdin=sys.stdin,
    )
    return runner.run()


if __name__ == "__main__":
    _configure_stdio()
    raise SystemExit(main())
