"""Zero-token local Windows actions for Pip (`voice_to_brain.py`).

Handles dynamic ``--private <app>`` target switching (including following the
active foreground window) and instant volume / media / screenshot shortcuts
via stdlib ``ctypes`` Win32 ``SendInput`` — no LLM tokens, no subprocesses,
and no external dependencies.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Mapping

ACTIVE_WINDOW_SENTINEL = "__ACTIVE__"

# Win32 SendInput constants
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002

# Win32 virtual-key codes
VK_LSHIFT = 0xA0
VK_LWIN = 0x5B
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_S = ord("S")

_EXTENDED_VKS = frozenset(
    {
        VK_LWIN,
        0x5C,  # VK_RWIN
        VK_VOLUME_MUTE,
        VK_VOLUME_DOWN,
        VK_VOLUME_UP,
        VK_MEDIA_NEXT_TRACK,
        VK_MEDIA_PREV_TRACK,
        VK_MEDIA_PLAY_PAUSE,
    }
)

_VK_LABELS = {
    VK_LWIN: "Win",
    VK_LSHIFT: "Shift",
    VK_S: "S",
    VK_VOLUME_UP: "VolumeUp",
    VK_VOLUME_DOWN: "VolumeDown",
    VK_VOLUME_MUTE: "VolumeMute",
    VK_MEDIA_PLAY_PAUSE: "MediaPlayPause",
    VK_MEDIA_NEXT_TRACK: "MediaNextTrack",
    VK_MEDIA_PREV_TRACK: "MediaPrevTrack",
}

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


@dataclass(frozen=True)
class WinAction:
    """A zero-token Windows key action executed via Win32 SendInput."""

    kind: str
    label: str
    keys: tuple[int, ...]
    repeat: int = 1


@dataclass(frozen=True)
class LocalActionResult:
    """Result returned by ``try_handle_local_command`` to ``voice_to_brain``."""

    handled: bool
    kind: str  # "switch_app" | "volume" | "media" | "screenshot"
    message: str
    switch_app: str | None = None
    overlay_say: str | None = None
    succeeded: bool = True


@dataclass(frozen=True)
class WindowRouting:
    """Local window-title routing result for ``voice_to_brain.py``."""

    hint: str | None = None
    clarification: bool = False
    tab_hint: str | None = None


# Friendly spoken app aliases -> lowercase Windows process stem (without .exe).
APP_ALIASES: dict[str, str] = {
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "code": "code",
    "chrome": "chrome",
    "google chrome": "chrome",
    "chromium": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "msedge": "msedge",
    "firefox": "firefox",
    "mozilla firefox": "firefox",
    "brave": "brave",
    "brave browser": "brave",
    "opera": "opera",
    "vivaldi": "vivaldi",
    "spotify": "spotify",
    "discord": "discord",
    "notepad": "notepad",
    "notepad plus plus": "notepad++",
    "explorer": "explorer",
    "file explorer": "explorer",
    "files": "explorer",
    "terminal": "windowsterminal",
    "windows terminal": "windowsterminal",
    "powershell": "windowsterminal",
    "pwsh": "windowsterminal",
    "command prompt": "windowsterminal",
    "wt": "windowsterminal",
    "slack": "slack",
    "obsidian": "obsidian",
    "cursor": "cursor",
    "notion": "notion",
    "teams": "ms-teams",
    "microsoft teams": "ms-teams",
    "word": "winword",
    "microsoft word": "winword",
    "excel": "excel",
    "microsoft excel": "excel",
    "outlook": "outlook",
    "microsoft outlook": "outlook",
    "settings": "systemsettings",
    "windows settings": "systemsettings",
    "calculator": "calculatorapp",
    "calc": "calculatorapp",
    "paint": "mspaint",
    "steam": "steam",
    "telegram": "telegram",
    "zoom": "zoom",
    "vlc": "vlc",
}

_POLITE_PREFIX = re.compile(r"^(?:please\s+|can\s+you\s+|could\s+you\s+)+", re.IGNORECASE)
_POLITE_SUFFIX = re.compile(r"[\s,]+please[.!?]*$", re.IGNORECASE)

_FOLLOW_ACTIVE_PHRASES = frozenset(
    {
        "follow active window",
        "follow the active window",
        "follow current window",
        "follow the current window",
        "follow foreground window",
        "follow the foreground window",
        "follow me",
        "track active window",
        "target active window",
        "use active window",
    }
)

# Explicit verbs safe to accept a clean unknown single-token process name.
_EXPLICIT_SWITCH_VERBS = frozenset({"switch to", "work in", "target"})

_SWITCH_RE = re.compile(
    r"^(switch\s+to|work\s+in|look\s+at|target|focus(?:\s+on)?)\s+(.+)$",
    re.IGNORECASE,
)

_TASKY_WORDS = frozenset(
    {
        "and",
        "then",
        "for",
        "with",
        "from",
        "into",
        "onto",
        "about",
        "after",
        "before",
        "because",
        "until",
        "that",
        "which",
        "when",
        "where",
        "if",
    }
)

_NOT_APP_WORDS = frozenset(
    {
        "tab",
        "tabs",
        "window",
        "windows",
        "mode",
        "theme",
        "view",
        "account",
        "profile",
        "desktop",
        "space",
        "screen",
        "page",
        "list",
        "grid",
        "column",
        "columns",
        "one",
        "other",
        "next",
        "previous",
        "prev",
        "last",
        "first",
        "incognito",
        "fullscreen",
        "full",
        "split",
        "dark",
        "light",
        "english",
        "language",
        "keyboard",
        "layout",
        "drive",
        "background",
        "guide",
        "private",
        "dry-run",
        "it",
        "this",
        "that",
        "them",
        "him",
        "her",
        "me",
        "here",
        "there",
        "top",
        "bottom",
        "bar",
        "button",
        "link",
        "field",
        "menu",
        "sleep",
        "video",
        "song",
        "track",
        "music",
        "search",
        "address",
        "url",
        "box",
        "chart",
        "email",
        "inbox",
        "draft",
        "chat",
        "thread",
        "message",
        "messages",
        "file",
        "folder",
        "doc",
        "document",
        "error",
        "panel",
        "area",
        "section",
        "form",
        "input",
        "modal",
        "dialog",
        "popup",
        "card",
        "header",
        "footer",
        "sidebar",
        "toolbar",
        "image",
        "photo",
        "picture",
    }
)

_UNKNOWN_APP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

_MEDIA_VOLUME_PHRASES: dict[str, WinAction] = {
    "volume up": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=1),
    "turn volume up": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=1),
    "raise volume": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=1),
    "increase volume": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=1),
    "louder": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=1),
    "turn it up": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=2),
    "turn up volume": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=2),
    "turn up the volume": WinAction("volume_up", "Volume up", (VK_VOLUME_UP,), repeat=2),
    "volume down": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "turn volume down": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "lower volume": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "decrease volume": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "quieter": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "softer": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=1),
    "turn it down": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=2),
    "turn down volume": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=2),
    "turn down the volume": WinAction("volume_down", "Volume down", (VK_VOLUME_DOWN,), repeat=2),
    "mute": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "unmute": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "mute volume": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "unmute volume": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "mute audio": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "unmute audio": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "toggle mute": WinAction("volume_mute", "Mute toggled", (VK_VOLUME_MUTE,)),
    "play": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "pause": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "play pause": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "play or pause": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "resume": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "resume music": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "pause music": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "play music": WinAction("media_play_pause", "Play / pause", (VK_MEDIA_PLAY_PAUSE,)),
    "next track": WinAction("media_next", "Next track", (VK_MEDIA_NEXT_TRACK,)),
    "next song": WinAction("media_next", "Next track", (VK_MEDIA_NEXT_TRACK,)),
    "skip song": WinAction("media_next", "Next track", (VK_MEDIA_NEXT_TRACK,)),
    "skip track": WinAction("media_next", "Next track", (VK_MEDIA_NEXT_TRACK,)),
    "previous track": WinAction("media_prev", "Previous track", (VK_MEDIA_PREV_TRACK,)),
    "prev track": WinAction("media_prev", "Previous track", (VK_MEDIA_PREV_TRACK,)),
    "previous song": WinAction("media_prev", "Previous track", (VK_MEDIA_PREV_TRACK,)),
    "last song": WinAction("media_prev", "Previous track", (VK_MEDIA_PREV_TRACK,)),
    "last track": WinAction("media_prev", "Previous track", (VK_MEDIA_PREV_TRACK,)),
    "take a screenshot": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
    "take screenshot": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
    "screenshot": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
    "capture screen": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
    "snip screen": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
    "snipping tool": WinAction("screenshot", "Screenshot snip", (VK_LWIN, VK_LSHIFT, VK_S)),
}


def _clean_phrase(text: str) -> str:
    if not isinstance(text, str):
        return ""
    s = text.strip().replace("\u2019", "'")
    s = _POLITE_PREFIX.sub("", s)
    s = _POLITE_SUFFIX.sub("", s)
    s = re.sub(r"[.!?]+$", "", s).strip()
    return " ".join(s.lower().split())


def parse_switch_app(text: str, *, aliases: Mapping[str, str] | None = None) -> str | None:
    """Parse a voice command to retarget ``--private <app>``.

    Returns a normalized Windows process stem (e.g. ``"code"``, ``"msedge"``),
    ``ACTIVE_WINDOW_SENTINEL`` (``"__ACTIVE__"``) for ``"follow active window"``
    / ``"follow me"``, or ``None`` if the phrase is not a target-switch command.
    """
    cleaned = _clean_phrase(text)
    if not cleaned:
        return None
    if cleaned in _FOLLOW_ACTIVE_PHRASES:
        return ACTIVE_WINDOW_SENTINEL

    m = _SWITCH_RE.match(cleaned)
    if m is None:
        return None
    if any(ch in cleaned for ch in '"\',;!?'):
        return None

    verb_raw = " ".join(m.group(1).split())
    verb = "focus" if verb_raw == "focus on" else verb_raw
    raw_target = m.group(2).strip()
    if not raw_target:
        return None

    raw_target = re.sub(r"^(?:the|my)\s+", "", raw_target)
    raw_target, had_app_suffix = re.subn(r"\s+(?:app|application|window)$", "", raw_target)
    raw_target = raw_target.strip()
    if not raw_target:
        return None

    had_exe = raw_target.endswith(".exe")
    if had_exe:
        raw_target = raw_target[:-4].strip()
    if not raw_target or "/" in raw_target or "\\" in raw_target:
        return None

    # Check known alias table before non-app word guards so multi-word aliases
    # like "windows terminal" and "windows settings" resolve cleanly.
    if aliases and raw_target in aliases:
        return aliases[raw_target]
    if raw_target in APP_ALIASES:
        return APP_ALIASES[raw_target]

    # Reject URLs / dotted paths (e.g. "switch to github.com") and tasky text.
    if "." in raw_target:
        return None
    words = raw_target.split()
    if any(w in _TASKY_WORDS or w in _NOT_APP_WORDS for w in words):
        return None

    if len(words) == 1 and _UNKNOWN_APP_RE.match(raw_target):
        if verb in _EXPLICIT_SWITCH_VERBS or had_exe or had_app_suffix > 0:
            return raw_target
    return None


def parse_media_or_volume(text: str) -> WinAction | None:
    """Parse an exact volume, media, or screenshot voice command."""
    cleaned = _clean_phrase(text)
    if not cleaned:
        return None
    return _MEDIA_VOLUME_PHRASES.get(cleaned)


def _format_keys(keys: tuple[int, ...]) -> str:
    return "+".join(_VK_LABELS.get(vk, f"0x{vk:02X}") for vk in keys)


def _key_event(vk: int, *, up: bool) -> _INPUT:
    flags = _KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED_VKS:
        flags |= _KEYEVENTF_EXTENDEDKEY
    inp = _INPUT()
    inp.type = _INPUT_KEYBOARD
    inp.ki = _KEYBDINPUT(vk, 0, flags, 0, 0)
    return inp


def _build_chord_inputs(action: WinAction) -> list[_INPUT]:
    events: list[_INPUT] = []
    for _ in range(action.repeat):
        for vk in action.keys:
            events.append(_key_event(vk, up=False))
        for vk in reversed(action.keys):
            events.append(_key_event(vk, up=True))
    return events


def execute_win_action(action: WinAction, *, dry_run: bool = False) -> tuple[bool, str]:
    """Execute ``action`` via Win32 ``SendInput`` (no-op when ``dry_run=True``)."""
    if not action.keys or action.repeat < 1:
        return False, "invalid action"
    desc = f"{action.label} ({_format_keys(action.keys)}" + (f" x{action.repeat})" if action.repeat > 1 else ")")
    if dry_run:
        return True, f"[dry-run] {desc}"
    if sys.platform != "win32":
        return False, f"unsupported platform: {sys.platform}"

    inputs = _build_chord_inputs(action)
    array = (_INPUT * len(inputs))(*inputs)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    sent = int(user32.SendInput(len(inputs), array, ctypes.sizeof(_INPUT)))
    if sent != len(inputs):
        err = ctypes.get_last_error()
        return False, f"SendInput failed ({sent}/{len(inputs)}, err={err})"
    return True, action.label


def get_foreground_process_name() -> str | None:
    """Return the lowercased basename (without ``.exe``) of the active window."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    return _window_process(user32, user32.GetForegroundWindow())


def _window_process(user32, hwnd) -> str | None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return None
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return None
        path = buf.value
    finally:
        kernel32.CloseHandle(handle)

    if not path:
        return None
    stem = os.path.basename(path).strip().lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    return stem or None


def open_app_windows() -> list[tuple[str, str]]:
    """Local routing hints only. The native client still validates its binding."""
    if sys.platform != "win32":
        return []
    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsIconic.argtypes = [wintypes.HWND]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    windows = []

    @callback
    def visit(hwnd, _):
        if user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd):
            title = ctypes.create_unicode_buffer(512)
            if user.GetWindowTextW(hwnd, title, len(title)):
                app = _window_process(user, hwnd)
                if app:
                    windows.append((app, title.value))
        return True

    return windows if user.EnumWindows(visit, 0) else []


_BROWSERS = {"chrome", "brave", "msedge", "firefox", "opera", "vivaldi"}

_DICTATION_START_RE = re.compile(r"^(?:type|write|paste|enter|dictate|search for)\b", re.IGNORECASE)
_DICTATION_SPLIT_RE = re.compile(r"\b(?:type|write|paste|enter|dictate|search for)\b", re.IGNORECASE)

_GENERIC_WINDOW_KEYS = frozenset(
    {
        "new",
        "next",
        "last",
        "previous",
        "prev",
        "current",
        "active",
        "other",
        "first",
        "second",
        "browser",
        "window",
        "tab",
        "title",
        "page",
        "screen",
        "one",
        "it",
        "this",
        "that",
    }
)

_BARE_ACTION_WORDS = frozenset(
    {
        "refresh",
        "reload",
        "scroll",
        "click",
        "open",
        "close",
        "back",
        "forward",
        "copy",
        "paste",
        "save",
        "print",
        "undo",
        "redo",
        "zoom",
        "find",
        "search",
    }
)

_NOISE_TAB_PREFIX_WORDS = frozenset(
    {
        "his",
        "her",
        "their",
        "your",
        "our",
        "its",
        "this",
        "that",
        "these",
        "those",
        "here",
        "there",
        "please",
        "yes",
        "no",
        "ok",
        "okay",
        "maybe",
        "just",
        "actually",
        "sorry",
    }
)

_EXPLICIT_SELECT_WINDOW_RE = re.compile(r"^(?:use|pick|select|choose|switch to|go to)\s+(?:the\s+)?(.+?)\s+(window|tab)$")
_TITLE_CLARIFICATION_RE = re.compile(
    r"^(?:the\s+)?(?:(?:[\w.-]+\s+){0,2}(window|tab)\s+)?title\s+"
    r"(?:would\s+|should\s+|might\s+|will\s+)?(?:say|says|is|reads|has|contains)\s+(.+)$"
)
_WINDOW_CLARIFICATION_RE = re.compile(
    r"^(?:the\s+)?(?:[\w.-]+\s+){0,2}(window|tab)\s+"
    r"(?:(?:that|which)\s+)?(?:(?:has|with)\s+(?:a\s+)?title\s*[,;:-]*\s*)?"
    r"(?:(?:that|which|it)\s+)?(?:would\s+|should\s+|might\s+|will\s+)?"
    r"(?:say|says|is\s+called|is\s+named|is\s+titled|titled|named|called|reads|contains)\s+(.+)$"
)
_WINDOW_WITH_RE = re.compile(
    r"^(?:the\s+)?(?:[\w.-]+\s+){0,2}(window|tab)\s+(?:with|having)\s+"
    r"(?:(?:a|the)\s+title\s+)?(.+?)(?:\s+(?:in|as)\s+(?:the|its)\s+title)?$"
)
_NEEDED_SELECT_RE = re.compile(r"^(?:use|pick|select|choose)\s+(?:the\s+)?(.+)$")
_NEEDED_SAYS_RE = re.compile(
    r"^(?:it|that|this|the\s+one|one)(?:\s+(?:that|which))?\s+"
    r"(?:(?:would\s+|should\s+|might\s+|will\s+)?(?:say|says|is|reads|has|contains)|with|called|named|titled)\s+(.+)$"
)
_NEEDED_COPULA_RE = re.compile(
    r"^(?:it's|its|that's|thats)\s+(?:(?:the\s+)?one\s+)?(?:(?:called|named|titled|with)\s+)?(.+)$"
)

_COMMAND_WINDOW_NOUN_RE = re.compile(
    r"^(?:(?:in|on|using)\s+[\w .-]+?,\s*)?"
    r"(?:click(?:\s+on)?|select|switch\s+to|open|use|show(?:\s+me)?|go\s+to|look\s+at|check|(?:do\s+you\s+)?see|in|on)\s+(?:the\s+)?"
    r"([\w .-]{2,80}?)\s+(tab|window)\b"
)
_COMMAND_PREFIX_TITLE_RE = re.compile(r"^(?:in|on|using)\s+(?:the\s+)?([\w .-]{2,80}?),")
_COMMAND_TRAILING_IN_RE = re.compile(
    r"^.+\s+(?:in|inside)\s+(?:the\s+)?([\w .-]{2,80}?)(?:\s+(tab|window))?$"
)
_COMMAND_INSPECT_TITLE_RE = re.compile(
    r"^(?:(?:in|on|using)\s+[\w .-]+?,\s*)?"
    r"(?:do\s+you\s+see|see|look\s+at|check|show\s+me)\s+(?:the\s+)?([\w .-]{2,80}?)$"
)


def _title_key(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def _window_candidates(raw: str) -> list[str]:
    base = raw.strip(" \t\"'`.,;:-?!")
    base = re.sub(r"\s+(?:in\s+(?:the|its)\s+title|in\s+it|on\s+it)$", "", base).strip(" \t\"'`.,;:-?!")
    if not base:
        return []
    no_suffix = re.sub(r"\s+(?:window|tab|one)$", "", base).strip()
    no_article = re.sub(r"^(?:the|my|a|an)\s+", "", base).strip()
    both = re.sub(r"\s+(?:window|tab|one)$", "", no_article).strip()
    seen: list[str] = []
    for item in (base, no_suffix, no_article, both):
        if item and item not in seen:
            seen.append(item)
    return seen


# These are poor process names but common browser destinations.
_UI_WORDS = _NOT_APP_WORDS - {"inbox", "chat", "messages", "drive"}


def _match_window_key(
    raw: str,
    app: str,
    norm_titles: list[str],
    *,
    min_len: int = 2,
    reject_ui_words: bool = False,
) -> str | None:
    app_key = _title_key(app)
    for candidate in _window_candidates(raw):
        key = _title_key(candidate)
        if len(key) < min_len or key in _GENERIC_WINDOW_KEYS or key == app_key:
            continue
        if reject_ui_words and candidate in _UI_WORDS:
            continue
        if any(key in title for title in norm_titles):
            return key
    return None


def _tab_key(
    raw: str,
    *,
    min_len: int = 2,
    reject_ui_words: bool = False,
) -> str | None:
    base = raw.strip(" \t\"'`.,;:-?!")
    base = re.sub(r"\s+(?:in\s+(?:the|its)\s+title|in\s+it|on\s+it)$", "", base).strip(" \t\"'`.,;:-?!")
    if not base or re.search(r"\bwindow$", base):
        return None
    candidate = re.sub(r"^(?:the|my|a|an)\s+", "", base).strip()
    candidate = re.sub(r"\s+(?:tab|one)$", "", candidate).strip()
    if not candidate or "." in candidate:
        return None
    if "," in candidate or ";" in candidate:
        return None
    words = candidate.split()
    if len(words) > 5:
        return None
    if words[0] in _NOISE_TAB_PREFIX_WORDS or words[0] in _BARE_ACTION_WORDS:
        return None
    if any(w in _TASKY_WORDS for w in words):
        return None
    key = _title_key(candidate)
    if len(key) < min_len or key in _GENERIC_WINDOW_KEYS:
        return None
    if key in _BROWSERS or candidate in APP_ALIASES:
        return None
    if all(w in _UI_WORDS or w in _GENERIC_WINDOW_KEYS for w in words):
        return None
    if reject_ui_words and (candidate in _UI_WORDS or words[-1] in _UI_WORDS):
        return None
    return key


def resolve_window_routing(
    command: str,
    app: str,
    windows: list[tuple[str, str]],
    *,
    needs_window: bool = False,
) -> WindowRouting:
    """Resolve an explicit window hint, browser tab hint, or local title clarification.

    Matches exact normalized substrings of visible titles for ``app`` first
    (never fuzzy-binding mismatched words). For browser apps, unmatched tab
    destinations may populate ``tab_hint`` for native browser-scoped lookup.
    The native client still validates uniqueness and display scope.
    """
    raw = _POLITE_PREFIX.sub("", command.strip().replace("\u2019", "'")).strip()
    raw = _POLITE_SUFFIX.sub("", raw).strip()
    text = " ".join(raw.casefold().strip(" .?!").split())
    if not text or _DICTATION_START_RE.match(text):
        return WindowRouting()

    titles = [title for process, title in windows if process == app]
    norm_titles = [_title_key(title) for title in titles]
    is_browser = app in _BROWSERS

    match = _EXPLICIT_SELECT_WINDOW_RE.match(text)
    if match:
        target, noun = match[1], match[2]
        hint = _match_window_key(target, app, norm_titles) if norm_titles else None
        if hint is not None:
            return WindowRouting(hint=hint, clarification=True)
        tab_hint = _tab_key(target, reject_ui_words=True) if (is_browser and noun == "tab") else None
        return WindowRouting(hint=None, clarification=True, tab_hint=tab_hint)

    for pattern in (_TITLE_CLARIFICATION_RE, _WINDOW_CLARIFICATION_RE, _WINDOW_WITH_RE):
        match = pattern.match(text)
        if match:
            noun, target = match[1], match[2]
            hint = _match_window_key(target, app, norm_titles) if norm_titles else None
            if hint is not None:
                return WindowRouting(hint=hint, clarification=True)
            tab_hint = _tab_key(target, reject_ui_words=True) if (is_browser and noun != "window") else None
            return WindowRouting(hint=None, clarification=True, tab_hint=tab_hint)

    if needs_window:
        match = _NEEDED_SELECT_RE.match(text)
        if match and not re.search(r"\b(?:and|then|to)\b", match[1]):
            hint = _match_window_key(match[1], app, norm_titles) if norm_titles else None
            if hint is not None:
                return WindowRouting(hint=hint, clarification=True)
            tab_hint = _tab_key(match[1], reject_ui_words=True) if is_browser else None
            return WindowRouting(hint=None, clarification=True, tab_hint=tab_hint)
        for pattern in (_NEEDED_SAYS_RE, _NEEDED_COPULA_RE):
            match = pattern.match(text)
            if match:
                hint = _match_window_key(match[1], app, norm_titles) if norm_titles else None
                if hint is not None:
                    return WindowRouting(hint=hint, clarification=True)
                tab_hint = _tab_key(match[1], reject_ui_words=True) if is_browser else None
                return WindowRouting(hint=None, clarification=True, tab_hint=tab_hint)
        first_word = text.split(None, 1)[0]
        if first_word not in _BARE_ACTION_WORDS:
            if norm_titles:
                hint = _match_window_key(text, app, norm_titles)
                if hint is not None:
                    return WindowRouting(hint=hint, clarification=True)
            if is_browser:
                tab_hint = _tab_key(text, reject_ui_words=True)
                if tab_hint is not None:
                    return WindowRouting(hint=None, clarification=True, tab_hint=tab_hint)
                if re.search(r"\b(?:window|tab)$", text):
                    return WindowRouting(hint=None, clarification=True)

    can_match_window = bool(norm_titles)
    can_match_tab = is_browser and len(norm_titles) >= 1
    routing_prefix = _DICTATION_SPLIT_RE.split(text, maxsplit=1)[0].strip()
    if not routing_prefix:
        return WindowRouting()

    match = _COMMAND_WINDOW_NOUN_RE.match(routing_prefix)
    if match:
        target, noun = match[1], match[2]
        if can_match_window:
            hint = _match_window_key(target, app, norm_titles)
            if hint is not None:
                return WindowRouting(hint=hint)
        if can_match_tab and noun == "tab":
            tab_hint = _tab_key(target, reject_ui_words=True)
            if tab_hint is not None:
                # Native tab discovery already performs the selection. Do not
                # send a second click to the planner for a selection-only turn.
                only_select = match.end() == len(routing_prefix) == len(text) and bool(
                    re.match(r"^(?:click|select|switch to|go to|use)\b", text)
                    or re.match(r"^(?:in|on|using) [\w .-]+?,\s*click\b", text)
                )
                return WindowRouting(tab_hint=tab_hint, clarification=only_select)
        if (is_browser or noun == "window") and _title_key(target) not in _GENERIC_WINDOW_KEYS | {_title_key(app)}:
            return WindowRouting(clarification=True)
        return WindowRouting()

    for pattern in (_COMMAND_PREFIX_TITLE_RE, _COMMAND_INSPECT_TITLE_RE):
        match = pattern.match(routing_prefix)
        if match:
            if can_match_window:
                hint = _match_window_key(match[1], app, norm_titles, min_len=4, reject_ui_words=True)
                if hint is not None:
                    return WindowRouting(hint=hint)
            if can_match_tab and pattern is _COMMAND_PREFIX_TITLE_RE:
                tab_hint = _tab_key(match[1], min_len=4, reject_ui_words=True)
                if tab_hint is not None:
                    return WindowRouting(tab_hint=tab_hint)

    match = _COMMAND_TRAILING_IN_RE.match(routing_prefix)
    if match:
        target, noun = match[1], match[2]
        if can_match_window:
            hint = _match_window_key(target, app, norm_titles, min_len=4, reject_ui_words=True)
            if hint is not None:
                return WindowRouting(hint=hint)
        if can_match_tab and noun != "window":
            tab_hint = _tab_key(target, min_len=4, reject_ui_words=True)
            if tab_hint is not None:
                return WindowRouting(tab_hint=tab_hint)
        if noun and _title_key(target) not in _GENERIC_WINDOW_KEYS | {_title_key(app)}:
            return WindowRouting(clarification=True)

    return WindowRouting()


def window_hint(
    command: str,
    app: str,
    windows: list[tuple[str, str]],
    *,
    needs_window: bool = False,
) -> str | None:
    """Use only an explicitly named tab/window or title clarification, never arbitrary dictated text."""
    return resolve_window_routing(command, app, windows, needs_window=needs_window).hint


def infer_app(command: str, current: str, aliases: Mapping[str, str],
              windows: list[tuple[str, str]]) -> str | None:
    """Return None for ambiguous or unavailable targets. Never forward titles."""
    apps = {app for app, _ in windows}
    names = {**APP_ALIASES, **aliases}
    text = _POLITE_PREFIX.sub("", command.casefold()).strip(" .?!")
    # Only routing phrases count. "Type chrome" and "click Settings" are content.
    if re.match(r"^(?:type|write|paste|enter|dictate|search for)\b", text):
        return current
    # Do not interpret words inside dictated content as a second destination.
    text = re.split(r"\b(?:type|write|paste|enter|dictate|search for)\b", text, maxsplit=1)[0].strip()
    matches = {
        app for name, app in names.items()
        if re.search(r"(?:^|\b(?:in|inside|using) (?:the )?)" + re.escape(name) + r"(?=$|,|:| please$| app\b)", text)
        or re.match(r"(?:in|inside|using) (?:the )?" + re.escape(name) + r"\s", text)
        or re.match(r"(?:use |pick |select |choose )?(?:the )?" + re.escape(name) + r" window\b", text)
        or re.match(re.escape(name) + r" (?:click|show|find|open|refresh|scroll)\b", text)
    }
    if matches:
        return next(iter(matches)) if len(matches) == 1 and matches <= apps else None
    # An app may be absent from the spoken phrase ("scroll down in AI Studio").
    # Prefer a unique window title, then the current or only available browser.
    destination = _COMMAND_PREFIX_TITLE_RE.match(text) or _COMMAND_TRAILING_IN_RE.match(text)
    if destination and (current in _BROWSERS or current not in apps):
        key = _tab_key(destination[1], min_len=4, reject_ui_words=True)
        if key:
            hits = {app for app, title in windows if app in _BROWSERS and key in _title_key(title)}
            if hits:
                return next(iter(hits)) if len(hits) == 1 else None
            if current not in apps:
                browsers = apps & _BROWSERS
                return next(iter(browsers)) if len(browsers) == 1 else None
    if not re.search(
        r"\b(?:browser|webpage|website|address bar|browser tab)\b"
        r"|\b(?:in|on|inside|click(?: on)?|select|switch to|use|pick|choose|open)\s+(?:the\s+)?[\w .-]+?\s+tab\b"
        r"|\btab$",
        text,
    ):
        return current
    browsers = apps & _BROWSERS
    tab = re.search(r"(?:click(?: on)?|select|switch to|open|in|inside) (?:the )?(.+?) tab$", text)
    if tab:
        key = re.sub(r"\W", "", tab[1])
        hits = {app for app, title in windows if app in browsers and len(key) >= 4
                and key in re.sub(r"\W", "", title.casefold())}
        if hits:
            return next(iter(hits)) if len(hits) == 1 else None
    if current in browsers:
        return current
    return next(iter(browsers)) if len(browsers) == 1 else None


def try_handle_local_command(
    text: str,
    *,
    dry_run: bool = False,
    foreground_fn: Callable[[], str | None] | None = None,
    aliases: Mapping[str, str] | None = None,
) -> LocalActionResult | None:
    """Single entry point for ``voice_to_brain.py`` zero-token Windows commands.

    Returns a ``LocalActionResult`` when handled locally, or ``None`` when the
    command should continue to the Freefall brain.
    """
    target = parse_switch_app(text, aliases=aliases)
    if target is not None:
        if target == ACTIVE_WINDOW_SENTINEL:
            if dry_run and foreground_fn is None:
                return LocalActionResult(
                    handled=True,
                    kind="switch_app",
                    message="[dry-run] follow active window",
                    switch_app=ACTIVE_WINDOW_SENTINEL,
                    overlay_say="Following active window",
                )
            resolver = foreground_fn or get_foreground_process_name
            proc = resolver()
            if proc:
                return LocalActionResult(
                    handled=True,
                    kind="switch_app",
                    message=f"Targeting active window: {proc}",
                    switch_app=proc,
                    overlay_say=f"Switched to {proc}",
                )
            return LocalActionResult(
                handled=True,
                kind="switch_app",
                message="Could not detect active window process",
                switch_app=None,
                overlay_say="No active window found",
                succeeded=False,
            )
        return LocalActionResult(
            handled=True,
            kind="switch_app",
            message=f"Targeting {target}",
            switch_app=target,
            overlay_say=f"Switched to {target}",
        )

    action = parse_media_or_volume(text)
    if action is not None:
        ok, msg = execute_win_action(action, dry_run=dry_run)
        if action.kind.startswith("volume_"):
            kind = "volume"
        elif action.kind == "screenshot":
            kind = "screenshot"
        else:
            kind = "media"
        return LocalActionResult(
            handled=True,
            kind=kind,
            message=msg,
            switch_app=None,
            overlay_say=action.label if ok else msg,
            succeeded=ok,
        )

    return None
