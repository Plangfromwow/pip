"""Expanded instant browser commands: reopen tab, address bar, page top/bottom,
zoom reset, and `go to` / `navigate to` URLs. One key chord or one open line
each, matched without a model, browser-gated where the keys mean something else
outside a browser. No TCP, model or real input."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_instant import NoNetwork, ack, client, page_moved, send, until
from test_instant_browser_only import BROWSERS, NOT_BROWSERS

from freefall import instant
from freefall.commands import Command, parse_line, quote
from freefall.safety.gate import SafetyGate

MAC = {
    "reload": ("cmd", "r"),
    "close_tab": ("cmd", "w"),
    "reopen_tab": ("cmd", "shift", "t"),
    "address_bar": ("cmd", "l"),
    "top_of_page": ("cmd", "up"),
    "bottom_of_page": ("cmd", "down"),
    "zoom_reset": ("cmd", "0"),
}
OTHER = {
    "reload": ("control", "r"),
    "close_tab": ("control", "w"),
    "reopen_tab": ("control", "shift", "t"),
    "address_bar": ("control", "l"),
    "top_of_page": ("control", "home"),
    "bottom_of_page": ("control", "end"),
    "zoom_reset": ("control", "0"),
}

PHRASES = [
    ("refresh this tab", "reload"),
    ("reload the current tab", "reload"),
    ("refresh the current page", "reload"),
    ("close tab", "close_tab"),
    ("reopen tab", "reopen_tab"),
    ("reopen closed tab", "reopen_tab"),
    ("reopen last tab", "reopen_tab"),
    ("undo close tab", "reopen_tab"),
    ("address bar", "address_bar"),
    ("focus address bar", "address_bar"),
    ("Focus the address bar, please.", "address_bar"),
    ("go to the URL bar", "address_bar"),
    ("select the location bar", "address_bar"),
    ("select address bar", "address_bar"),
    ("url bar", "address_bar"),
    ("location bar", "address_bar"),
    ("scroll to top", "top_of_page"),
    ("scroll to the top", "top_of_page"),
    ("scroll to the top of the page", "top_of_page"),
    ("go to top", "top_of_page"),
    ("top of page", "top_of_page"),
    ("scroll to bottom", "bottom_of_page"),
    ("scroll to the bottom", "bottom_of_page"),
    ("go to bottom", "bottom_of_page"),
    ("go to the bottom of this page", "bottom_of_page"),
    ("bottom of page", "bottom_of_page"),
    ("reset zoom", "zoom_reset"),
    ("actual size", "zoom_reset"),
]


@pytest.mark.parametrize("text, name", PHRASES)
def test_new_shortcut_phrases_map_to_one_chord_per_platform(text, name):
    mac = instant.match(text, platform="macos", app="Safari")
    win = instant.match(text, platform="windows", app="chrome.exe")
    assert mac == instant.Intent("press", keys=MAC[name]), text
    assert win == instant.Intent("press", keys=OTHER[name]), text
    assert instant.match(text, platform="linux", app="Firefox") == instant.Intent("press", keys=OTHER[name]), text


@pytest.mark.parametrize(
    "text",
    [
        "scroll the page down",
        "scroll half a page up",
        "refresh this tab",
        "go to the address bar",
        "scroll to the top of the page",
        "go to the bottom of this page",
        "close tab",
        "reopen tab",
        "address bar",
        "focus address bar",
        "url bar",
        "location bar",
        "scroll to top",
        "scroll to the bottom",
        "go to top",
        "bottom of page",
        "reset zoom",
        "actual size",
    ],
)
@pytest.mark.parametrize("app", NOT_BROWSERS)
@pytest.mark.parametrize("platform", ["macos", "windows", "linux"])
def test_new_shortcuts_go_to_the_model_outside_a_browser(app, platform, text):
    assert instant.match(text, platform=platform, app=app) is None, (app, platform, text)


@pytest.mark.parametrize(
    "text, dy",
    [
        ("Scroll the page down.", 360),
        ("please scroll this page up", -360),
        ("scroll one page down", 680),
        ("scroll a page up", -680),
        ("scroll half a page down", 340),
        ("scroll half page up", -340),
    ],
)
def test_browser_page_scroll_uses_one_wheel_action_at_the_pointer(text, dy):
    intent = instant.match(text, platform="windows", app="chrome.exe")
    assert intent is not None
    assert instant.plan(intent, 1280, 800, (70, 120)) == [f"scroll 70 120 0 {dy}"]


@pytest.mark.parametrize(
    "text",
    [
        "refresh it",
        "refresh all tabs",
        "reload the other tab",
        "refresh this tab and send the result",
        "what does focus the address bar mean",
        "go to the address bar then type hello",
        "scroll the page",
        "scroll the page down in another window",
        "scroll half a page up and click",
        "scroll to the bottom of the page in Firefox",
        "go to the top of this page and submit",
        "“scroll the page down”",
    ],
)
def test_browser_navigation_requires_one_explicit_request_for_the_current_page(text):
    assert instant.match(text, platform="windows", app="chrome.exe") is None


def test_background_reload_uses_f5_only_for_a_windows_browser():
    def reload(platform, mode, app="chrome.exe"):
        return instant.match("refresh this tab", platform=platform, mode=mode, app=app)

    assert reload("windows", "background").keys == ("f5",)
    assert reload("windows", "background", "notepad") is None
    assert reload("windows", "drive").keys == ("control", "r")
    assert reload("linux", "background").keys == ("control", "r")
    assert reload("macos", "background", "Safari").keys == ("cmd", "r")


@pytest.mark.parametrize("app", BROWSERS)
def test_new_shortcuts_run_locally_in_every_known_browser(app):
    assert instant.match("reopen tab", platform="macos", app=app).keys == ("cmd", "shift", "t")
    assert instant.match("address bar", platform="windows", app=app).keys == ("control", "l")
    assert instant.match("scroll to top", platform="macos", app=app).keys == ("cmd", "up")
    assert instant.match("scroll to bottom", platform="windows", app=app).keys == ("control", "end")
    assert instant.match("reset zoom", platform="macos", app=app).keys == ("cmd", "0")


@pytest.mark.parametrize(
    "text",
    [
        "close the tab",
        "reopen the last tab",
        "scroll to the middle",
        "reset the zoom",
        "address the bar",
        "go to the top of the page and click it",  # a task, not a shortcut
    ],
)
def test_lookalikes_stay_with_the_model(text):
    assert instant.match(text, platform="macos", app="Safari") is None


WIN_ONLY_SHORTCUTS = [
    ("snap left", ("cmd", "left")),
    ("window left", ("cmd", "left")),
    ("snap right", ("cmd", "right")),
    ("window right", ("cmd", "right")),
    ("maximize", ("cmd", "up")),
    ("maximize window", ("cmd", "up")),
    ("minimize", ("cmd", "down")),
    ("minimize window", ("cmd", "down")),
    ("move to next monitor", ("cmd", "shift", "right")),
    ("move to monitor 2", ("cmd", "shift", "right")),
    ("next monitor", ("cmd", "shift", "right")),
    ("previous monitor", ("cmd", "shift", "left")),
    ("move to monitor 1", ("cmd", "shift", "left")),
    ("next window", ("alt", "tab")),
    ("switch window", ("alt", "tab")),
]


@pytest.mark.parametrize("text, keys", WIN_ONLY_SHORTCUTS)
@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_window_shortcuts_match_on_windows_and_linux(text, keys, platform):
    got = instant.match(text, platform=platform, app="notepad")
    assert got == instant.Intent("press", keys=keys), (text, platform)
    lines = instant.plan(got, 640, 400)
    cmd = parse_line(lines[0], width=640, height=400)
    assert isinstance(cmd, Command), lines


@pytest.mark.parametrize("text, _keys", WIN_ONLY_SHORTCUTS)
def test_window_shortcuts_are_skipped_on_macos(text, _keys):
    assert instant.match(text, platform="macos", app="Safari") is None, text


GLOBAL_EDIT_SHORTCUTS = [
    ("copy", ("cmd", "c"), ("control", "c")),
    ("copy that", ("cmd", "c"), ("control", "c")),
    ("paste", ("cmd", "v"), ("control", "v")),
    ("paste that", ("cmd", "v"), ("control", "v")),
    ("select all", ("cmd", "a"), ("control", "a")),
    ("save", ("cmd", "s"), ("control", "s")),
    ("save file", ("cmd", "s"), ("control", "s")),
]


@pytest.mark.parametrize("text, mac_keys, other_keys", GLOBAL_EDIT_SHORTCUTS)
@pytest.mark.parametrize("app", ["Safari", "Visual Studio Code", None])
def test_global_edit_shortcuts_work_everywhere_per_platform(text, mac_keys, other_keys, app):
    assert instant.match(text, platform="macos", app=app) == instant.Intent("press", keys=mac_keys)
    assert instant.match(text, platform="windows", app=app) == instant.Intent("press", keys=other_keys)
    assert instant.match(text, platform="linux", app=app) == instant.Intent("press", keys=other_keys)


def test_close_tab_is_browser_only():
    assert instant.match("close tab", platform="windows", app="chrome.exe") == instant.Intent(
        "press", keys=("control", "w")
    )
    assert instant.match("close tab", platform="macos", app="Safari") == instant.Intent("press", keys=("cmd", "w"))
    assert instant.match("close tab", platform="windows", app="notepad") is None


@pytest.mark.parametrize(
    "said, address",
    [
        ("go to example.com", "https://example.com"),
        ("Go to Amazon.com.", "https://Amazon.com"),
        ("navigate to github.com", "https://github.com"),
        ("Navigate to github.com/trending", "https://github.com/trending"),
        ("please navigate to https://example.org:8443/a", "https://example.org:8443/a"),
        ("go to http://example.org:8080/a", "http://example.org:8080/a"),
        ("go to example.org:8443/path", "https://example.org:8443/path"),
        ('go to "example.com/path?q=one&sort=two#top"', "https://example.com/path?q=one&sort=two#top"),
    ],
)
@pytest.mark.parametrize("platform", ["macos", "windows", "linux"])
def test_go_and_navigate_to_a_url_are_instant_open(said, address, platform):
    # Same result as `open <url>`, on every platform and even when no browser
    # is reported: the open command itself is decided by the gate.
    expected = instant.Intent("open", text=address)
    assert instant.match(said, platform=platform, app="Safari") == expected, said
    assert instant.match(said, platform=platform, app="Xcode") == expected, said
    assert instant.match(said, platform=platform) == expected, said
    lines = instant.plan(expected, 640, 400)
    assert lines == ["open " + quote(address)]
    command = parse_line(lines[0], width=640, height=400)
    assert isinstance(command, Command) and command.args["text"] == address


@pytest.mark.parametrize(
    "said",
    [
        "go to the settings",
        "go to sleep pip",
        "navigate to the login page",
        "go to example.com and click login",
        "navigate to example.com then scroll down",
        "go to example.com/path and find the docs",
        "go to",
        "navigate to",
    ],
)
def test_go_to_without_a_bare_link_stays_with_the_model(said):
    assert instant.match(said, platform="macos", app="Safari") is None, said


@pytest.mark.parametrize("address", ["localhost:8080", "custom:abc", "ftp://example.org"])
def test_go_to_unknown_scheme_is_refused_like_open(address):
    said = instant.match(f"go to {address}", platform="macos", app="Safari")
    assert said == instant.match(f"open {address}", platform="macos", app="Safari")
    with pytest.raises(instant.InstantError, match="open_scheme_refused"):
        instant.plan(said, 640, 400)


def test_go_to_top_and_bottom_are_not_read_as_urls():
    mac = instant.match("go to top", platform="macos", app="Safari")
    assert mac == instant.Intent("press", keys=("cmd", "up"))
    win = instant.match("go to bottom", platform="windows", app="Safari")
    assert win == instant.Intent("press", keys=("control", "end"))
    # The tab shortcut still wins over a URL: "the previous tab" is no link.
    assert instant.match("go to the previous tab", platform="macos") == instant.Intent(
        "press", keys=("control", "shift", "tab")
    )


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_new_shortcut_and_navigation_lines_pass_the_gate(monkeypatch, platform):
    as_brain_host(monkeypatch, platform)
    gate = SafetyGate(platform=platform)
    app = "Safari" if platform == "macos" else "Google Chrome"
    for text in (
        "scroll half a page down",
        "focus the address bar",
        "refresh this tab",
        "go to the top of the page",
        "reopen tab",
        "address bar",
        "scroll to top",
        "scroll to bottom",
        "reset zoom",
        "go to example.com",
        "navigate to example.com",
    ):
        intent = instant.match(text, platform=platform, app=app)
        assert intent is not None, text
        lines = instant.plan(intent, 640, 400)
        assert len(lines) == 1, lines
        cmd = parse_line(lines[0], width=640, height=400)
        assert isinstance(cmd, Command), lines
        assert asyncio.run(gate.check(cmd)).action == "allow", (text, lines)


@pytest.mark.parametrize(
    "platform, app, text, line",
    [
        ("macos", "Safari", "Focus address bar", "press cmd+l"),
        ("macos", "Safari", "Go to the address bar", "press cmd+l"),
        ("windows", "chrome.exe", "Scroll the page down", "scroll 64 48 0 360"),
        ("windows", "chrome.exe", "Refresh this tab", "press f5"),
    ],
)
def test_browser_navigation_runs_through_the_wire_with_no_model(monkeypatch, platform, app, text, line):
    as_brain_host(monkeypatch, platform)
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app=app)
            await send(ws, "input.text.append", text=text)
            started = await until(ws, "computer.safety.started")
            finished = await until(ws, "computer.safety.finished", cmd_id=started["cmd_id"])
            assert finished["outcome"] == "allow"
            (c,) = (await until(ws, "computer.commands"))["cmds"]
            assert c["line"] == line and c["mode"] == "background"
            await ack(ws, c)
            if line.startswith("scroll "):
                await page_moved(ws, s, "gray")
            await until(ws, "task.updated", state="done")
            await asyncio.wait_for(s.job, 1)

    asyncio.run(run())
    assert net.calls == []
