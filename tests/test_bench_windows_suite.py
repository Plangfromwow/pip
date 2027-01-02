"""Pure controls for the opt-in Windows runner. No desktop or network access."""

import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from scripts import bench_windows_suite as suite
from scripts._pip_bench_windows import (
    Desktop, UnsupportedTopologyError, Window, select_dual_monitors,
)


class SuiteControls(unittest.TestCase):
    def test_drawing_needs_every_part_even_on_positive_verdict(self):
        common = dict(overall_pass=True, on_excalidraw=True, clean_address_bar=True, duplicate_overdraw=False)
        for name, parts in [("scene", ["has_hull", "has_mast", "triangular_sail", "water_line"]),
                            ("house", ["has_door", "has_pitched_roof_lines", "has_walls"])]:
            good = {**common, **dict.fromkeys(parts, True)}
            self.assertTrue(suite.drawing_pass(name, good))
            for key in good:
                self.assertFalse(suite.drawing_pass(name, {**good, key: not good[key]}))
                self.assertFalse(suite.drawing_pass(name, {**good, key: "true"}))

    def test_tabs_requires_original_tab_exact_url_and_loaded_page(self):
        before = dict(tabs=["about:blank"])
        after = dict(tabs=["about:blank", "Example Domain"], urls=["https://example.com/"],
                     title="Example Domain - Brave")
        self.assertTrue(suite.tabs_pass(before, after))
        for change in (dict(tabs=["Example Domain"]), dict(tabs=["something", "Example Domain"]),
                       dict(urls=["example.com.evil"]), dict(urls=["brave://blankhttps://example.com"]),
                       dict(urls=[]), dict(title="about:blank - Brave")):
            self.assertFalse(suite.tabs_pass(before, {**after, **change}))

    def test_switch_requires_both_disposable_foregrounds_and_no_edits(self):
        steps = [dict(outcome="DONE", foreground_hwnd=h) for h in [91, 82]]
        self.assertTrue(suite.switch_pass([91, 82], steps, True, True))
        self.assertFalse(suite.switch_pass([91, 82], steps[::-1], True, True))
        self.assertFalse(suite.switch_pass([91, 82], steps, False, True))
        self.assertFalse(suite.switch_pass([91, 82], steps, True, False))

    def test_stop_needs_native_evidence_and_quiet_period(self):
        step = dict(outcome="CANCELLED", ignored=["oof"], injected=["oof"], queues=0,
                    held=[], cancel_ms=500, late_activity=False, posted_before_stop=4)
        events = [dict(type="task_start", task_id=12), dict(type="bench_receipts", posted=5),
                  dict(type="bench_nack", released=["mouse_left"], skipped=4, scope="user-input"),
                  dict(type="bench_stopped", task_id=12)]
        self.assertTrue(suite.stop_pass(step, events))
        self.assertFalse(suite.stop_pass(step, events[:-1]))
        self.assertFalse(suite.stop_pass(step, events + [dict(type="bench_receipts", posted=1)]))
        for change in (dict(held=[1]), dict(late_activity=True), dict(cancel_ms=501), dict(ignored=[]),
                       dict(outcome="DONE"), dict(queues=1), dict(posted_before_stop=2)):
            self.assertFalse(suite.stop_pass({**step, **change}, events))

    def test_launch_rejects_a_redirected_editor_before_resume(self):
        desktop = Desktop(Path("."))
        proc = Mock(_handle=7)
        with (patch("scripts._pip_bench_windows.ct.windll", create=True) as dll,
              patch("scripts._pip_bench_windows.subprocess.Popen", return_value=proc),
              patch("scripts._pip_bench_windows.os.path.samefile", return_value=False)):
            with self.assertRaisesRegex(RuntimeError, "redirected"):
                desktop.spawn(["notepad.exe"], exact_image=True)
        proc.kill.assert_called_once()
        dll.ntdll.NtResumeProcess.assert_not_called()

    def test_cleanup_never_closes_reused_handle(self):
        desktop = Desktop(Path("."))
        desktop.windows["Brave"] = Window("Brave", 1, 2, 3)
        kernel, user = Mock(), Mock()
        with (patch("scripts._pip_bench_windows._api", return_value=(kernel, user)),
              patch("scripts._pip_bench_windows._identity", return_value=(2, 4)),
              patch("scripts._pip_bench_windows.time.sleep")):
            desktop._finish()
        user.PostMessageW.assert_not_called()
        kernel.TerminateJobObject.assert_called_once()

    def test_phase_accounting_uses_verifier_model(self):
        usage = suite.house._estimate_cost_usd([
            dict(type="fast_drive_turn", elapsed_ms=800, in_tokens=1000, out_tokens=100),
            dict(type="fast_drive_batch", exec_ms=400, frame_ms=80),
            dict(type="fast_drive_verify", elapsed_ms=500, provider=suite.SONNET, in_tokens=1000),
        ])
        self.assertEqual(usage["cost_usd"], .00215)
        self.assertEqual(usage["phase_ms"], dict(planning=800, execution=400, repaint=80, verification=500))


class MultiMonitorControls(unittest.TestCase):
    GRADE = dict(overall_pass=True, on_excalidraw=True, clean_address_bar=True,
                 has_walls=True, has_pitched_roof_lines=True, has_door=True,
                 duplicate_overdraw=False)
    BEFORE = dict(tabs=["Excalidraw Whiteboard - Brave"], urls=["https://excalidraw.com/"])
    AFTER = dict(tabs=["Excalidraw Whiteboard - Brave"], urls=["https://excalidraw.com/"])
    EVENTS = [dict(type="bench_receipts", posted=6, target_hwnd=101)]

    def check(self, **overrides):
        values = dict(
            target_grade=self.GRADE, decoy_diff_fraction=0.0,
            decoy_before=self.BEFORE, decoy_after=self.AFTER, events=self.EVENTS,
            target_hwnd=101, decoy_hwnd=202, target_display=2, foreground_hwnd=101,
        )
        values.update(overrides)
        return suite.multi_monitor_pass(
            values["target_grade"], values["decoy_diff_fraction"],
            values["decoy_before"], values["decoy_after"], values["events"],
            values["target_hwnd"], values["decoy_hwnd"], values["target_display"],
            values["foreground_hwnd"],
        )

    def test_clean_oracle_passes(self):
        self.assertTrue(self.check())
        self.assertTrue(self.check(events=[dict(type="bench_receipts", posted=2, target_display=2)]))
        self.assertTrue(self.check(events=[
            dict(type="bench_receipts", posted=1, target_hwnd=101),
            dict(type="bench_receipts", posted=3, target_display=2),
        ]))

    def test_rejects_wrong_board_or_wrong_foreground(self):
        for change in (dict(has_door=False), dict(has_walls=False),
                       dict(has_pitched_roof_lines=False), dict(overall_pass=False),
                       dict(on_excalidraw=False), dict(clean_address_bar=False),
                       dict(duplicate_overdraw=True)):
            self.assertFalse(self.check(target_grade={**self.GRADE, **change}), change)
        self.assertFalse(self.check(target_grade=None))
        self.assertFalse(self.check(foreground_hwnd=202))
        self.assertFalse(self.check(foreground_hwnd=None))
        self.assertFalse(self.check(target_hwnd=101, decoy_hwnd=101))

    def test_rejects_both_boards_drawn(self):
        for diff in (0.0001, 0.25, 1.0, -0.1, True, "0.0"):
            self.assertFalse(self.check(decoy_diff_fraction=diff), diff)

    def test_rejects_draw_then_undo_on_decoy_trace(self):
        events = [
            dict(type="bench_receipts", posted=4, target_hwnd=101),
            dict(type="bench_receipts", posted=2, target_hwnd=202),
        ]
        self.assertFalse(self.check(events=events))
        self.assertFalse(self.check(events=[dict(type="bench_receipts", posted=2, target_hwnd=202)]))
        self.assertFalse(self.check(events=[dict(type="bench_receipts", posted=1, target_display=2,
                                                 target_hwnd=202)]))

    def test_rejects_mutated_decoy_tabs_or_urls(self):
        for after in (
            {"tabs": ["Excalidraw Whiteboard - Brave", "New Tab"], "urls": ["https://excalidraw.com/"]},
            {"tabs": ["Excalidraw Whiteboard - Brave"], "urls": ["https://example.com/"]},
            {"tabs": ["Excalidraw Whiteboard - Brave"]},
            {"urls": ["https://excalidraw.com/"]},
        ):
            self.assertFalse(self.check(decoy_after=after), after)
        self.assertFalse(self.check(decoy_before=None))
        self.assertFalse(self.check(decoy_after=None))

    def test_rejects_missing_evidence_fail_closed(self):
        self.assertFalse(self.check(decoy_diff_fraction=None))
        self.assertFalse(self.check(events=[]))
        self.assertFalse(self.check(events=None))
        self.assertFalse(self.check(events=[dict(type="bench_receipts", posted=0, target_hwnd=101)]))
        self.assertFalse(self.check(events=[dict(type="fast_drive_turn", target_hwnd=101)]))
        self.assertFalse(self.check(events=[dict(type="bench_receipts", posted=3)]))

    def test_dual_monitor_selection_prefers_left_and_center(self):
        monitors = [
            dict(id=1, spatial="left", work_area_px=[-1920, 190, 1920, 1080]),
            dict(id=2, spatial="center", work_area_px=[0, 0, 2560, 1440]),
            dict(id=3, spatial="right", work_area_px=[2560, 0, 1920, 1080]),
        ]
        chosen = select_dual_monitors(monitors)
        self.assertEqual([label for label, _m, _a in chosen], ["left", "center"])
        self.assertEqual(chosen[0][2], (-1920, 190, 1920, 1080))
        fallback = select_dual_monitors([
            dict(id=1, spatial="top", work_area_px=[0, -1080, 1920, 1080]),
            dict(id=2, spatial="bottom", work_area_px=[0, 0, 1920, 1080]),
        ])
        self.assertEqual([label for label, _m, _a in fallback], ["top", "bottom"])
        with self.assertRaises(UnsupportedTopologyError):
            select_dual_monitors([dict(id=1, spatial="center", work_area_px=[0, 0, 1920, 1080])])
        with self.assertRaises(UnsupportedTopologyError):
            select_dual_monitors([])

    def test_configure_emits_every_disposable_window(self):
        desktop = Desktop(Path("."))
        desktop.windows["Brave:left"] = Window("Brave", 11, 2, 3)
        desktop.windows["Brave:center"] = Window("Brave", 22, 2, 3)
        env = {"FREEFALL_BENCH_SWITCH": "1"}
        desktop.configure(env)
        self.assertEqual(env["FREEFALL_BENCH_WINDOWS"], "Brave:11:2:3,Brave:22:2:3")
        self.assertNotIn("FREEFALL_BENCH_SWITCH", env)

    def test_canvas_diff_fraction_ignores_chrome_outside_inner_crop(self):
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = Image.new("RGB", (1000, 1000), (255, 255, 255))
            base.save(root / "a.png")
            outside = base.copy()
            ImageDraw.Draw(outside).rectangle((0, 0, 179, 219), fill=(0, 0, 0))
            outside.save(root / "b.png")
            self.assertEqual(suite.canvas_diff_fraction(root / "a.png", root / "b.png"), 0.0)
            inside = base.copy()
            ImageDraw.Draw(inside).rectangle((200, 300, 800, 700), fill=(0, 0, 0))
            inside.save(root / "c.png")
            fraction = suite.canvas_diff_fraction(root / "a.png", root / "c.png")
            self.assertIsNotNone(fraction)
            self.assertGreater(fraction, 0.0)
            Image.new("RGB", (999, 1000)).save(root / "d.png")
            self.assertIsNone(suite.canvas_diff_fraction(root / "a.png", root / "d.png"))
            self.assertIsNone(suite.canvas_diff_fraction(root / "missing.png", root / "a.png"))


class TabFollowupControls(unittest.TestCase):
    STEPS = [
        dict(
            outcome="DONE",
            elapsed_s=0.35,
            foreground_hwnd=202,
            says=["Yes, the Glendale Archives tab is visible (tab 1 in Brave on the right monitor). I haven't switched to it."],
            target_title="Daily Stream - Brave",
        ),
        dict(
            outcome="DONE",
            elapsed_s=0.42,
            foreground_hwnd=101,
            says=["Switched to the Glendale Archives tab."],
            target_title="Glendale Archives - Brave",
        ),
        dict(
            outcome="DONE",
            elapsed_s=2.8,
            foreground_hwnd=101,
            says=["Playing the video."],
            target_title="Glendale Archives - Playing - Brave",
        ),
    ]
    AFTER_TARGET = dict(title="Glendale Archives - Playing - Brave", tabs=["Glendale Archives - Playing", "Daily Stream"])
    AFTER_DECOY = dict(title="Design Board - Brave", tabs=["Design Board"])
    EVENTS = [
        dict(type="target_resolve", query="Glendale Archive", status="resolved", tab_id="t1"),
        dict(type="fast_drive_batch", verbs=["click"], lines=["click 640 420"], diff_fraction=0.14),
        dict(type="run_done", status="done", elapsed_ms=2800),
    ]

    def check(self, **overrides):
        vals = dict(
            steps=[dict(s) for s in self.STEPS],
            after_target=dict(self.AFTER_TARGET),
            after_decoy=dict(self.AFTER_DECOY),
            events=list(self.EVENTS),
            target_hwnd=101,
            decoy_hwnd=202,
        )
        vals.update(overrides)
        return suite.tab_followup_pass(
            vals["steps"],
            vals["after_target"],
            vals["after_decoy"],
            vals["events"],
            vals["target_hwnd"],
            vals["decoy_hwnd"],
        )

    def test_clean_oracle_passes(self):
        self.assertTrue(self.check())

    def test_rejects_slow_lookup_or_contradictory_tts_or_unasked_switch(self):
        # Slow 14s lookup
        slow = [dict(s) for s in self.STEPS]
        slow[0]["elapsed_s"] = 14.06
        self.assertFalse(self.check(steps=slow))

        # Contradictory double speech ("I don't see it" then "Yes...")
        double_say = [dict(s) for s in self.STEPS]
        double_say[0]["says"] = ["No, I don't see it.", "Yes, the Glendale Archives tab is visible."]
        self.assertFalse(self.check(steps=double_say))

        # Unasked window switch during read-only "Do you see..." query
        switched = [dict(s) for s in self.STEPS]
        switched[0]["foreground_hwnd"] = 101
        self.assertFalse(self.check(steps=switched))

    def test_rejects_search_fallback_or_unplayed_video_or_missing_observability(self):
        # Step 2 typed a YouTube search instead of selecting the tab
        searched = [dict(s) for s in self.STEPS]
        searched[1]["target_title"] = "glendale archive - YouTube search - Brave"
        self.assertFalse(self.check(steps=searched))

        # Step 3 never clicked Play Video
        self.assertFalse(self.check(after_target=dict(title="Glendale Archives - Brave", tabs=["Glendale Archives"])))

        # Decoy window mutated
        self.assertFalse(self.check(after_decoy=dict(title="Something Else - Brave", tabs=["Something Else"])))

        # Missing rich JSONL observability (no lines / no diff_fraction / no run_done)
        self.assertFalse(self.check(events=[dict(type="fast_drive_batch", verbs=["click"])]))
        self.assertFalse(self.check(events=[dict(type="target_resolve"), dict(type="run_done", status="done")]))


