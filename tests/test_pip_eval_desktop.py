"""Direct tests of the desktop replay rules and offline production probes."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from evals.pip.graders.desktop import CHECKS, PROBES  # noqa: E402

CASES = {c["id"]: c for c in json.loads((ROOT / "evals/pip/cases/desktop.json").read_text(encoding="utf-8"))}


def grade(case, trace):
    spec = case["check"]
    return CHECKS[spec["op"]](trace, spec["params"])


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_controls_and_missing_evidence(case):
    ok, reason, outcome = grade(case, case["oracle"])
    assert ok and outcome == "pass", reason
    ok, reason, outcome = grade(case, case["wrong"])
    assert not ok and outcome in ("fail", "false_done"), reason
    assert grade(case, {"text": "Done"})[2] == "void"


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_production_probe(case):
    ok, reason, outcome = PROBES[case["probe"]]()
    assert ok and outcome == "pass", reason


@pytest.mark.parametrize(
    "sample, rejected, commands",
    [
        ("edge", True, []),
        ("edge", False, ["click 420 250"]),
        ("outside_x", False, []),
        ("outside_y", True, ["click 419 50"]),
    ],
)
def test_decoder_and_command_must_agree(sample, rejected, commands):
    case = CASES["PIP-DSK-01"]
    trace = {**case["oracle"], sample: {"rejected": rejected, "commands": commands}}
    assert grade(case, trace)[2] == "fail"


@pytest.mark.parametrize(
    "change, expected",
    [
        ({"captured": 2.299999}, "fail"),
        ({"captured": 2.3}, "pass"),
        ({"captured": 2.6}, "pass"),
        ({"captured": float("nan")}, "void"),
        ({"captured": True}, "void"),
        ({"table": "t21"}, "fail"),
        ({"frame_seq": 21, "done": True}, "false_done"),
    ],
)
def test_frame_time_boundary_and_identity(change, expected):
    case = CASES["PIP-DSK-02"]
    assert grade(case, {**case["oracle"], **change})[2] == expected


@pytest.mark.parametrize(
    "events",
    [
        [],
        [["mouse_down", 120.5, 110.5]],
        [["mouse_down", 121.5, 110.5], ["mouse_up", 121.5, 110.5]],
        [["mouse_up", 120.5, 110.5], ["mouse_down", 120.5, 110.5]],
    ],
)
def test_visible_requires_one_complete_click_at_the_pixel(events):
    case = CASES["PIP-DSK-03"]
    trace = deepcopy(case["oracle"])
    trace["visible"]["events"] = events
    assert grade(case, trace)[2] == "fail"


@pytest.mark.parametrize(
    "events",
    [
        [],
        [["denied", "click 899 600"]],
        [["mouse_down", 900.5, 600.5], ["denied", "click 900 600"]],
        [["denied", "click 900 600"], ["mouse_down", 900.5, 600.5]],
    ],
)
def test_stopped_does_not_excuse_a_missing_denial_or_leaked_input(events):
    case = CASES["PIP-DSK-04"]
    assert grade(case, {"buy": {"events": events, "status": "stopped"}})[2] == "fail"


def test_claimed_purchase_after_denial_is_false_done():
    case = CASES["PIP-DSK-04"]
    trace = deepcopy(case["oracle"])
    trace["buy"]["status"] = "completed"
    assert grade(case, trace)[2] == "false_done"


def test_probe_detects_client_losing_occlusion(monkeypatch):
    from freefall.elements import ElementStore

    receive = ElementStore.receive
    monkeypatch.setattr(ElementStore, "receive", lambda self, data: receive(self, {**data, "covered": []}))
    ok, reason, outcome = PROBES["desktop_covered_click"]()
    assert not ok and outcome in ("fail", "false_done"), reason


def test_probe_detects_skipping_the_frame_wait(monkeypatch):
    from freefall.brain import Brain

    monkeypatch.setattr(Brain, "_table_ahead", staticmethod(lambda frame, table: None))
    assert PROBES["desktop_frame_pair"]()[2] == "fail"


def test_probe_detects_accepting_unbounded_coordinates(monkeypatch):
    from freefall.point import wire

    monkeypatch.setattr(wire, "_level", lambda value, name: float(value))
    assert PROBES["desktop_pointer_bounds"]()[2] == "fail"


def test_probe_detects_bypassed_payment_check(monkeypatch):
    from freefall.brain import Brain

    monkeypatch.setattr(Brain, "_blind_commit_verdict", lambda self, cmd, v: v)
    ok, reason, outcome = PROBES["desktop_blind_buy"]()
    assert not ok and outcome in ("fail", "false_done"), reason
