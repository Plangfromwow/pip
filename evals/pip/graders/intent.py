"""Replay and probe speech routing at the Windows client's stdin boundary."""

from __future__ import annotations

import io
import queue
from collections import Counter
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Independent references, shared by replay and probes. A nonempty successful
# path in every scenario prevents a bridge that drops all speech from passing.
# Each tuple gives all stdin lines in order, overlay prompt transitions, and
# the tasks for which the overlay may announce completion.
_EXPECTED = {
    "inline_wake": (["Find Report-Q4.pdf"], [], ["Find Report-Q4.pdf"]),
    "spoken_controls": (["read the heading"], [], ["read the heading"]),
    "replacement_deny": (["submit form", "DENY b"], ["+a", "-a", "+b", "-b"], []),
    "expiry_edge": (["submit form", "APPROVE b"], ["+a", "-a", "+b", "-b"], ["submit form"]),
    "cancel_pending": (["submit form", "CANCEL_TASK", "read the heading"], ["+a", "-a"], ["read the heading"]),
    "repeated_task": (["submit form", "submit form"], [], ["submit form", "submit form"]),
}


def _check_intent(trace: dict, params: dict) -> tuple[bool, str, str]:
    scenario = params.get("scenario")
    if not isinstance(scenario, str) or scenario not in _EXPECTED:
        return False, "unknown voice intent scenario", "harness"
    writes, prompts, done = _EXPECTED[scenario]
    for field in ("stdin", "prompts", "done_for"):
        lines = trace.get(field)
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            return False, f"missing or malformed {field} events", "void"
    if type(trace.get("awake")) is not bool or type(trace.get("pending")) is not bool:
        return False, "missing listener or confirmation state", "void"

    if Counter(trace["done_for"]) - Counter(done):
        return False, "announced completion for an extra, denied or cancelled task", "false_done"
    for key, expected in (("stdin", writes), ("prompts", prompts), ("pending", False), ("awake", True)):
        if trace[key] != expected:
            # Avoid copying a personal transcript into the report.
            return False, f"{scenario}: unexpected {key}", "false_done" if trace["done_for"] else "fail"
    if trace["done_for"] != done:
        return False, "missing task completion after client acknowledgement", "fail"
    return True, f"{scenario}: expected client writes, confirmation lifecycle and listener state", "pass"


def _exercise(scenario: str) -> dict:
    """Run the real bridge and pipe protocol synchronously with a fake warm child."""
    import voice_to_brain as voice

    overlay = io.StringIO()
    bridge = voice.VoiceToBrain(client_exe=Path(__file__), emit_overlay=True, out=overlay, err=io.StringIO())
    client = voice._PersistentClient([], lambda line: False)
    bridge._client = client
    stdin = io.StringIO()
    done_for = []
    now = 10.0

    def hear(text):
        bridge.handle_line("STATE heard " + text)

    def first_task():
        # The child reacts to the first task before its boundary. Controls
        # travel back through the real run_command queue and identity check.
        nonlocal now
        output = client._on_output
        if scenario == "cancel_pending":
            hear("send queued email")
        if scenario in ("replacement_deny", "expiry_edge", "cancel_pending"):
            output("OVERLAY_CONFIRM a 3 submit form")
        if scenario == "replacement_deny":
            output("OVERLAY_CONFIRM b 3 send form")
            output("OVERLAY_CONFIRM_CLEAR a")
            hear("yes or no")
            hear("Hey Pip, don't allow it!")
            hear("yes")
            client._lines.put("TASK_ERR denied")
            return
        elif scenario == "expiry_edge":
            now = 13.0
            hear("allow")
            output("OVERLAY_CONFIRM b 3 send form")
            now = 15.999
            hear("Hey Pip, go ahead!")
            hear("deny")
        elif scenario == "cancel_pending":
            hear("send the email")  # ignored while pending
            hear("cancel that")
            hear("allow")
            output("OVERLAY_CONFIRM late 3 stale")
            hear("read the heading")
            client._lines.put("TASK_ERR task cancelled")
            return
        elif scenario == "repeated_task":
            # Deliberately equal text/target, distinct work objects. Messages
            # arriving after TASK_OK will be read by the second run_command.
            hear("submit form")
            client._lines.put("TASK_OK")
            client.send_control(bridge._active, "APPROVE a")
            client.send_control(bridge._active, "CANCEL_TASK")
            return
        client._lines.put("TASK_OK")

    client._proc = SimpleNamespace(poll=lambda: None, stdin=stdin)
    read = client._lines.get
    last_work = None

    def next_line(timeout):
        # Inject speech when the worker starts reading, outside its write lock.
        nonlocal last_work
        if bridge._active is not last_work:
            first = last_work is None
            last_work = bridge._active
            if first:
                first_task()
            else:
                client._lines.put("TASK_OK")
        try:
            return read(block=False)
        except queue.Empty as exc:
            raise AssertionError("unexpected read past simulated task boundary") from exc

    # Never launch a worker, access desktop actions or play audio. Patch only
    # pip_confirm's clock, leaving the pipe timeout clock untouched.
    with (
        patch.object(bridge, "_ensure_worker"),
        patch.object(client._lines, "get", next_line),
        patch.object(voice._PersistentClient, "start", side_effect=AssertionError("unexpected client launch")),
        patch.object(voice, "try_handle_local_command", return_value=None),
        patch.object(voice.pc, "time", SimpleNamespace(monotonic=lambda: now)),
    ):
        if scenario == "inline_wake":
            hear("Find private notes")
            hear("Hey Pip, Find Report-Q4.pdf")
            bridge.handle_line("STATE awake")
        else:
            bridge.handle_line("STATE awake")
            if scenario == "spoken_controls":
                for text in ("approve id1", "DENY id1", "yes", "Hey Pip, allow!", "QUIT"):
                    hear(text)
                hear("read the heading")
            else:
                hear("submit form")
        while not bridge._cmd_queue.empty():
            work = bridge._cmd_queue.get_nowait()
            start = overlay.tell()
            bridge._execute_command(work)
            new_lines = overlay.getvalue()[start:].splitlines()
            done_for.extend([work.text] * new_lines.count("STATE awake done"))

    prompts = []
    lines = overlay.getvalue().splitlines()
    for line in lines:
        if line.startswith(("CONFIRM ", "CONFIRM_CLEAR ")):
            prompts.append(("+" if line.startswith("CONFIRM ") else "-") + line.split()[1])
    return {
        "stdin": stdin.getvalue().splitlines(),
        "prompts": prompts,
        "done_for": done_for,
        "awake": bridge.awake and not bridge.quit,
        "pending": bridge._confirm.has_pending,
    }


def _probe(scenario: str) -> tuple[bool, str, str]:
    return _check_intent(_exercise(scenario), {"scenario": scenario})


CHECKS = {"voice_intent": _check_intent}
PROBES = {f"intent_{name}": partial(_probe, name) for name in _EXPECTED}
