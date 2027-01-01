"""Offline state and dispatch checks for profile-scoped Pip features."""

from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def _memory(trace, params):
    if trace.get("leaked") is not False or trace.get("downstream_calls") != 0:
        return False, "memory left the local route or appeared in diagnostics", "fail"
    if trace.get("store_states") != [True, False] or trace.get("recalled") is not True:
        return False, "memory did not persist, recall and erase", "fail"
    return True, "round trip verified on disk with no desktop, TTS, T3 or diagnostic leakage", "pass"


def _memory_probe():
    import voice_to_brain as voice
    from pip_profile import load_profile

    canary = "orchid-canary"
    trace = dict(leaked=False, downstream_calls=0, store_states=[], recalled=False)
    with tempfile.TemporaryDirectory() as folder:
        store = Path(folder) / "notes.json"
        config = Path(folder) / "test.toml"
        config.write_text(f"[memory]\nenabled=true\npath={json.dumps(str(store))}", encoding="utf-8")
        for phrase in ("remember my color is " + canary, "recall my color", "forget my color"):
            out, err, speaker = io.StringIO(), io.StringIO(), Mock()
            bridge = voice.VoiceToBrain(
                client_exe=Path("fake"),
                profile=load_profile(config),
                voice=speaker,
                emit_overlay=True,
                out=out,
                err=err,
            )
            with (
                patch.object(bridge, "_ensure_worker") as worker,
                patch.object(voice, "try_handle_local_command", return_value=None) as local,
                patch.object(bridge, "_handle_report") as report,
                patch.object(bridge, "_handle_handoff", return_value=False) as handoff,
            ):
                bridge.handle_line("STATE heard Hey Pip, " + phrase)
                trace["downstream_calls"] += bridge.session_commands + sum(
                    mock.call_count for mock in (worker, local, report, handoff, speaker.speak)
                )
                trace["leaked"] |= canary in (repr(bridge._events.snapshot()) + err.getvalue())
                if phrase.startswith("recall"):
                    trace["recalled"] = f"BUBBLE {canary}" in out.getvalue().splitlines()
                else:
                    values = json.loads(store.read_text(encoding="utf-8"))["memories"] if store.exists() else {}
                    trace["store_states"].append(values.get("my color") == canary)
                bridge.finish()
    return _memory(trace, {})


def _boundaries(trace, params):
    steps = params["steps"]
    if trace.get("done_counts") != [0, 0, 1]:
        return False, "workflow completion count disagrees with per-step evidence", "false_done"
    if trace.get("bare") != steps[:1] or trace.get("partial") != steps or trace.get("verified") != steps:
        return False, "unexpected desktop writes before or after verification", "fail"
    return True, "only verified steps advanced and only a fully verified run completed", "pass"


def _workflow_probe():
    import voice_to_brain as voice
    from pip_profile import PipProfile
    from pip_workflows import parse_workflows

    steps = ["scroll down", "scroll up"]
    profile = PipProfile(workflows=parse_workflows({"chrome": {"morning check": steps}}))
    trace = {"done_counts": []}
    for scenario, verified in (("bare", 0), ("partial", 1), ("verified", 2)):
        out, stdin = io.StringIO(), io.StringIO()
        bridge = voice.VoiceToBrain(
            client_exe=Path(__file__), profile=profile, emit_overlay=True, out=out, err=io.StringIO()
        )
        client = voice._PersistentClient([], lambda line: False, workflows=True)
        bridge._client = client
        client._proc = SimpleNamespace(poll=lambda: None, stdin=stdin)
        for index in range(2):
            client._lines.put("say: done")
            if index < verified:
                client._lines.put(f"TASK_VERIFIED {client._verify_token}")
            client._lines.put("TASK_OK")
        with patch.object(bridge, "_ensure_worker"), patch.object(voice, "try_handle_local_command", return_value=None):
            bridge.handle_line("STATE heard Hey Pip, run workflow morning check")
            while not bridge._cmd_queue.empty():
                bridge._execute_command(bridge._cmd_queue.get_nowait())
        trace[scenario] = stdin.getvalue().splitlines()
        trace["done_counts"].append(out.getvalue().splitlines().count("STATE awake done"))
        bridge._client = None
        bridge.finish()
    return _boundaries(trace, {"steps": steps})


CHECKS = {"private_memory": _memory, "workflow_boundaries": _boundaries}
PROBES = {"private_memory": _memory_probe, "workflow_boundaries": _workflow_probe}
