#!/usr/bin/env python3
"""Interactive confirmation pill and mid-task cancel helpers for Pip.

Pure, zero-dependency module designed to sit between ``voice_to_brain.py``,
the warm ``freefall-windows.exe --stdin`` client, and ``freefall-overlay-live``.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Literal

ConfirmDecision = Literal["approve", "deny"]

# Mirrors voice_to_brain.py and clients/windows-voice/src/lib.rs.
_WAKE_PHRASES = ("hey pip", "hi pip", "ok pip", "okay pip")
_QUIT_COMMANDS = frozenset({"exit", "stop"})

_APPROVE_EXACT = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "allow",
        "allow it",
        "allow that",
        "approve",
        "approve it",
        "approve that",
        "go ahead",
        "go ahead and do it",
        "do it",
        "now",
        "confirm",
        "confirm it",
        "confirm that",
        "sure",
        "ok",
        "okay",
        "yes please",
        "yeah please",
        "yep please",
        "yes allow",
        "yes allow it",
        "yes approve",
        "yes approve it",
        "yes confirm",
        "yes confirm it",
        "yes go ahead",
        "yes do it",
        "yeah allow",
        "yeah allow it",
        "yeah approve",
        "yeah go ahead",
        "yeah do it",
        "yep allow it",
        "yep go ahead",
        "yep do it",
        "ok do it",
        "okay do it",
        "ok go ahead",
        "okay go ahead",
        "ok allow it",
        "okay allow it",
        "ok confirm",
        "okay confirm",
        "please allow",
        "please allow it",
        "please approve",
        "please confirm",
        "please do it",
        "please go ahead",
    }
)

_DENY_EXACT = frozenset(
    {
        "no",
        "nope",
        "nah",
        "no thanks",
        "no thank you",
        "no please",
        "deny",
        "deny it",
        "deny that",
        "cancel",
        "cancel it",
        "cancel that",
        "dont",
        "dont do it",
        "dont allow",
        "dont allow it",
        "do not",
        "do not do it",
        "do not allow",
        "do not allow it",
        "stop",
        "stop it",
        "stop that",
        "never mind",
        "nevermind",
        "abort",
        "abort it",
        "abort that",
        "reject",
        "reject it",
        "reject that",
        "block",
        "block it",
        "skip",
        "skip it",
        "no cancel",
        "no cancel it",
        "no deny",
        "no deny it",
        "no dont",
        "no stop",
        "no stop it",
        "please dont",
        "please cancel",
        "please deny",
    }
)

_MID_TASK_CANCEL_EXACT = frozenset(
    {
        "cancel",
        "cancel that",
        "cancel it",
        "cancel task",
        "cancel the task",
        "wait",
        "wait a second",
        "wait a sec",
        "wait a minute",
        "wait hold on",
        "hold on",
        "hold up",
        "never mind",
        "nevermind",
        "abort",
        "abort that",
        "abort it",
        "abort task",
        "stop that",
        "stop it",
        "stop running",
        "stop pip",
        "pause",
        "pause that",
        "pause it",
        "pause task",
        "scratch that",
        "forget it",
        "forget that",
    }
)

_CLIENT_CONFIRM_PREFIX = "OVERLAY_CONFIRM "
_CLIENT_CONFIRM_CLEAR_PREFIX = "OVERLAY_CONFIRM_CLEAR "


def _normalize(text: str) -> str:
    """Lowercase, drop apostrophes, turn other punctuation into single spaces."""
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


def _strip_wake_prefix(normalized: str) -> str:
    for wake in _WAKE_PHRASES:
        if normalized == wake:
            return ""
        if normalized.startswith(wake + " "):
            return normalized[len(wake) + 1 :]
    return normalized


def _sanitize_token(text: str) -> str:
    return "_".join(text.split())


def _sanitize_summary(text: str) -> str:
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    return " ".join(cleaned.split())


@dataclass(frozen=True)
class PendingConfirmation:
    """State for an active brain confirmation request awaiting voice reply."""

    confirm_id: str
    summary: str
    timeout_s: float
    created_at: float
    expires_at: float

    def remaining_s(self, now: float | None = None) -> float:
        """Seconds left until expiry, clamped to ``>= 0.0``."""
        current = time.monotonic() if now is None else now
        return max(0.0, self.expires_at - current)

    def remaining_secs_int(self, now: float | None = None) -> int:
        """Ceiling whole seconds remaining, clamped to ``>= 0``."""
        return max(0, math.ceil(self.remaining_s(now)))

    def is_expired(self, now: float | None = None) -> bool:
        """True once ``now`` reaches or passes ``expires_at``."""
        current = time.monotonic() if now is None else now
        return current >= self.expires_at


def classify_confirm_reply(text: str) -> ConfirmDecision | None:
    """Classify a spoken confirmation reply as ``'approve'``, ``'deny'``, or ``None``.

    Strips optional wake prefixes (``"hey pip"``, ``"hi pip"``, ``"ok pip"``,
    ``"okay pip"``) and normalizes punctuation/apostrophes. A bare wake phrase
    returns ``None``.
    """
    normalized = _normalize(text)
    if not normalized:
        return None
    stripped = _strip_wake_prefix(normalized)
    if not stripped:
        return None
    if stripped in _APPROVE_EXACT:
        return "approve"
    if stripped in _DENY_EXACT:
        return "deny"
    return None


def is_mid_task_cancel(text: str) -> bool:
    """Return True for mid-task cancel phrases without matching full quit commands.

    Full listener quit words (``"exit"``, ``"stop"``) return ``False`` so the
    caller can keep quit handling distinct from cancelling an in-flight task.
    """
    normalized = _normalize(text)
    if not normalized:
        return False
    stripped = _strip_wake_prefix(normalized)
    if not stripped or stripped in _QUIT_COMMANDS:
        return False
    if stripped in _MID_TASK_CANCEL_EXACT:
        return True
    # Repeated stop/cancel utterances ("just stop stop stop", "stop it stop")
    words = stripped.split()
    if len(words) >= 2 and all(w in {"stop", "it", "that", "just", "please", "cancel"} for w in words) and (
        "stop" in words or "cancel" in words
    ):
        return True
    return False


def parse_overlay_confirm(
    line: str,
    *,
    now: float | None = None,
) -> PendingConfirmation | None:
    """Parse ``OVERLAY_CONFIRM <id> <timeout_s> <summary>`` from the client."""
    raw = line.strip()
    if not raw.startswith(_CLIENT_CONFIRM_PREFIX):
        return None
    rest = raw[len(_CLIENT_CONFIRM_PREFIX) :].strip()
    parts = rest.split(None, 2)
    if len(parts) < 3:
        return None
    confirm_id, timeout_raw, summary_raw = parts
    confirm_id = confirm_id.strip()
    summary = _sanitize_summary(summary_raw)
    if not confirm_id or not summary:
        return None
    try:
        timeout_s = float(timeout_raw)
    except ValueError:
        return None
    if not math.isfinite(timeout_s) or timeout_s < 0.0:
        return None
    created_at = time.monotonic() if now is None else now
    return PendingConfirmation(
        confirm_id=confirm_id,
        summary=summary,
        timeout_s=timeout_s,
        created_at=created_at,
        expires_at=created_at + timeout_s,
    )


def parse_overlay_confirm_clear(line: str) -> str | None:
    """Parse ``OVERLAY_CONFIRM_CLEAR <id>`` from the client."""
    raw = line.strip()
    if not raw.startswith(_CLIENT_CONFIRM_CLEAR_PREFIX):
        return None
    confirm_id = raw[len(_CLIENT_CONFIRM_CLEAR_PREFIX) :].strip()
    if not confirm_id or any(ch.isspace() for ch in confirm_id):
        return None
    return confirm_id


def format_confirm_overlay(
    confirm: PendingConfirmation,
    *,
    remaining_s: float | None = None,
) -> str:
    """Format a pending confirmation for ``overlay_live.rs``."""
    raw_secs = confirm.timeout_s if remaining_s is None else remaining_s
    secs = max(0, math.ceil(raw_secs)) if math.isfinite(raw_secs) else 0
    confirm_id = _sanitize_token(confirm.confirm_id)
    summary = _sanitize_summary(confirm.summary) or "confirm action"
    return f"CONFIRM {confirm_id} {secs} {summary}"


def format_confirm_clear_overlay(confirm_id: str) -> str:
    """Format a confirmation clear line for ``overlay_live.rs``."""
    return f"CONFIRM_CLEAR {_sanitize_token(confirm_id)}"


def format_client_confirm_reply(confirm_id: str, decision: ConfirmDecision) -> str:
    """Format a reply line for ``freefall-windows --stdin``."""
    verb = "APPROVE" if decision == "approve" else "DENY"
    return f"{verb} {_sanitize_token(confirm_id)}"


class ConfirmCoordinator:
    """Thread-safe state machine tracking a single active confirmation pill."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: PendingConfirmation | None = None

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    def register(
        self,
        confirm: PendingConfirmation,
    ) -> tuple[PendingConfirmation, PendingConfirmation | None]:
        """Set ``confirm`` as active, returning ``(confirm, superseded_or_none)``."""
        with self._lock:
            superseded = self._pending
            self._pending = confirm
            return confirm, superseded

    def current(self, now: float | None = None) -> PendingConfirmation | None:
        """Return the active confirmation if present and not yet expired."""
        with self._lock:
            pending = self._pending
            if pending is None or pending.is_expired(now):
                return None
            return pending

    def expire(self, now: float | None = None) -> PendingConfirmation | None:
        """Pop and return the active confirmation if it has expired."""
        with self._lock:
            pending = self._pending
            if pending is None or not pending.is_expired(now):
                return None
            self._pending = None
            return pending

    def clear(self, confirm_id: str | None = None) -> PendingConfirmation | None:
        """Clear the active confirmation (matching ``confirm_id`` if given)."""
        with self._lock:
            pending = self._pending
            if pending is None:
                return None
            if confirm_id is not None and pending.confirm_id != confirm_id.strip():
                return None
            self._pending = None
            return pending

    def resolve_reply(
        self,
        text: str,
        now: float | None = None,
    ) -> tuple[str, ConfirmDecision] | None:
        """Resolve the active confirmation from a spoken transcript.

        Returns ``(confirm_id, 'approve'|'deny')`` once per confirmation, or
        ``None`` if nothing is pending, it expired, or the text does not match.
        """
        decision = classify_confirm_reply(text)
        with self._lock:
            pending = self._pending
            if pending is None:
                return None
            if pending.is_expired(now):
                self._pending = None
                return None
            if decision is None:
                return None
            self._pending = None
            return pending.confirm_id, decision

    def resolve_by_id(
        self,
        confirm_id: str,
        decision: ConfirmDecision,
        now: float | None = None,
    ) -> bool:
        """Explicitly resolve the active confirmation by ID.

        Returns ``True`` only when ``confirm_id`` matches a live (unexpired)
        confirmation that has not already been resolved.
        """
        wanted = confirm_id.strip()
        with self._lock:
            pending = self._pending
            if pending is None:
                return False
            if pending.is_expired(now):
                self._pending = None
                return False
            if pending.confirm_id != wanted:
                return False
            self._pending = None
            return True
