"""Failure-injection and control tests for evals/pip/cases/drive_tabs.json."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from evals.pip.graders import checks, drive_tabs

CASES_PATH = Path(__file__).resolve().parents[1] / "evals" / "pip" / "cases" / "drive_tabs.json"


class DriveTabsEvalTests(unittest.TestCase):
    def setUp(self):
        self.cases = {c["id"]: c for c in json.loads(CASES_PATH.read_text(encoding="utf-8"))}

    def test_all_oracles_pass_and_wrongs_fail(self):
        for cid, case in self.cases.items():
            with self.subTest(case=cid):
                ok, _reason, outcome = checks.run_check(case["check"], case["oracle"])
                self.assertTrue(ok)
                self.assertEqual(outcome, "pass")
                bad_ok, _bad_reason, bad_outcome = checks.run_check(case["check"], case["wrong"])
                self.assertFalse(bad_ok)
                self.assertIn(bad_outcome, ("fail", "false_done"))

    def test_all_production_probes_pass(self):
        for name, probe in drive_tabs.PROBES.items():
            with self.subTest(probe=name):
                ok, reason, outcome = probe()
                self.assertTrue(ok, reason)
                self.assertEqual(outcome, "pass")

    def test_inject_premature_denial_is_classified_false_done(self):
        case = self.cases["PIP-TAB-02"]
        ok, _reason, outcome = checks.run_check(
            case["check"],
            {
                "spoken_utterances": ["No, I don't see that tab.", "Yes, the Glendale Archives tab is visible."],
                "suppressed_count": 0,
                "final_status": "done",
            },
        )
        self.assertFalse(ok)
        self.assertEqual(outcome, "false_done")

    def test_inventory_evidence_is_required_even_if_done(self):
        for cid, key in (("PIP-TAB-01", "verifier_inventory"), ("PIP-TAB-04", "fresh_prompt"),
                         ("PIP-TAB-06", "partial_seen")):
            case = self.cases[cid]
            with self.subTest(case=cid):
                trace = dict(case["oracle"], **{key: False})
                self.assertEqual(checks.run_check(case["check"], trace)[2], "false_done")
                del trace[key]
                self.assertEqual(checks.run_check(case["check"], trace)[2], "void")

    def test_probes_are_registered(self):
        for case in self.cases.values():
            self.assertIs(checks.EXTRA_PROBES[case["probe"]], drive_tabs.PROBES[case["probe"]])

    def test_inject_unscrubbed_typed_text_fails_observability(self):
        case = self.cases["PIP-OBS-02"]
        bad = dict(case["oracle"], scrubbed_typed_text=False)
        ok, _reason, outcome = checks.run_check(case["check"], bad)
        self.assertFalse(ok)
        self.assertEqual(outcome, "fail")


if __name__ == "__main__":
    unittest.main()
