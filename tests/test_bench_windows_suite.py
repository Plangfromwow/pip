"""Pure controls for the opt-in Windows runner. No desktop or network access."""

import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from scripts import bench_windows_suite as suite
from scripts._pip_bench_windows import Desktop, Window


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

