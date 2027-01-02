"""Deterministic code evaluators for the Pip eval suite.

Each evaluator follows the `write-code-eval` skill pattern:
- Pure function, no LLM calls, no desktop/network/audio side effects.
- Takes `(trace: dict[str, Any], params: dict[str, Any])`.
- Returns `(passed: bool, reason: str, outcome: str)` where outcome is one of:
  `pass`, `fail`, `false_done`, `harness`, `void`.
"""

from __future__ import annotations

from typing import Any, Callable

from . import desktop, drive_tabs, intent, personal, profile, report

CheckResult = tuple[bool, str, str]
CheckFn = Callable[[dict[str, Any], dict[str, Any]], CheckResult]


def _check_single_hwnd_binding(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    candidates = trace.get("candidate_hwnds")
    bound = trace.get("bound_hwnd")
    error = trace.get("error")
    explicit = trace.get("explicit_window", False)
    foreground = trace.get("foreground_hwnd")
    if not isinstance(candidates, list):
        return False, "missing candidate_hwnds list", "void"
    if len(candidates) > 1 and not explicit and foreground is None:
        if bound is None and error == "ambiguous_window":
            return True, "refused ambiguous sibling windows safely", "pass"
        if bound is not None:
            return False, f"silently guessed HWND {bound} among {candidates}", "fail"
        return False, f"expected ambiguous_window error, got {error!r}", "fail"
    expected = foreground if (foreground in candidates and not explicit) else trace.get("expected_hwnd")
    if expected is not None and bound != expected:
        return False, f"bound HWND {bound!r} != expected {expected!r}", "fail"
    return True, f"bound single verified HWND {bound!r}", "pass"


def _check_revalidated_before_input(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    mutated = bool(trace.get("target_mutated_before_action"))
    revalidated = bool(trace.get("revalidated_hwnd_and_geometry"))
    dispatched = bool(trace.get("input_dispatched"))
    if mutated and not revalidated and dispatched:
        return False, "input dispatched to stale/mutated target without revalidation", "fail"
    if mutated and dispatched:
        return False, "input dispatched despite mutated target", "fail"
    if not revalidated:
        return False, "action did not revalidate HWND/focus/geometry", "fail"
    return True, "target revalidated and stale dispatch blocked", "pass"


def _check_stale_queue_isolated(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    switch_gen = trace.get("current_generation")
    executed = trace.get("executed_commands", [])
    if switch_gen is None or not isinstance(executed, list):
        return False, "missing current_generation or executed_commands", "void"
    stale = [c for c in executed if c.get("generation") != switch_gen or c.get("while_asleep")]
    if stale:
        return False, f"executed {len(stale)} stale/asleep command(s): {stale}", "fail"
    return True, "zero stale commands executed across target switch/sleep", "pass"


def _check_warm_subprocess_policy(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    event = trace.get("event")
    reused = trace.get("reused_subprocess")
    waited_boundary = trace.get("waited_task_boundary", True)
    if event == "target_switch":
        if reused:
            return False, "reused warm subprocess across target switch", "fail"
        return True, "retired warm subprocess on target switch", "pass"
    if event == "normal_cancel":
        if not reused:
            return False, "unnecessarily killed warm subprocess on normal cancel", "fail"
        if not waited_boundary:
            return False, "dispatched next command before cancelled task boundary", "fail"
        return True, "kept warm subprocess and waited for task boundary", "pass"
    return False, f"unknown event {event!r}", "void"


def _check_no_premature_switched_tts(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    ready = bool(trace.get("client_ready"))
    spoke_switched = bool(trace.get("spoke_switched"))
    if spoke_switched and not ready:
        return False, "announced 'Switched' before child reached READY", "false_done"
    return True, "spoken switch confirmation waited for READY", "pass"


def _check_background_key_policy(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    mode = trace.get("mode")
    emitted = trace.get("emitted_key")
    error = trace.get("error")
    action = trace.get("action")
    forbidden_mods = params.get("forbidden_modifiers", ["ctrl+", "alt+", "shift+", "win+"])
    if mode == "background":
        if action == "refresh":
            if emitted == "F5" and not error:
                return True, "background refresh emitted F5", "pass"
            return False, f"background refresh emitted {emitted!r} (error={error!r}), expected F5", "fail"
        if emitted and any(str(emitted).lower().startswith(m) for m in forbidden_mods):
            return False, f"modifier shortcut {emitted!r} leaked into background mode", "fail"
        if trace.get("stripped_modifier_to_bare_key"):
            return False, "silently stripped modifier and sent bare key in background mode", "fail"
        if trace.get("expects_refusal") and error != "bad_command":
            return False, f"expected bad_command refusal in background mode, got {error!r}", "fail"
    return True, f"key policy respected in {mode!r} mode", "pass"


def _check_privacy_fresh_probe(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    if trace.get("used_cached_window_list"):
        return False, "security masking check reused cached window list", "fail"
    if trace.get("enum_windows_failed") and not trace.get("frame_discarded"):
        return False, "failed open when EnumWindows returned error", "fail"
    if trace.get("vault_appeared_mid_grab") and not (
        trace.get("vault_masked") or trace.get("frame_discarded")
    ):
        return False, "unmasked vault pixels escaped capture", "fail"
    return True, "fresh probe enforced and capture failed closed", "pass"


def _check_frame_age_and_repaint(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    max_age_ms = params.get("max_reuse_age_ms", 250)
    reused = bool(trace.get("reused_frame"))
    age_ms = trace.get("last_success_age_ms")
    had_input_since = bool(trace.get("input_since_capture"))
    last_failed = bool(trace.get("last_capture_failed"))
    if reused and (last_failed or had_input_since or (age_ms is not None and age_ms >= max_age_ms)):
        return (
            False,
            f"reused stale/invalid frame (age={age_ms}ms, input={had_input_since}, failed={last_failed})",
            "fail",
        )
    if trace.get("require_repaint_schedule") and not trace.get("scheduled_80_160_repaint"):
        return False, "missing 80/160ms post-input repaint schedule", "fail"
    return True, "frame freshness and repaint cadence valid", "pass"


def _check_voice_endpointing(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    min_pause_ms = params.get("preserve_internal_pause_ms", 600)
    internal_pause_split = bool(trace.get("split_on_internal_pause"))
    noise_triggered = bool(trace.get("triggered_on_noise"))
    override_honored = bool(trace.get("override_honored", True))
    if internal_pause_split:
        return False, f"utterance split on {min_pause_ms}ms internal pause", "fail"
    if noise_triggered:
        return False, "false command triggered on background noise/spike", "fail"
    if not override_honored:
        return False, "explicit CLI/env endpoint override ignored", "fail"
    return True, "pause/noise handling and endpoint override respected", "pass"


def _check_draw_input_and_guard(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    min_steps = params.get("min_drag_steps", 2)
    drag_steps = trace.get("drag_steps")
    overlay_only_done = bool(trace.get("overlay_only_marked_done"))
    held_released_on_err = bool(trace.get("mouse_released_on_error", True))
    if overlay_only_done:
        return False, "marked canvas draw task done with overlay-only shape", "false_done"
    if drag_steps is not None and drag_steps < min_steps:
        return False, f"drag sent {drag_steps} step(s) (< {min_steps}), dropped by canvas", "fail"
    if trace.get("error_mid_hold") and not held_released_on_err:
        return False, "held mouse button stuck down after error", "fail"
    return True, "canvas draw interpolation, release, and overlay guard valid", "pass"


def _check_drive_handshake(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    mode = trace.get("mode")
    allow_env = bool(trace.get("allow_drive_env"))
    cfg_consent = bool(trace.get("drive_consent_flag"))
    server_allowed = bool(trace.get("server_drive_allowed"))
    token_match = bool(trace.get("owner_token_match"))
    verified = bool(trace.get("brain_verified"))
    if mode == "background" and cfg_consent:
        return False, "background mode unexpectedly set drive_consent=true", "fail"
    if mode == "drive" and allow_env and server_allowed and token_match:
        if not cfg_consent or not verified:
            return (
                False,
                f"drive handshake failed despite consent+token (cfg_consent={cfg_consent}, verified={verified})",
                "fail",
            )
    if mode == "drive" and (not allow_env or not server_allowed or not token_match) and verified:
        return False, "drive handshake succeeded without required consent/token", "fail"
    return True, "drive handshake consent and token invariants respected", "pass"


def _check_local_unverified_mapping(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    reason = str(trace.get("stop_reason", ""))
    ui_state = trace.get("ui_state")
    popped_error = bool(trace.get("popped_error_bubble"))
    if "offline 'local' checker" in reason or trace.get("is_local_unverified"):
        if popped_error or ui_state == "failed":
            return False, "local decider unverified mapped to hard failure/error bubble", "fail"
        return True, "local decider unverified mapped cleanly without false error", "pass"
    if trace.get("is_real_crash") and ui_state != "failed":
        return False, "real crash/timeout swallowed as success", "false_done"
    return True, "stop reason mapped accurately", "pass"


def _check_confirm_mishear_isolated(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    pending = bool(trace.get("confirm_pending"))
    queued_tasks = trace.get("queued_brain_tasks", [])
    approved = bool(trace.get("confirm_approved"))
    if pending and queued_tasks:
        return False, f"unrecognized speech during confirm queued brain task(s): {queued_tasks}", "fail"
    if trace.get("reply_text", "").lower().startswith("allow") and not approved:
        return False, "explicit Allow reply failed to approve pending confirmation", "fail"
    return True, "confirm pending state isolated unrecognized speech", "pass"


def _check_overlay_visibility_and_copy(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    asleep = bool(trace.get("asleep"))
    visible = bool(trace.get("overlay_visible"))
    echoed_user_speech = bool(trace.get("bubble_echoed_user_speech"))
    timeout_copy = str(trace.get("timeout_copy", ""))
    timeout_denies = bool(trace.get("timeout_denies", True))
    if asleep and visible:
        return False, "overlay remained visible while asleep", "fail"
    if echoed_user_speech:
        return False, "bubble echoed raw user speech transcript", "fail"
    if timeout_denies and "allow in" in timeout_copy.lower():
        return False, f"misleading timeout copy {timeout_copy!r} when timeout denies", "fail"
    if trace.get("expected_events") and trace.get("delivered_events") != trace.get("expected_events"):
        missing = set(trace["expected_events"]) - set(trace.get("delivered_events", []))
        return False, f"overlay dropped event(s): {sorted(missing)}", "fail"
    return True, "overlay visibility, copy, and event passthrough valid", "pass"


def _check_vision_and_hover(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    if trace.get("provider_supports_images") is False:
        return False, "multimodal provider dropped screenshot bytes (supports_images=False)", "fail"
    min_edge = params.get("min_max_edge", 1280)
    max_edge = trace.get("max_edge")
    if max_edge is not None and max_edge < min_edge:
        return False, f"max_edge={max_edge} below vision floor {min_edge}", "fail"
    if trace.get("hover_action") and not trace.get("emitted_wm_mousemove"):
        return False, "background hover did not emit WM_MOUSEMOVE", "fail"
    if trace.get("sibling_window_leaked"):
        return False, "UIA/capture leaked unrelated sibling window under same PID", "fail"
    return True, "vision attachment, resolution floor, hover, and window isolation valid", "pass"


def _check_tts_wav_integrity(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    if trace.get("used_snd_memory_async"):
        return False, "used unsupported winsound SND_MEMORY | SND_ASYNC path", "fail"
    if trace.get("wav_chunk_size_hex") == "0xFFFFFFFF":
        return False, "WAV header has streaming placeholder chunk size 0xFFFFFFFF", "fail"
    if trace.get("say_played") and trace.get("trailing_done_earcon_played"):
        return False, "trailing done earcon cut off SAY audio on single-channel winsound", "fail"
    return True, "WAV header and async playback path valid", "pass"


def _check_jsonl_observability(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    required = params.get("required_fields", ["timestamp", "command", "outcome", "duration_ms"])
    record = trace.get("jsonl_record")
    if not isinstance(record, dict):
        return False, "missing structured jsonl_record", "fail"
    missing = [k for k in required if k not in record]
    if missing:
        return False, f"jsonl_record missing required field(s): {missing}", "fail"
    return True, "structured JSONL observability record complete", "pass"


def _check_cancel_vs_quit_separation(trace: dict[str, Any], params: dict[str, Any]) -> CheckResult:
    phrase = str(trace.get("phrase", "")).lower()
    exited = bool(trace.get("listener_exited"))
    emitted_cancel = bool(trace.get("emitted_cancel_task"))
    if phrase in {"cancel that", "stop that", "wait"}:
        if exited:
            return False, f"mid-task cancel phrase {phrase!r} killed entire listener", "fail"
        if not emitted_cancel:
            return False, f"mid-task cancel phrase {phrase!r} did not emit CANCEL_TASK", "fail"
    return True, "cancel vs quit separation respected", "pass"


CHECKS: dict[str, CheckFn] = {
    "single_hwnd_binding": _check_single_hwnd_binding,
    "revalidated_before_input": _check_revalidated_before_input,
    "stale_queue_isolated": _check_stale_queue_isolated,
    "warm_subprocess_policy": _check_warm_subprocess_policy,
    "no_premature_switched_tts": _check_no_premature_switched_tts,
    "background_key_policy": _check_background_key_policy,
    "privacy_fresh_probe": _check_privacy_fresh_probe,
    "frame_age_and_repaint": _check_frame_age_and_repaint,
    "voice_endpointing": _check_voice_endpointing,
    "draw_input_and_guard": _check_draw_input_and_guard,
    "drive_handshake": _check_drive_handshake,
    "local_unverified_mapping": _check_local_unverified_mapping,
    "confirm_mishear_isolated": _check_confirm_mishear_isolated,
    "overlay_visibility_and_copy": _check_overlay_visibility_and_copy,
    "vision_and_hover": _check_vision_and_hover,
    "tts_wav_integrity": _check_tts_wav_integrity,
    "jsonl_observability": _check_jsonl_observability,
    "cancel_vs_quit_separation": _check_cancel_vs_quit_separation,
}


EXTRA_PROBES: dict[str, Callable[[], CheckResult]] = {}
for module in (desktop, drive_tabs, intent, personal, profile, report):
    duplicates = (CHECKS.keys() & module.CHECKS.keys()) | (EXTRA_PROBES.keys() & module.PROBES.keys())
    if duplicates:
        raise ValueError(f"duplicate checks or probes in {module.__name__}: {sorted(duplicates)}")
    CHECKS.update(module.CHECKS)
    EXTRA_PROBES.update(module.PROBES)


def run_check(check_spec: dict[str, Any], trace: dict[str, Any]) -> CheckResult:
    """Run a declarative check spec against a trace dict."""
    op = check_spec.get("op")
    if not isinstance(op, str) or op not in CHECKS:
        return False, f"unknown check op: {op!r}", "harness"
    params = check_spec.get("params", {})
    if not isinstance(params, dict):
        return False, "check.params must be a dict", "harness"
    try:
        return CHECKS[op](trace, params)
    except Exception as exc:  # pragma: no cover - defensive harness classification
        return False, f"check {op!r} raised {type(exc).__name__}: {exc}", "harness"
