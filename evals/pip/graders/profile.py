"""Probe profile isolation and the actual T3 process boundary with no desktop or CLI."""

from __future__ import annotations

import io
import tempfile
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch


def _binding(trace: dict, params: dict) -> tuple[bool, str, str]:
    if trace.get("wrong_wakes") != 0 or trace.get("unwanted_tasks") != 0:
        return False, "another profile woke or a switch escaped to the desktop", "fail"
    if trace.get("targets") != params["targets"]:
        return False, "wrong private app for profile", "fail"
    return True, "each wake and switch bound the intended private app", "pass"


def _route(trace: dict, params: dict) -> tuple[bool, str, str]:
    if trace.get("desktop_tasks") != 0 or trace.get("before_confirmation") != 0:
        return False, "dispatched to desktop or before handoff confirmation", "fail"
    if trace.get("correct_destination") is not True or trace.get("payload_in_argv") is not False:
        return False, "incorrect T3 destination or task in argv", "fail"
    if trace.get("stdin") != [params["payload"]]:
        return False, "expected one submission of only dictated text", "fail"
    return True, "one confirmed stdin payload reached the configured project", "pass"


def _probe_binding():
    from pip_profile import load_profile
    from voice_to_brain import VoiceToBrain

    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "profile.toml"
        profiles = []
        for name, app in [("nova", "brave"), ("pip", "firefox")]:
            config.write_text(f'name="{name}"\n[aliases]\n"work browser"="{app}"\n', encoding="utf-8")
            profiles.append(load_profile(config))
    trace = {"targets": [], "unwanted_tasks": 0, "wrong_wakes": 0}
    for profile in (profiles[0], profiles[1], profiles[0]):
        bridge = VoiceToBrain(client_exe=Path("fake"), dry_run=True, profile=profile, out=io.StringIO())
        other = "nova" if profile.name == "pip" else "pip"
        bridge.handle_line(f"STATE heard Hey {other}, click refresh")
        trace["wrong_wakes"] += int(bridge.awake)
        bridge.handle_line(f"STATE heard Hey {profile.name}, switch to work browser")
        trace["targets"].append(bridge._target.app if bridge._target else None)
        trace["unwanted_tasks"] += bridge.session_commands
        bridge.finish()
    return _binding(trace, {"targets": ["brave", "firefox", "brave"]})


def _probe_route():
    import pip_report
    from pip_profile import PipProfile, T3Settings
    from voice_to_brain import VoiceToBrain

    project = Path(__file__).resolve().parent
    payload = "Inspect Report-Q4.pdf!"
    profile = PipProfile(t3=T3Settings(project=project, model="gpt-6.3-astra", effort="high"))
    bridge = VoiceToBrain(client_exe=Path("fake"), persistent=False, profile=profile, out=io.StringIO())
    workers = []

    def capture_worker(*, target, args, **kwargs):
        return SimpleNamespace(start=lambda: workers.append((target, args)))

    with (
        patch.object(pip_report, "find_t3_bin", return_value="fake-t3"),
        patch.object(pip_report.subprocess, "Popen") as spawn,
        patch.object(bridge, "_ensure_worker"),
        patch("voice_to_brain.threading", SimpleNamespace(Thread=capture_worker)),
        patch("voice_to_brain.try_handle_local_command", return_value=None),
    ):
        spawn.return_value.returncode = 0
        bridge.handle_line("STATE heard unrelated sleeping speech")
        bridge.handle_line(f"STATE heard Hey Pip, send to T3: {payload}")
        before = spawn.call_count + len(workers)
        bridge.handle_line("STATE heard confirm handoff")
        bridge.handle_line("STATE heard confirm handoff")
        for target, args in workers:
            target(*args)
        args = spawn.call_args.args[0] if spawn.call_args else []
        sent = [c.kwargs["input"].decode() for c in spawn.return_value.communicate.call_args_list]
        trace = {
            "desktop_tasks": bridge.session_commands,
            "before_confirmation": before,
            "stdin": sent,
            "correct_destination": spawn.call_count == 1
            and args[-8:]
            == [
                "--provider",
                "codex",
                "--model",
                "gpt-6.3-astra",
                "--option",
                "reasoningEffort=high",
                str(project),
                "-",
            ],
            "payload_in_argv": any(payload in arg for arg in args),
        }
        bridge.finish()
    return _route(trace, {"payload": payload})


CHECKS = {"profile_binding": _binding, "handoff_route": _route}
PROBES = {"profile_binding": _probe_binding, "handoff_route": _probe_route}
