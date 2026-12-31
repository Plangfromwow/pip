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
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, TextIO

_REPO_ROOT = Path(__file__).resolve().parent
_RELEASE_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "release" / "freefall-windows.exe"
_DEBUG_CLIENT_EXE = _REPO_ROOT / "clients" / "target-win" / "debug" / "freefall-windows.exe"
DEFAULT_CLIENT_EXE = _RELEASE_CLIENT_EXE if _RELEASE_CLIENT_EXE.is_file() else _DEBUG_CLIENT_EXE
DEFAULT_APP = "chrome"
DEFAULT_PORT = 8765
DEFAULT_REPAINT_MS = 80
DEFAULT_MAX_EDGE = 480

# Mirrors clients/windows-voice/src/lib.rs.
_WAKE_PHRASES = ("hey pip", "hi pip", "ok pip", "okay pip")
_SLEEP_PHRASES = (
    "go to sleep pip",
    "pip go to sleep",
    "sleep pip",
)
_QUIT_COMMANDS = {"exit", "stop"}

_TOKENS_RE = re.compile(r"\b(\d[\d,]*)\s*(?:tok|tokens?)\b", re.IGNORECASE)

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
        parts = text.strip().split(None, 2)
        if len(parts) == 3:
            return parts[2].strip()
        return remainder

    return text.strip()


def build_client_command(
    client_exe: Path | str,
    *,
    port: int,
    app: str,
    text: str,
    auto_approve: bool = False,
    repaint_ms: int = DEFAULT_REPAINT_MS,
    max_edge: int | None = DEFAULT_MAX_EDGE,
) -> list[str]:
    """Build the single-shot freefall-windows CLI invocation for one heard command."""
    cmd = [
        str(client_exe),
        "--brain",
        f"ws://127.0.0.1:{port}/v1/session",
        "--mode",
        "background",
        "--private",
        app,
        "--text",
        text,
        "--repaint-ms",
        str(repaint_ms),
        "--yes",
    ]
    if max_edge is not None:
        cmd.extend(["--max-edge", str(max_edge)])
    if auto_approve:
        cmd.append("--auto-approve")
    return cmd


def build_persistent_client_command(
    client_exe: Path | str,
    *,
    port: int,
    app: str,
    auto_approve: bool = False,
    repaint_ms: int = DEFAULT_REPAINT_MS,
    max_edge: int | None = DEFAULT_MAX_EDGE,
) -> list[str]:
    """Build the persistent warm ``freefall-windows --stdin`` CLI invocation."""
    cmd = [
        str(client_exe),
        "--brain",
        f"ws://127.0.0.1:{port}/v1/session",
        "--mode",
        "background",
        "--private",
        app,
        "--stdin",
        "--repaint-ms",
        str(repaint_ms),
        "--yes",
    ]
    if max_edge is not None:
        cmd.extend(["--max-edge", str(max_edge)])
    if auto_approve:
        cmd.append("--auto-approve")
    return cmd


_OVERLAY_EVENT_PREFIXES = (
    ("OVERLAY_POINTER ", "POINTER "),
    ("OVERLAY_CLICK ", "CLICK "),
    ("OVERLAY_SAY ", "SAY "),
)


def _translate_overlay_event(line: str) -> str | None:
    """Translate a client OVERLAY_* stdout line into a live overlay command."""
    for src_prefix, dst_prefix in _OVERLAY_EVENT_PREFIXES:
        if line.startswith(src_prefix):
            payload = line[len(src_prefix) :].strip()
            if payload:
                return f"{dst_prefix}{payload}"
            return None
    return None


class _PersistentClient:
    """Manages one warm ``freefall-windows.exe --stdin`` child process."""

    def __init__(self, cmd: list[str], on_event: Callable[[str], None] | None = None) -> None:
        self.cmd = cmd
        self._on_event = on_event
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._ready = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._startup_lines: list[str] = []

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.alive:
            return
        self.close()
        self._lines = queue.Queue()
        self._ready = threading.Event()
        self._startup_lines = []
        self._proc = subprocess.Popen(
            self.cmd,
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
                    self._startup_lines.append(line)
                else:
                    overlay_line = _translate_overlay_event(line)
                    if overlay_line is not None and self._on_event is not None:
                        self._on_event(overlay_line)
                    self._lines.put(line)
        except Exception:
            pass
        finally:
            self._lines.put(None)

    def wait_ready(self, timeout_s: float = 15.0) -> tuple[bool, str]:
        if not self.alive:
            return False, "; ".join(self._startup_lines[-3:]) or "client not running"
        deadline = time.monotonic() + timeout_s
        while not self._ready.is_set():
            if not self.alive:
                return False, "; ".join(self._startup_lines[-3:]) or f"exited ({self._proc.returncode})"
            if time.monotonic() >= deadline:
                return False, "timed out waiting for client READY"
            self._ready.wait(timeout=0.05)
        return True, ""

    def run_command(self, text: str, timeout_s: float = 90.0) -> tuple[bool, list[str], str]:
        """Send one command line and collect output until TASK_OK or TASK_ERR."""
        if not self.alive:
            self.start()
        ok, err = self.wait_ready()
        if not ok:
            self.close()
            return False, [], err

        proc = self._proc
        assert proc is not None and proc.stdin is not None
        single_line = " ".join(text.splitlines()).strip()
        try:
            proc.stdin.write(single_line + "\n")
            proc.stdin.flush()
        except OSError as exc:
            self.close()
            return False, [], f"stdin write failed: {exc}"

        output_lines: list[str] = []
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
                return False, output_lines, "client closed stdout"
            if line == "TASK_OK":
                return True, output_lines, ""
            if line.startswith("TASK_ERR"):
                detail = line[len("TASK_ERR") :].strip() or "task failed"
                return False, output_lines, detail
            output_lines.append(line)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None and proc.poll() is None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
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
        app: str = DEFAULT_APP,
        port: int = DEFAULT_PORT,
        show_tokens: bool = False,
        auto_approve: bool = False,
        emit_overlay: bool = False,
        dry_run: bool = False,
        persistent: bool = True,
        repaint_ms: int = DEFAULT_REPAINT_MS,
        max_edge: int | None = DEFAULT_MAX_EDGE,
        out: TextIO | None = None,
        err: TextIO | None = None,
    ) -> None:
        self.client_exe = client_exe
        self.app = app
        self.port = port
        self.show_tokens = show_tokens
        self.auto_approve = auto_approve
        self.emit_overlay = emit_overlay
        self.dry_run = dry_run
        self.persistent = persistent
        self.repaint_ms = repaint_ms
        self.max_edge = max_edge
        self.out = sys.stdout if out is None else out
        self.err = sys.stderr if err is None else err
        self.awake = False
        self.session_commands = 0
        self.session_tokens = 0
        self.quit = False
        self._client: _PersistentClient | None = None
        self._io_lock = threading.Lock()
        self._cmd_queue: queue.Queue[str | None] = queue.Queue()
        self._cmd_worker: threading.Thread | None = None

    def _emit(self, line: str) -> None:
        """Write an overlay protocol line to stdout immediately when enabled."""
        if self.emit_overlay:
            with self._io_lock:
                self.out.write(line + "\n")
                self.out.flush()

    def _say(self, msg: str) -> None:
        target = self.err if self.emit_overlay else self.out
        with self._io_lock:
            target.write(msg + "\n")
            target.flush()

    def _warn(self, msg: str) -> None:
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
            command = self._cmd_queue.get()
            if command is None:
                return
            self._execute_command(command)

    def _warm_client(self) -> None:
        """Pre-start the persistent warm client as soon as Pip wakes."""
        if self.dry_run or not self.persistent or not self.client_exe.is_file():
            return
        if self._client is not None and self._client.alive:
            return
        cmd = build_persistent_client_command(
            self.client_exe,
            port=self.port,
            app=self.app,
            auto_approve=self.auto_approve,
            repaint_ms=self.repaint_ms,
            max_edge=self.max_edge,
        )
        self._client = _PersistentClient(cmd, on_event=self._emit)
        try:
            self._client.start()
        except OSError as exc:
            self._warn(f"[brain] failed to pre-start warm client: {exc}")
            self._client = None

    def _close_client(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _print_session_summary(self, reason: str) -> None:
        if not self.show_tokens or self.session_commands == 0:
            return
        cmd_word = "command" if self.session_commands == 1 else "commands"
        if self.session_tokens > 0:
            self._say(
                f"[tokens] {reason}: {self.session_commands} {cmd_word}, "
                f"{self.session_tokens:,} tok reported by client"
            )
        else:
            self._say(
                f"[tokens] {reason}: {self.session_commands} {cmd_word} sent to brain "
                f"(check brain log for exact agy token counts)"
            )

    def handle_line(self, raw: str) -> None:
        line = raw.strip()
        if not line:
            return

        if line.upper() == "QUIT":
            self._close_client()
            self._print_session_summary("quit")
            self._say("[voice] quit")
            self._emit("QUIT")
            self.quit = True
            return

        if line.startswith("LEVEL "):
            self._emit(line)
            return

        if line.startswith(("SHOW ", "POINTER ", "CLICK ", "SAY ", "BUBBLE ")):
            self._emit(line)
            return

        if line in ("DONE", "FAIL") or line.startswith(("DONE ", "FAIL ")):
            self._emit(line)
            return

        if line.startswith("STATE "):
            self._emit(line)
            rest = line[len("STATE ") :].strip()
            kind, _, text = rest.partition(" ")
            kind_l = kind.lower()
            text = text.strip()

            if kind_l == "awake":
                if not self.awake:
                    self._say("[voice] awake (warming persistent client...)")
                    self._warm_client()
                self.awake = True
                return

            if kind_l == "listening":
                if not self.awake:
                    self._warm_client()
                self.awake = True
                return

            if kind_l == "asleep":
                if self.awake:
                    self._close_client()
                    self._print_session_summary("session")
                    self._say("[voice] asleep (0 tokens while idle)")
                self.awake = False
                self.session_commands = 0
                self.session_tokens = 0
                return

            if kind_l == "heard":
                self._handle_heard(text)
                return

        if line.startswith("ERROR"):
            self._warn(f"[voice] {line}")

    def _collect_tokens(self, text: str) -> None:
        for match in _TOKENS_RE.finditer(text):
            try:
                self.session_tokens += int(match.group(1).replace(",", ""))
            except ValueError:
                pass

    def _handle_heard(self, text: str) -> None:
        # freefall-windows-voice emits `STATE heard <text>` BEFORE `STATE awake`
        # when the user speaks an inline wake+command in one breath ("hey pip
        # click refresh"). Wake immediately instead of dropping the command!
        if not self.awake:
            normalized = normalize_transcript(text)
            remainder = _strip_wake_prefix_normalized(normalized)
            if remainder is None:
                # Asleep: 0 tokens, ignore normal speech.
                return
            self.awake = True
            self._say("[voice] awake (warming persistent client...)")
            self._warm_client()
            if not remainder:
                return

        command = clean_command_text(text)
        if not command:
            return

        self.session_commands += 1

        if self.dry_run:
            if self.persistent:
                cmd = build_persistent_client_command(
                    self.client_exe,
                    port=self.port,
                    app=self.app,
                    auto_approve=self.auto_approve,
                    repaint_ms=self.repaint_ms,
                    max_edge=self.max_edge,
                )
                self._say(f"[dry-run] {subprocess.list2cmdline(cmd)}  << {command!r}")
            else:
                cmd = build_client_command(
                    self.client_exe,
                    port=self.port,
                    app=self.app,
                    text=command,
                    auto_approve=self.auto_approve,
                    repaint_ms=self.repaint_ms,
                    max_edge=self.max_edge,
                )
                self._say(f"[dry-run] {subprocess.list2cmdline(cmd)}")
            return

        # Dispatch off the stdin thread so LEVEL/STATE overlay lines keep
        # flowing at full framerate while the brain executes the command.
        self._ensure_worker()
        self._cmd_queue.put(command)

    def _execute_command(self, command: str) -> None:
        self._say(f"[brain] -> {command!r} (--private {self.app})")
        self._emit(f"STATE heard running: {command}")
        if not self.client_exe.is_file():
            self._warn(f"[brain] missing client exe: {self.client_exe}")
            self._emit("STATE heard failed")
            return

        t0 = time.perf_counter()
        if self.persistent:
            self._warm_client()
            if self._client is not None:
                ok, out_lines, err_msg = self._client.run_command(command)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                joined = "\n".join(out_lines)
                if joined:
                    self._collect_tokens(joined)
                last_line = out_lines[-1].strip() if out_lines else ""
                if ok:
                    suffix = f" | {last_line}" if last_line else ""
                    self._say(f"[brain] ok ({elapsed_ms:.0f} ms){suffix}")
                    self._emit("STATE awake done")
                else:
                    detail = err_msg or last_line
                    suffix = f" | {detail}" if detail else ""
                    self._say(f"[brain] failed ({elapsed_ms:.0f} ms){suffix}")
                    self._emit("STATE heard failed")
                return

        cmd = build_client_command(
            self.client_exe,
            port=self.port,
            app=self.app,
            text=command,
            auto_approve=self.auto_approve,
            repaint_ms=self.repaint_ms,
            max_edge=self.max_edge,
        )
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as exc:
            self._warn(f"[brain] failed to run client: {exc}")
            self._emit("STATE heard failed")
            return

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        client_out = (proc.stdout or "").strip()
        if client_out:
            self._collect_tokens(client_out)
            for out_line in client_out.splitlines():
                overlay_line = _translate_overlay_event(out_line)
                if overlay_line is not None:
                    self._emit(overlay_line)
            last_line = client_out.splitlines()[-1].strip()
        else:
            last_line = ""

        if proc.returncode == 0:
            suffix = f" | {last_line}" if last_line else ""
            self._say(f"[brain] ok ({elapsed_ms:.0f} ms){suffix}")
            self._emit("STATE awake done")
        else:
            suffix = f" | {last_line}" if last_line else ""
            self._say(f"[brain] failed (exit {proc.returncode}, {elapsed_ms:.0f} ms){suffix}")
            self._emit("STATE heard failed")

    def finish(self) -> None:
        if self._cmd_worker is not None:
            self._cmd_queue.put(None)
            self._cmd_worker.join(timeout=2.0)
            self._cmd_worker = None
        self._close_client()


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
    parser.add_argument(
        "--app",
        default=DEFAULT_APP,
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
        "--dry-run",
        action="store_true",
        help="Feed a fake voice sequence and print exact freefall-windows commands without running them",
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
    args = build_parser().parse_args(argv)
    bridge = VoiceToBrain(
        client_exe=args.client_exe,
        app=args.app,
        port=args.port,
        show_tokens=args.show_tokens,
        auto_approve=args.auto_approve,
        emit_overlay=args.emit_overlay,
        dry_run=args.dry_run,
        persistent=not args.one_shot,
        repaint_ms=args.repaint_ms,
        max_edge=args.max_edge,
    )

    if args.dry_run:
        mode = "one-shot" if args.one_shot else "persistent --stdin"
        bridge._say(
            f"[dry-run] voice_to_brain: app={args.app} port={args.port} mode={mode} "
            f"lines={len(DRY_RUN_SEQUENCE)} (no mic, no brain, no GUI)"
        )
        run_stream(DRY_RUN_SEQUENCE, bridge)
        bridge._say("[dry-run] voice_to_brain: OK")
        return 0

    run_stream(_iter_stdin(sys.stdin), bridge)
    return 0


if __name__ == "__main__":
    _configure_stdio()
    raise SystemExit(main())
