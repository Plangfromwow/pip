"""Offline FastDrive tab targeting, TTS gating, escalation, and JSONL observability evals.

Grounded in session s_31b7d5d8adc44c74b8f6a4215f42fef2 (multi-monitor tab lookup,
follow-up selection amnesia, premature contradictory TTS, stuck click loop, and
missing JSONL diagnostics). Pure offline probes with fake frames and scripted providers.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace


def _claimed_success(trace):
    return trace.get("final_status") == "done" or trace.get("done") is True or trace.get("status") in ("done", "completed")


def _failure(trace, reason):
    return False, reason, "false_done" if _claimed_success(trace) else "fail"


def _check_behavior(trace, params):
    expected = params.get("expected")
    if not isinstance(expected, dict) or not expected:
        return False, "missing reference evidence", "harness"
    for key, value in expected.items():
        if key not in trace:
            return False, f"missing {key}", "void"
        if type(trace[key]) is not type(value) or trace[key] != value:
            return _failure(trace, f"unexpected {key}")
    return True, "dispatch, verification and terminal evidence matched", "pass"


def _check_no_premature_done_tts(trace, params):
    spoken = trace.get("spoken_utterances")
    suppressed = trace.get("suppressed_count")
    final_status = trace.get("final_status")
    if not isinstance(spoken, list) or type(suppressed) is not int or not isinstance(final_status, str):
        return False, "missing spoken_utterances, suppressed_count, or final_status", "void"
    if spoken != [params["verified_answer"]]:
        return _failure(trace, "speech differed from the verified answer")
    if suppressed < 1:
        return _failure(trace, f"expected >=1 suppressed unverified say event, got {suppressed}")
    if final_status != "done":
        return _failure(trace, f"expected final_status='done', got {final_status!r}")
    return True, "held done=true speech until verification succeeded", "pass"


def _check_stuck_click_escalation(trace, params):
    for key in ("escalated", "escalated_reason", "primary_turns", "final_status"):
        if key not in trace:
            return False, f"missing field {key!r}", "void"
    max_primary = int(params.get("max_primary_turns", 3))
    if trace["escalated"] is not True:
        return _failure(trace, "stuck no-progress click loop never escalated to escalation provider")
    if trace["primary_turns"] > max_primary:
        return _failure(trace, f"primary model burned {trace['primary_turns']} turns (> {max_primary}) before escalation")
    if trace["escalated_reason"] not in ("no_progress", "stuck_clicks"):
        return _failure(trace, f"unexpected escalated_reason {trace['escalated_reason']!r}")
    if trace["final_status"] != "done":
        return _failure(trace, f"expected escalated task to finish done, got {trace['final_status']!r}")
    return True, f"escalated after {trace['primary_turns']} primary turns ({trace['escalated_reason']})", "pass"


def _check_drive_jsonl_observability(trace, params):
    required_events = params.get(
        "required_events",
        ["fast_drive_turn", "fast_drive_batch", "fast_drive_verify", "run_done"],
    )
    event_types = trace.get("event_types")
    if not isinstance(event_types, list):
        return False, "missing event_types list", "void"
    missing_events = [e for e in required_events if e not in event_types]
    if missing_events:
        return _failure(trace, f"JSONL trace missing event type(s): {missing_events}")
    for key in ("has_click_coords", "scrubbed_typed_text", "has_diff_fraction", "has_turn_say", "has_run_done_status"):
        if type(trace.get(key)) is not bool:
            return False, f"missing boolean field {key!r}", "void"
    if not trace["has_click_coords"]:
        return _failure(trace, "fast_drive_batch omitted click coordinates")
    if not trace["scrubbed_typed_text"]:
        return _failure(trace, "fast_drive_batch leaked raw typed text instead of scrubbed length")
    if not trace["has_diff_fraction"]:
        return _failure(trace, "fast_drive_batch omitted pixel diff_fraction")
    if not trace["has_turn_say"]:
        return _failure(trace, "fast_drive_turn omitted say/summary diagnostic fields")
    if not trace["has_run_done_status"]:
        return _failure(trace, "run_done omitted terminal status/elapsed_ms")
    return True, "FastDrive JSONL trace contains full redacted diagnostics", "pass"


class _ScriptedProvider:
    def __init__(self, name: str, plans: list[str], verifications: list[str]):
        self.name = name
        self._plans = list(plans)
        self._verifications = list(verifications)
        self.plan_calls: list[dict] = []
        self.verify_calls: list[dict] = []
        self.timing = SimpleNamespace(input_tokens=100, output_tokens=20)

    async def stream(self, messages, *, images=None, max_tokens=600):
        system_text = messages[0].content if messages else ""
        user_text = messages[-1].content if messages else ""
        if "Independently verify" in system_text:
            self.verify_calls.append({"user": user_text, "images": list(images or [])})
            reply = self._verifications.pop(0) if self._verifications else '{"verified": true, "confidence": 0.9, "missing": ""}'
        else:
            self.plan_calls.append({"user": user_text, "images": list(images or [])})
            reply = self._plans.pop(0) if self._plans else '{"actions": [], "done": true, "summary": "done"}'
        yield reply


class _FakeRing:
    def __init__(self, frame):
        self._frames = [frame]
        self._seq = frame.seq or 1
        frame.seq = self._seq

    def push(self, frame):
        self._seq += 1
        frame.seq = self._seq
        self._frames.append(frame)
        return frame

    def newest(self):
        return self._frames[-1]

    def latest(self, n=1):
        return self._frames[-n:]

    async def wait_for(self, predicate, timeout, poll=None):
        cur = self.newest()
        return cur if cur is not None and predicate(cur) else None


class _FakeBatchExecutor:
    def __init__(self, ring, *, same_bytes=False):
        self.ring = ring
        self.same_bytes = same_bytes
        self.executed = []
        self._n = 0

    async def execute_batch(self, commands, frame):
        for cmd in commands:
            self.executed.append(cmd.raw)
        prev = self.ring.newest()
        if self.same_bytes:
            jpeg = prev.jpeg
        else:
            self._n += 1
            jpeg = f"frame-after-{self._n}".encode()
        from freefall.types import Frame

        self.ring.push(Frame(jpeg, prev.width, prev.height, prev.t + 0.1, meta=dict(prev.meta)))
        return [SimpleNamespace(command=cmd, error=None, refusal_detail=None, posted_client_t=None) for cmd in commands]


def _probe_no_premature_done_tts():
    from freefall.brain.fast_drive import FastDriveBrain
    from freefall.brain.loop import BrainConfig
    from freefall.clock import SessionClock
    from freefall.types import Frame

    async def run():
        ring = _FakeRing(Frame(b"frame-0", 1280, 720, 0.0, meta={"display": 1}))
        executor = _FakeBatchExecutor(ring)
        provider = _ScriptedProvider(
            "primary",
            plans=[
                json.dumps({"mode": "answer", "say": "No, I don't see that tab.", "actions": [], "done": True, "summary": "Not visible"}),
                json.dumps({"mode": "answer", "say": "Yes, the Glendale Archives tab is visible.", "actions": [], "done": True, "summary": "Visible"}),
            ],
            verifications=[
                '{"verified": false, "confidence": 0.0, "missing": "Try checking again"}',
                '{"verified": true, "confidence": 0.9, "missing": ""}',
            ],
        )
        spoken: list[str] = []
        events: list[tuple[str, dict]] = []
        telemetry = SimpleNamespace(event=lambda name, **kw: events.append((name, kw)))

        async def say_fn(text: str):
            spoken.append(text)

        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=3, max_seconds=30),
            telemetry=telemetry,
            say_fn=say_fn,
        )
        result = await brain.run("Do you see the Glendale Archive tab?")
        suppressed = sum(1 for name, _ in events if name == "fast_drive_say_suppressed")
        return {
            "spoken_utterances": spoken,
            "suppressed_count": suppressed,
            "final_status": result.status,
        }

    trace = asyncio.run(run())
    return _check_no_premature_done_tts(trace, {"verified_answer": "Yes, the Glendale Archives tab is visible."})


def _probe_stuck_click_escalation():
    from freefall.brain.fast_drive import FastDriveBrain
    from freefall.brain.loop import BrainConfig
    from freefall.clock import SessionClock
    from freefall.types import Frame

    async def run():
        ring = _FakeRing(Frame(b"identical-frame", 1280, 720, 0.0, meta={"display": 1}))
        executor = _FakeBatchExecutor(ring, same_bytes=True)
        primary = _ScriptedProvider(
            "haiku",
            plans=[
                json.dumps({"actions": [{"op": "click", "x": 300, "y": 20}, {"op": "wait", "ms": 10}], "done": False}),
                json.dumps({"actions": [{"op": "click", "x": 305, "y": 20}, {"op": "wait", "ms": 10}], "done": False}),
                json.dumps({"actions": [{"op": "click", "x": 310, "y": 20}, {"op": "wait", "ms": 10}], "done": False}),
            ],
            verifications=[],
        )
        escalation = _ScriptedProvider(
            "sonnet",
            plans=[
                json.dumps({"actions": [{"op": "press", "key": "ctrl+4"}], "done": True, "summary": "Selected tab 4"}),
            ],
            verifications=['{"verified": true, "confidence": 0.95, "missing": ""}'],
        )
        # Once escalated, make frame bytes actually change so stage-1 pixel diff passes
        orig_exec = executor.execute_batch

        async def exec_with_change(commands, frame):
            if any(cmd.verb == "press" for cmd in commands):
                executor.same_bytes = False
            return await orig_exec(commands, frame)

        executor.execute_batch = exec_with_change
        events: list[tuple[str, dict]] = []
        telemetry = SimpleNamespace(event=lambda name, **kw: events.append((name, kw)))
        brain = FastDriveBrain(
            primary,
            executor,
            ring,
            SessionClock(),
            escalation_provider=escalation,
            config=BrainConfig(max_turns=6, max_seconds=30),
            telemetry=telemetry,
        )
        result = await brain.run("Select the Glendale Archive tab")
        turn_events = [kw for name, kw in events if name == "fast_drive_turn"]
        escalated_turns = [t for t in turn_events if t.get("escalated")]
        return {
            "escalated": bool(escalated_turns),
            "escalated_reason": escalated_turns[0].get("escalated_reason", "") if escalated_turns else "",
            "primary_turns": len(primary.plan_calls),
            "final_status": result.status,
        }

    trace = asyncio.run(run())
    return _check_stuck_click_escalation(trace, {"max_primary_turns": 3})


def _probe_drive_jsonl_observability():
    from freefall.brain.fast_drive import FastDriveBrain
    from freefall.brain.loop import BrainConfig
    from freefall.clock import SessionClock
    from freefall.telemetry import Telemetry, read_run
    from freefall.types import Frame

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            clock = SessionClock()
            tel = Telemetry(Path(tmp), clock, session_id="obs_probe")
            ring = _FakeRing(Frame(b"frame-before", 1280, 720, 0.0, meta={"display": 2, "window_id": "w2"}))
            executor = _FakeBatchExecutor(ring, same_bytes=False)
            provider = _ScriptedProvider(
                "haiku",
                plans=[
                    json.dumps(
                        {
                            "say": "Searching now.",
                            "actions": [
                                {"op": "click", "x": 500, "y": 500},
                                {"op": "type", "text": "SuperSecretPhrase123"},
                            ],
                            "done": True,
                            "summary": "Typed query",
                        }
                    )
                ],
                verifications=['{"verified": true, "confidence": 0.9, "missing": ""}'],
            )
            brain = FastDriveBrain(
                provider,
                executor,
                ring,
                clock,
                config=BrainConfig(max_turns=2, max_seconds=30),
                telemetry=tel,
            )
            await brain.run("Click and type in the search box")
            tel.close()
            raw_text = tel.path.read_text(encoding="utf-8")
            records = read_run(tel.path)

        types = [r["type"] for r in records]
        turn_rec = next((r for r in records if r["type"] == "fast_drive_turn"), {})
        batch_rec = next((r for r in records if r["type"] == "fast_drive_batch"), {})
        done_rec = next((r for r in records if r["type"] == "run_done"), {})
        lines = batch_rec.get("lines") or []
        return {
            "event_types": types,
            "has_click_coords": any(isinstance(line, str) and line.startswith("click ") and len(line.split()) >= 3 for line in lines),
            "scrubbed_typed_text": ("SuperSecretPhrase123" not in raw_text)
            and any(isinstance(line, str) and "type [typed 20 chars]" in line for line in lines),
            "has_diff_fraction": isinstance(batch_rec.get("diff_fraction"), (int, float)),
            "has_turn_say": bool(turn_rec.get("say")) and bool(turn_rec.get("summary")),
            "has_run_done_status": done_rec.get("status") == "done" and isinstance(done_rec.get("elapsed_ms"), int),
        }

    trace = asyncio.run(run())
    return _check_drive_jsonl_observability(trace, {})


def _snapshot(title, side, revision=1, complete=True):
    return {
        "revision": revision, "capture_display": 1, "layout_epoch": 4,
        "displays": [dict(id=1, spatial="center", primary=True), dict(id=3, spatial=side)],
        "windows": [dict(window_id="w8", display_id=3, app="Browser", title="Inbox",
                         tabs_complete=complete, tabs=[dict(tab_id="t9", title=title)])],
    }


async def _exercise(task, plans, snapshot, *, refresh=None, resolve=None, rejected=False, context=""):
    from freefall.brain.fast_drive import FastDriveBrain
    from freefall.brain.loop import BrainConfig
    from freefall.clock import SessionClock
    from freefall.types import Frame

    ring = _FakeRing(Frame(b"start", 1280, 720, 0, meta={"display": 1}))
    executor = _FakeBatchExecutor(ring)
    spoken, destinations = [], []
    execute = executor.execute_batch

    async def record(commands, frame):
        receipts = await execute(commands, frame)
        dest = commands[0].args.get("destination")
        if dest:
            destinations.append([dest.get("window_id"), dest.get("tab_id")])
            obs = dict(dest, target_epoch=2)
            receipts[0].observed = obs
            ring.newest().meta.update(obs)
        return receipts

    executor.execute_batch = record
    checks = ['{"verified":false,"missing":"Incomplete evidence"}'] if rejected else []
    provider = _ScriptedProvider("offline", [json.dumps(plan) for plan in plans], checks)
    brain = FastDriveBrain(provider, executor, ring, SessionClock(), say_fn=spoken.append,
                           config=BrainConfig(max_turns=len(plans)), initial_snapshot=snapshot,
                           desktop_snapshot_fn=refresh, resolve_destination_fn=resolve,
                           resolve_tab_fn=lambda title: None, verify_context=context)
    if context:
        brain.hints.append(context)
    result = await brain.run(task)
    return dict(final_status=result.status, commands=executor.executed, spoken=spoken,
                destinations=destinations, turns=result.turns, verifications=len(provider.verify_calls)), provider


def _probe_inventory_answer():
    title = "Glendale Archives"
    trace, provider = asyncio.run(_exercise(
        f"Do you see the {title} tab?", [dict(mode="answer", say="Yes, on the right.", done=True)],
        _snapshot(title, "right")))
    for name, calls in (("planner", provider.plan_calls), ("verifier", provider.verify_calls)):
        trace[name + "_inventory"] = bool(calls) and all(
            token in calls[0]["user"] for token in ("<<<DESKTOP INVENTORY", "w8", "t9 " + title, "right"))
    context = f"User asked about {title}. Assistant: " + " ".join(trace["spoken"])
    followup, second = asyncio.run(_exercise(
        "Select that one", [dict(actions=[dict(op="switch_tab", window_id="w8", tab_id="t9")], done=True)],
        _snapshot(title, "right"), context=context,
        resolve=lambda request, snapshot: dict(request, op="focus_window", display=3, layout_epoch=4)))
    trace["followup_destinations"] = followup["destinations"]
    trace["followup_status"] = followup["final_status"]
    trace["context_forwarded"] = all(calls and context in calls[0]["user"]
                                     for calls in (second.plan_calls, second.verify_calls))
    return _check_behavior(trace, dict(expected=dict(
        final_status="done", commands=[], spoken=["Yes, on the right."], planner_inventory=True,
        verifier_inventory=True, followup_destinations=[["w8", "t9"]], followup_status="done",
        context_forwarded=True)))


def _probe_id_replan():
    title = "Juniper Atlas"
    initial = _snapshot(title, "left")
    initial["windows"].append(dict(window_id="w3", display_id=1, app="Browser", title=title,
                                   tabs_complete=True, tabs=[dict(tab_id="t1", title=title)]))
    refreshed = _snapshot(title, "left", 2)
    refreshed["windows"][0]["tabs"][0]["tab_id"] = "expired"
    current = _snapshot(title, "left", 3)
    snapshots = iter([refreshed, current])
    revisions = []

    def resolve(request, snapshot):
        revisions.append(snapshot["revision"])
        if request.get("title"):
            raise ValueError("Ambiguous title")
        if request["tab_id"] == "expired":
            raise ValueError("Stale ID")
        return dict(request, op="focus_window", display=3, layout_epoch=4)

    requests = [dict(title=title), dict(tab_id="expired"), dict(window_id="w8", tab_id="t9")]
    trace, provider = asyncio.run(_exercise(
        "Select the left copy", [dict(actions=[dict(op="switch_tab", **r)], done=True) for r in requests],
        initial, refresh=lambda: next(snapshots, current), resolve=resolve))
    trace["revisions"] = revisions
    last = provider.plan_calls[-1]["user"]
    trace["fresh_prompt"] = "t9 " + title in last and "expired" not in last and "w3" not in last
    return _check_behavior(trace, dict(expected=dict(final_status="done", revisions=[1, 2, 3],
                                                     destinations=[["w8", "t9"]], fresh_prompt=True)))


def _probe_toolbar_ask():
    question = "Which file should I remove?"
    trace, _ = asyncio.run(_exercise("Open the toolbar menu and ask before removing a file", [
        dict(actions=[dict(op="click", x=500, y=20)]), dict(mode="ask", say=question, done=True),
    ], _snapshot("Apricot Ledger", "right")))
    return _check_behavior(trace, dict(expected=dict(final_status="asked", commands=["click 640 14"],
                                                     spoken=[question], turns=2, verifications=0)))


def _probe_partial_inventory():
    answer = "Found it on the left."
    trace, provider = asyncio.run(_exercise("Is Indigo Ferry open?", [
        dict(mode="answer", say="It is absent.", done=True),
        dict(actions=[dict(op="refresh_desktop")]),
        dict(mode="answer", say=answer, done=True),
    ], _snapshot("Other", "left", complete=False), refresh=lambda: _snapshot("Indigo Ferry", "left", 2),
        rejected=True))
    calls = provider.verify_calls
    trace["partial_seen"] = bool(calls) and "tabs_incomplete" in calls[0]["user"]
    trace["complete_seen"] = len(calls) == 2 and "tabs_complete" in calls[1]["user"] and "t9 Indigo Ferry" in calls[1]["user"]
    return _check_behavior(trace, dict(expected=dict(final_status="done", commands=[], spoken=[answer],
                                                     partial_seen=True, complete_seen=True)))


CHECKS = {
    "drive_behavior": _check_behavior,
    "drive_no_premature_done_tts": _check_no_premature_done_tts,
    "drive_stuck_click_escalation": _check_stuck_click_escalation,
    "drive_jsonl_observability": _check_drive_jsonl_observability,
}

PROBES = {
    "drive_inventory_answer": _probe_inventory_answer,
    "drive_no_premature_done_tts": _probe_no_premature_done_tts,
    "drive_stuck_click_escalation": _probe_stuck_click_escalation,
    "drive_jsonl_observability": _probe_drive_jsonl_observability,
    "drive_id_replan": _probe_id_replan,
    "drive_toolbar_ask": _probe_toolbar_ask,
    "drive_partial_inventory": _probe_partial_inventory,
}
