#!/usr/bin/env python3
"""Pipe freefall-windows-voice output into the real Freefall Windows client.

Reads overlay protocol lines on stdin (from
``freefall-windows-voice --live --emit-overlay --use-dictation`` with
``FREEFALL_VOICE_LISTENER=listen_whisper.ps1``).

- While asleep: 0 tokens, no capture session (ignores normal speech until wake).
- On wake (``STATE awake``): pre-starts ONE persistent warm
  ``freefall-windows.exe --stdin`` session in the background so D3D11, WGC,
  UIA, WebSocket, and the brain's warm ``agy`` worker are ready BEFORE the
  first command finishes speaking.
- While awake: each ``STATE heard <text>`` is sent immediately over the warm
  stdin pipe (0 ms process/D3D/WGC/WS startup overhead) and answered with
  ``TASK_OK`` / ``TASK_ERR``.
- On sleep (``STATE asleep``) or ``QUIT``: cleanly closes the persistent
  client so the Windows yellow capture border turns off while idle.

Pass ``--one-shot`` to fall back to spawning a fresh ``freefall-windows.exe``
per command.
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, TextIO

import pip_confirm as pc
import pip_report
import pip_visual_windows as pvw
from pip_memory import MemoryStore, is_memory_command
from pip_profile import PipProfile, load_profile
from pip_voice import PipVoice
from pip_win_actions import (
    ACTIVE_WINDOW_SENTINEL,
    infer_app,
    open_app_windows,
    parse_switch_app,
    resolve_window_routing,
    try_handle_local_command,
)
from pip_workflows import Workflow, lookup_workflow

_REPO_ROOT = Path(__file__).resolve().parent
_RELEASE_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "release" / "freefall-windows.exe"
_DEBUG_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "debug" / "freefall-windows.exe"
DEFAULT_CLIENT_EXE = _RELEASE_CLIENT_EXE if _RELEASE_CLIENT_EXE.is_file() else _DEBUG_CLIENT_EXE
DEFAULT_APP = "chrome"
DEFAULT_PORT = 8765
DEFAULT_REPAINT_MS = 80
DEFAULT_MAX_EDGE = 1280
DEFAULT_MODE = "background"

# Mirrors clients/windows-voice/src/lib.rs.
_WAKE_PHRASES = ("hey pip", "hi pip", "ok pip", "okay pip")
_SLEEP_PHRASES = (
    "go to sleep pip",
    "pip go to sleep",
    "sleep pip",
)
_QUIT_COMMANDS = {"exit", "stop"}
_HANDOFF = re.compile(r"^(?:(?:send|pass)(?:\s+this)?\s+to|ask)\s+t\s*(?:3|three)\b[\s,:;]*(.*)$", re.I)

# Only matches token counts the client prints. The Windows client does not
# print them: the brain sends model.call usage only to clients advertising
# activity.log (the macOS app), so these counts stay 0 unless a future
# client starts emitting them.
_TOKENS_RE = re.compile(r"\b(\d[\d,]*)\s*(?:tok|tokens?)\b", re.IGNORECASE)

_TOKEN_REPORTING_UNAVAILABLE = (
    "0 = unreported: Windows client does not advertise activity.log; "
    "brain omits model.call token events (no token counts on client protocol)"
)

DRY_RUN_SEQUENCE = [
    "STATE asleep",
    "LEVEL 0.04",
    "STATE heard just chatting while asleep",
    "STATE heard hey pip",
    "STATE awake",
    "STATE listening",
    "STATE heard open a new tab and draw a circle around the address bar",
    "STATE heard hey pip click the refresh button",
    "STATE heard go to sleep pip",
    "STATE asleep",
    "STATE heard more background chatter ignored",
    "STATE heard ok pip",
    "STATE awake",
    "STATE heard highlight the search box",
    "STATE heard sleep pip",
    "STATE asleep",
    "QUIT",
]


def normalize_transcript(text: str) -> str:
    """Lowercase, drop apostrophes, turn other punctuation into spaces."""
    out: list[str] = []
    prev_space = True
    for ch in text:
        if ch in ("'", "\u2019"):
            continue
        if ch.isalnum():
            out.append(ch.lower())
            prev_space = False
        elif not prev_space:
            out.append(" ")
            prev_space = True
    if out and out[-1] == " ":
        out.pop()
    return "".join(out)


def _contains_exact_phrase(normalized: str, phrase: str) -> bool:
    if not phrase:
        return False
    if normalized == phrase:
        return True
    start = 0
    while True:
        idx = normalized.find(phrase, start)
        if idx < 0:
            return False
        before_ok = idx == 0 or normalized[idx - 1] == " "
        end = idx + len(phrase)
        after_ok = end == len(normalized) or normalized[end] == " "
        if before_ok and after_ok:
            return True
        start = idx + 1


def _strip_wake_prefix_normalized(normalized: str) -> str | None:
    for wake in _WAKE_PHRASES:
        if normalized == wake:
            return ""
        if normalized.startswith(wake + " "):
            return normalized[len(wake) + 1 :]
    return None


def _addressed_text(text: str, name: str) -> str:
    """Map just the address to the existing control vocabulary, leaving dictation intact."""
    if name == "pip":
        return text
    if re.match(r"^(?:(?:hey|hi|ok|okay)\W+pip\b|pip\W+(?:report|file|log)\b)", text, re.I):
        return ""
    normalized = normalize_transcript(text)
    if any(_contains_exact_phrase(normalized, phrase.replace("pip", name)) for phrase in _SLEEP_PHRASES):
        return "sleep pip"
    text = re.sub(rf"^((?:hey|hi|ok|okay)\W+){re.escape(name)}\b", r"\1pip", text, flags=re.I)
    text = re.sub(rf"^{re.escape(name)}\b(?=\W+(?:go to sleep|report|file|log)\b)", "pip", text, flags=re.I)
    return re.sub(rf"^((?:go to )?sleep|stop)\s+{re.escape(name)}\b", r"\1 pip", text, flags=re.I)


def clean_command_text(text: str) -> str | None:
    """Return the actionable command text, or None if it should be skipped."""
    normalized = normalize_transcript(text)
    if not normalized:
        return None

    if any(_contains_exact_phrase(normalized, phrase) for phrase in _SLEEP_PHRASES):
        return None
    if normalized in _QUIT_COMMANDS:
        return None

    remainder = _strip_wake_prefix_normalized(normalized)
    if remainder is not None:
        if not remainder or remainder in _QUIT_COMMANDS:
            return None
        if any(_contains_exact_phrase(remainder, phrase) for phrase in _SLEEP_PHRASES):
            return None
        # Preserve original casing/punctuation after the two-word wake prefix.
        prefix = re.match(r"^(?:hey|hi|ok|okay)\W+pip\b[\s,:;.!?-]*", text.strip(), re.I)
        if prefix:
            return text.strip()[prefix.end():].strip()
        return remainder

    return text.strip()


_FULLSCREEN_APPS = ("auto", "screen", "all")


_BACKCHANNEL_PHRASES = frozenset({
    "oof",
    "ooh",
    "oooh",
    "nice",
    "very nice",
    "oh nice",
    "cool",
    "oh cool",
    "very cool",
    "whoa",
    "woah",
    "wow",
    "hmm",
    "hm",
    "uh",
    "um",
    "uh huh",
    "mm hm",
    "mhm",
    "mm",
    "ah",
    "oh",
    "huh",
    "yeah",
    "yep",
    "yup",
    "ok",
    "okay",
    "all right",
    "alright",
    "thanks",
    "thank you",
    "haha",
    "hahaha",
    "lol",
    "sweet",
    "sick",
    "neat",
    "awesome",
    "dope",
    "damn",
    "dang",
    "welp",
    "interesting",
    "looking good",
    "looks good",
    "that s cool",
    "thats cool",
    "that s nice",
    "thats nice",
    "oh wow",
    "oh boy",
    "oh man",
    "oh no",
    "not bad",
    "good job",
    "nice one",
    "thank you so much",
})

# Only suppress confirmation-adjacent reactions when no reply/choice is pending.
_CONTEXTUAL_BACKCHANNEL_PHRASES = frozenset({
    "perfect",
    "great",
    "sounds good",
    "got it",
})


def is_backchannel_utterance(text: str, *, pending_reply: bool = False) -> bool:
    """Return True for casual spoken reactions/commentary ('oof', 'nice', 'oh cool')
    that should be ignored instead of queued as desktop tasks."""
    norm = normalize_transcript(text)
    if not norm:
        return True
    # Explicit wake prefix ("hey pip ...") is never treated as passive chatter.
    if _strip_wake_prefix_normalized(norm) is not None:
        return False
    if norm in _BACKCHANNEL_PHRASES:
        return True
    if not pending_reply and norm in _CONTEXTUAL_BACKCHANNEL_PHRASES:
        return True
    # Repeated single-word reactions like "nice nice" or "oof oof".
    parts = norm.split()
    if len(parts) == 2 and parts[0] == parts[1]:
        if parts[0] in _BACKCHANNEL_PHRASES or (not pending_reply and parts[0] in _CONTEXTUAL_BACKCHANNEL_PHRASES):
            return True
    return False


def _is_fullscreen_drive(app: str | None, mode: str) -> bool:
    """True for full-screen Drive: no --private app, matching pip_live."""
    if mode != "drive":
        return False
    if app is None:
        return True
    name = app.strip()
    return not name or name.lower() in _FULLSCREEN_APPS


def build_client_command(
    client_exe: Path | str,
    *,
    port: int,
    app: str | None,
    text: str,
    auto_approve: bool = False,
    repaint_ms: int = DEFAULT_REPAINT_MS,
    max_edge: int | None = DEFAULT_MAX_EDGE,
    mode: str = DEFAULT_MODE,
    display: int | None = None,
    window: str | None = None,
    seconds: int = 120,
) -> list[str]:
    """Build the single-shot freefall-windows CLI invocation for one heard command."""
    fullscreen_drive = _is_fullscreen_drive(app, mode)
    cmd = [
        str(client_exe),
        "--brain",
        f"ws://127.0.0.1:{port}/v1/session",
        "--mode",
        mode,
    ]
    if not fullscreen_drive:
        cmd.extend(["--private", app if app is not None else ""])
    cmd.extend([
        "--text",
        text,
        "--seconds",
        str(seconds),
        "--repaint-ms",
        str(repaint_ms),
        "--yes",
    ])
    if display is not None:
        cmd.extend(["--display", str(display)])
    if window is not None and not fullscreen_drive:
        cmd.extend(["--window", window])
    if max_edge is not None:
        cmd.extend(["--max-edge", str(max_edge)])
    if auto_approve:
        cmd.append("--auto-approve")
    return cmd


def build_persistent_client_command(
    client_exe: Path | str,
    *,
    port: int,
    app: str | None,
    auto_approve: bool = False,
    repaint_ms: int = DEFAULT_REPAINT_MS,
    max_edge: int | None = DEFAULT_MAX_EDGE,
    mode: str = DEFAULT_MODE,
    display: int | None = None,
    window: str | None = None,
    seconds: int = 120,
) -> list[str]:
    """Build the persistent warm ``freefall-windows --stdin`` CLI invocation."""
    fullscreen_drive = _is_fullscreen_drive(app, mode)
    cmd = [
        str(client_exe),
        "--brain",
        f"ws://127.0.0.1:{port}/v1/session",
        "--mode",
        mode,
    ]
    if not fullscreen_drive:
        cmd.extend(["--private", app if app is not None else ""])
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
    if window is not None and not fullscreen_drive:
        cmd.extend(["--window", window])
    if max_edge is not None:
        cmd.extend(["--max-edge", str(max_edge)])
    if auto_approve:
        cmd.append("--auto-approve")
    return cmd


_OVERLAY_EVENT_PREFIXES = (
    ("OVERLAY_MONITOR ", "MONITOR "),
    ("OVERLAY_POINTER ", "POINTER "),
    ("OVERLAY_CLICK ", "CLICK "),
    ("OVERLAY_SAY ", "SAY "),
    ("OVERLAY_DRAW ", "DRAW "),
)


def _translate_overlay_event(line: str) -> str | None:
    """Translate a client OVERLAY_* stdout line into a live overlay command."""
    if line == "OVERLAY_DRAW_CLEAR":
        return "DRAW_CLEAR"
    for src_prefix, dst_prefix in _OVERLAY_EVENT_PREFIXES:
        if line.startswith(src_prefix):
            payload = line[len(src_prefix) :].strip()
            if payload:
                return f"{dst_prefix}{payload}"
            return None
    return None


def _is_local_unverified(output: str) -> bool:
    """True when the brain completed the action but the offline 'local' decider could not verify done."""
    low = output.lower()
    return "unverified:" in low and "offline 'local' checker" in low


@dataclass(frozen=True)
class _Target:
    generation: int
    app: str
    window: str | None
    display: int | None
    hint: str | None = None


@dataclass(frozen=True)
class _Unsent:
    """One desktop request that never reached a ready client."""
    text: str
    expires: float


@dataclass(frozen=True)
class _VisualPending:
    """A descriptive window request waiting for explicit user consent."""
    app: str
    query: str
    unsent: _Unsent | None
    selecting: bool
    expires: float


@dataclass(frozen=True)
class _VisualJob:
    """One in-flight visual preview capture + selection attempt."""
    generation: int
    app: str
    query: str
    unsent: _Unsent | None
    selecting: bool
    cancel_event: threading.Event


@dataclass(frozen=True)
class _Work:
    target: _Target
    text: str | None = None  # None prewarms the binding without sending a task.
    announce_on_ready: str | None = None
    workflow: Workflow | None = None
    step: int = 0
    unsent: _Unsent | None = None  # startup only, never retained after READY


@dataclass(frozen=True)
class _Control:
    work: _Work
    line: str


class _PersistentClient:
    """Manages one warm ``freefall-windows.exe --stdin`` child process."""

    def __init__(
        self,
        cmd: list[str],
        on_output: Callable[[str], bool],
        *,
        workflows: bool = False,
        hint: str | None = None,
    ) -> None:
        self.cmd = cmd
        self._hint = hint
        self._verify_token = secrets.token_hex(16) if workflows else None
        self._on_output = on_output
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | _Control | None] = queue.Queue()
        self._ready = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._stdin_lock = threading.Lock()
        self._closed = threading.Event()
        self._eof = threading.Event()
        self._startup_lines: list[str] = []

    @property
    def alive(self) -> bool:
        proc = self._proc
        return not self._closed.is_set() and not self._eof.is_set() and proc is not None and proc.poll() is None

    def start(self) -> None:
        # One object owns exactly one binding. Restarting could pick a sibling HWND.
        with self._stdin_lock:
            if self._closed.is_set() or self._proc is not None:
                return
            env = os.environ.copy()
            env.pop("PIP_WINDOW_HINT", None)
            if self._hint:
                env["PIP_WINDOW_HINT"] = self._hint
            env.pop("PIP_VERIFY_TOKEN", None)
            if self._verify_token:
                env["PIP_VERIFY_TOKEN"] = self._verify_token
            self._proc = subprocess.Popen(
                self.cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        self._reader_thread = threading.Thread(
            target=self._read_stdout,
            name="freefall-client-stdout",
            daemon=True,
        )
        self._reader_thread.start()

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._lines.put(None)
            return
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if line == "READY" and not self._ready.is_set():
                    self._ready.set()
                    continue
                if not self._ready.is_set():
                    if not self._on_output(line):
                        self._startup_lines.append(line)
                elif not self._on_output(line):
                    self._lines.put(line)
        except Exception:
            pass
        finally:
            self._eof.set()
            self._lines.put(None)

    def wait_ready(self, timeout_s: float = 15.0) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout_s
        while not self._ready.is_set():
            # Process exit can precede the reader draining the binding error.
            # Wait for EOF so the bridge can distinguish ambiguous windows.
            if self._eof.is_set() or self._closed.is_set() or self._proc is None:
                return False, "; ".join(self._startup_lines[-3:]) or "client exited before READY"
            if time.monotonic() >= deadline:
                return False, "timed out waiting for client READY"
            self._ready.wait(timeout=0.05)
        return True, ""

    def send_control(self, work: _Work, line: str) -> None:
        # Wake the task worker immediately. Never wait for a pipe on the mic thread.
        self._lines.put(_Control(work, line))

    def _write(self, line: str, current: Callable[[], bool] | None = None) -> bool:
        with self._stdin_lock:
            proc = self._proc
            if not self.alive or proc is None or proc.stdin is None:
                return False
            if current is not None and not current():
                return False
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def run_command(
        self,
        work: _Work,
        current: Callable[[], bool],
        on_output: Callable[[str], bool],
        timeout_s: float = 135.0,
    ) -> tuple[bool, list[str], str]:
        """Send one command line and collect output until TASK_OK or TASK_ERR."""
        assert work.text is not None
        self._on_output = on_output
        if not self._write(" ".join(work.text.splitlines()).strip(), current):
            if current():
                self.close()
            return False, [], "client unavailable"

        output_lines: list[str] = []
        verified = False
        deadline = time.monotonic() + timeout_s
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                self.close()
                return False, output_lines, "task timed out waiting for client"
            try:
                line = self._lines.get(timeout=min(0.25, left))
            except queue.Empty:
                if not self.alive:
                    return False, output_lines, "client exited mid-task"
                continue
            if line is None:
                self.close()
                return False, output_lines, "client closed stdout"
            if isinstance(line, _Control):
                # A reply or cancellation can race TASK_OK and be left in the queue.
                if line.work is not work:
                    continue
                cancel = line.line == "CANCEL_TASK"
                if self._write(line.line, None if cancel else current):
                    if cancel:
                        deadline = min(deadline, time.monotonic() + 1.5)
                elif cancel or current():
                    self.close()
                    return False, output_lines, "client control failed"
                continue
            if line == "TASK_OK":
                if work.workflow and not verified:
                    return False, output_lines, "workflow step unverified"
                return True, output_lines, ""
            # Only the native client can correlate the terminal update with
            # the current input and actual actions. Never retain the token.
            verified = self._verify_token is not None and line == f"TASK_VERIFIED {self._verify_token}"
            if line.startswith("TASK_VERIFIED"):
                continue
            if line.startswith("TASK_ERR"):
                detail = line[len("TASK_ERR") :].strip() or "task failed"
                return False, output_lines, detail
            output_lines.append(line)

    def close(self) -> None:
        with self._stdin_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self._lines.put(None)
            proc = self._proc
            if proc is None:
                return
            try:
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


class VoiceToBrain:
    """Stateful line processor that forwards awake commands to freefall-windows."""

    def __init__(
        self,
        *,
        client_exe: Path,
        app: str | None = None,
        profile: PipProfile | None = None,
        port: int = DEFAULT_PORT,
        show_tokens: bool = False,
        auto_approve: bool = False,
        emit_overlay: bool = False,
        dry_run: bool = False,
        report_dry_run: bool | None = None,
        auto_app: bool = False,
        auto_window: bool = False,
        visual_windows: bool | None = None,
        vision_provider_spec: str | None = None,
        visual_consent: bool = False,
        preview_fetcher: Callable[..., pvw.PreviewBatch] | None = None,
        visual_selector: Callable[..., pvw.VisualChoice] | None = None,
        persistent: bool = True,
        repaint_ms: int = DEFAULT_REPAINT_MS,
        max_edge: int | None = DEFAULT_MAX_EDGE,
        mode: str = DEFAULT_MODE,
        display: int | None = None,
        window: str | None = None,
        voice: PipVoice | None = None,
        out: TextIO | None = None,
        err: TextIO | None = None,
    ) -> None:
        self.client_exe = client_exe
        self.profile = profile or PipProfile()
        self._memory = MemoryStore(self.profile.memory)
        self._deferred_warm = False
        if mode == "drive" and _is_fullscreen_drive(app, mode):
            self.app = "auto"
        else:
            self.app = app or self.profile.app
        self.port = port
        self.show_tokens = show_tokens
        self.auto_approve = auto_approve
        self.emit_overlay = emit_overlay
        self.dry_run = dry_run
        self._report_dry_run = dry_run or not self.profile.t3.send_reports or bool(report_dry_run)
        self._handoff: tuple[str, float] | None = None
        self._sending = False
        self.persistent = persistent
        self.repaint_ms = repaint_ms
        self.max_edge = max_edge
        self.mode = mode
        self.display = display
        self.window = window
        self.auto_app = auto_app and not window and mode == "background" and not dry_run
        self.auto_window = (auto_window or self.auto_app) and persistent and not window and mode == "background" and not dry_run
        want_visual = self.profile.visual_windows if visual_windows is None else bool(visual_windows)
        self.visual_windows = want_visual and self.auto_window
        self._vision_provider_spec = vision_provider_spec
        self._visual_preconsented = bool(visual_consent)
        self._visual_consent = self._visual_preconsented
        self._preview_fetcher = preview_fetcher
        self._visual_selector = visual_selector
        self._visual_pending: _VisualPending | None = None
        self._visual_job: _VisualJob | None = None
        self._vision_provider: Any = None
        self._vision_provider_loaded = False
        self._needs_window = False
        self._unsent: _Unsent | None = None
        self.voice = voice
        self.out = sys.stdout if out is None else out
        self.err = sys.stderr if err is None else err
        self.awake = False
        self.session_commands = 0
        self.session_tokens = 0
        self.quit = False
        self._client: _PersistentClient | None = None
        self._confirm = pc.ConfirmCoordinator()
        self._target_choice: tuple[str, float] | None = None
        self._events = pip_report.EventRingBuffer(maxlen=80)
        self._io_lock = threading.Lock()
        self._state = threading.Lock()
        self._generation = 0
        self._target: _Target | None = None
        self._active: _Work | None = None
        self._one_shot: subprocess.Popen[str] | None = None
        self._cmd_queue: queue.Queue[_Work | None] = queue.Queue()
        self._cmd_worker: threading.Thread | None = None
        self._cmd_spoke = False
        self._cmd_emitted_say = False

    def _emit(self, line: str, *, record: bool = True) -> None:
        """Write an overlay protocol line to stdout immediately when enabled."""
        if record and not line.startswith("LEVEL "):
            self._events.record("overlay", line)
        if self.emit_overlay:
            with self._io_lock:
                self.out.write(line + "\n")
                self.out.flush()

    def _say(self, msg: str) -> None:
        self._events.record("say", msg)
        target = self.err if self.emit_overlay else self.out
        with self._io_lock:
            target.write(msg + "\n")
            target.flush()

    def _warn(self, msg: str) -> None:
        self._events.record("warn", msg)
        with self._io_lock:
            self.err.write(msg + "\n")
            self.err.flush()

    def _ensure_worker(self) -> None:
        if self.dry_run or self._cmd_worker is not None:
            return
        self._cmd_worker = threading.Thread(
            target=self._worker_loop,
            name="voice-to-brain-worker",
            daemon=True,
        )
        self._cmd_worker.start()

    def _worker_loop(self) -> None:
        while True:
            work = self._cmd_queue.get()
            try:
                if work is None:
                    return
                self._execute_command(work)
            finally:
                self._cmd_queue.task_done()

    def _command_busy(self) -> bool:
        """True when a real command (not just a warm-up) is active or queued."""
        with self._cmd_queue.mutex:
            return self._cmd_queue.unfinished_tasks > 0 and (
                (self._active is not None and self._active.text is not None)
                or any(item is not None and item.text is not None for item in self._cmd_queue.queue)
            )

    def _wake_target(self) -> None:
        if self.auto_app or self.auto_window:
            self._deferred_warm = True
        else:
            self._select_target()

    def _select_target(
        self, announce_on_ready: str | None = None, *, hint: str | None = None, unsent: _Unsent | None = None,
    ) -> None:
        self._deferred_warm = False
        self._generation += 1
        self._target = _Target(self._generation, self.app, self.window, self.display, hint)
        if self.persistent and not self.dry_run and self._client is None:
            self._ensure_worker()
            self._cmd_queue.put(_Work(self._target, announce_on_ready=announce_on_ready, unsent=unsent))

    def _current(self, work: _Work) -> bool:
        return self.awake and not self.quit and self._target is work.target

    def _client_command(self, work: _Work) -> list[str]:
        target = work.target
        build = build_persistent_client_command if self.persistent else build_client_command
        return build(
            self.client_exe,
            port=self.port,
            app=target.app,
            auto_approve=self.auto_approve,
            repaint_ms=self.repaint_ms,
            max_edge=self.max_edge,
            mode=self.mode,
            display=target.display,
            window=target.window,
            **({} if self.persistent else {"text": work.text}),
        )

    def _output_handler(self, work: _Work) -> Callable[[str], bool]:
        # A warm process spans commands and can survive cancellation. Bind
        # each callback to one work item, including the pre-READY monitor.
        def handle(line: str) -> bool:
            if not line.startswith(("OVERLAY_", "TARGET_CHOICE ")):
                return False
            with self._state:
                if self._active is not work or not self._current(work):
                    return True
                if work.text is None and not line.startswith("OVERLAY_MONITOR "):
                    return True
                if (event := _translate_overlay_event(line)) is not None:
                    self._handle_overlay_event(event)
                    return True
                return self._handle_client_control(line)

        return handle

    def _warm_client(self, work: _Work) -> None:
        # The worker owns process startup and READY. The input thread can
        # revoke the binding even while Popen or wait_ready is blocked.
        client = _PersistentClient(
            self._client_command(work), self._output_handler(work), workflows=bool(self.profile.workflows),
            hint=work.target.hint,
        )
        with self._state:
            if not self._current(work):
                return
            self._client = client
            self._active = work
        try:
            client.start()
            ok, error = client.wait_ready()
        except OSError as exc:
            ok, error = False, str(exc)
        with self._state:
            if self._client is client:
                self._active = None
                if not ok or not client.alive:
                    self._binding_failed(error or "client exited during startup", unsent=work.unsent if not ok else None)
                elif work.announce_on_ready:
                    self._handle_overlay_event(f"SAY {work.announce_on_ready}")
                    self._emit("STATE awake done")

    def _handle_overlay_event(self, overlay_line: str) -> None:
        self._emit(overlay_line)
        if overlay_line.startswith("SAY "):
            self._cmd_emitted_say = True
            if self.voice is not None:
                self._cmd_spoke = True
                self.voice.speak(overlay_line[4:].strip(), interrupt=True)

    def _handle_client_control(self, line: str) -> bool:
        if line.startswith("TARGET_CHOICE "):
            rid, _, prompt = line.removeprefix("TARGET_CHOICE ").partition(" ")
            if rid and prompt.strip():
                self._target_choice = (rid, time.monotonic() + 20)
                self._handle_overlay_event(f"SAY {prompt.strip()}")
            return True
        pending = pc.parse_overlay_confirm(line)
        if pending is not None:
            self._handoff = None
            _, superseded = self._confirm.register(pending)
            if superseded is not None:
                self._emit(pc.format_confirm_clear_overlay(superseded.confirm_id))
            self._emit(pc.format_confirm_overlay(pending))
            self._say(f"[confirm] pending {pending.confirm_id} ({pending.timeout_s:.0f}s): {pending.summary}")
            if self.voice is not None:
                self.voice.play_earcon("confirm")
            return True
        cleared_id = pc.parse_overlay_confirm_clear(line)
        if cleared_id is not None:
            if self._confirm.clear(cleared_id) is not None:
                self._emit(pc.format_confirm_clear_overlay(cleared_id))
            return True
        return False

    def _emit_usage(self) -> None:
        if not self.show_tokens:
            return
        if self.session_tokens > 0:
            if self.session_tokens >= 2000:
                label = f"{self.session_tokens / 1000.0:.1f}k tok"
            else:
                label = f"{self.session_tokens:,} tok"
        elif self.session_commands > 0:
            label = f"{self.session_commands} cmd"
        else:
            label = "0 tok (local)"
        self._emit(f"USAGE {label}")

    def _clear_confirmation(self) -> None:
        if (cleared := self._confirm.clear()) is not None:
            self._emit(pc.format_confirm_clear_overlay(cleared.confirm_id))

    def _cancel_visual(self, *, clear_pending: bool = True) -> None:
        if clear_pending:
            self._visual_pending = None
        job, self._visual_job = self._visual_job, None
        if job is not None:
            job.cancel_event.set()

    def _invalidate(self, *, cancel: bool = False) -> None:
        self._target_choice = None
        self._cancel_visual()
        self._needs_window = False
        self._unsent = None
        # Exactly one worker serializes tasks. Revoke queued work by identity
        # before any shutdown I/O, even when the next target has the same name.
        self._target = None
        self._deferred_warm = False
        self._handoff = None
        self._clear_confirmation()
        if self._one_shot is not None:
            proc, self._one_shot = self._one_shot, None
            if proc.poll() is None:
                proc.terminate()
        if self._client is not None:
            if cancel and (self._active is None or self._active.text is not None):
                if self._active is not None:
                    self._client.send_control(self._active, "CANCEL_TASK")
                # Reuse this HWND only after the worker drains its task boundary.
                return
            client, self._client = self._client, None
            threading.Thread(target=client.close, name="freefall-client-close", daemon=False).start()
        self._active = None

    def _binding_failed(self, detail: str, *, unsent: _Unsent | None = None) -> None:
        self._invalidate()
        if self.auto_window and ("multiple visible windows" in detail or "no matching spoken window" in detail):
            self._needs_window = True
            self._unsent = unsent
            self._warn(f"[brain] {detail}. Waiting for clarification.")
            self._emit("STATE heard failed")
            self._private_reply(
                f'Which {self.app} window? Say part of the window or tab name, like "AI Studio", or say "cancel".'
            )
            return
        self._warn(f"[brain] {detail}. Select a target again or wake Pip to retry.")
        self._emit("STATE heard failed")

    def _print_session_summary(self, reason: str) -> None:
        if not self.show_tokens or self.session_commands == 0:
            return
        cmd_word = "command" if self.session_commands == 1 else "commands"
        if self.session_tokens > 0:
            self._say(
                f"[tokens] {reason}: {self.session_commands} {cmd_word}, {self.session_tokens:,} tok reported by client"
            )
        else:
            self._say(
                f"[tokens] {reason}: {self.session_commands} {cmd_word} sent to brain "
                f"(token counts are not reported by the Windows client protocol)"
            )

    def handle_line(self, raw: str) -> None:
        with self._state:
            if not self.quit:
                self._handle_line(raw)

    def _handle_line(self, raw: str) -> None:
        line = raw.strip()
        if not line:
            return

        if line.upper() == "QUIT":
            self.quit = True
            self.awake = False
            self._visual_consent = self._visual_preconsented
            self._invalidate()
            if self.voice is not None:
                self.voice.stop()
            self._print_session_summary("quit")
            self._say("[voice] quit")
            self._emit("QUIT")
            return

        if line.startswith("LEVEL "):
            self._emit(line)
            return

        if line.startswith(("SHOW ", "POINTER ", "CLICK ", "SAY ", "BUBBLE ", "DRAW ", "CONFIRM ", "USAGE ")):
            self._emit(line)
            if line.startswith("SAY ") and self.voice is not None:
                self.voice.speak(line[4:].strip(), interrupt=True)
            return

        if line in ("DRAW_CLEAR", "CONFIRM_CLEAR", "USAGE") or line.startswith("CONFIRM_CLEAR "):
            self._emit(line)
            return

        if line in ("DONE", "FAIL") or line.startswith(("DONE ", "FAIL ")):
            self._emit(line)
            return

        if line.startswith("STATE "):
            rest = line[len("STATE ") :].strip()
            kind, _, text = rest.partition(" ")
            kind_l = kind.lower()
            text = text.strip()
            # Keep transcripts in the voice bridge. Even a literal "failed" is
            # speech here, not a result from the command worker.
            self._emit("STATE heard" if kind_l == "heard" else line)

            if kind_l in ("awake", "listening"):
                if not self.awake:
                    self.awake = True
                    self._say("[voice] awake")
                    if self.voice is not None:
                        self.voice.stop()
                        self.voice.play_earcon("wake")
                        self.voice.warm_phrases(background=True)
                    self._wake_target()
                    self._emit_usage()
                return

            if kind_l == "asleep":
                if self.awake:
                    self._visual_consent = self._visual_preconsented
                    self._invalidate()
                    if self.voice is not None:
                        self.voice.stop()
                        self.voice.play_earcon("sleep")
                    self._print_session_summary("session")
                    self._say("[voice] asleep (0 tokens while idle)")
                    self._emit("USAGE")
                self.awake = False
                self.session_commands = 0
                self.session_tokens = 0
                return

            if kind_l == "heard":
                addressed = _addressed_text(text, self.profile.name)
                if is_memory_command(text) and not pc.is_mid_task_cancel(addressed):
                    # Consume even malformed or disabled requests before
                    # logging, report parsing, desktop input, or T3 routing.
                    self._handle_memory(addressed)
                    return
                if _HANDOFF.fullmatch(clean_command_text(addressed) or ""):
                    self._events.record("heard", "[T3 handoff]", awake=self.awake)
                else:
                    self._events.record("heard", text, awake=self.awake)
                self._handle_heard(addressed)
                return

        if line.startswith("ERROR"):
            self._events.record("error", line)
            self._warn(f"[voice] {line}")

    def _private_reply(self, text: str) -> None:
        """Display locally without TTS or inclusion in the diagnostic buffer."""
        if self.emit_overlay:
            self._emit(f"BUBBLE {text}", record=False)
        else:
            with self._io_lock:
                print(text, file=self.out, flush=True)

    def _handle_memory(self, text: str) -> None:
        command = clean_command_text(text)
        if not command:
            return
        if not self.awake:
            if not _strip_wake_prefix_normalized(normalize_transcript(text)):
                return
            # A local-only wake does not need the desktop client or a frame.
            self.awake = True
            self._deferred_warm = True
            self._emit("STATE awake")
        self._handoff = None
        if self._confirm.current() is not None:
            self._private_reply("Resolve the pending desktop confirmation first.")
            return
        reply = self._memory.handle(command, dry_run=self.dry_run)
        if reply is not None:
            self._private_reply(reply)

    def _collect_tokens(self, text: str) -> None:
        for match in _TOKENS_RE.finditer(text):
            try:
                self.session_tokens += int(match.group(1).replace(",", ""))
            except ValueError:
                pass

    def _handle_report(self, note: str) -> None:
        context = {
            "app": self.app,
            "window": self.window,
            "display": self.display,
            "port": self.port,
            "mode": self.mode,
            "persistent": self.persistent,
            "awake": self.awake,
            "session_commands": self.session_commands,
            "session_tokens": self.session_tokens,
            "dry_run": self.dry_run,
            "report_dry_run": self._report_dry_run,
        }
        if self.session_tokens == 0:
            context["session_tokens_note"] = _TOKEN_REPORTING_UNAVAILABLE
        if brain_log := os.environ.get("FREEFALL_BRAIN_LOG"):
            context["brain_log"] = brain_log
        self._events.record("report_trigger", note or "(no note)")
        md_path, jsonl_path = pip_report.write_report_bundle(
            self._events.snapshot(),
            note=note,
            context=context,
        )
        prompt = pip_report.build_triage_prompt(
            md_path,
            jsonl_path,
            note=note,
            context=context,
        )
        result = pip_report.launch_t3_report_thread(
            prompt,
            title="Pip bug report",
            project_dir=_REPO_ROOT,
            dry_run=self._report_dry_run,
            async_spawn=True,
            **self.profile.t3.cli_options(),
        )
        self._events.record(
            "report",
            f"launched={result['launched']} reason={result['reason']} md={md_path}",
            launched=bool(result["launched"]),
            reason=str(result["reason"]),
            md_path=str(md_path),
        )
        feedback = "Saved bug report locally."
        if result["launched"]:
            feedback = "T3 accepted the bug report."
        elif result["reason"] == "queued_async":
            feedback = "Saved bug report locally. Trying T3."
        self._say(f"[report] {feedback} ({md_path})")
        self._handle_overlay_event(f"SAY {feedback}")
        if self.awake:
            self._emit("STATE awake done")

    def _send_handoff(self, payload: str, generation: int) -> None:
        """Wait for CLI acknowledgement off the mic thread. Never send the event buffer."""
        settings = self.profile.t3
        try:
            result = pip_report.launch_t3_report_thread(
                payload, title="Pip handoff", project_dir=settings.project,
                async_spawn=False, **settings.cli_options(),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            result = {"reason": "submission_failed", "launched": False}
        with self._state:
            self._sending = False
            self._events.record("handoff", result["reason"])
            if self.awake and generation == self._generation and not self.quit:
                message = "T3 accepted the handoff." if result["launched"] else "T3 handoff unconfirmed."
                self._say(f"[handoff] {message} ({result['reason']})")
                self._handle_overlay_event(f"SAY {message}")

    def _handle_handoff(self, command: str) -> bool:
        # Separate confirmation from desktop "allow". Any intervening command
        # consumes the preview, and a late reply must never become a brain task.
        pending, self._handoff = self._handoff, None
        if normalize_transcript(command) == "confirm handoff":
            if pending is None or time.monotonic() >= pending[1]:
                self._handle_overlay_event("SAY No pending T3 handoff.")
            elif self.dry_run:
                self._say("[dry-run] T3 handoff confirmed, nothing sent.")
            else:
                self._sending = True
                worker = threading.Thread(
                    target=self._send_handoff, args=(pending[0], self._generation),
                    name="pip-handoff", daemon=True,
                )
                try:
                    worker.start()
                except RuntimeError:
                    self._sending = False
                    self._handle_overlay_event("SAY Could not start T3 handoff.")
            return True
        match = _HANDOFF.fullmatch(command)
        if not match:
            return False
        payload = match[1].strip()
        project = self.profile.t3.project
        if project is None:
            self._handle_overlay_event("SAY Configure a T3 project in your Pip profile first.")
        elif self._sending:
            self._handle_overlay_event("SAY Still waiting for T3.")
        elif not normalize_transcript(payload):
            self._handle_overlay_event("SAY Say send to T3 followed by the task.")
        else:
            self._handoff = (payload, time.monotonic() + 20)
            preview = f"T3 ({project.name}): {payload} — say confirm handoff within 20 seconds or cancel"
            self._private_reply(preview)
            if self.voice is not None:
                self.voice.play_earcon("confirm")
        return True

    def _handle_heard(self, text: str) -> None:
        if not text:
            return
        # freefall-windows-voice emits `STATE heard <text>` BEFORE `STATE awake`
        # when the user speaks an inline wake+command in one breath ("hey pip
        # click refresh"). Wake immediately instead of dropping the command!
        if not self.awake:
            normalized = normalize_transcript(text)
            remainder = _strip_wake_prefix_normalized(normalized)
            if remainder is None:
                if normalized.startswith("pip "):
                    report_note = pip_report.parse_report_command(text)
                    if report_note is not None:
                        self._handle_report(report_note)
                # Asleep: 0 tokens, ignore normal speech.
                return
            report_note = pip_report.parse_report_command(text)
            if report_note is not None:
                self._handle_report(report_note)
                return
            self.awake = True
            self._emit("STATE awake")
            self._say("[voice] awake")
            if self.voice is not None:
                self.voice.stop()
                self.voice.play_earcon("wake")
                self.voice.warm_phrases(background=True)
            self._wake_target()
            self._emit_usage()
            if not remainder:
                return

        # The voice listener can also send QUIT after "stop". Act on the
        # transcript immediately while a task is in flight.
        stop_active = normalize_transcript(text) == "stop" and self._cmd_queue.unfinished_tasks > 0
        if pc.is_mid_task_cancel(text) or stop_active:
            if self._handoff is not None:
                self._handoff = None
                self._handle_overlay_event("SAY Cancelled T3 handoff.")
                return
            if self._visual_pending is not None or self._visual_job is not None:
                self._cancel_visual()
                self._needs_window = False
                self._unsent = None
                if self.voice is not None:
                    self.voice.stop()
                    self.voice.play_earcon("error")
                self._say("[visual] cancelled window preview check")
                self._emit("STATE awake cancelled")
                return
            had_target = self._target is not None
            self._invalidate(cancel=True)
            if had_target:
                self._select_target()
            elif self.auto_window:
                self._deferred_warm = True
            if self.voice is not None:
                self.voice.stop()
                self.voice.play_earcon("error")
            self._say("[voice] cancelled active task (staying awake)")
            self._emit("STATE awake cancelled")
            return

        if self._target_choice:
            if is_backchannel_utterance(text, pending_reply=True):
                self._say(f"[voice] ignored backchannel: {text}")
                return
            rid, expires = self._target_choice
            self._target_choice = None
            if time.monotonic() < expires and self._client is not None and self._active is not None:
                reply = " ".join((clean_command_text(text) or "").split())
                new_task = re.match(r"(?:open|switch|draw|click|type|write|launch|go to|look at)\b", reply, re.I)
                if reply and not new_task and len(reply.split()) <= 8 and len(reply) <= 100:
                    self._client.send_control(self._active, f"TARGET_REPLY {rid} {reply}")
                    return
                self._client.send_control(self._active, f"TARGET_REPLY {rid} cancel")

        report_note = pip_report.parse_report_command(text)
        if report_note is not None:
            self._handoff = None
            self._handle_report(report_note)
            return

        if (expired := self._confirm.expire()) is not None:
            self._emit(pc.format_confirm_clear_overlay(expired.confirm_id))

        command = clean_command_text(text)
        switch = command is not None and parse_switch_app(command, aliases=self.profile.aliases) is not None
        if self._confirm.has_pending and not switch:
            resolved = self._confirm.resolve_reply(text)
            if resolved is not None:
                cid, decision = resolved
                if self._client is not None and self._active is not None:
                    self._client.send_control(self._active, pc.format_client_confirm_reply(cid, decision))
                self._emit(pc.format_confirm_clear_overlay(cid))
                if self.voice is not None:
                    self.voice.stop()
                    self.voice.play_earcon("ack" if decision == "approve" else "error")
                self._say(f"[confirm] {decision} {cid}")
            else:
                self._say(
                    f"[confirm] ignored {text!r} while waiting for approval (say 'allow'/'yes' or 'deny'/'cancel')"
                )
            return

        if command and self._handle_handoff(command):
            return

        if self._visual_pending is not None:
            pending_v = self._visual_pending
            if time.monotonic() >= pending_v.expires:
                self._visual_pending = None
            elif not switch:
                decision = pc.classify_confirm_reply(text)
                if decision == "approve":
                    self._visual_pending = None
                    self._visual_consent = True
                    with self._cmd_queue.mutex:
                        busy = self._cmd_queue.unfinished_tasks > 0
                    if busy:
                        self._private_reply("Finish or cancel the current task before checking window previews.")
                        return
                    self._start_visual_discovery(
                        pending_v.app,
                        pending_v.query,
                        unsent=pending_v.unsent,
                        selecting=pending_v.selecting,
                    )
                    return
                if decision == "deny":
                    self._visual_pending = None
                    self._visual_consent = False
                    self._needs_window = True
                    if pending_v.unsent is not None and time.monotonic() < pending_v.unsent.expires:
                        self._unsent = pending_v.unsent
                    self._private_reply(
                        f'Okay, skipping window previews. Say part of the {pending_v.app} window or tab name, or say "cancel".'
                    )
                    return
                # Any other phrase (e.g., a window/tab name) clears the consent prompt and routes normally.
                self._visual_pending = None

        # Never turn a late confirmation reply or casual verbal reaction ("oof",
        # "nice", "oh cool") into a task, or let a transcript impersonate a
        # control line on the client's shared stdin protocol.
        if not command or pc.classify_confirm_reply(text) is not None:
            return
        if is_backchannel_utterance(text):
            self._say(f"[voice] ignored backchannel: {text}")
            return
        if re.fullmatch(r"(?i)(?:quit|exit|cancel_task|(?:approve|deny)\s+.+)", command):
            return

        # A private rebind does not bring the window forward. In full-screen
        # Drive leave the client warm and send the spoken switch to Drive.
        drive_switch = switch and _is_fullscreen_drive(self.app, self.mode)
        if switch and not drive_switch:
            self._invalidate()
            if self.voice is not None:
                self.voice.stop()
        local = None if drive_switch else try_handle_local_command(command, dry_run=self.dry_run, aliases=self.profile.aliases)
        if local is not None:
            if local.kind == "switch_app":
                # Even "follow active window" within the same app needs a new
                # binding. A title pin belongs to the original private app.
                app = local.switch_app
                if app and app != ACTIVE_WINDOW_SENTINEL and local.succeeded:
                    if self.window is not None and app.casefold() != self.app.casefold():
                        self._binding_failed("Cannot switch apps with --window pinned")
                        return
                    self.app = app
                    self._select_target(local.overlay_say)
                    if self.persistent and not self.dry_run:
                        self._say(f"[local:switch_app] binding {app}")
                        return
            self._say(f"[local:{local.kind}] {local.message}")
            if local.overlay_say:
                self._handle_overlay_event(f"SAY {local.overlay_say}")
            elif self.voice is not None:
                self.voice.play_earcon("done")
            self._emit("STATE awake done" if local.succeeded else "STATE heard failed")
            return

        workflow = lookup_workflow(command, self.app, self.profile.workflows)
        if isinstance(workflow, str):
            self._private_reply(workflow)
            return
        if workflow and not self.persistent:
            self._private_reply("Workflows need a persistent app binding. Restart without OneShot.")
            return
        resumed = False
        if (self.auto_app or self.auto_window) and not workflow:
            if normalize_transcript(command) in {"all right", "alright", "okay", "ok", "thanks", "thank you"}:
                self._emit("STATE awake")
                return
            windows = open_app_windows()
            app = infer_app(command, self.app, self.profile.aliases, windows) if self.auto_app else self.app
            routing = None
            if app is None and self._needs_window and self.auto_window:
                fallback = resolve_window_routing(command, self.app, windows, needs_window=True)
                if fallback.clarification and (fallback.hint or fallback.tab_hint):
                    app = self.app
                    routing = fallback
            if app is None:
                self._private_reply("Which open app should I use? Say switch to followed by its name.")
                return
            if self.auto_window:
                if routing is None:
                    routing = resolve_window_routing(command, app, windows, needs_window=self._needs_window)
                # The prefix cannot match a normalized title on older clients.
                hint = f"tab:{routing.tab_hint}" if routing.tab_hint else routing.hint
                selecting = routing.clarification
            else:
                hint, selecting = None, False
            if self._visual_job is not None:
                self._cancel_visual()
            pending = self._unsent if app == self.app else None
            if pending and time.monotonic() >= pending.expires:
                self._unsent = pending = None
            repeat = pending and normalize_transcript(command) == normalize_transcript(pending.text)
            if (
                not hint
                and self.visual_windows
                and app == self.app
                and not self._needs_window
                and not self._deferred_warm
                and pvw.is_descriptive_window_request(command, app, needs_window=False)
            ):
                with self._cmd_queue.mutex:
                    busy = self._cmd_queue.unfinished_tasks > 0
                if busy:
                    self._private_reply("Finish or cancel the current task before changing apps.")
                    return
                sel_only = pvw.is_selection_only_request(command, needs_window=False)
                unsent_req = None if sel_only else _Unsent(command, time.monotonic() + 30)
                self._request_visual_discovery(app, command, unsent=unsent_req, selecting=sel_only)
                return
            if app != self.app or self._needs_window or hint or selecting or self._deferred_warm:
                # Include work already dequeued but waiting for the state lock.
                with self._cmd_queue.mutex:
                    busy = self._cmd_queue.unfinished_tasks > 0
                if busy:
                    self._private_reply("Finish or cancel the current task before changing apps.")
                    return
                if not hint and (selecting or (self._needs_window and app == self.app and not repeat)):
                    if self.visual_windows and pvw.is_descriptive_window_request(
                        command, app, needs_window=self._needs_window
                    ):
                        self._request_visual_discovery(
                            app,
                            command,
                            unsent=pending,
                            selecting=True,
                        )
                        return
                    if not self._needs_window or self.app != app:
                        self._invalidate()
                        self.app = app
                        self._needs_window = True
                    self._private_reply("I couldn't identify that window or tab. Try another name or say cancel.")
                    return
                if (
                    not hint
                    and not selecting
                    and self.visual_windows
                    and pvw.is_descriptive_window_request(command, app, needs_window=self._needs_window)
                ):
                    sel_only = pvw.is_selection_only_request(command, needs_window=self._needs_window)
                    unsent_req = pending if (sel_only and pending) else (
                        None if sel_only else _Unsent(command, time.monotonic() + 30)
                    )
                    self._request_visual_discovery(
                        app,
                        command,
                        unsent=unsent_req,
                        selecting=sel_only,
                    )
                    return
                if selecting and pending:
                    command = pending.text
                    resumed = True
                self._invalidate()
                self.app = app
                self._say(f"[local] selected {app}")
                if selecting and not resumed:
                    self._select_target("Window selected.", hint=hint)
                    return
                # Preserve only the first task waiting on this startup. A late
                # failure after READY can never make an executed action eligible.
                unsent = pending if resumed else _Unsent(command, time.monotonic() + 30)
                self._select_target(hint=hint, unsent=unsent)
        if self._deferred_warm:
            self._select_target()
        if self._target is None:
            self._warn("[brain] No active binding. Select a target again or wake Pip to retry.")
            self._emit("STATE heard failed")
            return

        if workflow and self.dry_run:
            self._private_reply(f"Dry run: {len(workflow.steps)} steps in {workflow.app}. Nothing sent.")
            return
        work = _Work(self._target, workflow.steps[0] if workflow else command, workflow=workflow)
        if not resumed:
            self.session_commands += 1
        self._emit_usage()
        if self.dry_run:
            suffix = f"  << {command!r}" if self.persistent else ""
            self._say(f"[dry-run] {subprocess.list2cmdline(self._client_command(work))}{suffix}")
            return

        busy = self._command_busy()
        self._ensure_worker()
        self._cmd_queue.put(work)
        if busy:
            self._say("[brain] busy: queued behind current task")
            self._private_reply("Still working on the current task — queued that next.")

    def _request_visual_discovery(
        self,
        app: str,
        query: str,
        *,
        unsent: _Unsent | None,
        selecting: bool,
    ) -> None:
        self._cancel_visual()
        if not self._visual_consent:
            self._visual_pending = _VisualPending(
                app=app,
                query=query,
                unsent=unsent,
                selecting=selecting,
                expires=time.monotonic() + 30.0,
            )
            self._needs_window = True
            if unsent is not None and time.monotonic() < unsent.expires:
                self._unsent = unsent
            self._private_reply(
                f'I can check small previews of your open {app} windows with your configured vision model '
                f'to find that. Say "allow" to check previews, or say a window or tab name or "cancel".'
            )
            if self.voice is not None:
                self.voice.play_earcon("confirm")
            return
        self._start_visual_discovery(app, query, unsent=unsent, selecting=selecting)

    def _start_visual_discovery(
        self,
        app: str,
        query: str,
        *,
        unsent: _Unsent | None,
        selecting: bool,
    ) -> None:
        if self._visual_selector is None and not self._vision_provider_spec:
            self._needs_window = True
            if unsent is not None and time.monotonic() < unsent.expires:
                self._unsent = unsent
            self._private_reply(
                f'Visual window preview has no configured vision provider. Say part of the {app} window or tab name, or say "cancel".'
            )
            return
        self._cancel_visual()
        self.app = app
        self._needs_window = True
        if unsent is not None and time.monotonic() < unsent.expires:
            self._unsent = unsent
        job = _VisualJob(
            generation=self._generation,
            app=app,
            query=query,
            unsent=unsent,
            selecting=selecting,
            cancel_event=threading.Event(),
        )
        self._visual_job = job
        self._events.record("visual_start", f"app={app}")
        self._private_reply(f"Checking {app} window previews...")
        thread = threading.Thread(
            target=self._run_visual_job,
            args=(job,),
            name="pip-visual-window-discovery",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError:
            self._visual_job = None
            self._private_reply(
                f'Couldn\'t check {app} window previews. Say part of the window or tab name, or say "cancel".'
            )

    def _get_vision_provider(self) -> Any:
        if self._vision_provider_loaded:
            return self._vision_provider
        self._vision_provider_loaded = True
        if not self._vision_provider_spec:
            return None
        try:
            self._vision_provider = pvw.load_configured_vision_provider(self._vision_provider_spec)
        except Exception:
            self._vision_provider = None
        return self._vision_provider

    def _run_visual_job(self, job: _VisualJob) -> None:
        t0 = time.perf_counter()
        try:
            if job.cancel_event.is_set():
                result = pvw.VisualChoice(status="cancelled")
                eligible = 0
                truncated = False
            else:
                if self._preview_fetcher is not None:
                    batch = self._preview_fetcher(
                        app=job.app,
                        display=self.display,
                        cancel_event=job.cancel_event,
                    )
                else:
                    batch = pvw.capture_previews_subprocess(
                        self.client_exe,
                        app=job.app,
                        display=self.display,
                        cancel_event=job.cancel_event,
                    )
                eligible = batch.total_eligible
                truncated = batch.truncated
                if job.cancel_event.is_set():
                    result = pvw.VisualChoice(status="cancelled")
                elif self._visual_selector is not None:
                    result = self._visual_selector(
                        job.query,
                        batch,
                        cancel_event=job.cancel_event,
                    )
                else:
                    provider = self._get_vision_provider()
                    result = pvw.select_window_visually(
                        job.query,
                        batch,
                        provider=provider,
                        cancel_event=job.cancel_event,
                    )
        except InterruptedError:
            result = pvw.VisualChoice(status="cancelled")
            eligible = 0
            truncated = False
        except TimeoutError:
            result = pvw.VisualChoice(status="timeout", message="preview capture timed out")
            eligible = 0
            truncated = False
        except Exception:
            result = pvw.VisualChoice(status="error", message="preview capture failed")
            eligible = 0
            truncated = False

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self._state:
            if (
                self._visual_job is not job
                or not self.awake
                or self.quit
                or job.cancel_event.is_set()
                or self.app != job.app
            ):
                return
            self._visual_job = None
            # Log only safe counters/status — never previews, base64, titles, or model JSON.
            self._events.record(
                "visual_done",
                f"status={result.status} eligible={eligible} truncated={truncated} elapsed_ms={elapsed_ms:.0f}",
                status=result.status,
                eligible=eligible,
                truncated=truncated,
                elapsed_ms=round(elapsed_ms, 1),
            )
            if result.status == "cancelled":
                return
            if result.status == "selected" and result.candidate is not None:
                with self._cmd_queue.mutex:
                    busy = self._cmd_queue.unfinished_tasks > 0
                if busy:
                    self._private_reply("Finish or cancel the current task before changing apps.")
                    return
                try:
                    hint = pvw.format_hwnd_hint(result.candidate)
                except ValueError:
                    self._visual_failed(job, "abstain", truncated=truncated)
                    return
                unsent = job.unsent
                resume_text = None
                if unsent is not None and time.monotonic() < unsent.expires:
                    resume_text = unsent.text
                self._invalidate()
                self.app = job.app
                self._say(f"[visual] selected {job.app} confidence={result.confidence} ({elapsed_ms:.0f} ms)")
                if resume_text is None:
                    self._select_target("Window selected.", hint=hint)
                    return
                self._select_target(hint=hint, unsent=unsent)
                if self._target is None:
                    return
                work = _Work(self._target, resume_text)
                if not job.selecting:
                    self.session_commands += 1
                    self._emit_usage()
                self._ensure_worker()
                self._cmd_queue.put(work)
                return
            self._visual_failed(job, result.status, truncated=truncated)

    def _visual_failed(self, job: _VisualJob, status: str, *, truncated: bool = False) -> None:
        self._needs_window = True
        if job.unsent is not None and time.monotonic() < job.unsent.expires:
            self._unsent = job.unsent
        else:
            self._unsent = None
        if status == "timeout":
            msg = f'Checking {job.app} window previews timed out. Say part of the window or tab name, or say "cancel".'
        elif status == "unavailable":
            msg = f'Visual window preview isn\'t available right now. Say part of the {job.app} window or tab name, or say "cancel".'
        elif status == "error":
            msg = f'Couldn\'t check {job.app} window previews. Say part of the window or tab name, or say "cancel".'
        elif truncated:
            msg = (
                f'I checked the first few {job.app} windows and couldn\'t tell which one you meant. '
                f'Say part of the window or tab name, or say "cancel".'
            )
        else:
            msg = (
                f'I couldn\'t tell which {job.app} window you meant. '
                f'Say part of the window or tab name, or say "cancel".'
            )
        self._emit("STATE heard failed")
        self._private_reply(msg)

    def _execute_command(self, work: _Work) -> None:
        # Keep a workflow in one queue slot. Every step has its own identity
        # for approvals, while the exact same target must survive all steps.
        while work is not None:
            work = self._execute_step(work)

    def _execute_step(self, work: _Work) -> _Work | None:
        with self._state:
            if not self._current(work):
                return
            if not self.client_exe.is_file():
                self._binding_failed(f"missing client exe: {self.client_exe}")
                return
            if work.text is not None:
                label = work.text
                if work.workflow:
                    label = f"workflow step {work.step + 1}/{len(work.workflow.steps)}"
                    self._private_reply(label)
                self._events.record("cmd_start", label, app=work.target.app)
                self._say(f"[brain] -> {label!r} (--private {work.target.app})")
                self._emit("STATE heard running:")
                self._active = work
                self._cmd_spoke = False
                self._cmd_emitted_say = False
                if self.voice is not None:
                    self.voice.play_earcon("ack")
            client = self._client

        if work.text is None:
            self._warm_client(work)
            return

        t0 = time.perf_counter()
        if self.persistent:
            if client is None or not client.alive:
                with self._state:
                    if self._current(work):
                        self._binding_failed("warm client exited")
                return
            ok, lines, error = client.run_command(work, lambda: self._current(work), self._output_handler(work))
        else:
            ok, lines, error = self._run_one_shot(work)

        with self._state:
            if self._active is not work:
                return
            self._active = None
            self._target_choice = None
            if not self._current(work):
                if client is not None and not client.alive:
                    self._invalidate()
                return
            if client is not None and not client.alive:
                self._binding_failed(error or "warm client exited")
                return
            self._clear_confirmation()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            joined = "\n".join(lines)
            if not ok and (
                error.startswith(("capture failed", "stale_target", "target_not_shown"))
                or (not self.persistent and "OVERLAY_MONITOR " not in joined and not _is_local_unverified(joined))
            ):
                self._binding_failed(error or (lines[-1] if lines else "client startup failed"))
                return
            if joined:
                self._collect_tokens(joined)
                self._emit_usage()
                if not self.persistent:
                    for line in lines:
                        if (overlay_line := _translate_overlay_event(line)) is not None:
                            self._handle_overlay_event(overlay_line)
                if not self._cmd_emitted_say:
                    said = " ".join(line[5:].strip() for line in lines if line.startswith("say: ") and line[5:].strip())
                    if said:
                        self._handle_overlay_event(f"SAY {said}")
            detail = error or (lines[-1].strip() if lines else "")
            if work.workflow:
                step = work.step + 1
                self._events.record("workflow_step", "verified" if ok else "halted", step=step, verified=ok)
                if not ok:
                    unverified = error == "workflow step unverified" or _is_local_unverified(joined)
                    why = "could not be verified" if unverified else "failed"
                    self._private_reply(f"Workflow stopped. Step {step} {why}.")
                    self._emit("STATE awake unverified" if unverified else "STATE heard failed")
                    return
                if step < len(work.workflow.steps):
                    self.session_commands += 1
                    self._emit_usage()
                    return _Work(work.target, work.workflow.steps[step], workflow=work.workflow, step=step)
                detail = f"verified all {step} workflow steps"
            if ok:
                state = "STATE awake done"
            elif _is_local_unverified(joined):
                ok = True
                detail = "unverified by local decider"
                state = "STATE awake unverified"
            else:
                state = "STATE heard failed"
            suffix = f" | {detail}" if detail else ""
            self._events.record(
                "cmd_done",
                f"ok={ok} elapsed_ms={elapsed_ms:.0f}{suffix}",
                ok=ok,
                elapsed_ms=round(elapsed_ms, 1),
            )
            self._say(f"[brain] {'ok' if ok else 'failed'} ({elapsed_ms:.0f} ms){suffix}")
            if self.voice is not None and not self._cmd_spoke:
                self.voice.play_earcon("done" if ok else "error")
            self._emit(state)

    def _run_one_shot(self, work: _Work) -> tuple[bool, list[str], str]:
        cmd = self._client_command(work)
        if not self._current(work):
            return False, [], "cancelled"
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            return False, [], f"failed to run client: {exc}"
        with self._state:
            if self._current(work):
                self._one_shot = proc
            else:
                proc.terminate()
        output, _ = proc.communicate()
        with self._state:
            if self._one_shot is proc:
                self._one_shot = None
        return proc.returncode == 0, (output or "").splitlines(), ""

    def finish(self) -> None:
        with self._state:
            self.quit = True
            self.awake = False
            self._invalidate()
        if self._cmd_worker is not None:
            self._cmd_queue.put(None)
            self._cmd_worker.join(timeout=2.0)
            self._cmd_worker = None
        if self.voice is not None:
            self.voice.stop()
            self.voice.close()


def run_stream(
    lines: Iterable[str],
    bridge: VoiceToBrain,
) -> VoiceToBrain:
    try:
        for raw in lines:
            bridge.handle_line(raw)
            if bridge.quit:
                break
    finally:
        bridge.finish()
    return bridge


def _iter_stdin(stream: TextIO):
    while True:
        line = stream.readline()
        if not line:
            break
        yield line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Forward awake freefall-windows-voice commands to freefall-windows.exe.",
    )
    parser.add_argument("--auto-app", action="store_true", help="Infer open apps locally in background mode")
    parser.add_argument("--auto-window", action="store_true", help="Choose a named window within the selected app")
    parser.add_argument(
        "--visual-window-discovery",
        action="store_true",
        help="Opt in to bounded per-window visual previews as a fallback for ambiguous/descriptive window requests",
    )
    parser.add_argument(
        "--vision-provider",
        default=None,
        help="Configured provider spec (e.g. openrouter:...) used for opt-in visual window discovery",
    )
    parser.add_argument(
        "--visual-window-consent",
        action="store_true",
        help="Pre-consent to sending bounded per-window previews to the configured vision provider for this launch",
    )
    parser.add_argument("--profile", type=Path, help="Local TOML preferences (defaults to PIP_PROFILE)")
    parser.add_argument(
        "--app",
        help=f"Target app name for --private (default: {DEFAULT_APP})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Local Freefall brain WebSocket port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--client-exe",
        type=Path,
        default=DEFAULT_CLIENT_EXE,
        help=f"Path to freefall-windows.exe (default: {DEFAULT_CLIENT_EXE})",
    )
    parser.add_argument(
        "--show-tokens",
        action="store_true",
        help="Report per-session command/token counts on sleep (default: off)",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="Forward --auto-approve to freefall-windows.exe so confirm.request prompts are approved automatically (default: off)",
    )
    parser.add_argument(
        "--emit-overlay",
        action="store_true",
        help="Pass STATE/LEVEL/QUIT lines through to stdout for freefall-overlay-live (status logs go to stderr)",
    )
    parser.add_argument(
        "--one-shot",
        action="store_true",
        help="Spawn a fresh freefall-windows.exe per command instead of keeping a warm --stdin session",
    )
    parser.add_argument(
        "--repaint-ms",
        type=int,
        default=DEFAULT_REPAINT_MS,
        help=f"Post-action capture delay in ms passed to freefall-windows.exe (default: {DEFAULT_REPAINT_MS})",
    )
    parser.add_argument(
        "--max-edge",
        type=int,
        default=DEFAULT_MAX_EDGE,
        help=f"Max encoded frame edge in px passed to freefall-windows.exe (default: {DEFAULT_MAX_EDGE})",
    )
    parser.add_argument(
        "--mode",
        choices=("background", "drive"),
        default=DEFAULT_MODE,
        help=f"Client input mode passed to freefall-windows.exe (default: {DEFAULT_MODE}; use drive for modifier shortcuts and real hover)",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=None,
        help="Pin screen capture to Windows display number N (e.g. 3 for \\\\.\\DISPLAY3)",
    )
    parser.add_argument(
        "--window",
        default=None,
        help="Bind only the single window of --app whose title contains this text (isolates it from other browser windows like Messages)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Feed a fake voice sequence and print exact freefall-windows commands without running them",
    )
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="Disable Pip earcons and TTS voice output",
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
    try:
        profile = load_profile(args.profile)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.mode == "drive" and _is_fullscreen_drive(args.app, args.mode):
        args.app = "auto"
    else:
        args.app = args.app or profile.app
    voice = (
        None
        if (args.dry_run or args.no_voice)
        else PipVoice(
            backend=os.environ.get("PIP_TTS_BACKEND") or profile.tts_backend,
            voice_id=os.environ.get("FREEFALL_PIP_VOICE") or profile.tts_voice,
            on_error=lambda msg: (sys.stderr.write(msg + "\n"), sys.stderr.flush()),
        )
    )
    bridge = VoiceToBrain(
        client_exe=args.client_exe,
        app=args.app,
        auto_app=args.auto_app,
        auto_window=args.auto_window,
        visual_windows=True if args.visual_window_discovery else None,
        vision_provider_spec=args.vision_provider,
        visual_consent=args.visual_window_consent,
        profile=profile,
        port=args.port,
        show_tokens=args.show_tokens,
        auto_approve=args.auto_approve,
        emit_overlay=args.emit_overlay,
        dry_run=args.dry_run,
        persistent=not args.one_shot,
        repaint_ms=args.repaint_ms,
        max_edge=args.max_edge,
        mode=args.mode,
        display=args.display,
        window=args.window,
        voice=voice,
    )

    if args.dry_run:
        mode = "one-shot" if args.one_shot else "persistent --stdin"
        bridge._say(
            f"[dry-run] voice_to_brain: app={args.app} port={args.port} mode={mode} "
            f"lines={len(DRY_RUN_SEQUENCE)} (no mic, no brain, no GUI)"
        )
        run_stream((line.replace("pip", profile.name) for line in DRY_RUN_SEQUENCE), bridge)
        bridge._say("[dry-run] voice_to_brain: OK")
        return 0

    run_stream(_iter_stdin(sys.stdin), bridge)
    return 0


if __name__ == "__main__":
    _configure_stdio()
    raise SystemExit(main())
