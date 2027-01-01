"""Unit tests for pip_win_actions.py (strictly dry-run / mocked Win32 APIs)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pip_win_actions as pwa


class TestInferApp(unittest.TestCase):
    def test_routing_hints_and_content(self):
        windows = [("notepad", "Notes"), ("brave", "Mail"), ("chrome", "OpenRouter")]
        for command, expected in [
            ("Click on the open router tab", "chrome"),
            ("In Notepad, type in Chrome", "notepad"),
            ("Find this in notes app", "notepad"),
            ("The Brave window has a title, says Mail.", "brave"),
            ("Click on Settings", "brave"),
            ("Type click on the OpenRouter tab", "brave"),
            ("Find this in Firefox", None),
            ("Refresh this", "brave"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(pwa.infer_app(command, "brave", {"notes": "notepad"}, windows), expected)


class TestWindowRouting(unittest.TestCase):
    def test_report_utterances_and_natural_title_clarifications(self):
        windows = [
            ("brave", "Google AI Studio - Brave"),
            ("brave", "Inbox - News - Brave"),
        ]
        # Initial utterances with visible title names route directly without literal tab/window.
        for command, expected in [
            ("Do you see the Google AI studio?", pwa.WindowRouting("googleaistudio", False)),
            ("In Brave, do you see the Google AI studio?", pwa.WindowRouting("googleaistudio", False)),
            ("In Google AI Studio, click run", pwa.WindowRouting("googleaistudio", False)),
            ("Do you see the submit button?", pwa.WindowRouting(None, False)),
            ("Type do you see the Google AI studio", pwa.WindowRouting(None, False)),
            ("Type the title would say Google AI Studio", pwa.WindowRouting(None, False)),
        ]:
            with self.subTest(initial=command):
                self.assertEqual(pwa.resolve_window_routing(command, "brave", windows), expected)

        # Follow-up clarifications stay local and never blindly fuzzy-bind mistranscriptions.
        for command, expected in [
            ("The title would say Google AI Studio.", pwa.WindowRouting("googleaistudio", True)),
            ("The Brave window has a title, says AI Studio.", pwa.WindowRouting("aistudio", True)),
            ("Use the Google AI Studio.", pwa.WindowRouting("googleaistudio", True)),
            ("That says Google AI Studio.", pwa.WindowRouting("googleaistudio", True)),
            ("Google AI Studio.", pwa.WindowRouting("googleaistudio", True)),
            ("Use the Kuva.ai studio.", pwa.WindowRouting(None, True)),
            ("That's his Google AI studio.", pwa.WindowRouting(None, True)),
            ("Use the Brave window.", pwa.WindowRouting(None, True)),
            ("Refresh this", pwa.WindowRouting(None, False)),
        ]:
            with self.subTest(followup=command):
                self.assertEqual(
                    pwa.resolve_window_routing(command, "brave", windows, needs_window=True),
                    expected,
                )

    def test_unmatched_browser_tab_hints_and_single_window(self):
        one_window = [("brave", "Inbox - Brave")]
        # Unmatched browser tab names return normalized tab_hint even with 1 window.
        for command, expected in [
            ("click the AI Studio tab", pwa.WindowRouting(None, True, "aistudio")),
            ("in AI Studio, scroll down", pwa.WindowRouting(None, False, "aistudio")),
            ("scroll down in AI Studio", pwa.WindowRouting(None, False, "aistudio")),
            ("scroll down in the AI Studio tab", pwa.WindowRouting(None, False, "aistudio")),
            ("In Brave, click the AI Studio tab", pwa.WindowRouting(None, True, "aistudio")),
            ("In AI Studio, type hello", pwa.WindowRouting(None, False, "aistudio")),
            # Generic actions, app names, dictation, UI controls, and unknown windows do not become tab_hint.
            ("scroll down in Brave", pwa.WindowRouting(None, False, None)),
            ("in Brave, scroll down", pwa.WindowRouting(None, False, None)),
            ("scroll down in the sidebar", pwa.WindowRouting(None, False, None)),
            ("scroll down in the submit button", pwa.WindowRouting(None, False, None)),
            ("in the modal, scroll down", pwa.WindowRouting(None, False, None)),
            ("scroll down in this tab", pwa.WindowRouting(None, False, None)),
            ("scroll down in the AI Studio window", pwa.WindowRouting(None, True, None)),
            ("in the missing window, scroll down", pwa.WindowRouting(None, True, None)),
            ("switch to the AI Studio tab", pwa.WindowRouting(None, True, "aistudio")),
            ("scroll down in Inbox", pwa.WindowRouting("inbox", False)),
            ("click on the submit button", pwa.WindowRouting(None, False, None)),
            ("type scroll down in AI Studio", pwa.WindowRouting(None, False, None)),
            ("refresh this", pwa.WindowRouting(None, False, None)),
        ]:
            with self.subTest(single_window=command):
                self.assertEqual(pwa.resolve_window_routing(command, "brave", one_window), expected)

        # Clarification follow-ups populate tab_hint for unmatched browser tabs, not unknown windows.
        for command, expected in [
            ("AI Studio", pwa.WindowRouting(None, True, "aistudio")),
            ("the AI Studio one", pwa.WindowRouting(None, True, "aistudio")),
            ("the AI Studio tab", pwa.WindowRouting(None, True, "aistudio")),
            ("use the AI Studio tab", pwa.WindowRouting(None, True, "aistudio")),
            ("the title says AI Studio", pwa.WindowRouting(None, True, "aistudio")),
            ("the unknown window", pwa.WindowRouting(None, True, None)),
            ("use the unknown window", pwa.WindowRouting(None, True, None)),
            ("the window title says AI Studio", pwa.WindowRouting(None, True, None)),
            ("the Brave window has a title, says AI Studio", pwa.WindowRouting(None, True, None)),
            ("the Brave tab", pwa.WindowRouting(None, True, None)),
            ("scroll down", pwa.WindowRouting(None, False, None)),
        ]:
            with self.subTest(followup_unmatched=command):
                self.assertEqual(
                    pwa.resolve_window_routing(command, "brave", one_window, needs_window=True),
                    expected,
                )

        # Visible window title match always prefers normal hint over tab_hint.
        two_windows = [("brave", "Google AI Studio - Brave"), ("brave", "Inbox - Brave")]
        self.assertEqual(
            pwa.resolve_window_routing("click the AI Studio tab", "brave", two_windows),
            pwa.WindowRouting("aistudio", False, None),
        )
        self.assertEqual(
            pwa.resolve_window_routing("the AI Studio one", "brave", two_windows, needs_window=True),
            pwa.WindowRouting("aistudio", True, None),
        )
        self.assertEqual(
            pwa.window_hint("click the AI Studio tab", "brave", one_window),
            None,
        )
        self.assertEqual(
            pwa.window_hint("click the AI Studio tab", "brave", two_windows),
            "aistudio",
        )

        # Non-browser apps never emit tab_hint.
        notepad = [("notepad", "Notes - Notepad")]
        self.assertEqual(
            pwa.resolve_window_routing("AI Studio", "notepad", notepad, needs_window=True),
            pwa.WindowRouting(None, False, None),
        )
        self.assertEqual(
            pwa.resolve_window_routing("click the AI Studio tab", "notepad", notepad),
            pwa.WindowRouting(None, False, None),
        )

    def test_infer_app_explicit_tab_phrases(self):
        one_browser = [("notepad", "Notes"), ("brave", "Inbox - Brave")]
        two_browsers = [("brave", "Inbox - Brave"), ("chrome", "Docs - Chrome")]
        self.assertEqual(pwa.infer_app("click the AI Studio tab", "notepad", {}, one_browser), "brave")
        self.assertEqual(pwa.infer_app("scroll down in the AI Studio tab", "notepad", {}, one_browser), "brave")
        self.assertEqual(pwa.infer_app("in the AI Studio tab, scroll down", "notepad", {}, one_browser), "brave")
        self.assertEqual(pwa.infer_app("click the AI Studio tab", "brave", {}, two_browsers), "brave")
        self.assertIsNone(pwa.infer_app("click the AI Studio tab", "notepad", {}, two_browsers))
        self.assertEqual(pwa.infer_app("scroll down in the Docs tab", "brave", {}, two_browsers), "chrome")
        self.assertEqual(pwa.infer_app("scroll down in AI Studio", "chrome", {}, one_browser), "brave")
        self.assertEqual(pwa.infer_app("in Inbox, scroll down", "chrome", {}, two_browsers), "brave")


class TestParseSwitchApp(unittest.TestCase):
    def test_aliases_and_verbs(self) -> None:
        cases = [
            ("switch to vs code", "code"),
            ("Switch to VSCode please.", "code"),
            ("work in visual studio code", "code"),
            ("target code", "code"),
            ("switch to chrome", "chrome"),
            ("look at google chrome", "chrome"),
            ("focus edge", "msedge"),
            ("switch to microsoft edge", "msedge"),
            ("work in spotify", "spotify"),
            ("switch to discord", "discord"),
            ("target notepad", "notepad"),
            ("switch to file explorer", "explorer"),
            ("open? no", None),
            ("switch to explorer", "explorer"),
            ("work in terminal", "windowsterminal"),
            ("switch to windows terminal", "windowsterminal"),
            ("focus powershell", "windowsterminal"),
            ("switch to firefox", "firefox"),
            ("switch to brave", "brave"),
            ("switch to slack", "slack"),
            ("switch to obsidian", "obsidian"),
            ("switch to windows settings", "systemsettings"),
            ("target notepad.exe", "notepad"),
            ("switch to the chrome app", "chrome"),
            ("focus on spotify", "spotify"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(pwa.parse_switch_app(text), expected)

    def test_follow_active_window(self) -> None:
        for text in (
            "follow active window",
            "Follow the active window.",
            "follow me",
            "track active window",
            "use active window",
        ):
            with self.subTest(text=text):
                self.assertEqual(pwa.parse_switch_app(text), pwa.ACTIVE_WINDOW_SENTINEL)

    def test_unknown_single_token_only_for_explicit_verbs(self) -> None:
        self.assertEqual(pwa.parse_switch_app("switch to figma"), "figma")
        self.assertEqual(pwa.parse_switch_app("work in blender"), "blender")
        self.assertEqual(pwa.parse_switch_app("target godot"), "godot")
        self.assertEqual(pwa.parse_switch_app("look at rider app"), "rider")
        self.assertEqual(pwa.parse_switch_app("focus mytool.exe"), "mytool")
        # Ambiguous visual/UI phrases must NOT hijack the brain.
        self.assertIsNone(pwa.parse_switch_app("look at the chart"))
        self.assertIsNone(pwa.parse_switch_app("look at blender"))
        self.assertIsNone(pwa.parse_switch_app("focus search"))

    def test_guards_do_not_hijack_non_app_switches(self) -> None:
        for text in (
            "switch to next tab",
            "switch to previous tab",
            "switch to dark mode",
            "switch to light mode",
            "switch to incognito",
            "switch to fullscreen",
            "switch to github.com",
            "switch to it",
            "switch to this window",
            "switch to chrome and open gmail",
            "work in the search box",
            "focus address bar",
            "look at this",
            "look at that button",
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(pwa.parse_switch_app(text))


class TestParseMediaOrVolume(unittest.TestCase):
    def test_volume_media_and_screenshot_phrases(self) -> None:
        cases = [
            ("volume up", "volume_up", (pwa.VK_VOLUME_UP,), 1),
            ("turn it up", "volume_up", (pwa.VK_VOLUME_UP,), 2),
            ("Please turn up the volume!", "volume_up", (pwa.VK_VOLUME_UP,), 2),
            ("volume down", "volume_down", (pwa.VK_VOLUME_DOWN,), 1),
            ("turn it down", "volume_down", (pwa.VK_VOLUME_DOWN,), 2),
            ("mute", "volume_mute", (pwa.VK_VOLUME_MUTE,), 1),
            ("unmute", "volume_mute", (pwa.VK_VOLUME_MUTE,), 1),
            ("mute volume", "volume_mute", (pwa.VK_VOLUME_MUTE,), 1),
            ("play", "media_play_pause", (pwa.VK_MEDIA_PLAY_PAUSE,), 1),
            ("pause", "media_play_pause", (pwa.VK_MEDIA_PLAY_PAUSE,), 1),
            ("play pause", "media_play_pause", (pwa.VK_MEDIA_PLAY_PAUSE,), 1),
            ("resume music", "media_play_pause", (pwa.VK_MEDIA_PLAY_PAUSE,), 1),
            ("next track", "media_next", (pwa.VK_MEDIA_NEXT_TRACK,), 1),
            ("skip song", "media_next", (pwa.VK_MEDIA_NEXT_TRACK,), 1),
            ("previous track", "media_prev", (pwa.VK_MEDIA_PREV_TRACK,), 1),
            ("last song", "media_prev", (pwa.VK_MEDIA_PREV_TRACK,), 1),
            ("take a screenshot", "screenshot", (pwa.VK_LWIN, pwa.VK_LSHIFT, pwa.VK_S), 1),
            ("screenshot", "screenshot", (pwa.VK_LWIN, pwa.VK_LSHIFT, pwa.VK_S), 1),
        ]
        for text, kind, keys, repeat in cases:
            with self.subTest(text=text):
                action = pwa.parse_media_or_volume(text)
                self.assertIsNotNone(action)
                assert action is not None
                self.assertEqual((action.kind, action.keys, action.repeat), (kind, keys, repeat))

    def test_longer_tasks_pass_through(self) -> None:
        for text in (
            "play the second video on youtube",
            "take a screenshot and highlight the error",
            "skip the intro",
            "mute notifications in slack",
            "open spotify",
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(pwa.parse_media_or_volume(text))


class TestExecuteWinAction(unittest.TestCase):
    def test_dry_run_never_calls_windll(self) -> None:
        action = pwa.WinAction("volume_up", "Volume up", (pwa.VK_VOLUME_UP,), repeat=2)
        with patch.object(pwa.ctypes, "WinDLL", side_effect=AssertionError("dry_run must not touch WinDLL")):
            ok, msg = pwa.execute_win_action(action, dry_run=True)
        self.assertTrue(ok)
        self.assertIn("dry-run", msg)
        self.assertIn("VolumeUp", msg)
        self.assertIn("x2", msg)

    def test_invalid_action_rejected(self) -> None:
        ok, msg = pwa.execute_win_action(pwa.WinAction("bad", "Bad", ()), dry_run=True)
        self.assertFalse(ok)
        self.assertIn("invalid", msg)

    def test_chord_events_press_in_order_and_release_in_reverse(self) -> None:
        action = pwa.WinAction("screenshot", "Screenshot snip", (pwa.VK_LWIN, pwa.VK_LSHIFT, pwa.VK_S))
        events = pwa._build_chord_inputs(action)
        self.assertEqual(len(events), 6)
        self.assertEqual(
            [(e.ki.wVk, bool(e.ki.dwFlags & pwa._KEYEVENTF_KEYUP)) for e in events],
            [
                (pwa.VK_LWIN, False),
                (pwa.VK_LSHIFT, False),
                (pwa.VK_S, False),
                (pwa.VK_S, True),
                (pwa.VK_LSHIFT, True),
                (pwa.VK_LWIN, True),
            ],
        )
        # Extended key flag set on Win key, not on plain S or LShift.
        self.assertTrue(events[0].ki.dwFlags & pwa._KEYEVENTF_EXTENDEDKEY)
        self.assertFalse(events[1].ki.dwFlags & pwa._KEYEVENTF_EXTENDEDKEY)
        self.assertFalse(events[2].ki.dwFlags & pwa._KEYEVENTF_EXTENDEDKEY)


class TestMockedSendInputAndForeground(unittest.TestCase):
    def test_non_dry_run_uses_sendinput_mocked(self) -> None:
        sent_counts: list[int] = []

        class _FakeUser32:
            class _SendInput:
                argtypes = None
                restype = None

                def __call__(self, count, array, size):
                    sent_counts.append(count)
                    return count

            def __init__(self) -> None:
                self.SendInput = self._SendInput()

        with patch.object(pwa.sys, "platform", "win32"), patch.object(
            pwa.ctypes, "WinDLL", return_value=_FakeUser32()
        ):
            ok, msg = pwa.execute_win_action(
                pwa.WinAction("volume_mute", "Mute toggled", (pwa.VK_VOLUME_MUTE,)),
                dry_run=False,
            )
        self.assertTrue(ok)
        self.assertEqual(msg, "Mute toggled")
        self.assertEqual(sent_counts, [2])

    def test_get_foreground_process_name_mocked(self) -> None:
        class _FakeUser32:
            class _Fn:
                def __init__(self, fn):
                    self._fn = fn
                    self.argtypes = None
                    self.restype = None

                def __call__(self, *args):
                    return self._fn(*args)

            def __init__(self) -> None:
                self.GetForegroundWindow = self._Fn(lambda: 12345)

                def _get_pid(hwnd, pid_ptr):
                    pid_ptr._obj.value = 4242
                    return 99

                self.GetWindowThreadProcessId = self._Fn(_get_pid)

        class _FakeKernel32:
            class _Fn:
                def __init__(self, fn):
                    self._fn = fn
                    self.argtypes = None
                    self.restype = None

                def __call__(self, *args):
                    return self._fn(*args)

            def __init__(self) -> None:
                self.closed: list[int] = []
                self.OpenProcess = self._Fn(lambda access, inherit, pid: 777)

                def _query(handle, flags, buf, size_ptr):
                    buf.value = r"C:\Program Files\Microsoft VS Code\Code.exe"
                    size_ptr._obj.value = len(buf.value)
                    return 1

                self.QueryFullProcessImageNameW = self._Fn(_query)
                self.CloseHandle = self._Fn(lambda handle: self.closed.append(handle) or 1)

        fake_user = _FakeUser32()
        fake_kernel = _FakeKernel32()

        def _fake_dll(name, use_last_error=True):
            del use_last_error
            return fake_user if name == "user32" else fake_kernel

        with patch.object(pwa.sys, "platform", "win32"), patch.object(pwa.ctypes, "WinDLL", side_effect=_fake_dll):
            self.assertEqual(pwa.get_foreground_process_name(), "code")
        self.assertEqual(fake_kernel.closed, [777])

    def test_get_foreground_process_name_non_windows(self) -> None:
        with patch.object(pwa.sys, "platform", "darwin"):
            self.assertIsNone(pwa.get_foreground_process_name())


class TestTryHandleLocalCommand(unittest.TestCase):
    def test_switch_app_result(self) -> None:
        res = pwa.try_handle_local_command("switch to vs code", dry_run=True)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.handled)
        self.assertEqual(res.kind, "switch_app")
        self.assertEqual(res.switch_app, "code")
        self.assertIn("code", res.overlay_say or "")

    def test_follow_active_with_foreground_fn(self) -> None:
        res = pwa.try_handle_local_command("follow active window", dry_run=True, foreground_fn=lambda: "spotify")
        assert res is not None
        self.assertTrue(res.handled)
        self.assertEqual(res.kind, "switch_app")
        self.assertEqual(res.switch_app, "spotify")

    def test_follow_active_dry_run_without_probe(self) -> None:
        res = pwa.try_handle_local_command("follow me", dry_run=True)
        assert res is not None
        self.assertEqual(res.switch_app, pwa.ACTIVE_WINDOW_SENTINEL)

    def test_follow_active_no_window_found(self) -> None:
        res = pwa.try_handle_local_command("follow active window", dry_run=False, foreground_fn=lambda: None)
        assert res is not None
        self.assertTrue(res.handled)
        self.assertIsNone(res.switch_app)

    def test_volume_media_screenshot_kinds(self) -> None:
        vol = pwa.try_handle_local_command("volume up", dry_run=True)
        med = pwa.try_handle_local_command("next track", dry_run=True)
        shot = pwa.try_handle_local_command("screenshot", dry_run=True)
        assert vol and med and shot
        self.assertEqual(vol.kind, "volume")
        self.assertEqual(med.kind, "media")
        self.assertEqual(shot.kind, "screenshot")
        self.assertIsNone(vol.switch_app)

    def test_unhandled_returns_none(self) -> None:
        self.assertIsNone(pwa.try_handle_local_command("highlight the search box", dry_run=True))
        self.assertIsNone(pwa.try_handle_local_command("switch to next tab", dry_run=True))


if __name__ == "__main__":
    unittest.main()
