"""Offline unit tests for pip_report and VoiceToBrain bug reporting."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pip_report
import voice_to_brain as vtb


class PipReportTests(unittest.TestCase):
    def test_parse_report_command_positives_no_note(self) -> None:
        phrases = [
            "report that",
            "report that.",
            "Report That!",
            "pip report that",
            "pip, report that",
            "hey pip report that",
            "hi pip report that",
            "ok pip report that",
            "okay pip report that",
            "report this",
            "report this bug",
            "report that bug",
            "report an issue",
            "file a bug",
            "log a bug",
            "log that bug",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(pip_report.parse_report_command(phrase), "")

    def test_parse_report_command_positives_with_note(self) -> None:
        cases = [
            ("report that: it missed the button", "it missed the button"),
            ("report that the hover didn't show", "the hover didn't show"),
            ("hey pip report that - clicked the wrong tab", "clicked the wrong tab"),
            ("pip, report this bug: overlay froze", "overlay froze"),
            ("log that bug, it typed twice!", "it typed twice"),
            ("file a bug about slow scroll", "about slow scroll"),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(pip_report.parse_report_command(phrase), expected)

    def test_parse_report_command_negatives(self) -> None:
        negatives = [
            "",
            "   ",
            "report the quarterly numbers",
            "show me the bug report",
            "click report",
            "open the issue tracker",
            "report thatness",
            "how do I file an appeal",
        ]
        for phrase in negatives:
            with self.subTest(phrase=phrase):
                self.assertIsNone(pip_report.parse_report_command(phrase))

    def test_event_ring_buffer_caps_and_sanitizes(self) -> None:
        buf = pip_report.EventRingBuffer(maxlen=3)
        buf.record("a", "first\nline\twith\x00ctrl")
        buf.record("b", "x" * 700, extra=42)
        buf.record("c", "third")
        buf.record("d", "fourth")

        snap = buf.snapshot()
        self.assertEqual([e["kind"] for e in snap], ["b", "c", "d"])
        self.assertEqual(snap[0]["extra"], 42)
        self.assertLessEqual(len(snap[0]["detail"]), pip_report.MAX_DETAIL_CHARS)
        self.assertTrue(snap[0]["detail"].endswith("..."))
        self.assertTrue(snap[0]["timestamp"].endswith("Z"))

        # Mutating snapshot does not affect buffer contents.
        snap[0]["kind"] = "mutated"
        self.assertEqual(buf.snapshot()[0]["kind"], "b")

    def test_event_ring_buffer_strips_newlines(self) -> None:
        buf = pip_report.EventRingBuffer(maxlen=5)
        entry = buf.record("say", "line1\r\nline2\t\x07line3")
        self.assertNotIn("\n", entry["detail"])
        self.assertNotIn("\r", entry["detail"])
        self.assertNotIn("\x07", entry["detail"])
        self.assertEqual(entry["detail"], "line1 line2 line3")

    def test_write_report_bundle_creates_valid_jsonl_and_markdown(self) -> None:
        buf = pip_report.EventRingBuffer(maxlen=10)
        buf.record("heard", "click submit")
        buf.record("error", "missed target")
        context = {"app": "chrome", "port": 8765, "mode": "background"}

        with tempfile.TemporaryDirectory() as tmp:
            md_path, jsonl_path = pip_report.write_report_bundle(
                buf.snapshot(),
                note="missed the button",
                context=context,
                out_dir=Path(tmp) / "bundle",
            )
            self.assertTrue(md_path.is_file())
            self.assertTrue(jsonl_path.is_file())

            rows = [
                json.loads(line)
                for line in jsonl_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["kind"], "heard")
            self.assertEqual(rows[1]["detail"], "missed target")

            md = md_path.read_text(encoding="utf-8")
            self.assertIn("missed the button", md)
            self.assertIn("| `app` | chrome |", md)
            self.assertIn("**[error]** missed target", md)

            prompt = pip_report.build_triage_prompt(
                md_path,
                jsonl_path,
                note="missed the button",
                context=context,
            )
            self.assertIn("AGENTS.md", prompt)
            self.assertIn(".agents/skills/evals-start/SKILL.md", prompt)
            self.assertIn("evals/pip/cases/pip_regressions.json", prompt)
            self.assertIn("python scripts/pip_eval.py --validate", prompt)

    def test_launch_t3_report_thread_dry_run_never_spawns(self) -> None:
        with patch.object(pip_report.subprocess, "Popen") as popen:
            result = pip_report.launch_t3_report_thread(
                "triage prompt body",
                title="Pip bug report: test",
                project_dir=Path(r"D:\source\repos\freefall"),
                t3_bin=r"C:\Users\twoo1\.t3\bin\t3.cmd",
                dry_run=True,
                async_spawn=False,
            )
            popen.assert_not_called()

        self.assertFalse(result["launched"])
        self.assertEqual(result["reason"], "dry_run")
        cmd = result["command"]
        self.assertEqual(
            cmd,
            [
                r"C:\Users\twoo1\.t3\bin\t3.cmd",
                "thread",
                "start",
                "--title",
                "Pip bug report: test",
                "--provider",
                "antigravity",
                "--model",
                "gemini-helium",
                "--option",
                "thought_level=medium",
                r"D:\source\repos\freefall",
                "-",
            ],
        )

    def test_voice_to_brain_report_that_dry_run_does_not_queue_brain_task(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            bundle_root = Path(tmp) / "reports"
            with patch.object(pip_report, "DEFAULT_REPORTS_ROOT", bundle_root), patch.object(
                vtb.subprocess, "Popen"
            ) as vtb_popen, patch.object(pip_report.subprocess, "Popen") as rep_popen:
                bridge = vtb.VoiceToBrain(
                    client_exe=Path(__file__),
                    emit_overlay=True,
                    dry_run=True,
                    out=out,
                    err=err,
                )
                self.addCleanup(bridge.finish)
                bridge.handle_line("STATE awake")
                bridge.handle_line("STATE heard report that: hover missed")

                vtb_popen.assert_not_called()
                rep_popen.assert_not_called()

            self.assertEqual(bridge.session_commands, 0)
            self.assertIn("SAY Saved bug report locally.", out.getvalue())
            self.assertIn("[report] Saved bug report locally.", err.getvalue())

            bundles = list(bundle_root.iterdir())
            self.assertEqual(len(bundles), 1)
            md_path = bundles[0] / "report.md"
            jsonl_path = bundles[0] / "events.jsonl"
            self.assertTrue(md_path.is_file())
            self.assertTrue(jsonl_path.is_file())
            self.assertIn("hover missed", md_path.read_text(encoding="utf-8"))

            kinds = [e["kind"] for e in bridge._events.snapshot()]
            self.assertIn("heard", kinds)
            self.assertIn("report_trigger", kinds)
            self.assertIn("report", kinds)

    def test_voice_to_brain_asleep_pip_report_that_triggers_without_waking(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            bundle_root = Path(tmp) / "reports"
            with patch.object(pip_report, "DEFAULT_REPORTS_ROOT", bundle_root), patch.object(
                pip_report.subprocess, "Popen"
            ) as rep_popen:
                bridge = vtb.VoiceToBrain(
                    client_exe=Path(__file__),
                    emit_overlay=True,
                    dry_run=True,
                    out=out,
                    err=err,
                )
                self.addCleanup(bridge.finish)
                bridge.handle_line("STATE heard report that")  # bare while asleep: ignored
                self.assertFalse(bundle_root.exists())
                bridge.handle_line("STATE heard pip report that: missed click")
                rep_popen.assert_not_called()

            self.assertFalse(bridge.awake)
            self.assertEqual(bridge.session_commands, 0)
            bundles = list(bundle_root.iterdir())
            self.assertEqual(len(bundles), 1)
            self.assertIn("missed click", (bundles[0] / "report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
