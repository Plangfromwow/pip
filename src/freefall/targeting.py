"""Deterministic multi-monitor and duplicate-tab target resolution.

This module is pure: it parses the user's request, matches it against a
``client.targets`` snapshot, and returns either a resolved destination or a
short spoken clarification. It never touches the OS, sockets or models.

The resolver favors strictness over guessing: an explicit monitor qualifier
never silently falls back to another display, and a drawing task aimed at a
site that is not found never resolves to an unrelated window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re


# --------------------------------------------------------------------- catalogs

_APP_NAMES = {
    "t3 code": "T3 Code",
    "visual studio code": "VS Code",
    "vs code": "VS Code",
    "windows terminal": "Terminal",
    "file explorer": "File Explorer",
    "google chrome": "Chrome",
    "microsoft edge": "Edge",
    "brave browser": "Brave",
    "brave": "Brave",
    "chrome": "Chrome",
    "edge": "Edge",
    "firefox": "Firefox",
    "notepad": "Notepad",
    "mspaint": "Paint",
    "paint": "Paint",
    "explorer": "File Explorer",
    "terminal": "Terminal",
    "powershell": "Terminal",
    "calculator": "Calculator",
    "calc": "Calculator",
    "vscode": "VS Code",
    "figma": "Figma",
    "slack": "Slack",
    "discord": "Discord",
    "obsidian": "Obsidian",
    "spotify": "Spotify",
    "t3": "T3",
}

# Canonical executable/process-stem aliases for recognized spoken app names.
# Matching stays bound to process identity (`window["app"]`), never untrusted tab titles.
_APP_EXE_ALIASES: dict[str, tuple[str, ...]] = {
    "brave": ("brave", "brave browser"),
    "chrome": ("chrome", "google chrome"),
    "edge": ("edge", "msedge", "microsoft edge"),
    "firefox": ("firefox",),
    "notepad": ("notepad",),
    "paint": ("paint", "mspaint"),
    "vs code": ("vs code", "vscode", "code", "visual studio code"),
    "file explorer": ("file explorer", "explorer"),
    "terminal": ("terminal", "windowsterminal", "windows terminal", "wt", "powershell", "pwsh"),
    "calculator": ("calculator", "calculatorapp", "calc"),
    "t3": ("t3", "t3 code", "t3-code"),
    "t3 code": ("t3 code", "t3-code", "t3"),
    "figma": ("figma",),
    "slack": ("slack",),
    "discord": ("discord",),
    "obsidian": ("obsidian",),
    "spotify": ("spotify",),
}

_SITE_NAMES = {
    "excalidraw": "Excalidraw",
    "github.com": "GitHub",
    "github": "GitHub",
    "youtube": "YouTube",
    "gmail": "Gmail",
    "google": "Google",
    "notion": "Notion",
    "figma": "Figma",
}

_SPATIAL_WORDS = ("left", "right", "center", "centre", "middle", "main", "primary", "top", "bottom")
_SPATIAL_CANON = {"centre": "center", "middle": "center"}
_SPATIAL_ORDER = {
    "left": 0,
    "top": 1,
    "center": 2,
    "main": 3,
    "primary": 3,
    "right": 4,
    "bottom": 5,
}

_ORDINAL_WORDS = (
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
)
_ORDINAL_NUMBERS = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "1st": 1,
    "2nd": 2,
    "3rd": 3,
    "4th": 4,
    "5th": 5,
    "6th": 6,
    "7th": 7,
    "8th": 8,
    "9th": 9,
    "10th": 10,
}
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_BROWSER_RE = re.compile(
    r"(?<![a-z])(?:brave|chrome|chromium|msedge|edge|firefox|safari|arc|opera|vivaldi|browser)(?![a-z])"
)

_ACTION_RE = re.compile(
    r"\b(?:draw|write|type|click|press|fill|edit|create|make|add|erase|delete|read|"
    r"highlight|drag|select|scroll|find|search|play|pause|watch|book|reply|send|update|"
    r"rename|copy|paste|zoom|sketch|annotate|circle|box|arrow|line)\b",
    re.IGNORECASE,
)
_OPEN_RE = re.compile(r"\b(?:open|launch|start|create|new)\b", re.IGNORECASE)
_PREDICATIVE_OPEN_RE = re.compile(r"\b(?:is|are|was|were|'s|still|already)\s+open\b", re.IGNORECASE)
_LOOK_ONLY_RE = re.compile(
    r"^\s*(?:look at|take a look at|have a look at|show me|see|view|what'?s on|what is on|look)\b",
    re.IGNORECASE,
)
_OPEN_OR_SWITCH_RE = re.compile(
    r"\b(?:open|launch|start|create|switch|focus|go to|bring up|bring forward|activate|move to|pull up)\b",
    re.IGNORECASE,
)
_BRAVE_MEM_SUFFIX_RE = re.compile(r"\s*-\s*Memory\s+usage\s*-\s*[\d.]+\s*[KMGT]?B\s*$", re.IGNORECASE)


def clean_tab_title(title: str | None) -> str:
    """Strip volatile browser memory-usage suffixes from UIA tab names."""
    if not isinstance(title, str):
        return ""
    return _BRAVE_MEM_SUFFIX_RE.sub("", title).strip()


_LEFT_EDGE_RE = re.compile(
    r"\b(?:on|at|in|to)\s+(?:the\s+|my\s+|our\s+)?"
    r"(left|right|center|centre|middle|main|primary|top|bottom)\b"
    r"(?!\s+(?:side|edge|half|corner|part|button|hand|click|menu|pane|panel|bar|"
    r"column|row|list|of|image|page|canvas|board|window|monitor|screen|display)\b)",
    re.IGNORECASE,
)


def _compile_names(names):
    alt = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])(?:{alt})(?![a-z0-9])", re.IGNORECASE)


_APP_RE = _compile_names(_APP_NAMES)
_SITE_RE = _compile_names(_SITE_NAMES)

# Direction + app/site ("left Excalidraw", "right Brave") is a target qualifier.
# "edge" is left out on purpose: "left edge" is ordinary directional English.
_DIRECTIONAL_TARGETS = sorted(
    {name for name in (*_APP_NAMES, *_SITE_NAMES) if name != "edge"},
    key=len,
    reverse=True,
)
_DIRECTIONAL_TARGET_RE = _compile_names(_DIRECTIONAL_TARGETS)


# --------------------------------------------------------------------- parsing


@dataclass
class ParsedTargetRequest:
    display_qualifier: str | int | None = None
    app: str | None = None
    site: str | None = None
    is_look_only: bool = False
    is_open_or_switch: bool = False
    is_action_on_site: bool = False
    cleaned_task: str = ""
    is_open: bool = False


def _canon_spatial(word: str) -> str:
    word = word.strip().lower()
    return _SPATIAL_CANON.get(word, word)


def _spatial_key(word: str) -> str:
    word = _canon_spatial(word)
    return "main" if word == "primary" else word


def _ordinal(index: int) -> str:
    if 0 <= index < len(_ORDINAL_WORDS):
        return _ORDINAL_WORDS[index]
    return str(index + 1)


def _normalize_reply_word(word: str) -> str:
    w = word.strip().lower().strip(".,!?;:'\"")
    if not w:
        return ""
    if w in _SPATIAL_CANON:
        return _SPATIAL_CANON[w]
    if w == "primary":
        return "main"
    if w in _ORDINAL_NUMBERS:
        return _ordinal(_ORDINAL_NUMBERS[w] - 1)
    if w in _NUMBER_WORDS:
        return _ordinal(_NUMBER_WORDS[w] - 1)
    if w.isdigit():
        n = int(w)
        if 1 <= n <= len(_ORDINAL_WORDS):
            return _ordinal(n - 1)
        return w
    return w


def _find_entities(text: str) -> tuple[str | None, str | None]:
    lower = text.lower()
    app = None
    app_span = None
    for match in _APP_RE.finditer(lower):
        key = match.group(0).lower()
        if key == "edge":
            before = re.search(r"([a-z]+)\s+$", lower[: match.start()])
            if before and before.group(1) in _SPATIAL_WORDS:
                continue
        app = _APP_NAMES[key]
        app_span = match.span()
        break

    site = None
    for match in _SITE_RE.finditer(lower):
        if app_span is not None and not (match.end() <= app_span[0] or match.start() >= app_span[1]):
            continue
        site = _SITE_NAMES[match.group(0).lower()]
        break
    return app, site


def _parse_display_qualifier(text: str) -> str | int | None:
    lower = text.lower()

    m = re.search(
        r"\b(first|second|third|fourth|fifth|sixth|1st|2nd|3rd|4th|5th|6th)\s+(?:monitor|screen|display)\b",
        lower,
    )
    if m:
        return _ORDINAL_NUMBERS[m.group(1)]

    m = re.search(r"\b(?:monitor|screen|display)\s*(?:#|no\.?|number)?\s*(\d+)\b", lower)
    if m:
        return int(m.group(1))

    m = re.search(r"\b(?:monitor|screen|display)\s*(?:number\s*)?(one|two|three|four|five|six)\b", lower)
    if m:
        return _NUMBER_WORDS[m.group(1)]

    m = re.search(
        r"\b(left|right|center|centre|middle|main|primary|top|bottom)\s+(?:monitor|screen|display)\b",
        lower,
    )
    if m:
        return _canon_spatial(m.group(1))

    m = _LEFT_EDGE_RE.search(lower)
    if m:
        return _canon_spatial(m.group(1))

    m = _DIRECTIONAL_TARGET_RE.search(lower)
    if m:
        before = lower[: m.start()]
        # A directional word immediately before an app/site name is the target
        # qualifier: "draw on the left Excalidraw" -> left.
        d = re.search(
            r"\b(left|right|center|centre|middle|main|primary|top|bottom)\s+(?:the\s+)?$",
            before,
        )
        if d:
            return _canon_spatial(d.group(1))
    return None


def parse_target_request(text: str) -> ParsedTargetRequest:
    text = str(text or "")
    app, site = _find_entities(text)
    qualifier = _parse_display_qualifier(text)
    is_look_only = bool(_LOOK_ONLY_RE.match(text))
    # Predicative "it's open in Brave" describes state, not an imperative "open" command.
    text_for_open = _PREDICATIVE_OPEN_RE.sub("", text)
    is_open = bool(_OPEN_RE.search(text_for_open))
    is_open_or_switch = bool(_OPEN_OR_SWITCH_RE.search(text_for_open))
    is_action_on_site = bool(site) and bool(_ACTION_RE.search(text)) and not is_open_or_switch
    return ParsedTargetRequest(
        display_qualifier=qualifier,
        app=app,
        site=site,
        is_look_only=is_look_only,
        is_open_or_switch=is_open_or_switch,
        is_action_on_site=is_action_on_site,
        cleaned_task=" ".join(text.split()).strip(),
        is_open=is_open,
    )


def needs_target_query(text: str, *, monitor_count: int = 1, has_site_or_app: bool = False) -> bool:
    parsed = parse_target_request(text)
    if parsed.display_qualifier is not None:
        return True
    if monitor_count > 1 and (parsed.app or parsed.site or has_site_or_app):
        return True
    return False


# --------------------------------------------------------------------- display


def resolve_display(displays: list[dict], qualifier: str | int | None) -> dict | None:
    if qualifier is None or isinstance(qualifier, bool):
        return None
    displays = [d for d in (displays or []) if isinstance(d, dict)]

    if isinstance(qualifier, int):
        return _display_by_number(displays, qualifier)

    q = str(qualifier).strip().lower()
    if not q:
        return None
    if q.startswith("gdi:"):
        rest = q[4:].strip()
        if rest.isdigit():
            return _display_by_number(displays, int(rest))
        return None
    if q.isdigit():
        return _display_by_number(displays, int(q))

    q = _spatial_key(q)
    for display in displays:
        spatial = display.get("spatial")
        if isinstance(spatial, str) and _spatial_key(spatial) == q:
            return display
        aliases = display.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            if isinstance(alias, str) and _spatial_key(alias) == q:
                return display
        if q == "main" and display.get("primary") is True:
            return display
    return None


def _display_by_number(displays: list[dict], number: int) -> dict | None:
    for display in displays:
        gdi = display.get("gdi_index")
        if gdi is not None:
            try:
                if int(gdi) == number:
                    return display
            except (TypeError, ValueError):
                pass
        elif display.get("id") == number:
            return display
    # No display had gdi_index: older snapshots use id as the number.
    if all(d.get("gdi_index") is None for d in displays):
        for display in displays:
            if str(display.get("id")) == str(number):
                return display
    return None


def _display_label(display: dict | None) -> str | None:
    if not isinstance(display, dict):
        return None
    spatial = display.get("spatial")
    if isinstance(spatial, str) and spatial.strip():
        return _canon_spatial(spatial)
    if display.get("primary") is True:
        return "main"
    aliases = display.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    for alias in aliases:
        if isinstance(alias, str) and alias.strip():
            return _canon_spatial(alias)
    return None


# --------------------------------------------------------------------- matching


def _norm_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _token_matches(title_tok: str, query_tok: str) -> bool:
    if title_tok == query_tok:
        return True
    if len(query_tok) >= 3 and len(title_tok) >= 3:
        if title_tok.rstrip("s") == query_tok.rstrip("s"):
            return True
        if title_tok.startswith(query_tok) and len(title_tok) - len(query_tok) <= 2:
            return True
    return False


def _contains(text, term: str | None) -> bool:
    if not isinstance(text, str) or not term:
        return False
    low_text = clean_tab_title(text).lower()
    low_term = clean_tab_title(term).lower().strip()
    if not low_term:
        return False
    if low_term in low_text:
        return True
    q_tokens = _norm_tokens(low_term)
    if not q_tokens:
        return False
    t_tokens = _norm_tokens(low_text)
    if not t_tokens:
        return False
    # Handle Whisper word splits like "crash out" <-> "CRASHOUT".
    q_compact = "".join(q_tokens)
    t_compact = "".join(t_tokens)
    if len(q_compact) >= 4 and q_compact in t_compact:
        return True
    return all(any(_token_matches(tt, qt) for tt in t_tokens) for qt in q_tokens)


def _norm_app_name(name: str) -> str:
    low = " ".join(name.strip().lower().split())
    if low.endswith(".exe"):
        low = low[:-4].strip()
    return low


def _app_matches(window: dict, app: str) -> bool:
    window_app = window.get("app")
    if not isinstance(window_app, str) or not app:
        return False
    win_norm = _norm_app_name(window_app)
    app_norm = _norm_app_name(app)
    if not win_norm or not app_norm:
        return False
    if win_norm == app_norm:
        return True
    aliases = _APP_EXE_ALIASES.get(app_norm)
    if aliases:
        for alias in aliases:
            if win_norm == alias or re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", win_norm):
                return True
        return False
    return bool(
        re.search(
            rf"(?<![a-z0-9]){re.escape(app_norm)}(?![a-z0-9])",
            win_norm,
        )
    )


def _site_matches(window: dict, site: str) -> bool:
    if _contains(window.get("title"), site):
        return True
    for tab in window.get("tabs") or []:
        if isinstance(tab, dict) and _contains(tab.get("title"), site):
            return True
    return False


def _window_matches_target(window: dict, app: str | None, site: str | None) -> bool:
    if app and not _app_matches(window, app):
        return False
    if site and not _site_matches(window, site):
        return False
    return True


def _is_browser_window(window: dict) -> bool:
    app = window.get("app")
    if not isinstance(app, str):
        return False
    return bool(_BROWSER_RE.search(app.lower()))


def _is_browser_app(app: str | None) -> bool:
    return bool(app) and bool(_BROWSER_RE.search(app.lower()))


def _needs_tabs(windows: list[dict], app: str | None, site: str | None) -> bool:
    if not site:
        return False
    # A title or already-listed tab matching the site is enough to decide.
    for window in windows:
        if app and not _app_matches(window, app):
            continue
        if _site_matches(window, site):
            return False
    for window in windows:
        if app:
            if not _app_matches(window, app) or not _is_browser_window(window):
                continue
        elif not _is_browser_window(window):
            continue
        if window.get("tabs_complete") is not True:
            return True
    return False


def _find_display(displays: list[dict], display_id) -> dict | None:
    if display_id is None:
        return None
    for display in displays:
        if display.get("id") == display_id or str(display.get("id")) == str(display_id):
            return display
    return None


def _same_display(left, right) -> bool:
    if left is None or right is None:
        return False
    return left == right or str(left) == str(right)


def _display_sort_key(display: dict | None):
    if not isinstance(display, dict):
        return (1, 0.0, 0.0, 99)
    order = _SPATIAL_ORDER.get(_display_label(display) or "", 99)
    bounds = display.get("bounds_px")
    if isinstance(bounds, (list, tuple)) and len(bounds) >= 2:
        try:
            return (0, float(bounds[0]), float(bounds[1]), order)
        except (TypeError, ValueError):
            pass
    return (1, 0.0, 0.0, order)


def _foreground_window(snapshot: dict, windows: list[dict]) -> dict | None:
    foreground_id = snapshot.get("foreground_window_id")
    if foreground_id is not None:
        for window in windows:
            if window.get("window_id") == foreground_id or str(window.get("window_id")) == str(foreground_id):
                return window
    for window in windows:
        if window.get("foreground") is True:
            return window
    return None


# --------------------------------------------------------------------- resolution


@dataclass
class Resolution:
    status: str
    op: str
    display_id: object | None = None
    display_spatial: str | None = None
    window_id: object | None = None
    tab_id: object | None = None
    prompt: str | None = None
    candidates: list[dict] = field(default_factory=list)
    needs_tabs: bool = False
    tab_title: str | None = None
    tab_index: int | None = None
    app: str | None = None
    selected: bool = False
    foreground: bool = False


def _choice_phrase(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} or {items[1]}"
    return ", ".join(items[:-1]) + f", or {items[-1]}"


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _ambiguous_windows(
    matching: list[dict],
    displays: list[dict],
    app: str | None,
    site: str | None,
) -> Resolution:
    def sort_key(window):
        display = _find_display(displays, window.get("display_id"))
        return (_display_sort_key(display), str(window.get("window_id", "")))

    ordered = sorted(matching, key=sort_key)
    labels = []
    display_by_window = []
    for window in ordered:
        display = _find_display(displays, window.get("display_id"))
        display_by_window.append(display)
        labels.append(_display_label(display))

    if all(labels) and len(set(labels)) == len(labels):
        keys = [str(label) for label in labels]
    else:
        keys = [_ordinal(i) for i in range(len(ordered))]

    candidates = []
    for window, key, label, display in zip(ordered, keys, labels, display_by_window):
        candidates.append(
            {
                "key": key,
                "display_id": window.get("display_id"),
                "display_spatial": label,
                "window_id": window.get("window_id"),
                "tab_id": None,
                "title": window.get("title", ""),
                "app": window.get("app", ""),
                "aliases": list((display or {}).get("aliases") or []),
            }
        )
    name = site or app or "window"
    prompt = f"{_capitalize(_choice_phrase(keys))} {name}?"
    return Resolution(
        status="ambiguous",
        op="focus_window",
        prompt=prompt,
        candidates=candidates,
    )


def _resolve_single_window(
    window: dict,
    app: str | None,
    site: str | None,
    displays: list[dict],
    explicit_display_id=None,
    explicit_label: str | None = None,
) -> Resolution:
    display_id = explicit_display_id if explicit_display_id is not None else window.get("display_id")
    label = explicit_label
    if label is None:
        label = _display_label(_find_display(displays, window.get("display_id")))

    if site:
        tabs = [tab for tab in (window.get("tabs") or []) if isinstance(tab, dict)]
        selected = next((tab for tab in tabs if tab.get("selected")), None)
        if selected is not None and _contains(selected.get("title"), site):
            return Resolution(
                status="resolved",
                op="focus_window",
                display_id=display_id,
                display_spatial=label,
                window_id=window.get("window_id"),
                tab_id=selected.get("tab_id"),
                tab_title=clean_tab_title(selected.get("title")),
                tab_index=selected.get("index"),
                app=window.get("app"),
                selected=True,
                foreground=bool(window.get("foreground")),
            )

        matches = [tab for tab in tabs if _contains(tab.get("title"), site)]
        if len(matches) == 1:
            return Resolution(
                status="resolved",
                op="focus_window",
                display_id=display_id,
                display_spatial=label,
                window_id=window.get("window_id"),
                tab_id=matches[0].get("tab_id"),
                tab_title=clean_tab_title(matches[0].get("title")),
                tab_index=matches[0].get("index"),
                app=window.get("app"),
                selected=bool(matches[0].get("selected")),
                foreground=bool(window.get("foreground")),
            )
        if len(matches) >= 2:
            indexed = list(enumerate(matches))
            indexed.sort(
                key=lambda pair: (
                    pair[1].get("index") if isinstance(pair[1].get("index"), int) else 10**9,
                    pair[0],
                )
            )
            keys = [_ordinal(i) for i in range(len(indexed))]
            candidates = []
            for key, (_, tab) in zip(keys, indexed):
                candidates.append(
                    {
                        "key": key,
                        "tab_id": tab.get("tab_id"),
                        "index": tab.get("index"),
                        "title": tab.get("title", ""),
                        "window_id": window.get("window_id"),
                        "display_id": display_id,
                        "display_spatial": label,
                        "app": window.get("app", ""),
                    }
                )
            name = site or app or "tab"
            suffix = f" on the {label}" if len(displays) > 1 and label else ""
            prompt = f"{_capitalize(_choice_phrase(keys))} {name} tab{suffix}?"
            return Resolution(
                status="ambiguous",
                op="focus_window",
                display_id=display_id,
                display_spatial=label,
                window_id=window.get("window_id"),
                prompt=prompt,
                candidates=candidates,
            )

        if _contains(window.get("title"), site):
            return Resolution(
                status="resolved",
                op="focus_window",
                display_id=display_id,
                display_spatial=label,
                window_id=window.get("window_id"),
                tab_id=None,
                tab_title=window.get("title"),
                app=window.get("app"),
                selected=True,
                foreground=bool(window.get("foreground")),
            )
        if window.get("tabs_complete") is not True and (
            _is_browser_window(window) or _is_browser_app(app)
        ):
            return Resolution(
                status="not_found",
                op="focus_window",
                display_id=display_id,
                display_spatial=label,
                needs_tabs=True,
            )
        return Resolution(
            status="not_found",
            op="focus_window",
            display_id=display_id,
            display_spatial=label,
        )

    return Resolution(
        status="resolved",
        op="focus_window",
        display_id=display_id,
        display_spatial=label,
        window_id=window.get("window_id"),
    )


def resolve_target(snapshot: dict, request: ParsedTargetRequest) -> Resolution:
    snapshot = snapshot or {}
    displays = [d for d in (snapshot.get("displays") or []) if isinstance(d, dict)]
    windows = [w for w in (snapshot.get("windows") or []) if isinstance(w, dict)]
    app = request.app
    site = request.site
    has_target = bool(app or site)
    not_found_op = "open" if request.is_open else "focus_window"

    if request.display_qualifier is not None:
        display = resolve_display(displays, request.display_qualifier)
        if display is None:
            return Resolution(
                status="display_not_found",
                op=not_found_op if has_target else "switch_display",
            )
        display_id = display.get("id")
        label = _display_label(display)
        if not has_target:
            return Resolution(
                status="resolved",
                op="switch_display",
                display_id=display_id,
                display_spatial=label,
            )

        on_display = [w for w in windows if _same_display(w.get("display_id"), display_id)]
        matching = [w for w in on_display if _window_matches_target(w, app, site)]
        if not matching:
            needs_tabs = bool(site) and _needs_tabs(on_display, app, site)
            return Resolution(
                status="not_found",
                op=not_found_op,
                display_id=display_id,
                display_spatial=label,
                needs_tabs=needs_tabs,
            )
        if len(matching) > 1:
            resolution = _ambiguous_windows(matching, displays, app, site)
            resolution.op = not_found_op if request.is_open else "focus_window"
            return resolution
        resolution = _resolve_single_window(
            matching[0],
            app,
            site,
            displays,
            explicit_display_id=display_id,
            explicit_label=label,
        )
        if resolution.status == "not_found":
            resolution.op = not_found_op
        return resolution

    if not has_target:
        if request.is_look_only:
            capture = snapshot.get("capture_display")
            display = resolve_display(displays, capture)
            if display is not None:
                return Resolution(
                    status="resolved",
                    op="switch_display",
                    display_id=display.get("id"),
                    display_spatial=_display_label(display),
                )
        return Resolution(status="not_found", op="switch_display")

    foreground = _foreground_window(snapshot, windows)
    if foreground is not None and _window_matches_target(foreground, app, site):
        resolution = _resolve_single_window(foreground, app, site, displays)
        if resolution.status != "not_found" or not resolution.needs_tabs:
            return resolution

    matching = [w for w in windows if _window_matches_target(w, app, site)]
    if len(matching) == 1:
        return _resolve_single_window(matching[0], app, site, displays)
    if len(matching) > 1:
        resolution = _ambiguous_windows(matching, displays, app, site)
        resolution.op = not_found_op if request.is_open else "focus_window"
        return resolution

    if site and _needs_tabs(windows, app, site):
        return Resolution(
            status="not_found",
            op=not_found_op,
            needs_tabs=True,
        )
    return Resolution(status="not_found", op=not_found_op)


# --------------------------------------------------------------------- pending


@dataclass
class PendingTarget:
    request_id: str
    original_task: str
    candidates: list[dict]
    layout_epoch: int | None = None
    revision: int | None = None
    expires_at: float = 0.0
    prompt: str = ""


def _candidate_list(candidates) -> list[dict]:
    if isinstance(candidates, dict):
        out = []
        for key, value in candidates.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("key", key)
                out.append(item)
            else:
                out.append({"key": key, "value": value})
        return out
    if isinstance(candidates, (list, tuple)):
        return [c for c in candidates if isinstance(c, dict)]
    return []


def match_pending_reply(pending: PendingTarget, utterance: str, now: float) -> dict | None:
    if pending is None:
        return None
    if now >= pending.expires_at:
        return None
    if not isinstance(utterance, str):
        return None

    tokens = re.findall(r"[a-z0-9]+", utterance.lower())
    filler = {
        "the",
        "a",
        "an",
        "my",
        "our",
        "your",
        "on",
        "at",
        "in",
        "to",
        "it",
        "that",
        "this",
        "please",
        "one",
        "window",
        "tab",
        "monitor",
        "screen",
        "display",
        "side",
        "number",
        "no",
        "option",
        "choice",
        "pick",
        "choose",
        "select",
        "ok",
        "okay",
        "yes",
    }
    cleaned = [token for token in tokens if token not in filler]
    if not cleaned or len(cleaned) > 2:
        return None

    if len(cleaned) == 1:
        word = _normalize_reply_word(cleaned[0])
    else:
        phrase = " ".join(_normalize_reply_word(token) for token in cleaned)
        word = phrase
        # Very short numeric/monitor phrases collapse to the last answer token.
        if cleaned[-1].isdigit() or cleaned[-1] in _NUMBER_WORDS or cleaned[-1] in _ORDINAL_NUMBERS:
            word = _normalize_reply_word(cleaned[-1])

    candidates = _candidate_list(pending.candidates)
    if not candidates:
        return None

    for candidate in candidates:
        key = _normalize_reply_word(str(candidate.get("key", "")))
        if key and word == key:
            return candidate
        spatial = candidate.get("display_spatial")
        if isinstance(spatial, str) and word == _normalize_reply_word(spatial):
            return candidate
        aliases = candidate.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            if isinstance(alias, str) and word == _normalize_reply_word(alias):
                return candidate

    # Numeric/ordinal replies may also choose by candidate order.
    if word in _ORDINAL_WORDS:
        index = _ORDINAL_WORDS.index(word)
        if 0 <= index < len(candidates):
            return candidates[index]
    return None
