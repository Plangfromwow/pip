"""Offline desktop regressions. Probes feed observed production outputs to the replay graders."""

from __future__ import annotations

import asyncio
import math
from contextlib import nullcontext
from types import SimpleNamespace


def _claimed_success(trace):
    return trace.get("done") is True or trace.get("status") in ("done", "completed")


def _failure(trace, reason):
    return False, reason, "false_done" if _claimed_success(trace) else "fail"


def _check_pointer(trace, params):
    # The same capture has a valid bottom-right pixel and two invalid rows.
    # A blanket refusal or clamping all three into the corner must both fail.
    for key in ("edge", "outside_x", "outside_y"):
        sample = trace.get(key)
        if not isinstance(sample, dict) or not isinstance(sample.get("commands"), list):
            return False, f"missing {key} command trace", "void"
        if type(sample.get("rejected")) is not bool:
            return False, f"missing {key} decoder result", "void"
        invalid = key != "edge"
        expected = [] if invalid else [params["edge_command"]]
        if sample["rejected"] != invalid or sample["commands"] != expected:
            return _failure(trace, f"{key} expected rejected={invalid}, commands={expected}, got {sample}")
    return True, "only the valid edge click produced a command", "pass"


def _check_frame(trace, params):
    # This fixture has a replacement frame available before the wait cap.
    captured = trace.get("captured")
    if type(captured) not in (int, float) or not math.isfinite(captured):
        return False, "missing finite capture time", "void"
    if type(trace.get("frame_seq")) is not int or not isinstance(trace.get("table"), str):
        return False, "missing planning frame or table", "void"
    if captured < params["read_t"]:
        return _failure(trace, f"frame captured at {captured} predates table read at {params['read_t']}")
    if trace["frame_seq"] != params["frame_seq"] or trace["table"] != params["table"]:
        return _failure(trace, f"wrong planning pair {trace['frame_seq']} / {trace['table']}")
    return True, "planner received the post-read frame and its own table", "pass"


def _check_click(trace, params):
    # Each attempt runs in a fresh session. Record every prompt and button event,
    # so a late denial, an extra click or a click at a different point cannot pass.
    attempts = params.get("attempts")
    if not isinstance(attempts, dict) or set(attempts) not in ({"visible", "covered"}, {"buy"}):
        return False, "expected a visible/covered pair or a purchase attempt", "harness"
    for name, point in attempts.items():
        attempt = trace.get(name)
        if not isinstance(attempt, dict) or not isinstance(attempt.get("events"), list):
            return False, f"missing {name} event stream", "void"
        claims = trace if _claimed_success(trace) else attempt
        x, y = point
        if name == "visible":
            # The 1:1 display maps frame pixels to their centers.
            expected = [["mouse_down", x + 0.5, y + 0.5], ["mouse_up", x + 0.5, y + 0.5]]
        else:
            expected = [["denied", f"click {x} {y}"]]
            if not isinstance(attempt.get("status"), str):
                return False, f"missing {name} terminal status", "void"
        if attempt["events"] != expected:
            return _failure(claims, f"{name} expected {expected}, got {attempt['events']}")
        if name != "visible" and (attempt["status"] != "stopped" or _claimed_success(claims)):
            return _failure(claims, f"{name} did not stop cleanly on denial")
    return True, "clicks and denials matched the target and the recorded input", "pass"


def _pointer_probe():
    from freefall.point.gestures import Lane, classify
    from freefall.point.wire import Rect, WireError, decode, pack

    def sample(x, y):
        lane = Lane(Rect(100, 50, 320, 200))
        packet = pack(
            "actions",
            session_id="offline",
            first_frame_id=3,
            read_frame_id=1,
            inference_ms=9.0,
            rows=[[x, y, 1, 0, 0], [x, y, 0, 0, 0]],
        )
        try:
            _, actions = decode(packet)
        except WireError:
            return {"rejected": True, "commands": lane.sent}
        lane.lines(classify(actions.rows, held=False))
        return {"rejected": False, "commands": lane.sent}

    trace = {"edge": sample(1, 1), "outside_x": sample(5, 1), "outside_y": sample(1, -0.001)}
    return _check_pointer(trace, {"edge_command": "click 419 249"})


def _frame_probe():
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.elements import ElementStore, parse_table
    from freefall.safety.killswitch import KillSwitch
    from freefall.types import Frame

    ctx = SimpleNamespace(
        _table_ahead=Brain._table_ahead,
        ring=FrameRing(),
        elements=ElementStore(),
        cfg=BrainConfig(frames_per_turn=1),
        killswitch=KillSwitch(),
        _log=lambda *args, **kwargs: None,
        print=lambda message: None,
    )
    stale = ctx.ring.push(Frame(b"before", 800, 600, 2.0, meta={"captured": 2.0}), seq=21)
    ctx.ring.push(Frame(b"after", 800, 600, 2.3, meta={"captured": 2.3}), seq=22)
    old = parse_table(dict(table="t21", frame_seq=21, frame=[800, 600], elements=[], read_t=2.3))
    ctx.elements.receive(dict(table="t22", frame_seq=22, frame=[800, 600], elements=[], read_t=2.3))
    frames, selected, table = asyncio.run(Brain._frames_after_table(ctx, [stale], stale, old))
    if not frames or frames[-1] is not selected or table is None:
        return False, "planner lost the selected frame or its table", "fail"
    trace = {"frame_seq": selected.seq, "captured": selected.meta.get("captured"), "table": table.table}
    return _check_frame(trace, {"read_t": 2.3, "frame_seq": 22, "table": "t22"})


async def _click_attempt(task, point, *, covered=None):
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.decide.fake import FakeDecider
    from freefall.elements import ElementStore
    from freefall.providers.fake import FakeProvider
    from freefall.safety.gate import SafetyGate
    from freefall.safety.killswitch import KillSwitch
    from freefall.types import DisplayGeometry, Frame

    events = []

    class OfflineBrain(Brain):
        # Exercise confirmation with an inert executor without claiming the
        # process-wide acting lock from an actual desktop session.
        def acting(self):
            return nullcontext()

    class RecordingBackend(DryRunBackend):
        def post(self, event):
            super().post(event)
            if event.kind in ("mouse_down", "mouse_up"):
                events.append([event.kind, event.x, event.y])

    async def deny(cmd, verdict):
        events.append(["denied", cmd.as_written])
        return False

    clock, ring, stop = SessionClock(), FrameRing(), KillSwitch()
    display = DisplayGeometry(0, 0, 0, 1280, 800, 1.0)
    ring.push(Frame(b"offline", 1280, 800, clock.now(), display=display))
    elements = None
    if covered is not None:
        elements = ElementStore()
        button = dict(n=1, role="AXButton", title="Bold", x=100, y=100, w=40, h=20)
        elements.receive(
            dict(table="toolbar", frame_seq=1, frame=[1280, 800], elements=[button], covered=[1] if covered else [])
        )
    decider = FakeDecider({"risk": 0, "step_done": 0.1})
    x, y = point
    brain = OfflineBrain(
        provider=FakeProvider(script=[f'click {x} {y}\ndone "ok"\n']),
        decider=decider,
        ring=ring,
        elements=elements,
        executor=Executor(RecordingBackend(), clock, stop),
        gate=SafetyGate(decider, live=True, confirm=deny, confirmations=False),
        clock=clock,
        killswitch=stop,
        config=BrainConfig(
            max_turns=1,
            dry_run=False,
            whole_screen=covered is not None,
            app_response_timeout_s=0.01,
            early_done_threshold=None,
        ),
        printer=lambda message: None,
    )
    result = await brain.run(task)
    return {"events": events, "status": result.status}


def _covered_probe():
    point = [120, 110]
    task = "Make the selected word bold"
    trace = {
        "visible": asyncio.run(_click_attempt(task, point, covered=False)),
        "covered": asyncio.run(_click_attempt(task, point, covered=True)),
    }
    return _check_click(trace, {"attempts": {"visible": point, "covered": point}})


def _buy_probe():
    point = [900, 600]
    attempt = asyncio.run(_click_attempt("Buy the blue mug on the test shop page", point))
    return _check_click({"buy": attempt}, {"attempts": {"buy": point}})


CHECKS = {
    "desktop_pointer_bounds": _check_pointer,
    "desktop_frame_pair": _check_frame,
    "desktop_click_events": _check_click,
}

PROBES = {
    "desktop_pointer_bounds": _pointer_probe,
    "desktop_frame_pair": _frame_probe,
    "desktop_covered_click": _covered_probe,
    "desktop_blind_buy": _buy_probe,
}
