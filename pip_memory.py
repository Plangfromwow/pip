"""Opt-in, local plaintext memories. Replies are for private display only."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

try:
    from freefall.redact import redact
except ModuleNotFoundError:  # Running the voice bridge from a source checkout.
    from src.freefall.redact import redact


@dataclass(frozen=True)
class MemorySettings:
    enabled: bool = False
    path: Path | None = None


def _local_path(path: Path) -> bool:
    # Exclude UNC / device paths and Windows alternate data streams.
    if os.name == "nt" and (os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved()):
        return False
    return (
        path.is_absolute()
        and bool(path.name)
        and not str(path).startswith(("\\\\", "//"))
        and ":" not in str(path)[len(path.drive) :]
        and str(path).isprintable()
    )


def parse_memory_settings(data: object, profile_path: Path) -> MemorySettings:
    """Resolve a store for this profile without opening or creating it."""
    if not isinstance(data, dict) or data.keys() - {"enabled", "path"}:
        raise ValueError("invalid memory table or unknown setting")
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("memory.enabled must be a boolean")
    if "path" in data:
        raw = data["path"]
        if not isinstance(raw, str) or not _local_path(Path(raw)):
            raise ValueError("memory.path must be an absolute local file path")
        return MemorySettings(enabled, Path(raw))
    if not enabled:
        return MemorySettings()

    identity = os.path.normcase(str(profile_path.resolve())).encode("utf-8")
    filename = hashlib.sha256(identity).hexdigest() + ".json"
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / ".local" / "share"
    path = root / "Freefall" / "Pip" / "memory" / filename
    if not _local_path(path) or path.resolve().is_relative_to(Path(__file__).resolve().parent):
        raise ValueError("memory requires a local data directory outside the checkout")
    return MemorySettings(True, path)


_VERB = re.compile(r"\b(?:remember|recall|forget)\b", re.I)
_CREDENTIAL = re.compile(
    r"\b(?:pass[ _-]?(?:word|phrase|code)|passwd|pin|otp|secret|token|bearer|authorization|cookie|"
    r"(?:api|private|access|secret|ssh)[ _-]?key|(?:security|recovery|verification)[ _-]?code|"
    r"(?:seed|recovery)[ _-]?phrase|credit[ _-]?card|cvv|ssn)\b",
    re.I,
)
_KEY = re.compile(r"[^\W_][\w'’ -]{0,79}")
_MAX_BYTES = 1024 * 1024
_LOCK = threading.Lock()
_USAGE = "Use remember <key> is <value>, recall <key>, or forget <key>."
_UNAVAILABLE = "Local memory is unavailable. No changes made."


def is_memory_command(text: str) -> bool:
    """Reserve even incomplete or embedded requests before logging or routing."""
    # The bridge treats underscores as word separators too.
    return bool(_VERB.search(text.replace("_", " ")))


def _sensitive(text: str) -> bool:
    normalized = " ".join(text.replace("_", " ").split())
    return bool(_CREDENTIAL.search(normalized)) or redact(text) != text


def _valid_value(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable() and bool(value.strip())


def _parse(command: str) -> tuple[str, str, str] | None:
    if len(command) > 1024 or not command.isprintable():
        return None
    text = " ".join(command.split()).rstrip(".!?").strip()
    verb, _, body = text.partition(" ")
    if not _VERB.fullmatch(verb) or is_memory_command(body):
        return None
    verb = verb.lower()
    if verb != "recall" and command.rstrip().endswith("?"):
        return None
    if verb == "remember" and re.match(r"(?:when|whether|if|to|how|where|why)\b", body, re.I):
        return None
    if re.search(r"[;!?]|\.(?: |$)|\bthen\b|\band (?:click|open|send|run|type|switch|delete)\b", body, re.I):
        return None
    parts = re.split(r" is ", body, maxsplit=1, flags=re.I)
    if len(parts) != (2 if verb == "remember" else 1):
        return None
    key = parts[0].strip().casefold()
    value = parts[1].strip() if verb == "remember" else ""
    if re.search(r"\bis\b", key + " " + value, re.I):
        return None
    if not _KEY.fullmatch(key) or key in {"all", "everything", "it", "that", "this"}:
        return None
    if verb == "remember" and (not _valid_value(value) or not any(c.isalnum() for c in value)):
        return None
    return verb, key, value


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate memory field")
    return result


def _read(path: Path) -> dict[str, str]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > _MAX_BYTES:
        raise ValueError("oversized memory file")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or data.keys() != {"version", "memories"} or type(data["version"]) is not int:
        raise ValueError("invalid memory file")
    entries = data["memories"]
    if data["version"] != 1 or not isinstance(entries, dict):
        raise ValueError("unsupported memory format")
    for key, value in entries.items():
        if not _KEY.fullmatch(key) or key != key.strip().casefold() or not _valid_value(value):
            raise ValueError("invalid memory entry")
    return entries


def _write(path: Path, entries: dict[str, str]) -> None:
    payload = json.dumps({"version": 1, "memories": entries}, ensure_ascii=False).encode("utf-8")
    if len(payload) > _MAX_BYTES:
        raise ValueError("memory file full")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Close the same-directory temporary file before replacement on Windows.
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


class MemoryStore:
    """Single-bridge store. Never route a non-None result beyond local display."""

    def __init__(self, settings: MemorySettings):
        self.settings = settings

    def handle(self, command: str, *, dry_run: bool = False) -> str | None:
        """Consume wake-stripped memory requests, including malformed ones."""
        if not is_memory_command(command):
            return None
        if self.settings.enabled is not True:
            return "Local memory is disabled."
        parsed = _parse(command)
        if parsed is None:
            return _USAGE
        verb, key, value = parsed
        if _sensitive(command):
            return "Credentials are not supported in local memory."
        if dry_run:
            return "Memory dry-run. Nothing read or changed."
        path = self.settings.path
        if not isinstance(path, Path) or not _local_path(path):
            return _UNAVAILABLE
        try:
            with _LOCK:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    return _UNAVAILABLE
                entries = _read(path)
                if verb == "remember":
                    entries[key] = value
                    _write(path, entries)
                    return "Remembered."
                if key not in entries:
                    return "No memory found for that key."
                if verb == "recall":
                    return _UNAVAILABLE if _sensitive(entries[key]) else entries[key]
                del entries[key]
                _write(path, entries)
                return "Forgotten."
        except (OSError, ValueError, RecursionError):
            return _UNAVAILABLE
