#!/usr/bin/env python3
"""Live voice bridge: freefall-windows-voice -> AgyProvider -> freefall-overlay-live.

Reads overlay protocol lines from stdin (from
``freefall-windows-voice --live --emit-overlay --use-dictation``), forwards
them immediately to stdout (to ``freefall-overlay-live``), and sends heard
commands that the offline voice client does not handle itself to the local
``agy`` CLI provider. The model is asked for at most one ``SHOW <shape>``
command plus a short subtitle.

Token usage is always counted per wake-to-sleep session; pass ``--show-tokens``
to display it on the overlay and print a one-line summary on sleep.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path
from typing import Any, Iterable, TextIO

_REPO_ROOT = Path(__file__).resolve().parent
_SRC = str(_REPO_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

DEFAULT_MODEL = "gemini-helium-low"
VALID_SHAPES = ("circle", "box", "arrow", "highlight", "clear")

SYSTEM_PROMPT = (
    "You control a desktop overlay. Reply with ONE overlay command at most: "
    "SHOW circle, SHOW box, SHOW arrow, SHOW highlight, or SHOW clear. "
    "You may add a short reply of at most 5 words. No markdown, no extra lines."
)

# Mirrors clients/windows-voice/src/lib.rs (wake/sleep phrases, shortcuts, quit).
_WAKE_PHRASES = ("hey pip", "hi pip", "ok pip", "okay pip")
_SLEEP_PHRASES = (
    "go to sleep pip",
    "pip go to sleep",
    "sleep pip",
)
_SHORTCUTS = {
    "draw a circle": "circle",
    "circle": "circle",
    "draw a box": "box",
    "box": "box",
    "draw an arrow": "arrow",
    "arrow": "arrow",
    "highlight": "highlight",
    "clear": "clear",
    "clear screen": "clear",
}
_QUIT_COMMANDS = {"exit", "stop"}

_SHOW_RE = re.compile(r"\bshow\s*:?\s*(circle|box|arrow|highlight|clear)\b", re.IGNORECASE)
_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*")


# ---------------------------------------------------------------------------
# Phrase classification (kept in sync with the Rust voice client)
# ---------------------------------------------------------------------------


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
    for idx, _ in _iter_phrase_matches(normalized, phrase):
        before_ok = idx == 0 or normalized[idx - 1] == " "
        end = idx + len(phrase)
        after_ok = end == len(normalized) or normalized[end] == " "
        if before_ok and after_ok:
            return True
    return False


def _iter_phrase_matches(text: str, phrase: str):
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx < 0:
            return
        yield idx, idx + len(phrase)
        start = idx + 1


def _strip_wake_prefix_normalized(normalized: str) -> str | None:
    """Return the text after a leading wake phrase, '' for just the wake phrase,
    or None when there is no leading wake phrase."""
    for wake in _WAKE_PHRASES:
        if normalized == wake:
            return ""
        if normalized.startswith(wake + " "):
            return normalized[len(wake) + 1 :]
    return None


def strip_wake_prefix(text: str) -> str:
    """Drop a leading 'hey pip' style wake phrase from a transcript."""
    normalized = normalize_transcript(text)
    remainder = _strip_wake_prefix_normalized(normalized)
    if not remainder:
        return text.strip()
    parts = text.split()
    if len(parts) > 2:
        return " ".join(parts[2:]).strip()
    return text.strip()


def is_wake_only(text: str) -> bool:
    return _strip_wake_prefix_normalized(normalize_transcript(text)) == ""


def is_sleep_phrase(text: str) -> bool:
    normalized = normalize_transcript(text)
    return any(_contains_exact_phrase(normalized, phrase) for phrase in _SLEEP_PHRASES)


def shortcut_for(text: str) -> str | None:
    """The built-in SHOW action the offline voice client handles, if any."""
    normalized = normalize_transcript(text)
    remainder = _strip_wake_prefix_normalized(normalized)
    if remainder is not None:
        return _SHORTCUTS.get(remainder)
    return _SHORTCUTS.get(normalized)


def needs_model(text: str, *, all_commands: bool = False) -> bool:
    """True when a heard transcript should be sent to the model."""
    normalized = normalize_transcript(text)
    if not normalized:
        return False

    remainder = _strip_wake_prefix_normalized(normalized)
    if remainder is not None:
        if not remainder:
            return False
        if remainder in _QUIT_COMMANDS:
            return False
        if not all_commands and remainder in _SHORTCUTS:
            return False
        return True

    if any(_contains_exact_phrase(normalized, phrase) for phrase in _SLEEP_PHRASES):
        return False
    if normalized in _QUIT_COMMANDS:
        return False
    if not all_commands and normalized in _SHORTCUTS:
        return False
    return True


# ---------------------------------------------------------------------------
# Model reply parsing
# ---------------------------------------------------------------------------


def parse_model_reply(reply: str) -> tuple[str | None, str]:
    """Parse a model reply into ``(show_command_or_None, short_reply)``.

    The overlay command is the first ``SHOW <shape>`` anywhere in the reply;
    the short reply is the remaining text, stripped of markdown/punctuation and
    capped at 5 words.
    """
    text = _FENCE_RE.sub(" ", reply or "")
    text = text.replace("`", " ")
    match = _SHOW_RE.search(text)
    show = f"SHOW {match.group(1).lower()}" if match else None
    cleaned = _SHOW_RE.sub(" ", text)
    cleaned = cleaned.replace("**", " ").replace("__", " ")
    cleaned = " ".join(cleaned.split())
    cleaned = cleaned.strip(" \t\r\n\"'\u201c\u201d\u2018\u2019.,;:!-\u2013\u2014")
    words = cleaned.split()
    if len(words) > 5:
        words = words[:5]
    return show, " ".join(words)


# ---------------------------------------------------------------------------
# Provider helpers
# ---------------------------------------------------------------------------


def make_provider(model: str) -> Any:
    """Create the real ``agy:<model>`` provider (never touches credentials)."""
    from freefall.providers import get_provider

    provider = get_provider(f"agy:{model}")
    return provider


async def _collect_reply(provider: Any, text: str) -> str:
    from freefall.types import Message

    messages = [
        Message(role="system", content=SYSTEM_PROMPT),
        Message(role="user", content=text),
    ]
    chunks: list[str] = []
    async for chunk in provider.stream(messages):
        chunks.append(str(chunk))
    return "".join(chunks)


_SHARED_LOOP: asyncio.AbstractEventLoop | None = None


def _get_loop() -> asyncio.AbstractEventLoop:
    """Reuse one persistent asyncio event loop so AgyProvider's warm stream worker stays alive."""
    global _SHARED_LOOP
    if _SHARED_LOOP is None or _SHARED_LOOP.is_closed():
        _SHARED_LOOP = asyncio.new_event_loop()
    return _SHARED_LOOP


def call_provider(provider: Any, text: str) -> str:
    """Run one provider turn synchronously on the persistent event loop."""
    return _get_loop().run_until_complete(_collect_reply(provider, text))


def warm_provider_sync(provider: Any) -> None:
    """Best-effort warm-up of AgyProvider's stream worker on the persistent loop."""
    warm = getattr(provider, "warm", None)
    if callable(warm):
        try:
            _get_loop().run_until_complete(warm())
        except Exception:
            pass


class _DryTiming:
    def __init__(self) -> None:
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None


class DryRunProvider:
    """Deterministic stand-in for AgyProvider used by --dry-run (never calls agy)."""

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        self.model = model
        self.name = f"agy:{model}"
        self.timing = _DryTiming()
        self.calls: list[str] = []

    async def stream(self, messages: Any, *, images: Any = (), tools: Any = (), max_tokens: int = 800):
        del images, tools, max_tokens
        user_text = messages[-1].content if messages else ""
        self.calls.append(user_text)
        low = user_text.lower()
        if "circle" in low:
            reply = "SHOW circle\nCircle is up"
        elif "arrow" in low:
            reply = "SHOW arrow\nArrow points there"
        elif "highlight" in low:
            reply = "SHOW highlight\nHighlighting the center"
        elif "clear" in low or "erase" in low:
            reply = "SHOW clear\nOverlay cleared"
        else:
            reply = "SHOW box\nHere is your box"
        self.timing.input_tokens = 412
        self.timing.output_tokens = 21
        yield reply


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------


DRY_RUN_SEQUENCE = [
    "STATE asleep",
    "LEVEL 0.05",
    "STATE heard hey pip",
    "STATE awake",
    "LEVEL 0.62",
    "STATE listening",
    "LEVEL 0.10",
    "STATE awake",
    "STATE heard draw a circle",
    "SHOW circle",
    "STATE heard highlight the center of the screen",
    "STATE heard make a box around the chart",
    "STATE heard go to sleep pip",
    "STATE asleep",
    "STATE heard ok pip",
    "STATE awake",
    "STATE heard explain what you see",
    "STATE heard sleep pip",
    "STATE asleep",
    "QUIT",
]


def _fmt_int(value: int) -> str:
    return f"{int(value):,}"


def _call_word(calls: int) -> str:
    return "call" if calls == 1 else "calls"


class Bridge:
    """Line-oriented bridge between the voice client and the overlay."""

    def __init__(
        self,
        provider: Any,
        *,
        out: TextIO,
        err: TextIO,
        model: str = DEFAULT_MODEL,
        show_tokens: bool = False,
        all_commands: bool = False,
    ) -> None:
        self.provider = provider
        self.out = out
        self.err = err
        self.model = model
        self.show_tokens = show_tokens
        self.all_commands = all_commands
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.quit = False

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    # -- output helpers ----------------------------------------------------

    def _emit(self, line: str) -> None:
        self.out.write(line + "\n")
        self.out.flush()

    def _log(self, message: str) -> None:
        self.err.write(f"[agy_voice_bridge] {message}\n")
        self.err.flush()

    def _tok_note(self) -> str:
        return f"({_fmt_int(self.total_tokens)} tok)"

    def _with_tok(self, line: str) -> str:
        if not self.show_tokens:
            return line
        return f"{line} {self._tok_note()}"

    def _reset_usage(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    # -- protocol ----------------------------------------------------------

    def handle_line(self, raw: str) -> None:
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            return

        if stripped.upper() == "QUIT":
            self._emit("QUIT")
            self.quit = True
            return

        if stripped.startswith("STATE "):
            rest = stripped[len("STATE ") :].strip()
            kind, _, text = rest.partition(" ")
            kind_l = kind.lower()
            text = text.strip()
            if kind_l == "heard":
                self._handle_heard(text)
                return
            if kind_l == "awake":
                base = f"STATE awake {text}" if text else "STATE awake"
                self._emit(self._with_tok(base))
                warm_provider_sync(self.provider)
                return
            if kind_l == "listening":
                self._emit(f"STATE listening {text}" if text else "STATE listening")
                return
            if kind_l == "asleep":
                self._handle_asleep()
                return

        # LEVEL, SHOW, ERROR, STATE <other>, and unknown lines pass through.
        self._emit(line)

    def _handle_asleep(self) -> None:
        if self.show_tokens and self.calls >= 1:
            total = self.total_tokens
            word = _call_word(self.calls)
            self._emit(f"STATE asleep {_fmt_int(total)} tok ({self.calls} {word})")
            self._log(
                f"session: {self.calls} {word}, {_fmt_int(total)} tokens "
                f"({_fmt_int(self.input_tokens)} in / {_fmt_int(self.output_tokens)} out) "
                f"[agy:{self.model}]"
            )
        else:
            self._emit("STATE asleep")
        self._reset_usage()

    def _handle_heard(self, text: str) -> None:
        if not text:
            self._emit("STATE heard")
            return

        self._emit(self._with_tok(f"STATE heard {text}"))

        if not needs_model(text, all_commands=self.all_commands):
            return

        prompt = strip_wake_prefix(text) or text
        try:
            reply = call_provider(self.provider, prompt)
        except Exception as exc:  # provider errors must never kill the live bridge
            self._log(f"provider error: {exc}")
            return

        self.calls += 1
        timing = getattr(self.provider, "timing", None)
        input_tokens = getattr(timing, "input_tokens", None)
        output_tokens = getattr(timing, "output_tokens", None)
        self.input_tokens += int(input_tokens or 0)
        self.output_tokens += int(output_tokens or 0)

        show, short = parse_model_reply(reply)
        if show:
            self._emit(show)
        if short:
            self._emit(self._with_tok(f"STATE heard {short}"))
        elif not show:
            self._log(f"empty model reply for {text!r}")

    def finish(self) -> None:
        if self.show_tokens and self.calls >= 1:
            word = _call_word(self.calls)
            self._log(
                f"session ended before sleep: {self.calls} {word}, "
                f"{_fmt_int(self.total_tokens)} tokens "
                f"({_fmt_int(self.input_tokens)} in / {_fmt_int(self.output_tokens)} out) "
                f"[agy:{self.model}]"
            )


def run_stream(
    lines: Iterable[str],
    provider: Any,
    *,
    out: TextIO,
    err: TextIO,
    model: str = DEFAULT_MODEL,
    show_tokens: bool = False,
    all_commands: bool = False,
) -> Bridge:
    bridge = Bridge(
        provider,
        out=out,
        err=err,
        model=model,
        show_tokens=show_tokens,
        all_commands=all_commands,
    )
    for raw in lines:
        bridge.handle_line(raw)
        if bridge.quit:
            break
    bridge.finish()
    return bridge


def _iter_stdin(stream: TextIO):
    while True:
        line = stream.readline()
        if not line:
            break
        yield line


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bridge freefall-windows-voice overlay lines to the local agy CLI.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"agy model id (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--show-tokens",
        action="store_true",
        help="append awake/heard token counts and emit a sleep summary (default: off)",
    )
    parser.add_argument(
        "--all-commands",
        action="store_true",
        help="send every heard command to the model, even built-in SHOW shortcuts",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="feed a built-in fake sequence through a mocked provider; never calls agy",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    if args.dry_run:
        provider = DryRunProvider(args.model)
        stderr.write(
            f"[agy_voice_bridge] dry-run: {len(DRY_RUN_SEQUENCE)} fake lines, "
            f"provider {provider.name} (no agy call)\n"
        )
        stderr.flush()
        run_stream(
            DRY_RUN_SEQUENCE,
            provider,
            out=stdout,
            err=stderr,
            model=args.model,
            show_tokens=args.show_tokens,
            all_commands=args.all_commands,
        )
        stderr.write("[agy_voice_bridge] dry-run: OK\n")
        stderr.flush()
        return 0

    try:
        provider = make_provider(args.model)
    except Exception as exc:
        stderr.write(f"[agy_voice_bridge] could not create provider agy:{args.model}: {exc}\n")
        stderr.flush()
        return 1

    run_stream(
        _iter_stdin(stdin),
        provider,
        out=stdout,
        err=stderr,
        model=args.model,
        show_tokens=args.show_tokens,
        all_commands=args.all_commands,
    )
    return 0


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


if __name__ == "__main__":
    _configure_stdio()
    raise SystemExit(main())
