"""Headless regression tests for the Pip report fixtures, graders and CLI submission."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pip_report
from evals.pip.graders.report import CHECKS, PROBES

CASES = json.loads((Path(__file__).resolve().parents[1] / "evals/pip/cases/report.json").read_text(encoding="utf-8"))


class ReportEvalTests(unittest.TestCase):
    def test_controls_and_production_probes(self):
        for case in CASES:
            with self.subTest(case=case["id"]):
                op, params = case["check"]["op"], case["check"]["params"]
                self.assertEqual(CHECKS[op](case["oracle"], params)[::2], (True, "pass"))
                expected = "false_done" if op == "report_delivery" else "fail"
                self.assertEqual(CHECKS[op](case["wrong"], params)[::2], (False, expected))
                ok, reason, outcome = PROBES[case["probe"]]()
                self.assertEqual((ok, outcome), (True, "pass"), reason)

    def test_each_leak_is_independently_detected_without_echoing_it(self):
        case = next(c for c in CASES if c["check"]["op"] == "report_privacy")
        params, good = case["check"]["params"], case["oracle"]
        check = CHECKS["report_privacy"]
        private = "PRIVATE-canary-hidden"
        for field, value in {
            "markdown": good["markdown"] + private,
            "events": [*good["events"], {"metadata": [{"Password": private}]}],
            "stdin": good["stdin"] + private,
            "argv": ["t3", private, "-"],
        }.items():
            with self.subTest(field=field):
                ok, reason, outcome = check({**good, field: value}, params)
                self.assertEqual((ok, outcome), (False, "fail"))
                self.assertNotIn(private, reason)
                self.assertEqual(check({**good, field: None}, params)[2], "void")
        self.assertEqual(check({**good, "events": []}, params)[2], "fail")
        self.assertEqual(check({**good, "argv": ["t3", params["note"], "-"]}, params)[2], "fail")
        self.assertEqual(check(good, {**params, "forbidden": []})[2], "harness")

    def test_only_confirmed_single_submission_can_be_claimed(self):
        check, sync = CHECKS["report_delivery"], {"async": False}
        good = {"attempts": 1, "stdin_matched": True, "exit_code": 0, "launched": True}
        self.assertEqual(check(good, sync)[2], "pass")
        self.assertEqual(check(good, {"async": True})[2], "false_done")
        for change in (
            {"attempts": 0},
            {"attempts": 2},
            {"attempts": True},
            {"stdin_matched": False},
            {"exit_code": None},
            {"exit_code": -1},
            {"exit_code": False},
            {"exit_code": "0"},
        ):
            with self.subTest(change=change):
                self.assertEqual(check({**good, **change}, sync)[2], "false_done")
        self.assertEqual(check({"launched": True}, sync)[2], "false_done")
        self.assertEqual(check({"launched": False}, sync)[2], "void")
        self.assertEqual(check({**good, "launched": False}, sync)[2], "fail")

    def test_bundle_scrubs_raw_records_without_losing_awake_evidence_or_session_counts(self):
        events = [
            {"kind": "heard", "detail": "canary-asleep", "awake": False},
            {"kind": "heard", "detail": "click save", "awake": True, "nested": [{"refresh_token": "canary-token"}]},
            {"kind": "error", "detail": "failed with canary-configured"},
        ]
        kwargs = {
            "note": "hover missed, my password is canary-spoken with spaces",
            "context": {"session_tokens": 42, "API-Key": "canary-key", "app": "browser"},
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, PIP_TEST_API_KEY="canary-configured"):
            md, log = pip_report.write_report_bundle(iter(events), out_dir=folder, **kwargs)
            prompt = pip_report.build_triage_prompt(md, log, **kwargs)
            summary, raw = md.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")
        self.assertNotIn("canary-", prompt + summary + raw)
        self.assertNotIn("with spaces", prompt + summary)
        self.assertIn("session_tokens=42", prompt)
        self.assertIn("hover missed", summary)
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual([r["kind"] for r in rows], ["heard", "error"])
        self.assertEqual(rows[0]["detail"], "click save")
        self.assertEqual(events[1]["nested"][0]["refresh_token"], "canary-token")

    def test_launch_failure_timeout_and_missing_cli_do_not_claim_success(self):
        options = {"title": "Pip bug report", "project_dir": ".", "async_spawn": False}
        with patch.object(pip_report.subprocess, "Popen") as popen:
            for overrides in ({"t3_bin": ""}, {"t3_bin": "fake", "dry_run": True}):
                result = pip_report.launch_t3_report_thread("test", **options, **overrides)
                self.assertFalse(result["launched"])
            popen.assert_not_called()
            proc = popen.return_value
            proc.communicate.side_effect = pip_report.subprocess.TimeoutExpired("fake", 30)
            result = pip_report.launch_t3_report_thread("test", t3_bin="fake", **options)
            self.assertFalse(result["launched"])
            self.assertEqual(result["reason"], "cli_timeout")
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()
            popen.side_effect = FileNotFoundError("private path")
            result = pip_report.launch_t3_report_thread("test", t3_bin="fake", **options)
            self.assertFalse(result["launched"])
            self.assertNotIn("private path", result["reason"])

    def test_custom_profile_keeps_general_task_body_intact_and_off_argv(self):
        body = "explain the text password=example\n第二行"
        with patch.object(pip_report.subprocess, "Popen") as popen:
            popen.return_value.returncode = 0
            result = pip_report.launch_t3_report_thread(
                body,
                title="Handoff",
                project_dir=".",
                t3_bin="fake",
                provider="codex",
                model="gpt-6.2-sol",
                option=None,
                async_spawn=False,
            )
        self.assertTrue(result["launched"])
        self.assertEqual(
            popen.call_args.args[0],
            [
                "fake",
                "thread",
                "start",
                "--title",
                "Handoff",
                "--provider",
                "codex",
                "--model",
                "gpt-6.2-sol",
                ".",
                "-",
            ],
        )
        popen.return_value.communicate.assert_called_once_with(input=body.encode(), timeout=30)
