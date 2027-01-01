"""Windows profile and handoff tests. All I/O is local and the T3 boundary is faked."""

import io
from unittest.mock import Mock, patch

import pytest

import pip_report
import voice_to_brain as voice
from pip_profile import PipProfile, T3Settings, load_profile


def make_bridge(tmp_path, *, dry_run=True, profile=None, **kwargs):
    return voice.VoiceToBrain(
        client_exe=tmp_path / "fake",
        persistent=False,
        emit_overlay=True,
        dry_run=dry_run,
        profile=profile or PipProfile(name="nova", t3=T3Settings(project=tmp_path)),
        out=io.StringIO(),
        err=io.StringIO(),
        **kwargs,
    )


def hear(bridge, text):
    bridge.handle_line("STATE heard " + text)


def test_profile_defaults_env_override_and_local_aliases(tmp_path, monkeypatch):
    prefs = tmp_path / "prefs.toml"
    prefs.write_text(
        'name="Nova"\napp="brave"\ntts_backend="edge"\ntts_voice="test-voice"\n'
        '[aliases]\n"work browser"="firefox"\n[t3]\nproject="' + tmp_path.as_posix() + '"\n'
        'model="gpt-6.3-astra"\neffort="high"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PIP_PROFILE", str(prefs))
    profile = load_profile()
    assert profile.tts_voice == "test-voice"
    assert profile.t3.project == tmp_path
    assert profile.t3.cli_options() == {"provider": "codex", "model": "gpt-6.3-astra", "option": "reasoningEffort=high"}
    other = tmp_path / "other.toml"
    other.write_text("", encoding="utf-8")
    assert load_profile(other) == PipProfile()
    assert not voice.parse_switch_app("switch to work browser")
    bridge = make_bridge(tmp_path, profile=profile, app="code")
    hear(bridge, "hey pip click save")
    assert not bridge.awake
    hear(bridge, "Hey, Nova! Find Report-Q4.pdf")
    assert bridge._target.app == "code"
    assert "Find Report-Q4.pdf" in bridge.err.getvalue()
    hear(bridge, "switch to work browser")
    assert bridge._target.app == "firefox"
    hear(bridge, "Nova go to sleep")
    hear(bridge, "Hey Nova, go to sleep Nova")
    assert bridge.session_commands == 1
    bridge.finish()


@pytest.mark.parametrize(
    "config",
    [
        "auto_approve=true",
        'name=""',
        'app="chrome.exe"',
        'app="x & start y"',
        'tts_backend="unsupported"',
        '[aliases]\nwork="C:/program.exe"',
        '[t3]\nproject="." ',
        '[t3]\nmodel="--evil"',
        '[t3]\nsend_reports="yes"',
        '[t3]\nprovider="other"',
        '[t3]\neffort="wild"',
    ],
)
def test_invalid_config_fails_closed(tmp_path, config):
    path = tmp_path / "profile.toml"
    path.write_text(config, encoding="utf-8")
    with pytest.raises(ValueError):
        load_profile(path)


@pytest.mark.parametrize("interruption", ["cancel", "deny", "allow", "switch to brave", "sleep", "timeout", "client"])
def test_interruption_or_desktop_approval_never_sends_pending_payload(tmp_path, interruption):
    bridge = make_bridge(tmp_path, dry_run=False)
    with (
        patch.object(voice.time, "monotonic", return_value=10.0) as clock,
        patch.object(voice, "threading") as threads,
        patch.object(pip_report, "launch_t3_report_thread") as launch,
    ):
        hear(bridge, "Hey Nova, send to T3: private-canary")
        assert "private-canary" in bridge.out.getvalue()
        assert "private-canary" not in repr(bridge._events.snapshot())
        if interruption == "sleep":
            bridge.handle_line("STATE asleep")
            bridge.handle_line("STATE awake")
        elif interruption == "timeout":
            clock.return_value = 30.0
        elif interruption == "client":
            bridge._handle_client_control("OVERLAY_CONFIRM desktop 15 submit form")
        else:
            hear(bridge, interruption)
        hear(bridge, "confirm handoff")
        assert not bridge.session_commands
        threads.Thread.assert_not_called()
        launch.assert_not_called()
    bridge.finish()


def test_unconfigured_or_dry_run_never_submits_or_becomes_desktop_task(tmp_path):
    with patch.object(pip_report, "launch_t3_report_thread") as launch:
        for profile in (PipProfile(), PipProfile(t3=T3Settings(project=tmp_path))):
            bridge = make_bridge(tmp_path, profile=profile)
            hear(bridge, "Hey Pip, pass this to T three: Review the diff")
            hear(bridge, "confirm handoff")
            assert not bridge.session_commands
            bridge.finish()
        launch.assert_not_called()


def test_console_preview_is_private_and_only_the_exact_confirmation_can_send(tmp_path):
    out = io.StringIO()
    profile = PipProfile(t3=T3Settings(project=tmp_path))
    bridge = voice.VoiceToBrain(client_exe=tmp_path / "fake", profile=profile, out=out, dry_run=True)
    hear(bridge, "Hey Pip, ask T3: inspect private-canary")
    assert "inspect private-canary" in out.getvalue()
    assert "private-canary" not in repr(bridge._events.snapshot())
    hear(bridge, "allow")
    hear(bridge, "confirm handoff")
    assert "handoff confirmed" not in out.getvalue()
    bridge.finish()


def test_failures_and_superseded_sessions_do_not_claim_delivery(tmp_path):
    bridge = make_bridge(tmp_path, dry_run=False)
    bridge.handle_line("STATE awake")
    with patch.object(
        pip_report,
        "launch_t3_report_thread",
        side_effect=[{"reason": "cli_failed", "launched": False}, {"reason": "cli_accepted", "launched": True}],
    ):
        bridge._send_handoff("review", bridge._generation)
        bridge._send_handoff("review", bridge._generation - 1)
    assert "unconfirmed" in bridge.out.getvalue()
    assert "accepted" not in bridge.out.getvalue()
    bridge.finish()


def test_report_delivery_is_opt_in_and_queued_is_not_accepted(tmp_path):
    for enabled in (False, True):
        bridge = make_bridge(tmp_path, dry_run=False, profile=PipProfile(t3=T3Settings(send_reports=enabled)))
        with (
            patch.object(pip_report, "DEFAULT_REPORTS_ROOT", tmp_path),
            patch.object(
                pip_report,
                "launch_t3_report_thread",
                return_value={"reason": "queued_async" if enabled else "dry_run", "launched": False},
            ) as launch,
        ):
            hear(bridge, "hey pip report that: missed click")
        assert launch.call_args.kwargs["dry_run"] is not enabled
        assert launch.call_args.kwargs["title"] == "Pip bug report"
        assert ("Trying T3" in bridge.out.getvalue()) == enabled
        assert "accepted" not in bridge.out.getvalue()
        bridge.finish()


def test_profile_voice_and_explicit_app_reach_cli(tmp_path, monkeypatch):
    path = tmp_path / "settings.toml"
    path.write_text('app="brave"\ntts_backend="edge"\ntts_voice="custom"', encoding="utf-8")
    monkeypatch.delenv("PIP_TTS_BACKEND", raising=False)
    monkeypatch.delenv("FREEFALL_PIP_VOICE", raising=False)
    with patch.object(voice, "PipVoice", Mock()) as tts, patch.object(voice, "run_stream") as stream:
        voice.main(["--profile", str(path), "--app", "firefox"])
    assert tts.call_args.kwargs["backend"] == "edge"
    assert tts.call_args.kwargs["voice_id"] == "custom"
    assert stream.call_args.args[1].app == "firefox"


def test_profile_memory_wake_stays_local_then_defers_warmup_until_desktop(tmp_path):
    from pip_memory import MemorySettings

    profile = PipProfile(name="nova", memory=MemorySettings(True, tmp_path / "notes.json"))
    speaker = Mock()
    bridge = voice.VoiceToBrain(
        client_exe=tmp_path / "fake",
        voice=speaker,
        profile=profile,
        out=io.StringIO(),
        err=io.StringIO(),
        emit_overlay=True,
    )
    with (
        patch.object(bridge, "_ensure_worker") as worker,
        patch.object(bridge, "_handle_report") as report,
        patch.object(bridge, "_handle_handoff", return_value=False) as handoff,
    ):
        hear(bridge, "remember code name is wrong")
        assert not profile.memory.path.exists()
        hear(bridge, "Hey Nova, remember code name is orchid-canary")
        bridge.handle_line("STATE awake")
        hear(bridge, "recall code name")
        assert "BUBBLE orchid-canary" in bridge.out.getvalue()
        hear(bridge, "send to T3: remember code name is orchid-canary")
        hear(bridge, "report that: recall code name")
        bridge._handle_client_control("OVERLAY_CONFIRM q 30 send")
        hear(bridge, "remember code name is violet-canary")
        assert bridge._confirm.has_pending
        assert "violet-canary" not in profile.memory.path.read_text(encoding="utf-8")
        assert "canary" not in repr(bridge._events.snapshot()) + bridge.err.getvalue()
        assert not bridge.session_commands and bridge._cmd_queue.empty()
        for fn in (speaker.speak, worker, report, handoff):
            fn.assert_not_called()
        bridge._handle_client_control("OVERLAY_CONFIRM_CLEAR q")
        hear(bridge, "click refresh")
        assert bridge._cmd_queue.get_nowait().text is None
        assert bridge._cmd_queue.get_nowait().text == "click refresh"
        bridge.finish()


def test_disabled_memory_and_wrong_app_workflows_cannot_fall_back(tmp_path):
    path = tmp_path / "local.toml"
    path.write_text('[workflows.chrome]\n"page review"=["scroll down","scroll up"]', encoding="utf-8")
    profile = load_profile(path)
    bridge = make_bridge(tmp_path, profile=profile, app="code")
    hear(bridge, "Hey Pip, remember color is orange")
    assert "memory is disabled" in bridge.out.getvalue()
    hear(bridge, "run workflow page review")
    assert "No workflow" in bridge.out.getvalue()
    assert bridge.session_commands == 0
    bridge.finish()
    bridge = make_bridge(tmp_path, profile=profile)
    hear(bridge, "Hey Pip, run workflow page review")
    assert "persistent app binding" in bridge.out.getvalue()
    assert bridge.session_commands == 0
    bridge.finish()
