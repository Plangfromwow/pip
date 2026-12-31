#!/usr/bin/env python3
"""Fast, low-CPU voice and procedural earcon engine for Pip (Freefall Windows).

Designed for weak CPU-only Windows machines:
1. Zero-CPU procedural earcons (gentle harmonic chimes synthesized once in
   memory as 24 kHz mono 16-bit WAV and played asynchronously via ``winsound``).
2. Tiered fast cloud / neural TTS with HTTP keep-alive and zero heavy local
   models (auto-selects Cartesia -> ElevenLabs -> Deepgram -> OpenAI -> Gemini
   -> edge-tts -> none; Windows SAPI is opt-in only).
3. Two-tier phrase cache (in-memory + disk under ``~/.cache/freefall/pip-voice``)
   so repeated short replies ("Ready.", "On it.", "Done.") play in <5 ms with
   zero network calls.
4. Non-blocking worker queue with instant barge-in (``stop()`` /
   ``speak(..., interrupt=True)``) so Pip never talks over the user.

No vendor SDKs are required; HTTP calls use ``httpx`` (already installed in
Freefall). Never logs or prints API key values.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import hashlib
import importlib.util
import io
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is installed in Freefall
    httpx = None  # type: ignore[assignment]

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows
    winsound = None  # type: ignore[assignment]


DEFAULT_SAMPLE_RATE = 24_000
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "freefall" / "pip-voice"
DEFAULT_HTTP_TIMEOUT_S = 12.0
DEFAULT_MAX_SPEECH_CHARS = 240
DEFAULT_MAX_SPEECH_SENTENCES = 3

CORE_PHRASES: tuple[str, ...] = (
    "Ready.",
    "On it.",
    "Done.",
    "Going to sleep.",
    "Cancelled.",
    "Allow or cancel?",
)

# Auto-selection priority: ultra-low-latency dedicated TTS first, then
# general cloud APIs, then free neural edge-tts. SAPI is intentionally opt-in.
AUTO_BACKEND_ORDER: tuple[str, ...] = (
    "cartesia",
    "elevenlabs",
    "deepgram",
    "openai",
    "gemini",
    "edge",
)

ALL_BACKENDS: tuple[str, ...] = AUTO_BACKEND_ORDER + ("sapi", "none")

# Endpoint & model defaults (verified Dec 2026).
CARTESIA_ENDPOINT = "https://api.cartesia.ai/tts/bytes"
CARTESIA_API_VERSION = "2026-08-14"
DEFAULT_CARTESIA_MODEL = "sonic-3.6"
DEFAULT_CARTESIA_VOICE = "db6b0ed5-d5d3-463d-ae85-518a07d3c2b4"

ELEVENLABS_BASE_URL = "https://api.elevenlabs.io/v1/text-to-speech"
DEFAULT_ELEVENLABS_MODEL = "eleven_flash_v2_5"
DEFAULT_ELEVENLABS_VOICE = "JBFqnCBsd6RMkjVDRZzb"

DEEPGRAM_ENDPOINT = "https://api.deepgram.com/v1/speak"
DEFAULT_DEEPGRAM_VOICE = "aura-2-thalia-en"

OPENAI_ENDPOINT = "https://api.openai.com/v1/audio/speech"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini-tts"
DEFAULT_OPENAI_VOICE = "sage"

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_GEMINI_VOICE = "Kore"

DEFAULT_EDGE_VOICE = "en-US-AriaNeural"
DEFAULT_SAPI_VOICE = ""

# ---------------------------------------------------------------------------
# Environment helpers (never reveal values)
# ---------------------------------------------------------------------------


def _read_windows_registry_env(name: str) -> str | None:
    """Read a User or Machine env var from the Windows registry if present."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    locations = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    )
    for hive, subkey in locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def get_env_value(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
    check_registry: bool = True,
) -> str | None:
    """Return a non-empty env var from ``env``/``os.environ`` (or Windows registry)."""
    source = os.environ if env is None else env
    val = source.get(name)
    if isinstance(val, str) and val.strip():
        return val.strip()
    if check_registry and env is None:
        return _read_windows_registry_env(name)
    return None


def has_env_key(
    *names: str,
    env: Mapping[str, str] | None = None,
    check_registry: bool = True,
) -> bool:
    return any(get_env_value(n, env=env, check_registry=check_registry) for n in names)


def _package_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


# ---------------------------------------------------------------------------
# WAV helpers
# ---------------------------------------------------------------------------


def is_wav_bytes(data: bytes) -> bool:
    """Return True if ``data`` starts with a RIFF/WAVE header."""
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def pcm16_to_wav(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = 1,
) -> bytes:
    """Wrap raw signed 16-bit little-endian PCM bytes in a RIFF/WAVE container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _parse_sample_rate_from_mime(mime_type: str, default: int = DEFAULT_SAMPLE_RATE) -> int:
    match = re.search(r"rate\s*=\s*(\d+)", mime_type or "", re.IGNORECASE)
    if not match:
        return default
    rate = int(match.group(1))
    if 8_000 <= rate <= 96_000:
        return rate
    return default


def _mp3_to_wav_ffmpeg(mp3_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
    """Convert MP3 bytes to mono 16-bit PCM WAV using ffmpeg over stdio pipes.

    Outputs raw ``s16le`` PCM and wraps it via Python's ``wave`` module so the
    RIFF/data chunk sizes are exact (``ffmpeg -f wav pipe:1`` writes
    ``0xFFFFFFFF`` sizes because stdout is non-seekable).
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TTSError("edge-tts returned MP3 and ffmpeg is not installed on PATH")
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-acodec",
            "pcm_s16le",
            "pipe:1",
        ],
        input=mp3_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise TTSError(f"ffmpeg MP3->WAV conversion failed: {err or proc.returncode}")
    return pcm16_to_wav(proc.stdout, sample_rate=sample_rate, channels=1)


# ---------------------------------------------------------------------------
# Text sanitization for fast, natural speech
# ---------------------------------------------------------------------------

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.|mailto:)[^)]+\)", re.IGNORECASE)
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\\\s\"']+\\){2,}([^\\\s\"']+)")
_POSIX_PATH_RE = re.compile(r"(?<!\w)/(?:[^/\s\"']+/){2,}([^/\s\"']+)")
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+", re.MULTILINE)
_MD_DECOR_RE = re.compile(r"\*{1,3}|~{1,2}|(?<!\w)_{1,3}|_{1,3}(?!\w)")
_MULTI_PUNCT_RE = re.compile(r"([!?.,;:])\1+")
_ELLIPSIS_RE = re.compile(r"\.{2,}|\u2026+")
_NON_SPEECH_RE = re.compile(r"[\x00-\x1f\x7f<>|\\^{}\[\]]")
_SPACE_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def sanitize_for_speech(
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_SPEECH_CHARS,
    max_sentences: int = DEFAULT_MAX_SPEECH_SENTENCES,
) -> str:
    """Strip markdown/code/URLs and cap length so Pip stays snappy and natural."""
    if not text:
        return ""

    s = _FENCED_CODE_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub(" ", s)
    s = _WIN_PATH_RE.sub(r"\1", s)
    s = _POSIX_PATH_RE.sub(r"\1", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _MD_HEADING_RE.sub("", s)
    s = _MD_LIST_RE.sub("", s)
    s = _MD_DECOR_RE.sub("", s)
    s = _ELLIPSIS_RE.sub(".", s)
    s = _MULTI_PUNCT_RE.sub(r"\1", s)
    s = _NON_SPEECH_RE.sub(" ", s)
    # Remove stray emojis/symbols outside basic Latin + common punctuation.
    s = "".join(
        ch
        for ch in s
        if ord(ch) < 0x2000 or ch in ("\u2013", "\u2014", "\u2018", "\u2019", "\u201c", "\u201d")
    )
    s = _SPACE_RE.sub(" ", s).strip()
    # Collapse spaces before punctuation left by stripped tokens, without splitting filenames like notes.md.
    s = re.sub(r"\s+([,.!?;:])", r"\1", s)
    s = re.sub(r"([,!?;:])(?=[A-Za-z])", r"\1 ", s)
    s = re.sub(r"(\.)(?=[A-Z])", r"\1 ", s)
    s = _SPACE_RE.sub(" ", s).strip()

    if not s or not any(ch.isalnum() for ch in s):
        return ""

    if max_sentences > 0:
        sentences = [part.strip() for part in _SENTENCE_SPLIT_RE.split(s) if part.strip()]
        if len(sentences) > max_sentences:
            s = " ".join(sentences[:max_sentences])

    if max_chars > 0 and len(s) > max_chars:
        cut = s[:max_chars]
        # Prefer ending on a sentence boundary inside the window.
        best_sent = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        if best_sent >= max_chars // 2:
            s = cut[: best_sent + 1].strip()
        else:
            last_space = cut.rfind(" ")
            s = (cut[:last_space] if last_space > 0 else cut).rstrip(" ,;:-")
            if s and s[-1] not in ".!?":
                s += "."

    return s


def normalize_cache_text(text: str) -> str:
    """Canonical form used for phrase cache hashing."""
    return _SPACE_RE.sub(" ", (text or "").strip().lower())


# ---------------------------------------------------------------------------
# Audio playback (winsound primary on Windows, sounddevice fallback, safe mute)
# ---------------------------------------------------------------------------


class AudioPlayer:
    """Non-blocking WAV playback with instant purge/stop and silent mode."""

    def __init__(
        self,
        *,
        mute: bool = False,
        dry_run: bool = False,
        backend: str = "auto",
        play_fn: Callable[[bytes], None] | None = None,
        stop_fn: Callable[[], None] | None = None,
    ) -> None:
        self.mute = mute
        self.dry_run = dry_run
        self._backend = backend
        self._play_fn = play_fn
        self._stop_fn = stop_fn
        self._lock = threading.Lock()
        # Hold reference / temp file while winsound plays asynchronously.
        self._active_buf: bytes | None = None
        self._temp_wav: str | None = None
        self._used_sounddevice = False
        self.play_count = 0
        self.stop_count = 0

    @property
    def silent(self) -> bool:
        return self.mute or self.dry_run

    @property
    def backend_name(self) -> str:
        if self.silent:
            return "silent"
        if self._play_fn is not None:
            return "custom"
        if self._backend == "auto":
            if sys.platform == "win32" and winsound is not None:
                return "winsound"
            if _package_available("sounddevice"):
                return "sounddevice"
            return "none"
        return self._backend

    def play_wav(self, wav_bytes: bytes, *, block: bool = False) -> bool:
        """Play RIFF/WAVE bytes. Returns True if playback was dispatched."""
        if not wav_bytes or self.silent:
            return False

        with self._lock:
            self.play_count += 1
            if self._play_fn is not None:
                self._active_buf = wav_bytes
                self._play_fn(wav_bytes)
                return True

            mode = self.backend_name
            if mode == "winsound" and winsound is not None:
                self._active_buf = wav_bytes
                self._used_sounddevice = False
                if block:
                    flags = winsound.SND_MEMORY | winsound.SND_NODEFAULT
                    try:
                        winsound.PlaySound(wav_bytes, flags)
                        return True
                    except RuntimeError:
                        return False
                # Python's winsound forbids SND_MEMORY | SND_ASYNC ("Cannot play
                # asynchronously from memory"), so async playback uses a temp WAV file.
                return self._play_winsound_async_file(wav_bytes)

            if mode == "sounddevice":
                return self._play_via_sounddevice(wav_bytes, block=block)

            return False

    def _cleanup_temp_wav(self, path: str | None) -> None:
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            pass

    def _play_winsound_async_file(self, wav_bytes: bytes) -> bool:
        prev = self._temp_wav
        fd, path = tempfile.mkstemp(prefix="pip-play-", suffix=".wav")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes)
        except OSError:
            self._cleanup_temp_wav(path)
            return False
        flags = winsound.SND_FILENAME | winsound.SND_NODEFAULT | winsound.SND_ASYNC
        try:
            winsound.PlaySound(path, flags)
            self._temp_wav = path
            self._cleanup_temp_wav(prev)
            return True
        except RuntimeError:
            self._cleanup_temp_wav(path)
            return self._play_via_sounddevice(wav_bytes, block=False)

    def _play_via_sounddevice(self, wav_bytes: bytes, *, block: bool) -> bool:
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError:
            return False

        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                channels = wf.getnchannels()
                rate = wf.getframerate()
                frames = wf.readframes(wf.getnframes())
            pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
            if channels > 1:
                pcm = pcm.reshape(-1, channels)
            self._used_sounddevice = True
            sd.play(pcm, samplerate=rate, blocking=block)
            return True
        except Exception:
            return False

    def stop(self) -> None:
        """Immediately halt any active playback."""
        with self._lock:
            self.stop_count += 1
            self._active_buf = None
            if self._stop_fn is not None:
                self._stop_fn()
                return
            if self.silent:
                return
            if winsound is not None and self.backend_name == "winsound":
                try:
                    winsound.PlaySound(None, winsound.SND_PURGE)
                except RuntimeError:
                    pass
                prev, self._temp_wav = self._temp_wav, None
                self._cleanup_temp_wav(prev)
            if self._used_sounddevice:
                self._used_sounddevice = False
                try:
                    import sounddevice as sd

                    sd.stop()
                except Exception:
                    pass

    def __del__(self) -> None:
        self._cleanup_temp_wav(getattr(self, "_temp_wav", None))


# ---------------------------------------------------------------------------
# Zero-CPU procedural earcons (warm harmonic plucks/chimes, pure stdlib)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _ToneNote:
    freq_hz: float
    start_s: float
    duration_s: float
    gain: float = 1.0
    freq_end_hz: float | None = None


def _render_notes_wav(
    notes: Iterable[_ToneNote],
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    peak: float = 0.28,
) -> bytes:
    """Synthesize soft harmonic chimes with raised-cosine attack & exp decay."""
    note_list = list(notes)
    if not note_list:
        return pcm16_to_wav(b"", sample_rate=sample_rate)

    total_s = max(n.start_s + n.duration_s for n in note_list) + 0.015
    total_samples = max(1, int(round(total_s * sample_rate)))
    buf = [0.0] * total_samples

    for n in note_list:
        start_idx = max(0, int(round(n.start_s * sample_rate)))
        length = max(1, int(round(n.duration_s * sample_rate)))
        attack = max(1, min(length // 3, int(round(0.008 * sample_rate))))
        release = max(1, min(length // 2, int(round(0.025 * sample_rate))))
        phase = 0.0
        for i in range(length):
            idx = start_idx + i
            if idx >= total_samples:
                break
            t_norm = i / length
            freq = (
                n.freq_hz
                if n.freq_end_hz is None
                else n.freq_hz + (n.freq_end_hz - n.freq_hz) * t_norm
            )
            phase += 2.0 * math.pi * freq / sample_rate

            # Soft raised-cosine attack + warm exponential decay + gentle tail.
            if i < attack:
                env = 0.5 * (1.0 - math.cos(math.pi * i / attack))
            else:
                decay_t = (i - attack) / max(1, length - attack)
                env = math.exp(-4.2 * decay_t)
            if i >= length - release:
                tail = (length - 1 - i) / max(1, release - 1)
                env *= max(0.0, 0.5 * (1.0 - math.cos(math.pi * tail)))

            # Warm sine fundamental + subtle 2nd & 3rd harmonics (glassy chime).
            sample = (
                0.78 * math.sin(phase)
                + 0.16 * math.sin(2.0 * phase)
                + 0.06 * math.sin(3.0 * phase)
            )
            buf[idx] += n.gain * env * sample

    max_abs = max((abs(v) for v in buf), default=0.0)
    scale = (peak / max_abs) if max_abs > 1e-6 else 0.0
    int_samples = [max(-32767, min(32767, int(round(v * scale * 32767.0)))) for v in buf]
    pcm = struct.pack(f"<{len(int_samples)}h", *int_samples)
    return pcm16_to_wav(pcm, sample_rate=sample_rate)


def build_earcon_bank(sample_rate: int = DEFAULT_SAMPLE_RATE) -> dict[str, bytes]:
    """Build Pip's warm purple/obsidian procedural earcon bank in memory."""
    # Musical key: D major pentatonic / fifths — warm, calm, non-fatiguing.
    return {
        "wake": _render_notes_wav(
            [
                _ToneNote(587.33, 0.000, 0.095, gain=0.90),  # D5
                _ToneNote(880.00, 0.060, 0.135, gain=1.00),  # A5
            ],
            sample_rate=sample_rate,
            peak=0.26,
        ),
        "sleep": _render_notes_wav(
            [
                _ToneNote(783.99, 0.000, 0.105, gain=0.85),  # G5
                _ToneNote(523.25, 0.070, 0.150, gain=0.95),  # C5
            ],
            sample_rate=sample_rate,
            peak=0.22,
        ),
        "ack": _render_notes_wav(
            [
                _ToneNote(739.99, 0.000, 0.055, gain=1.00, freq_end_hz=698.46),  # F#5 soft tick
            ],
            sample_rate=sample_rate,
            peak=0.18,
        ),
        "click": _render_notes_wav(
            [
                _ToneNote(987.77, 0.000, 0.040, gain=1.00, freq_end_hz=783.99),  # B5->G5 micro tick
            ],
            sample_rate=sample_rate,
            peak=0.16,
        ),
        "done": _render_notes_wav(
            [
                _ToneNote(587.33, 0.000, 0.110, gain=0.80),  # D5
                _ToneNote(739.99, 0.050, 0.120, gain=0.85),  # F#5
                _ToneNote(880.00, 0.100, 0.150, gain=1.00),  # A5
            ],
            sample_rate=sample_rate,
            peak=0.24,
        ),
        "error": _render_notes_wav(
            [
                _ToneNote(293.66, 0.000, 0.110, gain=0.95),  # D4
                _ToneNote(220.00, 0.095, 0.145, gain=1.00),  # A3
            ],
            sample_rate=sample_rate,
            peak=0.24,
        ),
        "confirm": _render_notes_wav(
            [
                _ToneNote(659.25, 0.000, 0.090, gain=0.85),  # E5
                _ToneNote(783.99, 0.065, 0.125, gain=0.95),  # G5
            ],
            sample_rate=sample_rate,
            peak=0.24,
        ),
    }


EARCON_NAMES: tuple[str, ...] = ("wake", "sleep", "ack", "click", "done", "error", "confirm")


class EarconPlayer:
    """Instant, zero-CPU procedural chime player backed by in-memory WAV bytes."""

    def __init__(
        self,
        *,
        player: AudioPlayer | None = None,
        mute: bool = False,
        dry_run: bool = False,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
    ) -> None:
        self.player = player if player is not None else AudioPlayer(mute=mute, dry_run=dry_run)
        self.sample_rate = sample_rate
        self._bank: dict[str, bytes] | None = None
        self._lock = threading.Lock()
        self.last_played: str | None = None

    @property
    def bank(self) -> dict[str, bytes]:
        with self._lock:
            if self._bank is None:
                self._bank = build_earcon_bank(self.sample_rate)
            return self._bank

    def get_wav(self, name: str) -> bytes:
        key = name.strip().lower()
        bank = self.bank
        if key not in bank:
            raise KeyError(f"Unknown earcon {name!r}; expected one of {tuple(bank)}")
        return bank[key]

    def play(self, name: str, *, block: bool = False) -> bool:
        """Play a named earcon asynchronously. Returns True if dispatched."""
        wav_bytes = self.get_wav(name)
        self.last_played = name.strip().lower()
        return self.player.play_wav(wav_bytes, block=block)

    def stop(self) -> None:
        self.player.stop()


# ---------------------------------------------------------------------------
# Two-tier phrase cache (RAM + disk)
# ---------------------------------------------------------------------------


class PhraseCache:
    """Caches synthesized WAV bytes keyed by (backend, voice_id, normalized_text)."""

    def __init__(self, cache_dir: Path | str | None = None, *, enabled: bool = True) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else DEFAULT_CACHE_DIR
        self.enabled = enabled
        self._mem: dict[str, bytes] = {}
        self._lock = threading.Lock()

    @staticmethod
    def make_key(backend: str, voice_id: str, text: str) -> str:
        norm = normalize_cache_text(text)
        raw = f"{backend.strip().lower()}\x1f{voice_id.strip()}\x1f{norm}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def _path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.wav"

    def get(self, backend: str, voice_id: str, text: str) -> bytes | None:
        if not self.enabled:
            return None
        key = self.make_key(backend, voice_id, text)
        with self._lock:
            cached = self._mem.get(key)
            if cached is not None:
                return cached
        path = self._path_for(key)
        if not path.is_file():
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if not is_wav_bytes(data):
            return None
        with self._lock:
            self._mem[key] = data
        return data

    def put(self, backend: str, voice_id: str, text: str, wav_bytes: bytes) -> Path | None:
        if not self.enabled or not is_wav_bytes(wav_bytes):
            return None
        key = self.make_key(backend, voice_id, text)
        with self._lock:
            self._mem[key] = wav_bytes
        path = self._path_for(key)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".wav.tmp")
            tmp.write_bytes(wav_bytes)
            os.replace(tmp, path)
            return path
        except OSError:
            return None

    def count_disk_entries(self) -> int:
        if not self.cache_dir.is_dir():
            return 0
        try:
            return sum(1 for p in self.cache_dir.iterdir() if p.suffix == ".wav" and p.is_file())
        except OSError:
            return 0


# ---------------------------------------------------------------------------
# TTS backends
# ---------------------------------------------------------------------------


class TTSError(RuntimeError):
    """Raised when a TTS backend fails to synthesize audio."""


@dataclasses.dataclass(frozen=True)
class BackendStatus:
    name: str
    ready: bool
    cost: str
    typical_ttfa: str
    quality: str
    voice_id: str
    reason: str


def _http_post_bytes(
    client: Any,
    url: str,
    *,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
    backend_name: str,
) -> bytes:
    if client is None:
        raise TTSError("httpx is not installed")
    try:
        resp = client.post(url, headers=dict(headers), json=dict(payload), timeout=timeout_s)
    except Exception as exc:
        raise TTSError(f"{backend_name} request failed: {exc}") from exc
    if resp.status_code >= 400:
        raise TTSError(f"{backend_name} HTTP {resp.status_code}")
    return bytes(resp.content)


def _http_post_json(
    client: Any,
    url: str,
    *,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
    backend_name: str,
) -> dict[str, Any]:
    if client is None:
        raise TTSError("httpx is not installed")
    try:
        resp = client.post(url, headers=dict(headers), json=dict(payload), timeout=timeout_s)
    except Exception as exc:
        raise TTSError(f"{backend_name} request failed: {exc}") from exc
    if resp.status_code >= 400:
        raise TTSError(f"{backend_name} HTTP {resp.status_code}")
    try:
        data = resp.json()
    except Exception as exc:
        raise TTSError(f"{backend_name} returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise TTSError(f"{backend_name} returned unexpected JSON shape")
    return data


def _extract_gemini_audio_wav(data: Mapping[str, Any]) -> bytes:
    """Extract WAV bytes from a Gemini generateContent audio response."""
    candidates = data.get("candidates")
    if not isinstance(candidates, list):
        raise TTSError("gemini response missing candidates")
    for cand in candidates:
        if not isinstance(cand, Mapping):
            continue
        content = cand.get("content") or {}
        parts = content.get("parts") or []
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if not isinstance(inline, Mapping):
                continue
            b64 = inline.get("data")
            if not isinstance(b64, str) or not b64:
                continue
            raw = base64.b64decode(b64)
            if is_wav_bytes(raw):
                return raw
            mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
            rate = _parse_sample_rate_from_mime(mime, DEFAULT_SAMPLE_RATE)
            return pcm16_to_wav(raw, sample_rate=rate)
    raise TTSError("gemini response contained no inline audio data")


def synthesize_cartesia(
    text: str,
    *,
    api_key: str,
    voice_id: str = DEFAULT_CARTESIA_VOICE,
    model_id: str = DEFAULT_CARTESIA_MODEL,
    client: Any,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> bytes:
    payload = {
        "model_id": model_id,
        "transcript": text,
        "voice": voice_id,
        "output_format": {
            "container": "wav",
            "encoding": "pcm_s16le",
            "sample_rate": DEFAULT_SAMPLE_RATE,
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Cartesia-Version": CARTESIA_API_VERSION,
        "Content-Type": "application/json",
    }
    audio = _http_post_bytes(
        client,
        CARTESIA_ENDPOINT,
        headers=headers,
        payload=payload,
        timeout_s=timeout_s,
        backend_name="cartesia",
    )
    if not is_wav_bytes(audio):
        raise TTSError("cartesia did not return WAV bytes")
    return audio


def synthesize_elevenlabs(
    text: str,
    *,
    api_key: str,
    voice_id: str = DEFAULT_ELEVENLABS_VOICE,
    model_id: str = DEFAULT_ELEVENLABS_MODEL,
    client: Any,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> bytes:
    url = f"{ELEVENLABS_BASE_URL}/{voice_id}?output_format=pcm_{DEFAULT_SAMPLE_RATE}"
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "text": text,
        "model_id": model_id,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }
    raw = _http_post_bytes(
        client,
        url,
        headers=headers,
        payload=payload,
        timeout_s=timeout_s,
        backend_name="elevenlabs",
    )
    if not raw:
        raise TTSError("elevenlabs returned empty audio")
    return raw if is_wav_bytes(raw) else pcm16_to_wav(raw, sample_rate=DEFAULT_SAMPLE_RATE)


def synthesize_deepgram(
    text: str,
    *,
    api_key: str,
    voice_id: str = DEFAULT_DEEPGRAM_VOICE,
    client: Any,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> bytes:
    url = (
        f"{DEEPGRAM_ENDPOINT}?model={voice_id}"
        f"&encoding=linear16&container=wav&sample_rate={DEFAULT_SAMPLE_RATE}"
    )
    headers = {
        "Authorization": f"Token {api_key}",
        "Content-Type": "application/json",
    }
    audio = _http_post_bytes(
        client,
        url,
        headers=headers,
        payload={"text": text},
        timeout_s=timeout_s,
        backend_name="deepgram",
    )
    if not is_wav_bytes(audio):
        raise TTSError("deepgram did not return WAV bytes")
    return audio


def synthesize_openai(
    text: str,
    *,
    api_key: str,
    voice_id: str = DEFAULT_OPENAI_VOICE,
    model_id: str = DEFAULT_OPENAI_MODEL,
    client: Any,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> bytes:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model_id,
        "voice": voice_id,
        "input": text,
        "response_format": "wav",
    }
    audio = _http_post_bytes(
        client,
        OPENAI_ENDPOINT,
        headers=headers,
        payload=payload,
        timeout_s=timeout_s,
        backend_name="openai",
    )
    if not is_wav_bytes(audio):
        raise TTSError("openai did not return WAV bytes")
    return audio


def synthesize_gemini(
    text: str,
    *,
    api_key: str,
    voice_id: str = DEFAULT_GEMINI_VOICE,
    model_id: str = DEFAULT_GEMINI_TTS_MODEL,
    client: Any,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> bytes:
    url = f"{GEMINI_BASE_URL}/models/{model_id}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": voice_id},
                }
            },
        },
    }
    data = _http_post_json(
        client,
        url,
        headers=headers,
        payload=payload,
        timeout_s=timeout_s,
        backend_name="gemini",
    )
    return _extract_gemini_audio_wav(data)


def synthesize_edge(
    text: str,
    *,
    voice_id: str = DEFAULT_EDGE_VOICE,
) -> bytes:
    try:
        import edge_tts
    except ImportError as exc:
        raise TTSError("edge-tts is not installed (pip install edge-tts)") from exc

    async def _fetch() -> bytes:
        comm = edge_tts.Communicate(text, voice_id)
        chunks: list[bytes] = []
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(bytes(chunk["data"]))
        return b"".join(chunks)

    try:
        mp3_bytes = asyncio.run(_fetch())
    except Exception as exc:
        raise TTSError(f"edge-tts failed: {exc}") from exc
    if not mp3_bytes:
        raise TTSError("edge-tts returned empty audio")
    return _mp3_to_wav_ffmpeg(mp3_bytes, sample_rate=DEFAULT_SAMPLE_RATE)


def synthesize_sapi(text: str, *, voice_id: str = DEFAULT_SAPI_VOICE) -> bytes:
    """Opt-in Windows built-in SAPI fallback via PowerShell System.Speech."""
    if sys.platform != "win32":
        raise TTSError("sapi backend is only available on Windows")
    fd, tmp_path = tempfile.mkstemp(prefix="pip-sapi-", suffix=".wav")
    os.close(fd)
    try:
        # Pass text via env var to avoid any PowerShell quoting/injection issues.
        env = dict(os.environ)
        env["PIP_SAPI_TEXT"] = text
        env["PIP_SAPI_OUT"] = tmp_path
        env["PIP_SAPI_VOICE"] = voice_id
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "if ($env:PIP_SAPI_VOICE) { $s.SelectVoice($env:PIP_SAPI_VOICE) }; "
            "$s.SetOutputToWaveFile($env:PIP_SAPI_OUT); "
            "$s.Speak($env:PIP_SAPI_TEXT); "
            "$s.Dispose()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=15,
        )
        if proc.returncode != 0:
            raise TTSError("Windows SAPI synthesis failed")
        data = Path(tmp_path).read_bytes()
        if not is_wav_bytes(data):
            raise TTSError("Windows SAPI did not produce WAV data")
        return data
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _default_voice_for(
    backend: str,
    *,
    env: Mapping[str, str] | None = None,
    check_registry: bool = True,
) -> str:
    if backend == "cartesia":
        return get_env_value("PIP_CARTESIA_VOICE", env=env, check_registry=check_registry) or DEFAULT_CARTESIA_VOICE
    if backend == "elevenlabs":
        return get_env_value("PIP_ELEVENLABS_VOICE", env=env, check_registry=check_registry) or DEFAULT_ELEVENLABS_VOICE
    if backend == "deepgram":
        return get_env_value("PIP_DEEPGRAM_VOICE", env=env, check_registry=check_registry) or DEFAULT_DEEPGRAM_VOICE
    if backend == "openai":
        return get_env_value("PIP_OPENAI_VOICE", env=env, check_registry=check_registry) or DEFAULT_OPENAI_VOICE
    if backend == "gemini":
        return get_env_value("PIP_GEMINI_VOICE", env=env, check_registry=check_registry) or DEFAULT_GEMINI_VOICE
    if backend == "edge":
        return get_env_value("PIP_EDGE_VOICE", env=env, check_registry=check_registry) or DEFAULT_EDGE_VOICE
    if backend == "sapi":
        return get_env_value("PIP_SAPI_VOICE", env=env, check_registry=check_registry) or DEFAULT_SAPI_VOICE
    return ""


def probe_backends(
    *,
    env: Mapping[str, str] | None = None,
    check_registry: bool = True,
    edge_available: bool | None = None,
    ffmpeg_ok: bool | None = None,
) -> list[BackendStatus]:
    """Inspect all TTS backends without exposing any secret values."""
    has_edge = _package_available("edge_tts") if edge_available is None else edge_available
    has_ffmpeg = _ffmpeg_available() if ffmpeg_ok is None else ffmpeg_ok

    def _voice(name: str) -> str:
        return _default_voice_for(name, env=env, check_registry=check_registry)

    cartesia_ok = has_env_key("CARTESIA_API_KEY", env=env, check_registry=check_registry)
    eleven_ok = has_env_key("ELEVENLABS_API_KEY", env=env, check_registry=check_registry)
    deepgram_ok = has_env_key("DEEPGRAM_API_KEY", env=env, check_registry=check_registry)
    openai_ok = has_env_key("OPENAI_API_KEY", env=env, check_registry=check_registry)
    gemini_ok = has_env_key("GEMINI_API_KEY", "GOOGLE_API_KEY", env=env, check_registry=check_registry)
    sapi_ok = sys.platform == "win32"

    return [
        BackendStatus(
            name="cartesia",
            ready=cartesia_ok,
            cost="Free 20k chars/mo (~27m), then $5/mo",
            typical_ttfa="~90-180 ms (Sonic 3.6)",
            quality="Excellent / natural",
            voice_id=_voice("cartesia"),
            reason="CARTESIA_API_KEY set" if cartesia_ok else "set CARTESIA_API_KEY",
        ),
        BackendStatus(
            name="elevenlabs",
            ready=eleven_ok,
            cost="Free ~20k chars/mo, then ~$0.04/1k",
            typical_ttfa="~100-220 ms (Flash v2.5)",
            quality="Excellent / expressive",
            voice_id=_voice("elevenlabs"),
            reason="ELEVENLABS_API_KEY set" if eleven_ok else "set ELEVENLABS_API_KEY",
        ),
        BackendStatus(
            name="deepgram",
            ready=deepgram_ok,
            cost="$200 free credit (~6.6M chars), then $0.03/1k",
            typical_ttfa="~150-300 ms (Aura-2 REST)",
            quality="Very good / crisp",
            voice_id=_voice("deepgram"),
            reason="DEEPGRAM_API_KEY set" if deepgram_ok else "set DEEPGRAM_API_KEY",
        ),
        BackendStatus(
            name="openai",
            ready=openai_ok,
            cost="Paid (deprecated endpoint; use Realtime)",
            typical_ttfa="~380-550 ms (gpt-4o-mini-tts)",
            quality="Very good",
            voice_id=_voice("openai"),
            reason="OPENAI_API_KEY set" if openai_ok else "set OPENAI_API_KEY",
        ),
        BackendStatus(
            name="gemini",
            ready=gemini_ok,
            cost="~$0.50/1M in + $6/1M out (Flash-Lite TTS)",
            typical_ttfa="~600-1500 ms unary (<5 ms cached)",
            quality="Excellent / expressive",
            voice_id=_voice("gemini"),
            reason="GEMINI_API_KEY set" if gemini_ok else "set GEMINI_API_KEY",
        ),
        BackendStatus(
            name="edge",
            ready=has_edge and has_ffmpeg,
            cost="Free (no API key)",
            typical_ttfa="~250-550 ms (+ffmpeg decode)",
            quality="Good neural voices",
            voice_id=_voice("edge"),
            reason=(
                "edge_tts + ffmpeg ready"
                if (has_edge and has_ffmpeg)
                else ("pip install edge-tts" if not has_edge else "install ffmpeg for MP3->WAV")
            ),
        ),
        BackendStatus(
            name="sapi",
            ready=sapi_ok,
            cost="Free (built-in Windows)",
            typical_ttfa="~80-200 ms",
            quality="Dated / robotic (opt-in only)",
            voice_id=_voice("sapi") or "(system default)",
            reason="opt-in only (PIP_TTS_BACKEND=sapi)" if sapi_ok else "Windows only",
        ),
        BackendStatus(
            name="none",
            ready=True,
            cost="Free",
            typical_ttfa="<1 ms (earcons only)",
            quality="Earcons only (silent TTS)",
            voice_id="",
            reason="always available",
        ),
    ]


def select_backend(
    requested: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    check_registry: bool = True,
    edge_available: bool | None = None,
    ffmpeg_ok: bool | None = None,
) -> str:
    """Resolve ``requested`` / ``PIP_TTS_BACKEND`` / ``auto`` to a concrete backend name."""
    raw = (
        requested
        if requested is not None
        else get_env_value("PIP_TTS_BACKEND", env=env, check_registry=check_registry)
    )
    choice = (raw or "auto").strip().lower()
    if choice and choice != "auto":
        if choice not in ALL_BACKENDS:
            raise ValueError(f"Unknown TTS backend {choice!r}; expected 'auto' or one of {ALL_BACKENDS}")
        return choice

    statuses = {
        st.name: st
        for st in probe_backends(
            env=env,
            check_registry=check_registry,
            edge_available=edge_available,
            ffmpeg_ok=ffmpeg_ok,
        )
    }
    for name in AUTO_BACKEND_ORDER:
        if statuses[name].ready:
            return name
    return "none"


# ---------------------------------------------------------------------------
# High-level PipVoice engine (earcons + cached fast TTS + barge-in queue)
# ---------------------------------------------------------------------------


class PipVoice:
    """Unified voice + earcon engine for Pip with caching and instant barge-in."""

    def __init__(
        self,
        *,
        backend: str | None = None,
        voice_id: str | None = None,
        cache_dir: Path | str | None = None,
        cache_enabled: bool = True,
        mute: bool = False,
        dry_run: bool = False,
        http_client: Any | None = None,
        player: AudioPlayer | None = None,
        env: Mapping[str, str] | None = None,
        check_registry: bool = True,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._env = env
        self._check_registry = check_registry
        self._timeout_s = timeout_s
        self._on_error = on_error

        self.backend = select_backend(backend, env=env, check_registry=check_registry)
        self.voice_id = (
            voice_id
            if voice_id is not None
            else _default_voice_for(self.backend, env=env, check_registry=check_registry)
        )
        self.mute = mute
        self.dry_run = dry_run
        self.cache = PhraseCache(cache_dir=cache_dir, enabled=cache_enabled)
        self.player = (
            player
            if player is not None
            else AudioPlayer(mute=mute, dry_run=dry_run)
        )
        self.earcons = EarconPlayer(player=self.player, mute=mute, dry_run=dry_run)

        self._owns_client = http_client is None and httpx is not None
        self._client = http_client if http_client is not None else (
            httpx.Client(timeout=timeout_s) if httpx is not None else None
        )

        self._lock = threading.Lock()
        self._gen = 0
        self._queue: queue.Queue[tuple[int, str, threading.Event] | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._closed = False
        self.synth_calls = 0
        self.cache_hits = 0

    def _report_error(self, msg: str) -> None:
        if self._on_error is not None:
            self._on_error(msg)

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed or self._worker is not None:
                return
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="pip-voice-worker",
                daemon=True,
            )
            self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            gen, text, done = item
            try:
                if gen != self._current_gen():
                    continue
                wav = self.synthesize(text)
                if not wav or gen != self._current_gen():
                    continue
                self.player.play_wav(wav, block=False)
            except Exception as exc:
                self._report_error(f"[voice] TTS error ({self.backend}): {exc}")
            finally:
                done.set()

    def _current_gen(self) -> int:
        with self._lock:
            return self._gen

    def synthesize(self, text: str, *, use_cache: bool = True) -> bytes | None:
        """Return RIFF/WAVE bytes for ``text`` (using RAM/disk cache when hit)."""
        clean = sanitize_for_speech(text)
        if not clean or self.backend == "none":
            return None

        if use_cache:
            cached = self.cache.get(self.backend, self.voice_id, clean)
            if cached is not None:
                with self._lock:
                    self.cache_hits += 1
                return cached

        if self.dry_run:
            return None

        wav = self._synthesize_uncached(clean)
        with self._lock:
            self.synth_calls += 1
        if wav and use_cache:
            self.cache.put(self.backend, self.voice_id, clean, wav)
        return wav

    def _synthesize_uncached(self, text: str) -> bytes:
        env = self._env
        reg = self._check_registry
        b = self.backend

        if b == "cartesia":
            key = get_env_value("CARTESIA_API_KEY", env=env, check_registry=reg)
            if not key:
                raise TTSError("CARTESIA_API_KEY is not set")
            model = get_env_value("PIP_CARTESIA_MODEL", env=env, check_registry=reg) or DEFAULT_CARTESIA_MODEL
            return synthesize_cartesia(
                text,
                api_key=key,
                voice_id=self.voice_id,
                model_id=model,
                client=self._client,
                timeout_s=self._timeout_s,
            )

        if b == "elevenlabs":
            key = get_env_value("ELEVENLABS_API_KEY", env=env, check_registry=reg)
            if not key:
                raise TTSError("ELEVENLABS_API_KEY is not set")
            model = get_env_value("PIP_ELEVENLABS_MODEL", env=env, check_registry=reg) or DEFAULT_ELEVENLABS_MODEL
            return synthesize_elevenlabs(
                text,
                api_key=key,
                voice_id=self.voice_id,
                model_id=model,
                client=self._client,
                timeout_s=self._timeout_s,
            )

        if b == "deepgram":
            key = get_env_value("DEEPGRAM_API_KEY", env=env, check_registry=reg)
            if not key:
                raise TTSError("DEEPGRAM_API_KEY is not set")
            return synthesize_deepgram(
                text,
                api_key=key,
                voice_id=self.voice_id,
                client=self._client,
                timeout_s=self._timeout_s,
            )

        if b == "openai":
            key = get_env_value("OPENAI_API_KEY", env=env, check_registry=reg)
            if not key:
                raise TTSError("OPENAI_API_KEY is not set")
            model = get_env_value("PIP_OPENAI_MODEL", env=env, check_registry=reg) or DEFAULT_OPENAI_MODEL
            return synthesize_openai(
                text,
                api_key=key,
                voice_id=self.voice_id,
                model_id=model,
                client=self._client,
                timeout_s=self._timeout_s,
            )

        if b == "gemini":
            key = (
                get_env_value("GEMINI_API_KEY", env=env, check_registry=reg)
                or get_env_value("GOOGLE_API_KEY", env=env, check_registry=reg)
            )
            if not key:
                raise TTSError("GEMINI_API_KEY is not set")
            model = get_env_value("PIP_GEMINI_TTS_MODEL", env=env, check_registry=reg) or DEFAULT_GEMINI_TTS_MODEL
            return synthesize_gemini(
                text,
                api_key=key,
                voice_id=self.voice_id,
                model_id=model,
                client=self._client,
                timeout_s=self._timeout_s,
            )

        if b == "edge":
            return synthesize_edge(text, voice_id=self.voice_id)

        if b == "sapi":
            return synthesize_sapi(text, voice_id=self.voice_id)

        raise TTSError(f"Unsupported backend {b!r}")

    def play_earcon(self, name: str, *, block: bool = False) -> bool:
        """Play a zero-CPU earcon chime (wake / sleep / ack / click / done / error / confirm)."""
        return self.earcons.play(name, block=block)

    def speak(
        self,
        text: str,
        *,
        interrupt: bool = True,
        earcon: str | None = None,
        wait: bool = False,
        timeout_s: float = 15.0,
    ) -> bool:
        """Sanitize and queue ``text`` for non-blocking playback.

        When ``interrupt=True`` (default), cancels any queued or active speech
        immediately (instant barge-in).
        """
        if interrupt:
            self.stop()

        if earcon:
            self.earcons.play(earcon)

        clean = sanitize_for_speech(text)
        if not clean or self.backend == "none":
            return False

        self._ensure_worker()
        done = threading.Event()
        with self._lock:
            if self._closed:
                return False
            gen = self._gen
        self._queue.put((gen, clean, done))
        if wait:
            return done.wait(timeout=timeout_s)
        return True

    def stop(self) -> None:
        """Instant barge-in: drop queued speech and halt active playback now."""
        with self._lock:
            self._gen += 1
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                _, _, done = item
                done.set()
        self.player.stop()

    def warm_phrases(
        self,
        phrases: Iterable[str] | None = None,
        *,
        background: bool = True,
    ) -> threading.Thread | int:
        """Pre-synthesize and cache common short Pip replies."""
        targets = tuple(CORE_PHRASES if phrases is None else phrases)
        if self.backend == "none" or self.dry_run:
            return 0

        def _run() -> int:
            warmed = 0
            for phrase in targets:
                if self._closed:
                    break
                clean = sanitize_for_speech(phrase)
                if not clean:
                    continue
                if self.cache.get(self.backend, self.voice_id, clean) is not None:
                    continue
                try:
                    if self.synthesize(clean, use_cache=True):
                        warmed += 1
                except Exception as exc:
                    self._report_error(f"[voice] warm_phrases skipped {clean!r}: {exc}")
            return warmed

        if background:
            thread = threading.Thread(target=_run, name="pip-voice-warm", daemon=True)
            thread.start()
            return thread
        return _run()

    def close(self) -> None:
        self.stop()
        with self._lock:
            self._closed = True
            worker = self._worker
            self._worker = None
        if worker is not None:
            self._queue.put(None)
            worker.join(timeout=2.0)
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass

    def __enter__(self) -> "PipVoice":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _format_backend_table(statuses: list[BackendStatus], active: str) -> str:
    lines = [
        f"{'Backend':<12} {'Ready':<7} {'Typical TTFA':<32} {'Quality':<28} {'Status / Setup'}",
        "-" * 110,
    ]
    for st in statuses:
        marker = "*" if st.name == active else " "
        ready = "yes" if st.ready else "no"
        lines.append(
            f"{marker}{st.name:<11} {ready:<7} {st.typical_ttfa:<32} {st.quality:<28} {st.reason}"
        )
    return "\n".join(lines)


def _run_demo_dry_run(backend: str | None) -> int:
    with PipVoice(backend=backend, dry_run=True) as voice:
        print(f"[dry-run] backend={voice.backend} voice={voice.voice_id or '(none)'} player={voice.player.backend_name}")
        bank = voice.earcons.bank
        for name in EARCON_NAMES:
            wav = bank[name]
            with wave.open(io.BytesIO(wav), "rb") as wf:
                dur_ms = wf.getnframes() / wf.getframerate() * 1000.0
            voice.play_earcon(name)
            print(f"[dry-run] earcon {name:<8} {len(wav):>6} B  {dur_ms:5.0f} ms")
        samples = [
            "Ready.",
            "On it — opening **Chrome** and checking https://example.com!",
            "```python\nprint('ignore me')\n```\nDone! Saved to D:\\source\\repos\\freefall\\notes.md.",
            "Allow or cancel?",
        ]
        for raw in samples:
            clean = sanitize_for_speech(raw)
            voice.speak(raw, interrupt=True, wait=True)
            print(f"[dry-run] say    {clean!r}")
        voice.stop()
        print("[dry-run] barge-in stop OK (0 speaker output, 0 network calls)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pip fast voice & procedural earcon engine.",
    )
    parser.add_argument("--backend", default=None, help="Force backend (auto|cartesia|elevenlabs|deepgram|openai|gemini|edge|sapi|none)")
    parser.add_argument("--voice", default=None, help="Override voice ID for selected backend")
    parser.add_argument("--cache-dir", type=Path, default=None, help=f"Phrase cache dir (default: {DEFAULT_CACHE_DIR})")
    parser.add_argument("--info", action="store_true", help="Show active backend, cache, and readiness (no secrets, no audio)")
    parser.add_argument("--list-backends", action="store_true", help="List all TTS backends and readiness")
    parser.add_argument("--demo-dry-run", action="store_true", help="Run silent dry-run demo of earcons, sanitization, and queue")
    parser.add_argument("--mute", action="store_true", help="Disable speaker playback")
    parser.add_argument("--earcon", choices=EARCON_NAMES, default=None, help="Play one earcon chime")
    parser.add_argument("--speak", default=None, help="Synthesize and play text")
    parser.add_argument("--warm", action="store_true", help="Pre-warm core Pip phrases into disk cache")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.demo_dry_run:
        return _run_demo_dry_run(args.backend)

    statuses = probe_backends()
    active = select_backend(args.backend)

    if args.list_backends:
        print(_format_backend_table(statuses, active))
        return 0

    if args.info or (not args.earcon and not args.speak and not args.warm):
        cache = PhraseCache(cache_dir=args.cache_dir)
        player = AudioPlayer(mute=args.mute)
        voice_id = args.voice if args.voice is not None else _default_voice_for(active)
        print(f"Active backend : {active}")
        print(f"Voice ID       : {voice_id or '(none)'}")
        print(f"Audio player   : {player.backend_name}")
        print(f"ffmpeg on PATH : {'yes' if _ffmpeg_available() else 'no'}")
        print(f"Cache dir      : {cache.cache_dir} ({cache.count_disk_entries()} cached phrases)")
        print()
        print(_format_backend_table(statuses, active))
        return 0

    with PipVoice(
        backend=args.backend,
        voice_id=args.voice,
        cache_dir=args.cache_dir,
        mute=args.mute,
        on_error=lambda m: print(m, file=sys.stderr),
    ) as voice:
        if args.earcon:
            voice.play_earcon(args.earcon, block=True)
        if args.warm:
            count = voice.warm_phrases(background=False)
            print(f"Warmed {count} new phrase(s) for {voice.backend} ({voice.voice_id}).")
        if args.speak:
            voice.speak(args.speak, wait=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
