"""Offline tests for the deterministic multi-monitor/duplicate-tab resolver."""

import unittest

from freefall.targeting import (
    ParsedTargetRequest,
    PendingTarget,
    Resolution,
    match_pending_reply,
    needs_target_query,
    parse_target_request,
    resolve_display,
    resolve_target,
)


def display(display_id, gdi_index, spatial, *, primary=False, bounds=None, aliases=None, dpi=96):
    return {
        "id": display_id,
        "gdi_index": gdi_index,
        "spatial": spatial,
        "aliases": list(aliases if aliases is not None else ([spatial] if spatial else [])),
        "bounds_px": list(bounds or [0, 0, 1920, 1080]),
        "work_area_px": list(bounds or [0, 0, 1920, 1040]),
        "primary": primary,
        "dpi_x": dpi,
        "dpi_y": dpi,
    }


def tab(tab_id, index, title, selected=False):
    return {"tab_id": tab_id, "index": index, "title": title, "selected": selected}


def window(
    window_id,
    app,
    title,
    display_id,
    *,
    foreground=False,
    minimized=False,
    tabs=None,
    tabs_complete=True,
    bounds=None,
):
    return {
        "window_id": window_id,
        "app": app,
        "title": title,
        "bounds_px": list(bounds or [0, 0, 1280, 900]),
        "display_id": display_id,
        "foreground": foreground,
        "minimized": minimized,
        "tabs": list(tabs or []),
        "tabs_complete": tabs_complete,
    }


def jacob_layout():
    """Three monitors: center=1, left=2, right=3."""
    return [
        display(1, 1, "center", primary=True, bounds=[0, 0, 1920, 1080], aliases=["center", "main", "primary"]),
        display(2, 2, "left", bounds=[-1920, 0, 1920, 1080], aliases=["left"]),
        display(3, 3, "right", bounds=[1920, 0, 1920, 1080], aliases=["right"]),
    ]


def duplicate_excalidraw_snapshot(foreground_id=103):
    displays = jacob_layout()
    windows = [
        window(
            101,
            "Brave",
            "Excalidraw Whiteboard - Brave",
            2,
            tabs=[tab("tab_l1", 0, "Excalidraw Whiteboard", selected=True)],
        ),
        window(
            102,
            "Brave",
            "Excalidraw Whiteboard - Brave",
            1,
            tabs=[tab("tab_c1", 0, "Excalidraw Whiteboard", selected=True)],
        ),
        window(103, "T3 Code", "T3 Code", 1),
    ]
    return {
        "query_id": "tq_1",
        "layout_epoch": 4,
        "revision": 9,
        "capture_display": 1,
        "foreground_window_id": foreground_id,
        "displays": displays,
        "windows": windows,
    }


class ParseTargetRequestTests(unittest.TestCase):
    def test_spatial_monitor_screen_display_qualifiers(self):
        cases = {
            "look at my left monitor": "left",
            "show me the center monitor": "center",
            "middle screen": "center",
            "main monitor": "main",
            "primary screen": "primary",
            "right monitor": "right",
            "top screen": "top",
            "bottom display": "bottom",
            "on the right display": "right",
            "my left display": "left",
            "look at the Excalidraw on the left": "left",
            "draw a house on the Excalidraw on my left monitor": "left",
            "centre screen": "center",
            "on the main": "main",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_target_request(text).display_qualifier, expected)

    def test_numbered_qualifiers(self):
        cases = {
            "monitor 2": 2,
            "screen 1": 1,
            "display 3": 3,
            "second monitor": 2,
            "first screen": 1,
            "third monitor": 3,
            "on screen #2": 2,
            "monitor two": 2,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_target_request(text).display_qualifier, expected)

    def test_directional_app_or_site_is_a_qualifier(self):
        left = parse_target_request("left Excalidraw")
        self.assertEqual(left.display_qualifier, "left")
        self.assertEqual(left.site, "Excalidraw")
        right = parse_target_request("right Brave")
        self.assertEqual(right.display_qualifier, "right")
        self.assertEqual(right.app, "Brave")
        on_left = parse_target_request("draw on the left Excalidraw")
        self.assertEqual(on_left.display_qualifier, "left")
        self.assertEqual(on_left.site, "Excalidraw")

    def test_ordinary_directional_ui_instructions_do_not_trigger(self):
        cases = [
            "click the left button",
            "draw a window on the left side",
            "scroll right",
            "move left",
            "draw a house on the left side",
            "click the left edge",
            "click the right window border",
        ]
        for text in cases:
            with self.subTest(text=text):
                parsed = parse_target_request(text)
                self.assertIsNone(parsed.display_qualifier)
                self.assertIsNone(parsed.site)

    def test_does_not_mistake_left_edge_for_the_edge_app(self):
        parsed = parse_target_request("click the left edge")
        self.assertIsNone(parsed.app)
        self.assertIsNone(parsed.display_qualifier)
        self.assertEqual(parse_target_request("open Edge on monitor 2").app, "Edge")

    def test_site_action_example(self):
        parsed = parse_target_request("draw a house on the Excalidraw on my left monitor")
        self.assertEqual(parsed.display_qualifier, "left")
        self.assertEqual(parsed.site, "Excalidraw")
        self.assertIsNone(parsed.app)
        self.assertTrue(parsed.is_action_on_site)
        self.assertFalse(parsed.is_open_or_switch)
        self.assertFalse(parsed.is_look_only)
        self.assertIn("Excalidraw", parsed.cleaned_task)

    def test_look_only_and_switch_examples(self):
        look = parse_target_request("look at my left monitor")
        self.assertTrue(look.is_look_only)
        self.assertEqual(look.display_qualifier, "left")
        self.assertIsNone(look.app)
        self.assertIsNone(look.site)

        switch = parse_target_request("switch to Brave on my right monitor")
        self.assertTrue(switch.is_open_or_switch)
        self.assertFalse(switch.is_action_on_site)
        self.assertEqual(switch.app, "Brave")
        self.assertEqual(switch.display_qualifier, "right")

    def test_common_app_and_site_names(self):
        cases = [
            ("open Excalidraw on the left monitor", None, "Excalidraw"),
            ("open Brave on my right monitor", "Brave", None),
            ("open Chrome on the left monitor", "Chrome", None),
            ("open Microsoft Edge on the right screen", "Edge", None),
            ("open Notepad on monitor 2", "Notepad", None),
            ("open T3 Code on my primary screen", "T3 Code", None),
            ("open Paint on the top screen", "Paint", None),
            ("open Figma on the left display", "Figma", None),
            ("open Slack on monitor 2", "Slack", None),
            ("open Discord on the left monitor", "Discord", None),
            ("open VS Code on the right monitor", "VS Code", None),
            ("open GitHub in Chrome on my right screen", "Chrome", "GitHub"),
        ]
        for text, app, site in cases:
            with self.subTest(text=text):
                parsed = parse_target_request(text)
                self.assertEqual(parsed.app, app)
                self.assertEqual(parsed.site, site)


class NeedsTargetQueryTests(unittest.TestCase):
    def test_single_monitor_fast_path_has_no_latency_tax(self):
        self.assertFalse(needs_target_query("click the left button", monitor_count=1))
        self.assertFalse(needs_target_query("draw a window on the left side", monitor_count=1))
        self.assertFalse(needs_target_query("open Excalidraw", monitor_count=1))
        self.assertFalse(needs_target_query("draw a house on the Excalidraw", monitor_count=1))

    def test_monitor_qualifier_always_queries(self):
        self.assertTrue(needs_target_query("show me my left monitor", monitor_count=1))
        self.assertTrue(needs_target_query("open Notepad on screen 3", monitor_count=1))
        self.assertTrue(
            needs_target_query("draw a house on the Excalidraw on my left monitor", monitor_count=3)
        )

    def test_multi_monitor_names_app_or_site(self):
        self.assertTrue(needs_target_query("draw a house on the Excalidraw", monitor_count=2))
        self.assertTrue(needs_target_query("open Notepad", monitor_count=2))
        self.assertTrue(
            needs_target_query("click the button", monitor_count=3, has_site_or_app=True)
        )

    def test_multi_monitor_ordinary_instructions_without_apps_do_not_query(self):
        self.assertFalse(needs_target_query("scroll right", monitor_count=2))
        self.assertFalse(needs_target_query("move left", monitor_count=3))
        self.assertFalse(needs_target_query("draw a window on the left side", monitor_count=3))
        self.assertFalse(needs_target_query("draw a house on the left side", monitor_count=3))
        self.assertFalse(needs_target_query("click the left button", monitor_count=3))
        self.assertFalse(needs_target_query("click the button", monitor_count=3))


class ResolveDisplayTests(unittest.TestCase):
    def setUp(self):
        self.displays = jacob_layout()

    def test_spatial_and_aliases_case_insensitive(self):
        self.assertEqual(resolve_display(self.displays, "LEFT")["id"], 2)
        self.assertEqual(resolve_display(self.displays, "right")["id"], 3)
        self.assertEqual(resolve_display(self.displays, "center")["id"], 1)
        self.assertEqual(resolve_display(self.displays, "middle")["id"], 1)
        self.assertEqual(resolve_display(self.displays, "main")["id"], 1)
        self.assertEqual(resolve_display(self.displays, "primary")["id"], 1)
        self.assertEqual(resolve_display(self.displays, "centre")["id"], 1)

    def test_primary_boolean_and_custom_aliases(self):
        displays = [
            display(9, 1, None, primary=True, aliases=["primary", "left-side"]),
            display(8, 2, "top", aliases=["upper"]),
        ]
        self.assertEqual(resolve_display(displays, "main")["id"], 9)
        self.assertEqual(resolve_display(displays, "primary")["id"], 9)
        self.assertEqual(resolve_display(displays, "LEFT-SIDE")["id"], 9)
        self.assertEqual(resolve_display(displays, "upper")["id"], 8)

    def test_numbered_matches_gdi_index(self):
        self.assertEqual(resolve_display(self.displays, 2)["id"], 2)
        self.assertEqual(resolve_display(self.displays, "2")["id"], 2)
        self.assertEqual(resolve_display(self.displays, "gdi:2")["id"], 2)
        self.assertEqual(resolve_display(self.displays, "gdi:3")["id"], 3)

    def test_gdi_index_preferred_over_id(self):
        displays = [
            display(2, 1, "left"),
            display(1, 2, "center", primary=True),
        ]
        self.assertEqual(resolve_display(displays, 2)["id"], 1)
        self.assertEqual(resolve_display(displays, "gdi:2")["id"], 1)
        self.assertEqual(resolve_display(displays, 1)["id"], 2)

    def test_falls_back_to_id_when_gdi_absent(self):
        displays = [{"id": 2, "spatial": "left"}, {"id": 3, "spatial": "right"}]
        self.assertEqual(resolve_display(displays, 2)["id"], 2)
        self.assertEqual(resolve_display(displays, "2")["id"], 2)
        self.assertEqual(resolve_display(displays, "gdi:3")["id"], 3)

    def test_unknown_display_returns_none(self):
        self.assertIsNone(resolve_display(self.displays, "bottom"))
        self.assertIsNone(resolve_display(self.displays, 9))
        self.assertIsNone(resolve_display(self.displays, "gdi:9"))
        self.assertIsNone(resolve_display(self.displays, None))


class ResolveTargetTests(unittest.TestCase):
    def test_explicit_left_picks_left_window_even_when_center_is_foreground(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=102)
        request = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result = resolve_target(snapshot, request)
        self.assertIsInstance(result, Resolution)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.op, "focus_window")
        self.assertEqual(result.window_id, 101)
        self.assertEqual(result.tab_id, "tab_l1")
        self.assertEqual(result.display_id, 2)
        self.assertEqual(result.display_spatial, "left")
        self.assertFalse(result.needs_tabs)

    def test_explicit_screen_3_matches_gdi_index_even_when_id_differs(self):
        displays = [
            display(1, 1, "center", primary=True, bounds=[0, 0, 1920, 1080]),
            display(2, 2, "left", bounds=[-1920, 0, 1920, 1080]),
            display(10, 3, "right", bounds=[1920, 0, 1920, 1080]),
        ]
        snapshot = {
            "layout_epoch": 1,
            "revision": 1,
            "capture_display": 1,
            "foreground_window_id": 500,
            "displays": displays,
            "windows": [
                window(500, "Brave", "Excalidraw - Brave", 1),
                window(600, "Notepad", "Untitled - Notepad", 10),
            ],
        }
        request = parse_target_request("open Notepad on screen 3")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.window_id, 600)
        self.assertEqual(result.display_id, 10)
        self.assertEqual(result.display_spatial, "right")

    def test_explicit_right_without_target_never_falls_back_to_center(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=102)
        request = parse_target_request("draw a house on the Excalidraw on my right monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "not_found")
        self.assertEqual(result.display_id, 3)
        self.assertEqual(result.display_spatial, "right")
        self.assertIsNone(result.window_id)
        self.assertEqual(result.candidates, [])
        self.assertFalse(result.needs_tabs)

    def test_nonexistent_display_is_display_not_found(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=102)
        request = parse_target_request("open Excalidraw on monitor 9")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "display_not_found")
        self.assertIsNone(result.display_id)
        self.assertIsNone(result.window_id)

    def test_explicit_display_only_look_request_switches_display(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=102)
        request = parse_target_request("look at my left monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.op, "switch_display")
        self.assertEqual(result.display_id, 2)
        self.assertEqual(result.display_spatial, "left")
        self.assertIsNone(result.window_id)

    def test_no_qualifier_foreground_matching_target_resolves_immediately(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=102)
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.window_id, 102)
        self.assertEqual(result.tab_id, "tab_c1")
        self.assertEqual(result.display_id, 1)
        self.assertEqual(result.display_spatial, "center")
        self.assertEqual(result.prompt, None)

    def test_no_qualifier_multiple_monitors_asks_which_monitor(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=103)
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.prompt, "Left or center Excalidraw?")
        self.assertEqual([c["key"] for c in result.candidates], ["left", "center"])
        self.assertEqual([c["window_id"] for c in result.candidates], [101, 102])
        self.assertIsNone(result.window_id)
        self.assertFalse(result.needs_tabs)

        pending = PendingTarget(
            request_id="req_1",
            original_task=request.cleaned_task,
            candidates=result.candidates,
            layout_epoch=snapshot["layout_epoch"],
            revision=snapshot["revision"],
            expires_at=100.0,
            prompt=result.prompt,
        )
        self.assertEqual(match_pending_reply(pending, "left", 10.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "the left one", 10.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "center", 10.0)["window_id"], 102)
        self.assertEqual(match_pending_reply(pending, "the center one", 10.0)["window_id"], 102)

    def test_no_qualifier_single_unique_window_resolves(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=103)
        snapshot["windows"] = [snapshot["windows"][0], snapshot["windows"][2]]
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.window_id, 101)
        self.assertEqual(result.display_id, 2)

    def test_explicit_monitor_with_single_monitor_tab_prompt_has_no_monitor_suffix(self):
        snapshot = {
            "layout_epoch": 1,
            "revision": 1,
            "capture_display": 1,
            "foreground_window_id": 200,
            "displays": [display(1, 1, "main", primary=True)],
            "windows": [
                window(
                    200,
                    "Brave",
                    "Excalidraw - Brave",
                    1,
                    foreground=True,
                    tabs=[
                        tab("t0", 0, "New Tab", selected=True),
                        tab("t1", 1, "Excalidraw Board"),
                        tab("t2", 2, "Excalidraw Notes"),
                    ],
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.prompt, "First or second Excalidraw tab?")
        self.assertEqual([c["tab_id"] for c in result.candidates], ["t1", "t2"])

    def test_duplicate_background_tabs_ask_first_or_second_on_left(self):
        displays = jacob_layout()
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": displays,
            "windows": [
                window(
                    201,
                    "Brave",
                    "Excalidraw - Brave",
                    2,
                    foreground=True,
                    tabs=[
                        tab("tab_other", 0, "New Tab", selected=True),
                        tab("tab_first", 1, "Excalidraw Whiteboard"),
                        tab("tab_second", 2, "Excalidraw Notes"),
                    ],
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.prompt, "First or second Excalidraw tab on the left?")
        self.assertEqual(result.window_id, 201)
        self.assertEqual([c["key"] for c in result.candidates], ["first", "second"])
        self.assertEqual([c["tab_id"] for c in result.candidates], ["tab_first", "tab_second"])

        pending = PendingTarget(
            request_id="req_tabs",
            original_task=request.cleaned_task,
            candidates=result.candidates,
            layout_epoch=3,
            revision=7,
            expires_at=50.0,
            prompt=result.prompt,
        )
        self.assertEqual(match_pending_reply(pending, "first", 10.0)["tab_id"], "tab_first")
        self.assertEqual(match_pending_reply(pending, "1", 10.0)["tab_id"], "tab_first")
        self.assertEqual(match_pending_reply(pending, "second", 10.0)["tab_id"], "tab_second")
        self.assertEqual(match_pending_reply(pending, "2", 10.0)["tab_id"], "tab_second")
        self.assertEqual(match_pending_reply(pending, "monitor 2", 10.0)["tab_id"], "tab_second")

    def test_selected_matching_tab_resolves_immediately(self):
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": jacob_layout(),
            "windows": [
                window(
                    201,
                    "Brave",
                    "Excalidraw - Brave",
                    2,
                    foreground=True,
                    tabs=[
                        tab("tab_bg", 0, "Excalidraw Notes"),
                        tab("tab_selected", 1, "Excalidraw Whiteboard", selected=True),
                    ],
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.tab_id, "tab_selected")
        self.assertEqual(result.window_id, 201)

    def test_single_matching_background_tab_resolves(self):
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": jacob_layout(),
            "windows": [
                window(
                    201,
                    "Brave",
                    "Brave",
                    2,
                    foreground=True,
                    tabs=[
                        tab("tab_other", 0, "New Tab", selected=True),
                        tab("tab_only", 1, "Excalidraw Whiteboard"),
                    ],
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.tab_id, "tab_only")
        self.assertEqual(result.window_id, 201)

    def test_lazy_tabs_needed_when_browser_titles_are_inconclusive(self):
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": jacob_layout(),
            "windows": [
                window(
                    201,
                    "Brave",
                    "New Tab - Brave",
                    2,
                    foreground=True,
                    tabs=[],
                    tabs_complete=False,
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "not_found")
        self.assertTrue(result.needs_tabs)
        self.assertEqual(result.candidates, [])

        on_left = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result_left = resolve_target(snapshot, on_left)
        self.assertEqual(result_left.status, "not_found")
        self.assertTrue(result_left.needs_tabs)
        self.assertEqual(result_left.display_id, 2)
        self.assertEqual(result_left.display_spatial, "left")

    def test_title_match_needs_no_lazy_tabs_even_if_tabs_incomplete(self):
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": jacob_layout(),
            "windows": [
                window(
                    201,
                    "Brave",
                    "Excalidraw Whiteboard - Brave",
                    2,
                    foreground=True,
                    tabs=[],
                    tabs_complete=False,
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertFalse(result.needs_tabs)
        self.assertEqual(result.window_id, 201)

    def test_complete_tabs_with_no_match_is_not_found_without_lazy_query(self):
        snapshot = {
            "layout_epoch": 3,
            "revision": 7,
            "capture_display": 1,
            "foreground_window_id": 201,
            "displays": jacob_layout(),
            "windows": [
                window(
                    201,
                    "Brave",
                    "New Tab - Brave",
                    2,
                    foreground=True,
                    tabs=[tab("t0", 0, "New Tab", selected=True)],
                    tabs_complete=True,
                )
            ],
        }
        request = parse_target_request("draw a house on the Excalidraw on my left monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "not_found")
        self.assertFalse(result.needs_tabs)
        self.assertEqual(result.display_id, 2)

    def test_open_missing_target_on_requested_monitor_returns_open_op_with_display(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=103)
        request = parse_target_request("open Notepad on my right monitor")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "not_found")
        self.assertEqual(result.op, "open")
        self.assertEqual(result.display_id, 3)
        self.assertEqual(result.display_spatial, "right")
        self.assertFalse(result.needs_tabs)

    def test_app_only_target_matches_foreground_or_reports_ambiguous(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=103)
        foreground_t3 = parse_target_request("switch to T3 Code")
        resolved = resolve_target(snapshot, foreground_t3)
        self.assertEqual(resolved.status, "resolved")
        self.assertEqual(resolved.window_id, 103)
        self.assertEqual(resolved.op, "focus_window")

        brave = resolve_target(snapshot, parse_target_request("switch to Brave"))
        self.assertEqual(brave.status, "ambiguous")
        self.assertEqual(brave.prompt, "Left or center Brave?")

    def test_foreground_window_match_wins_even_on_non_primary_display(self):
        snapshot = duplicate_excalidraw_snapshot(foreground_id=101)
        request = parse_target_request("look at the Excalidraw")
        result = resolve_target(snapshot, request)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(result.window_id, 101)
        self.assertEqual(result.display_id, 2)
        self.assertEqual(result.display_spatial, "left")


class PendingTargetTests(unittest.TestCase):
    def pending(self, candidates=None, expires_at=100.0):
        return PendingTarget(
            request_id="req_1",
            original_task="draw a house on Excalidraw",
            candidates=candidates
            if candidates is not None
            else [
                {"key": "left", "window_id": 101, "display_spatial": "left", "aliases": ["left"]},
                {"key": "center", "window_id": 102, "display_spatial": "center", "aliases": ["center", "main", "primary"]},
                {"key": "right", "window_id": 103, "display_spatial": "right", "aliases": ["right"]},
            ],
            expires_at=expires_at,
        )

    def test_matches_short_display_replies(self):
        pending = self.pending()
        self.assertEqual(match_pending_reply(pending, "left", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "the left one", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "left monitor", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "on the left", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "center", 1.0)["window_id"], 102)
        self.assertEqual(match_pending_reply(pending, "middle", 1.0)["window_id"], 102)
        self.assertEqual(match_pending_reply(pending, "right", 1.0)["window_id"], 103)
        self.assertEqual(match_pending_reply(pending, "main", 1.0)["window_id"], 102)

    def test_matches_ordinal_and_numeric_replies_by_order(self):
        pending = self.pending()
        self.assertEqual(match_pending_reply(pending, "first", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "second", 1.0)["window_id"], 102)
        self.assertEqual(match_pending_reply(pending, "1", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "2", 1.0)["window_id"], 102)
        self.assertEqual(match_pending_reply(pending, "monitor 2", 1.0)["window_id"], 102)

    def test_ordinal_candidate_keys(self):
        pending = self.pending(
            candidates=[
                {"key": "first", "tab_id": "t1", "display_spatial": "left"},
                {"key": "second", "tab_id": "t2", "display_spatial": "left"},
            ]
        )
        self.assertEqual(match_pending_reply(pending, "first one", 1.0)["tab_id"], "t1")
        self.assertEqual(match_pending_reply(pending, "2", 1.0)["tab_id"], "t2")
        self.assertEqual(match_pending_reply(pending, "tab 2", 1.0)["tab_id"], "t2")

    def test_expired_pending_returns_none(self):
        pending = self.pending(expires_at=10.0)
        self.assertEqual(match_pending_reply(pending, "left", 9.9)["window_id"], 101)
        self.assertIsNone(match_pending_reply(pending, "left", 10.0))
        self.assertIsNone(match_pending_reply(pending, "left", 11.0))

    def test_unrelated_or_long_reply_returns_none(self):
        pending = self.pending()
        for utterance in [
            "delete the file",
            "open Chromium and go to GitHub",
            "no",
            "",
            "something unrelated entirely",
        ]:
            with self.subTest(utterance=utterance):
                self.assertIsNone(match_pending_reply(pending, utterance, 1.0))

    def test_accepts_dict_candidates_too(self):
        pending = self.pending(
            candidates={
                "left": {"window_id": 101, "display_spatial": "left"},
                "center": {"window_id": 102, "display_spatial": "center"},
            }
        )
        self.assertEqual(match_pending_reply(pending, "left", 1.0)["window_id"], 101)
        self.assertEqual(match_pending_reply(pending, "center", 1.0)["window_id"], 102)


class GeneralTargetingHygieneTests(unittest.TestCase):
    def test_clean_tab_title_strips_volatile_memory_usage_suffix(self):
        from freefall.targeting import clean_tab_title

        self.assertEqual(
            clean_tab_title("Glendale Archives - YouTube - Memory usage - 438 MB"),
            "Glendale Archives - YouTube",
        )
        self.assertEqual(clean_tab_title("Design Spec - Memory usage - 1.2 GB"), "Design Spec")
        self.assertEqual(clean_tab_title("Memory usage dashboard"), "Memory usage dashboard")

    def test_predicative_open_mention_is_not_treated_as_imperative_open(self):
        p = parse_target_request("Yeah, it's open in Brave.")
        self.assertEqual(p.app, "Brave")
        self.assertFalse(p.is_open)
        self.assertFalse(p.is_open_or_switch)

        p2 = parse_target_request("It is open in Chrome right now.")
        self.assertEqual(p2.app, "Chrome")
        self.assertFalse(p2.is_open)
        self.assertFalse(p2.is_open_or_switch)

        imperative = parse_target_request("Open Brave")
        self.assertTrue(imperative.is_open)
        self.assertTrue(imperative.is_open_or_switch)

    def test_arbitrary_tab_and_video_phrases_do_not_trigger_single_monitor_regex_hijack(self):
        for phrase in (
            "Do you see the Glendale Archive tab?",
            "Yeah, go ahead and select that one.",
            "It's the one that's called juniper atlas break out.",
            "Can you pause the Glendale Archives video?",
            "It is a brave tab that says Glendale Archives.",
        ):
            with self.subTest(phrase=phrase):
                self.assertFalse(needs_target_query(phrase, monitor_count=1))

    def test_contains_handles_normalized_titles_and_word_splits(self):
        from freefall.targeting import _contains

        self.assertTrue(_contains("Juniper Atlas BREAKOUT - YouTube - Memory usage - 312 MB", "break out"))
        self.assertTrue(_contains("The Glendale Archives | The Story So Far - YouTube", "Glendale Archive"))
        self.assertFalse(_contains("Docs - Memory usage - 438 MB", "438 MB"))


class SessionDestinationResolverTests(unittest.TestCase):
    def _make_session(self):
        from freefall.config import Config
        from freefall.server.session import Session

        s = Session(Config(provider="fake:demo"), ws=object())
        s.mode = "drive"
        s.modes = {"dry-run", "drive"}
        s.consent = True
        s.capabilities = {"desktop.targets.v1"}
        s.displays = {1: {}, 2: {}, 3: {}}
        return s

    def _snapshot(self):
        return {
            "layout_epoch": 4,
            "revision": 9,
            "capture_display": 1,
            "foreground_window_id": "w1",
            "displays": jacob_layout(),
            "windows": [
                window("w1", "Steam", "Slay the Spire 2", 1, foreground=True),
                window(
                    "w2",
                    "Brave",
                    "Video - Brave",
                    2,
                    tabs=[
                        tab("t1", 0, "Design Doc", selected=True),
                        tab("t2", 1, "Design Doc", selected=False),
                        tab("t3", 2, "Glendale Archives - YouTube - Memory usage - 438 MB", selected=False),
                    ],
                ),
            ],
        }

    def test_resolve_destination_uses_exact_snapshot_ids_and_rejects_stale_ids(self):
        import asyncio

        s = self._make_session()
        snap = self._snapshot()

        # Exact window_id + tab_id resolves even for duplicate tab titles!
        dest = asyncio.run(s._resolve_destination({"op": "focus_window", "window_id": "w2", "tab_id": "t2"}, snap))
        self.assertEqual(
            dest,
            {"op": "focus_window", "display": 2, "window_id": "w2", "tab_id": "t2", "layout_epoch": 4, "revision": 9},
        )

        # switch_tab by tab_id resolves uniquely
        dest_tab = asyncio.run(s._resolve_destination({"op": "switch_tab", "tab_id": "t3"}, snap))
        self.assertEqual(dest_tab["window_id"], "w2")
        self.assertEqual(dest_tab["tab_id"], "t3")
        self.assertEqual(dest_tab["display"], 2)

        # Stale window_id / tab_id raises ValueError (never silently substitutes)
        with self.assertRaisesRegex(ValueError, "Stale or unknown window_id"):
            asyncio.run(s._resolve_destination({"op": "focus_window", "window_id": "w99"}, snap))
        with self.assertRaisesRegex(ValueError, "Stale or unknown tab_id"):
            asyncio.run(s._resolve_destination({"op": "switch_tab", "window_id": "w2", "tab_id": "t99"}, snap))

        # Duplicate title lookup fails closed and asks for window_id/tab_id
        with self.assertRaisesRegex(ValueError, "Multiple tabs matched"):
            asyncio.run(s._resolve_destination({"op": "switch_tab", "title": "Design Doc"}, snap))

        # switch_display resolves spatial label against snapshot
        disp_dest = asyncio.run(s._resolve_destination({"op": "switch_display", "display": "right"}, snap))
        self.assertEqual(disp_dest, {"op": "switch_display", "display": 3, "layout_epoch": 4, "revision": 9})

    def test_fast_drive_routing_leaves_incidental_mentions_for_planner(self):
        import asyncio
        import os
        from types import SimpleNamespace
        from unittest.mock import patch

        s = self._make_session()
        captured: list[tuple[str, object]] = []

        async def fake_plan(b, t, routine=None, logged=False, *, input_id=None, parsed=None):
            captured.append((t.title, parsed))

        dummy_brain = SimpleNamespace(cfg=SimpleNamespace(guide=False), typed_task=False, recording=None)

        async def run_check():
            with (
                patch.dict(os.environ, {"FREEFALL_FAST_DRIVE": "1"}),
                patch.object(s, "require_key", return_value=None),
                patch.object(s, "planning_brain", return_value=dummy_brain),
                patch.object(s, "plan", side_effect=fake_plan),
            ):
                for phrase in (
                    "Yeah, it's open in Brave.",
                    "Can you pause the Harbor Stream YouTube video?",
                    "Do you see the Glendale Archive tab?",
                    "Switch to Notepad",
                    "Draw a house on the Excalidraw on my left monitor",
                ):
                    await s.start(phrase, mode="drive", user=True)
                    if s.job is not None:
                        await s.job
                        s.job = None

        asyncio.run(run_check())
        by_phrase = dict(captured)
        self.assertIsNone(by_phrase["Yeah, it's open in Brave."])
        self.assertIsNone(by_phrase["Can you pause the Harbor Stream YouTube video?"])
        self.assertIsNone(by_phrase["Do you see the Glendale Archive tab?"])
        self.assertIsNotNone(by_phrase["Switch to Notepad"])
        self.assertIsNotNone(by_phrase["Draw a house on the Excalidraw on my left monitor"])

    def test_windows_executable_aliases_resolve_and_never_spoof_via_browser_title(self):
        from freefall.targeting import resolve_target

        snap = {
            "layout_epoch": 5,
            "revision": 1,
            "capture_display": 1,
            "foreground_window_id": "w_brave",
            "displays": jacob_layout(),
            "windows": [
                window("w_brave", "brave.exe", "Notepad - Windows tips - Brave", 1, foreground=True),
                window("w_code", "Code", "main.py - Visual Studio Code", 2),
                window("w_edge", "msedge.exe", "Docs - Microsoft Edge", 3),
                window("w_paint", "mspaint", "Untitled - Paint", 1),
                window("w_exp", "explorer", "Downloads - File Explorer", 1),
                window("w_term", "WindowsTerminal", "PowerShell", 2),
            ],
        }
        cases = [
            ("Switch to VS Code", "w_code"),
            ("Switch to Edge", "w_edge"),
            ("Switch to Paint", "w_paint"),
            ("Switch to File Explorer", "w_exp"),
            ("Switch to Terminal", "w_term"),
        ]
        for utterance, expected_wid in cases:
            with self.subTest(utterance=utterance):
                res = resolve_target(snap, parse_target_request(utterance))
                self.assertEqual(res.status, "resolved")
                self.assertEqual(res.window_id, expected_wid)

        # Brave tab titled "Notepad - Windows tips - Brave" must NEVER match Notepad.
        res_notepad = resolve_target(snap, parse_target_request("Switch to Notepad"))
        self.assertEqual(res_notepad.status, "not_found")

        # msedge must be recognized as a browser app for tab queries.
        edge_snap = {
            "layout_epoch": 5,
            "revision": 2,
            "capture_display": 1,
            "foreground_window_id": "w_edge",
            "displays": jacob_layout(),
            "windows": [
                window("w_edge", "msedge", "Start - Edge", 1, foreground=True, tabs=[tab("t1", 0, "GitHub - Issues")]),
            ],
        }
        res_edge_tab = resolve_target(edge_snap, parse_target_request("Switch to GitHub on my center monitor"))
        self.assertEqual(res_edge_tab.status, "resolved")
        self.assertEqual(res_edge_tab.tab_id, "t1")


if __name__ == "__main__":
    unittest.main()
