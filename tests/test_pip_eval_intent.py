"""Controls and fault injection for offline voice intent evals."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.pip.graders import intent  # noqa: E402

CASES = json.loads((REPO_ROOT / "evals/pip/cases/intent.json").read_text(encoding="utf-8"))


class IntentTests(unittest.TestCase):
    def test_controls_and_real_probes(self):
        self.assertEqual({case["probe"] for case in CASES}, set(intent.PROBES))
        for case in CASES:
            with self.subTest(case=case["id"]):
                spec = case["check"]
                check = intent.CHECKS[spec["op"]]
                self.assertEqual(check(case["oracle"], spec["params"])[2], "pass")
                self.assertIn(check(case["wrong"], spec["params"])[2], {"fail", "false_done"})
                passed, reason, outcome = intent.PROBES[case["probe"]]()
                self.assertTrue(passed, reason)
                self.assertEqual(outcome, "pass")

    def test_incomplete_evidence_is_unscorable(self):
        check = intent.CHECKS["voice_intent"]
        self.assertEqual(check({}, {"scenario": "unknown"})[2], "harness")
        for case in CASES:
            params = case["check"]["params"]
            for key in case["oracle"]:
                with self.subTest(case=case["id"], key=key):
                    trace = dict(case["oracle"])
                    del trace[key]
                    self.assertEqual(check(trace, params)[2], "void")
                    trace[key] = 0
                    self.assertEqual(check(trace, params)[2], "void")

    def test_cancel_must_clear_prompt_and_only_finish_fresh_task(self):
        check = intent.CHECKS["voice_intent"]
        params = {"scenario": "cancel_pending"}
        trace = next(case["oracle"] for case in CASES if case["check"]["params"] == params)
        for change in (
            {"stdin": ["submit form", "read the heading", "CANCEL_TASK"]},
            {"stdin": ["submit form", "CANCEL_TASK", "APPROVE a", "read the heading"]},
            {"prompts": ["+a"]},
            {"prompts": ["+a", "-a", "+late", "-late"]},
            {"pending": True},
            {"awake": False},
            {"done_for": ["submit form"]},
        ):
            with self.subTest(change=change):
                self.assertEqual(check(trace | change, params)[2], "false_done")
        self.assertEqual(check(trace | {"done_for": []}, params)[2], "fail")

    def test_exact_deadline_regression_is_detected(self):
        import pip_confirm

        def expires_too_late(prompt, now=None):
            return (pip_confirm.time.monotonic() if now is None else now) > prompt.expires_at

        with patch.object(pip_confirm.PendingConfirmation, "is_expired", expires_too_late):
            self.assertEqual(intent.PROBES["intent_expiry_edge"]()[2], "false_done")

    def test_bypassing_task_ownership_is_detected(self):
        import voice_to_brain

        def unscoped_control(client, work, line):
            client._write(line)

        with patch.object(voice_to_brain._PersistentClient, "send_control", unscoped_control):
            self.assertEqual(intent.PROBES["intent_repeated_task"]()[2], "false_done")
