"""Expanded instant browser commands: reopen tab, address bar, page top/bottom,
zoom reset, and `go to` / `navigate to` URLs. One key chord or one open line
each, matched without a model, browser-gated where the keys mean something else
outside a browser. No TCP, model or real input."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_instant import NoNetwork, ack, client, send, until
from test_instant_browser_only import BROWSERS, NOT_BROWSERS

from freefall import instant
from freefall.commands import Command, parse_line, quote
from freefall.safety.gate import SafetyGate

MAC = {
    "reopen_tab": ("cmd", "shift", "t"),
    "address_bar": ("cmd", "l"),
    "top_of_page": ("cmd", "up"),
    "bottom_of_page": ("cmd", "down"),
    "zoom_reset": ("cmd", "0"),
}
OTHER = {
    "reopen_tab": ("control", "shift", "t"),
    "address_bar": ("control", "l"),
    "top_of_page": ("control", "home"),
    "bottom_of_page": ("control", "end"),
    "zoom_reset": ("control", "0"),
}

PHRASES = [
    ("reopen tab", "reopen_tab"),
    ("reopen closed tab", "reopen_tab"),
    ("reopen last tab", "reopen_tab"),
    ("undo close tab", "reopen_tab"),
    ("address bar", "address_bar"),
    ("focus address bar", "address_bar"),
    ("select address bar", "address_bar"),
    ("url bar", "address_bar"),
    ("location bar", "address_bar"),
    ("scroll to top", "top_of_page"),
    ("scroll to the top", "top_of_page"),
    ("go to top", "top_of_page"),
    ("top of page", "top_of_page"),
    ("scroll to bottom", "bottom_of_page"),
    ("scroll to the bottom", "bottom_of_page"),
    ("go to bottom", "bottom_of_page"),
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
        "close tab",  # closing a tab may lose unsaved work: stays with the model
        "close the tab",
        "reopen the last tab",
        "scroll to the middle",
        "reset the zoom",
        "address the bar",
        "go to the top of the page and click it",  # a task, not a shortcut
    ],
)
def test_lookalikes_and_close_tab_stay_with_the_model(text):
    assert instant.match(text, platform="macos", app="Safari") is None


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


def test_address_bar_runs_through_the_wire_with_no_model(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Safari")
            await send(ws, "input.text.append", text="Focus address bar")
            started = await until(ws, "computer.safety.started")
            finished = await until(ws, "computer.safety.finished", cmd_id=started["cmd_id"])
            assert finished["outcome"] == "allow"
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press cmd+l" and c["mode"] == "background"
            await ack(ws, c)
            await until(ws, "task.updated", state="done")
            await asyncio.wait_for(s.job, 1)

    asyncio.run(run())
    assert net.calls == []
