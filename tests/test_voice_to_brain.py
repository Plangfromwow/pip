"""Bridge races using in-memory client pipes. No Windows, audio or model calls."""

import io
import queue
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import voice_to_brain as vtb


class FakeProcess:
    def __init__(self, cmd):
        self.cmd = cmd
        self.writes = queue.Queue()
        self.lines = queue.Queue()
        self.stdin = self
        self.stdout = iter(self.lines.get, None)
        self.returncode = None
        self.exited = threading.Event()
        self.communicating = threading.Event()
        self.output = ""

    def write(self, data):
        self.writes.put(data.rstrip())

    def flush(self):
        pass

    def close(self):
        self.terminate()

    def terminate(self):
        self.returncode = -1
        self.lines.put(None)
        self.exited.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        assert self.exited.wait(timeout)
        return self.returncode

    def communicate(self):
        self.communicating.set()
        self.wait(4)
        return self.output, None

    def emit(self, *lines):
        for line in lines:
            self.lines.put(line + "\n")

    def sent(self):
        return self.writes.get(timeout=2)


class VoiceBridgeTests(unittest.TestCase):
    def setUp(self):
        self.children = queue.Queue()
        self.spawn = self.enterContext(patch.object(vtb.subprocess, "Popen", side_effect=self.start))
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.voice = Mock()

    def start(self, cmd, **kwargs):
        proc = FakeProcess(cmd)
        self.children.put(proc)
        return proc

    def bridge(self, **kwargs):
        bridge = vtb.VoiceToBrain(
            client_exe=Path(__file__),
            emit_overlay=True,
            out=self.out,
            err=self.err,
            voice=self.voice,
            show_tokens=True,
            **kwargs,
        )
        self.addCleanup(bridge.finish)
        bridge.handle_line("STATE awake")
        return bridge

    def child(self, app="chrome"):
        proc = self.children.get(timeout=2)
        self.assertEqual(proc.cmd[proc.cmd.index("--private") + 1], app)
        return proc

    def drain(self, bridge):
        done = threading.Event()

        def join():
            bridge._cmd_queue.join()
            done.set()

        threading.Thread(target=join, daemon=True).start()
        self.assertTrue(done.wait(2), "command worker did not drain")

    def running(self, **kwargs):
        bridge = self.bridge(**kwargs)
        child = self.child()
        child.emit("READY")
        bridge.handle_line("STATE heard first task")
        self.assertEqual(child.sent(), "first task")
        bridge.handle_line("STATE heard second task")
        return bridge, child

    @patch.object(vtb, "open_app_windows", return_value=[
        ("chrome", "Mail"), ("brave", "OpenRouter | Credits"), ("notepad", "Notes"),
    ])
    def test_auto_app_routes_before_capture_and_keeps_followups(self, windows):
        bridge = self.bridge(auto_app=True)
        bridge.handle_line("STATE heard All right.")
        self.spawn.assert_not_called()
        bridge.handle_line("STATE heard Can you click on the open router tab?")
        proc = self.child("brave")
        proc.emit("READY")
        self.assertIn("open router", proc.sent())
        proc.emit("OVERLAY_CLICK 566 219 Pressing", "TASK_OK")
        self.drain(bridge)
        self.assertIn("CLICK 566 219 Pressing", self.out.getvalue())
        bridge.handle_line("STATE heard Refresh this")
        self.assertEqual(proc.sent(), "Refresh this")
        proc.emit("TASK_OK")
        self.drain(bridge)
        bridge.handle_line("STATE heard In Notepad, find lunch")
        self.assertEqual(proc.sent(), "QUIT")
        notes = self.child("notepad")
        notes.emit("READY")
        self.assertIn("lunch", notes.sent())
        notes.emit("TASK_OK")
        self.drain(bridge)

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News"), ("firefox", "Mail")])
    def test_auto_app_ambiguous_and_unavailable_targets_do_not_capture(self, windows):
        bridge = self.bridge(auto_app=True)
        bridge.handle_line("STATE heard click the open router tab")
        bridge.handle_line("STATE heard search in Notepad")
        self.spawn.assert_not_called()
        self.assertIn("Which open app", self.out.getvalue())

    @patch.object(vtb, "open_app_windows", return_value=[
        ("brave", "Mail"), ("brave", "OpenRouter | Credits"), ("brave", "News"),
    ])
    def test_pinned_app_uses_spoken_title_before_first_capture(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        self.spawn.assert_not_called()
        bridge.handle_line("STATE heard Can you click on the open router tab?")
        child = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "openrouter")
        child.emit("READY")
        self.assertIn("open router", child.sent())
        child.emit("TASK_OK")
        self.drain(bridge)

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "Mail"), ("brave", "News")])
    def test_multiple_windows_resume_only_the_unsent_command_once(self, windows):
        bridge = self.bridge(app="brave", auto_app=True)
        bridge.handle_line("STATE heard refresh this")
        child = self.child("brave")
        child.emit('error: multiple visible windows of "brave" match; specify --window TITLE')
        child.terminate()
        self.drain(bridge)
        self.assertIn("Which brave window", self.out.getvalue())
        bridge.handle_line("STATE heard use the Mail window")
        mail = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "mail")
        mail.emit("READY")
        self.assertEqual(mail.sent(), "refresh this")
        mail.emit("TASK_OK")
        self.drain(bridge)
        self.assertTrue(mail.writes.empty())
        self.assertEqual(bridge.session_commands, 1)
        bridge.handle_line("STATE heard scroll down")
        self.assertEqual(mail.sent(), "scroll down")
        mail.emit("TASK_OK")
        self.drain(bridge)
        self.assertNotIn("No active binding", self.err.getvalue())

    @patch.object(vtb, "open_app_windows", return_value=[
        ("brave", "Google AI Studio - Brave"), ("brave", "News - Brave"),
    ])
    def test_initial_question_routes_visible_title_hint_before_capture(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        self.spawn.assert_not_called()
        bridge.handle_line("STATE heard Do you see the Google AI studio?")
        child = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "googleaistudio")
        child.emit("READY")
        self.assertEqual(child.sent(), "Do you see the Google AI studio?")
        child.emit("TASK_OK")
        self.drain(bridge)

    @patch.object(vtb, "open_app_windows", return_value=[
        ("brave", "Google AI Studio - Brave"), ("brave", "News - Brave"),
    ])
    def test_natural_title_clarifications_stay_local_and_reject_mistranscriptions(self, windows):
        bridge = self.bridge(app="brave", auto_app=True)
        bridge.handle_line("STATE heard refresh this")
        first = self.child("brave")
        self.assertNotIn("PIP_WINDOW_HINT", self.spawn.call_args.kwargs["env"])
        first.emit('error: multiple visible windows of "brave" match; bring one to the foreground or specify --window TITLE')
        first.terminate()
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)

        # Mistranscribed clarifications stay local: no fuzzy bind, no unhinted Brave retry.
        bridge.handle_line("STATE heard That's his Google AI studio.")
        bridge.handle_line("STATE heard Use the Kuva.ai studio.")
        self.assertEqual(self.spawn.call_count, 1)
        self.assertTrue(bridge._needs_window)

        # Natural title clarification passes PIP_WINDOW_HINT to native validation and stays local.
        bridge.handle_line("STATE heard The title would say Google AI Studio.")
        selected = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "googleaistudio")
        selected.emit("READY")
        self.assertEqual(selected.sent(), "refresh this")
        selected.emit("TASK_OK")
        self.drain(bridge)
        self.assertTrue(selected.writes.empty())

        # Another selection must never replay work that reached a client.
        bridge.handle_line("STATE heard The Brave window has a title, says AI Studio.")
        self.assertEqual(selected.sent(), "QUIT")
        selected2 = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "aistudio")
        selected2.emit("READY")
        self.drain(bridge)
        self.assertTrue(selected2.writes.empty())

        # Repeating a real command uses the bound window directly.
        bridge.handle_line("STATE heard scroll down")
        self.assertEqual(selected2.sent(), "scroll down")
        selected2.emit("TASK_OK")
        self.drain(bridge)

    @patch.object(vtb, "open_app_windows", return_value=[
        ("brave", "Google AI Studio - Chat 1 - Brave"), ("brave", "Google AI Studio - Chat 2 - Brave"),
    ])
    def test_ambiguous_clarification_relies_on_native_uniqueness_and_allows_foreground_retry(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        bridge.handle_line("STATE heard refresh this")
        first = self.child("brave")
        first.emit('error: multiple visible windows of "brave" match; bring one to the foreground or specify --window TITLE')
        first.terminate()
        self.drain(bridge)

        # Clarification matching two titles still defers uniqueness check to native client.
        bridge.handle_line("STATE heard The title would say Google AI Studio.")
        ambig = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "googleaistudio")
        ambig.emit('error: multiple visible windows of "brave" match; bring one to the foreground or specify --window TITLE')
        ambig.terminate()
        self.drain(bridge)
        self.assertTrue(bridge._needs_window)
        self.assertNotIn("Window selected", self.out.getvalue())

        # Bringing a window forward and repeating a command preserves foreground retry semantics.
        bridge.handle_line("STATE heard refresh this")
        fg = self.child("brave")
        self.assertNotIn("PIP_WINDOW_HINT", self.spawn.call_args.kwargs["env"])
        fg.emit("READY")
        self.assertEqual(fg.sent(), "refresh this")
        fg.emit("TASK_OK")
        self.drain(bridge)

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News"), ("brave", "Mail")])
    def test_bare_inactive_tab_reply_is_scoped_and_preserves_pending_task(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        bridge.handle_line("STATE heard scroll down")
        first = self.child("brave")
        first.emit("error: multiple visible windows of brave match")
        first.terminate()
        self.drain(bridge)
        for reply, key in [("AI Studio", "aistudio"), ("the image generator one", "imagegenerator")]:
            bridge.handle_line(f"STATE heard {reply}")
            child = self.child("brave")
            self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], f"tab:{key}")
            self.assertTrue(child.writes.empty())
            if key == "aistudio":
                child.emit("error: multiple visible windows or browser tabs match the spoken hint")
                child.terminate()
                self.drain(bridge)
        child.emit("READY")
        self.assertEqual(child.sent(), "scroll down")
        child.emit("TASK_OK")
        self.drain(bridge)
        bridge.handle_line("STATE heard now click Run")
        self.assertEqual(child.sent(), "now click Run")
        child.emit("TASK_OK")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 3)

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News")])
    def test_unknown_window_then_inactive_tab_is_a_local_selection_only(self, windows):
        bridge = self.bridge(app="brave", auto_app=True)
        bridge.handle_line("STATE heard use the Missing window")
        self.spawn.assert_not_called()
        bridge.handle_line("STATE heard click the AI Studio tab")
        child = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "tab:aistudio")
        child.emit("READY")
        self.drain(bridge)
        self.assertTrue(child.writes.empty())
        self.assertIn("Window selected", self.out.getvalue())

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News"), ("brave", "Mail")])
    def test_failure_after_dispatch_never_replays_action_after_clarification(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        bridge.handle_line("STATE heard click Run")
        child = self.child("brave")
        child.emit("READY")
        self.assertEqual(child.sent(), "click Run")
        child.emit("TASK_ERR capture failed: multiple visible windows of brave match")
        self.drain(bridge)
        self.assertTrue(bridge._needs_window)
        bridge.handle_line("STATE heard Mail")
        mail = self.child("brave")
        mail.emit("READY")
        self.drain(bridge)
        self.assertTrue(mail.writes.empty())

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News")])
    def test_unverified_tab_cannot_fall_back_and_cancel_discards_action(self, windows):
        bridge = self.bridge(app="brave", auto_app=True)
        bridge.handle_line("STATE heard scroll down in AI Studio")
        first = self.child("brave")
        self.assertEqual(self.spawn.call_args.kwargs["env"]["PIP_WINDOW_HINT"], "tab:aistudio")
        first.emit("error: no matching spoken window with a verified browser tab")
        first.terminate()
        self.drain(bridge)
        bridge.handle_line("STATE heard use the Missing window")
        self.assertIsNone(bridge._target)
        bridge.handle_line("STATE heard cancel")
        bridge.handle_line("STATE heard use the News window")
        child = self.child("brave")
        child.emit("READY")
        self.drain(bridge)
        self.assertTrue(child.writes.empty())

    @patch.object(vtb, "open_app_windows", return_value=[("brave", "News"), ("brave", "Mail")])
    def test_clarification_after_expiry_selects_without_resuming(self, windows):
        bridge = self.bridge(app="brave", auto_window=True)
        bridge.handle_line("STATE heard refresh this")
        child = self.child("brave")
        child.emit("error: multiple visible windows of brave match")
        child.terminate()
        self.drain(bridge)
        with patch.object(vtb.time, "monotonic", return_value=bridge._unsent.expires + 1):
            bridge.handle_line("STATE heard Mail")
        mail = self.child("brave")
        mail.emit("READY")
        self.drain(bridge)
        self.assertTrue(mail.writes.empty())

    def test_fullscreen_drive_switches_on_same_client_and_spoken_stop_interrupts(self):
        bridge = self.bridge(app="auto", mode="drive")
        proc = self.children.get(timeout=2)
        proc.emit("READY")
        for command in ("Switch to Notepad", "Switch back to Brave"):
            bridge.handle_line("STATE heard " + command)
            self.assertEqual(proc.sent().lower(), command.lower())
            proc.emit("TASK_OK")
            self.drain(bridge)
        bridge.handle_line("STATE heard draw a house")
        self.assertEqual(proc.sent(), "draw a house")
        bridge.handle_line("STATE heard oof")
        bridge.handle_line("STATE heard stop")
        self.assertEqual(proc.sent(), "CANCEL_TASK")
        proc.emit("TASK_ERR task cancelled")
        self.drain(bridge)
        self.assertTrue(bridge.awake)
        self.assertIn("STATE awake cancelled", self.out.getvalue())
        self.assertNotIn("queued behind", self.out.getvalue())

    def test_switch_drops_queue_and_late_output_across_same_app_reselection(self):
        bridge, old = self.running()
        stale = bridge._client._on_output
        bridge.handle_line("STATE heard switch to code")
        self.assertEqual(old.sent(), "QUIT")
        code = self.child("code")
        self.assertNotIn("--display", code.cmd)
        code.emit("READY")
        bridge.handle_line("STATE heard next task")
        self.assertEqual(code.sent(), "next task")
        stale("OVERLAY_SAY stale")
        stale("OVERLAY_MONITOR -10 0 10 20")
        stale("OVERLAY_CONFIRM old 60 stale")
        self.assertFalse(bridge._confirm.has_pending)
        self.assertNotIn("stale", self.out.getvalue())
        self.assertNotIn("MONITOR", self.out.getvalue())
        with patch("pip_win_actions.get_foreground_process_name", return_value="code"):
            bridge.handle_line("STATE heard follow active window")
        self.assertEqual(code.sent(), "QUIT")
        new = self.child("code")
        new.emit("READY")
        self.drain(bridge)
        self.assertTrue(new.writes.empty())

    def test_sleep_rewake_quit_and_eof_never_drain_old_tasks_into_new_session(self):
        bridge, old = self.running()
        bridge.handle_line("STATE asleep")
        self.assertEqual(old.sent(), "QUIT")
        bridge.handle_line("STATE heard hey pip fresh task")
        new = self.child()
        new.emit("READY")
        self.assertEqual(new.sent(), "fresh task")
        self.assertEqual(bridge.session_commands, 1)
        self.assertEqual(bridge.session_tokens, 0)
        bridge.handle_line("STATE heard queued task")
        bridge.handle_line("QUIT")
        bridge.handle_line("STATE awake")
        self.assertEqual(new.sent(), "QUIT")
        self.drain(bridge)
        self.assertFalse(bridge.awake)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertTrue(self.out.getvalue().endswith("QUIT\n"))

    def test_eof_while_warming_discards_commands(self):
        bridge = self.bridge()
        proc = self.child()
        bridge.handle_line("STATE heard old task")
        bridge.finish()
        self.assertEqual(proc.sent(), "QUIT")
        self.assertFalse(bridge.awake)

    def test_cancel_pending_confirmation_reuses_warm_client_after_task_boundary(self):
        bridge, proc = self.running()
        stale = bridge._client._on_output
        pending = threading.Event()
        self.voice.play_earcon.side_effect = lambda sound: pending.set() if sound == "confirm" else None
        proc.emit("OVERLAY_CONFIRM id1 60 press enter")
        self.assertTrue(pending.wait(2))
        bridge.handle_line("STATE heard cancel")
        self.assertEqual(proc.sent(), "CANCEL_TASK")
        self.assertIn("CONFIRM_CLEAR id1", self.out.getvalue())
        bridge.handle_line("STATE heard allow")
        bridge.handle_line("STATE heard fresh task")
        proc.emit("OVERLAY_SAY stale", "OVERLAY_CONFIRM late 20 stale", "999 tokens", "TASK_ERR task cancelled")
        self.assertEqual(proc.sent(), "fresh task")
        stale("OVERLAY_SAY stale")
        stale("OVERLAY_MONITOR 1 1 10 10")
        stale("OVERLAY_CONFIRM old 60 stale")
        self.assertNotIn("MONITOR", self.out.getvalue())
        proc.emit("7 tokens", "TASK_OK")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(bridge.session_tokens, 7)
        self.assertFalse(bridge._confirm.has_pending)
        self.voice.speak.assert_not_called()
        self.assertNotIn("stale", self.out.getvalue())
        self.assertNotIn("failed", self.out.getvalue())
        self.assertEqual(self.out.getvalue().count("STATE awake done"), 1)

    def test_late_controls_cannot_escape_into_the_next_task(self):
        bridge, proc = self.running()
        old_work = bridge._active
        proc.emit("TASK_OK")
        self.assertEqual(proc.sent(), "second task")
        bridge._client.send_control(old_work, "APPROVE id1")
        bridge._client.send_control(old_work, "CANCEL_TASK")
        proc.emit("TASK_OK")
        self.drain(bridge)
        self.assertTrue(proc.writes.empty())

    def test_blocked_spawn_does_not_block_mic_or_dispatch_revoked_work(self):
        started = threading.Event()
        resume = threading.Event()

        def delayed_start(cmd, **kwargs):
            started.set()
            assert resume.wait(3)
            return self.start(cmd, **kwargs)

        self.spawn.side_effect = delayed_start
        bridge = self.bridge()
        try:
            self.assertTrue(started.wait(2))
            bridge.handle_line("STATE heard first task")
            bridge.handle_line("STATE heard second task")
            bridge.handle_line("STATE heard switch to code")
            bridge.handle_line("LEVEL 0.50")
            self.assertIn("LEVEL 0.50", self.out.getvalue())
        finally:
            resume.set()
        self.assertEqual(self.child().sent(), "QUIT")
        new = self.child("code")
        new.emit("READY")
        self.drain(bridge)
        self.assertTrue(new.writes.empty())

    def test_binding_loss_drops_queued_task_until_explicit_reselection(self):
        bridge, proc = self.running()
        proc.emit("TASK_ERR capture failed: stale_target")
        self.assertEqual(proc.sent(), "QUIT")
        bridge.handle_line("STATE heard click refresh")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("stale_target", self.err.getvalue())

    def test_cancel_takes_priority_over_target_choice(self):
        bridge, proc = self.running()
        bridge._client._on_output("TARGET_CHOICE q1 Which board?")
        bridge.handle_line("STATE heard cancel")
        self.assertEqual(proc.sent(), "CANCEL_TASK")
        self.assertIsNone(bridge._target_choice)
        proc.emit("TASK_ERR task cancelled")
        self.drain(bridge)

    def test_target_reply_precedes_busy_queue(self):
        bridge, proc = self.running()
        prompt = threading.Event()
        self.voice.speak.side_effect = lambda text, **kw: prompt.set() if text == "Which board?" else None
        proc.emit("TARGET_CHOICE q1 Which board?")
        self.assertTrue(prompt.wait(2))
        bridge.handle_line("STATE heard the left one")
        self.assertEqual(proc.sent(), "TARGET_REPLY q1 the left one")
        proc.emit("TASK_OK")
        self.assertEqual(proc.sent(), "second task")
        proc.emit("TASK_OK")
        self.drain(bridge)
        self.assertIsNone(bridge._target_choice)

    def test_confirmation_reply_only_reaches_its_own_task(self):
        bridge, proc = self.running()
        pending = threading.Event()
        self.voice.play_earcon.side_effect = lambda sound: pending.set() if sound == "confirm" else None
        proc.emit("OVERLAY_CONFIRM id1 60 press enter")
        self.assertTrue(pending.wait(2))
        bridge.handle_line("STATE heard allow")
        self.assertEqual(proc.sent(), "APPROVE id1")
        proc.emit("TASK_OK")
        self.assertEqual(proc.sent(), "second task")
        proc.emit("TASK_OK")
        self.drain(bridge)
        bridge.handle_line("STATE heard approve id1")
        bridge.handle_line("STATE heard yes")
        self.drain(bridge)
        self.assertTrue(proc.writes.empty())

    def test_startup_failure_never_retries_queued_work_or_falls_back_to_one_shot(self):
        bridge = self.bridge()
        proc = self.child()
        bridge.handle_line("STATE heard first task")
        bridge.handle_line("STATE heard second task")
        proc.emit("ambiguous target")
        proc.terminate()
        self.drain(bridge)
        bridge.handle_line("STATE heard next task")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertTrue(proc.writes.empty())
        self.assertIn("STATE heard failed", self.out.getvalue())
        bridge.handle_line("STATE heard target chrome")
        self.child().emit("READY")
        self.drain(bridge)

    def test_ambiguous_switch_does_not_announce_success_or_retarget_queued_work(self):
        bridge, old = self.running()
        bridge.handle_line("STATE heard switch to code")
        self.assertEqual(old.sent(), "QUIT")
        proc = self.child("code")
        bridge.handle_line("STATE heard new task")
        proc.emit("multiple visible windows of code match")
        proc.terminate()
        self.drain(bridge)
        self.voice.speak.assert_not_called()
        self.assertNotIn("STATE awake done", self.out.getvalue())
        self.assertIn("STATE heard failed", self.out.getvalue())
        self.assertTrue(proc.writes.empty())
        self.assertEqual(self.spawn.call_count, 2)

    def test_spawn_error_cannot_trigger_one_shot_fallback(self):
        self.spawn.side_effect = OSError("could not start")
        bridge = self.bridge()
        bridge.handle_line("STATE heard click refresh")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("could not start", self.err.getvalue())

    def test_dead_warm_client_cannot_silently_bind_another_window(self):
        bridge = self.bridge()
        proc = self.child()
        proc.emit("READY")
        self.drain(bridge)
        proc.terminate()
        bridge.handle_line("STATE heard click refresh")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("STATE heard failed", self.out.getvalue())

    def test_pinned_window_and_display_do_not_follow_a_different_app(self):
        bridge = self.bridge(window="Work", display=3)
        proc = self.child()
        self.assertEqual(proc.cmd[proc.cmd.index("--window") + 1], "Work")
        self.assertEqual(proc.cmd[proc.cmd.index("--display") + 1], "3")
        bridge.handle_line("STATE heard switch to code")
        self.assertEqual(proc.sent(), "QUIT")
        bridge.handle_line("STATE heard click refresh")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("--window pinned", self.err.getvalue())

    def test_failed_foreground_resolution_never_keeps_old_binding(self):
        bridge, proc = self.running()
        with patch("pip_win_actions.get_foreground_process_name", return_value=None):
            bridge.handle_line("STATE heard follow active window")
        self.assertEqual(proc.sent(), "QUIT")
        bridge.handle_line("STATE heard click refresh")
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)

    def test_monitor_before_ready_and_during_task(self):
        bridge = self.bridge()
        proc = self.child()
        proc.emit("OVERLAY_MONITOR -1920 0 1920 1080", "READY")
        self.drain(bridge)
        self.assertIn("MONITOR -1920 0 1920 1080\n", self.out.getvalue())
        bridge.handle_line("STATE heard click refresh")
        self.assertEqual(proc.sent(), "click refresh")
        proc.emit("OVERLAY_MONITOR 0 0 1280 720", "TASK_OK")
        self.drain(bridge)
        self.assertIn("MONITOR 0 0 1280 720\n", self.out.getvalue())

    def test_one_shot_ambiguity_discards_queued_work(self):
        bridge = self.bridge(persistent=False)
        bridge.handle_line("STATE heard first task")
        child = self.child()
        bridge.handle_line("STATE heard second task")
        child.output = "multiple visible windows of chrome match"
        child.returncode = 1
        child.exited.set()
        self.drain(bridge)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertIn("multiple visible windows", self.err.getvalue())

    def test_one_shot_terminates_on_switch_and_suppresses_stale_monitor(self):
        bridge = self.bridge(persistent=False, display=2)
        bridge.handle_line("STATE heard first task")
        old = self.child()
        self.assertTrue(old.communicating.wait(2))
        old.output = "OVERLAY_MONITOR 0 0 10 10\nOVERLAY_SAY stale\n99 tokens"
        bridge.handle_line("STATE heard second task")
        bridge.handle_line("STATE heard switch to code")
        self.assertTrue(old.exited.wait(2))
        bridge.handle_line("STATE heard new task")
        proc = self.child("code")
        self.assertEqual(proc.cmd[proc.cmd.index("--text") + 1], "new task")
        self.assertEqual(proc.cmd[proc.cmd.index("--display") + 1], "2")
        proc.output = "OVERLAY_MONITOR 0 -720 1280 720\nOVERLAY_SAY fresh\n5 tokens"
        proc.returncode = 0
        proc.exited.set()
        self.drain(bridge)
        self.assertEqual(bridge.session_tokens, 5)
        self.assertNotIn("stale", self.out.getvalue())
        self.assertNotIn("MONITOR 0 0 10 10", self.out.getvalue())
        self.assertIn("MONITOR 0 -720 1280 720\nSAY fresh", self.out.getvalue())

    def workflow_bridge(self):
        from pip_workflows import parse_workflows

        profile = vtb.PipProfile(workflows=parse_workflows({"chrome": {"review page": ["scroll down", "scroll up"]}}))
        bridge = self.bridge(profile=profile)
        proc = self.child()
        marker = "TASK_VERIFIED " + self.spawn.call_args.kwargs["env"]["PIP_VERIFY_TOKEN"]
        proc.emit("READY")
        bridge.handle_line("STATE heard run workflow review page")
        self.assertEqual(proc.sent(), "scroll down")
        return bridge, proc, marker

    def test_verified_workflow_does_not_interleave_and_emits_one_completion(self):
        bridge, proc, marker = self.workflow_bridge()
        bridge.handle_line("STATE heard ordinary followup")
        proc.emit(marker, "TASK_OK")
        self.assertEqual(proc.sent(), "scroll up")
        self.assertNotIn("STATE awake done", self.out.getvalue())
        proc.emit(marker, "TASK_OK")
        self.assertEqual(proc.sent(), "ordinary followup")
        self.assertEqual(self.out.getvalue().count("STATE awake done"), 1)
        proc.emit("TASK_OK")
        self.drain(bridge)
        self.assertEqual(self.out.getvalue().count("STATE awake done"), 2)
        self.assertNotIn(marker, repr(bridge._events.snapshot()) + self.out.getvalue() + self.err.getvalue())
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(bridge.session_commands, 3)

    def test_unverified_workflow_halts_on_a_forged_or_displaced_marker(self):
        bridge, proc, marker = self.workflow_bridge()
        proc.emit(marker, "say: done", "TASK_VERIFIED wrong", "TASK_OK")
        self.drain(bridge)
        self.assertTrue(proc.writes.empty())
        self.assertIn("STATE awake unverified", self.out.getvalue())
        self.assertNotIn("STATE awake done", self.out.getvalue())

    def test_workflow_denial_does_not_start_a_second_step(self):
        bridge, proc, marker = self.workflow_bridge()
        bridge._client._on_output("OVERLAY_CONFIRM q1 60 approve the next action")
        bridge.handle_line("STATE heard deny")
        self.assertEqual(proc.sent(), "DENY q1")
        proc.emit("TASK_ERR denied")
        self.drain(bridge)
        self.assertTrue(proc.writes.empty())
        self.assertIn("STATE heard failed", self.out.getvalue())
        self.assertNotIn("STATE awake done", self.out.getvalue())

    def test_workflow_cancel_discards_late_verification(self):
        bridge, proc, marker = self.workflow_bridge()
        bridge.handle_line("STATE heard cancel that")
        self.assertEqual(proc.sent(), "CANCEL_TASK")
        proc.emit(marker, "TASK_OK")
        self.drain(bridge)
        self.assertTrue(proc.writes.empty())
        self.assertNotIn("STATE awake done", self.out.getvalue())

    def test_workflow_switch_drops_remaining_steps_even_on_same_app(self):
        bridge, proc, marker = self.workflow_bridge()
        bridge.handle_line("STATE heard switch to chrome")
        replacement = self.child()
        replacement.emit("READY")
        self.assertEqual(proc.sent(), "QUIT")
        proc.emit(marker, "TASK_OK")
        self.drain(bridge)
        self.assertTrue(replacement.writes.empty())
        self.assertEqual(bridge.session_commands, 1)

    def test_queued_command_while_busy_emits_bubble_and_log_without_tts(self):
        bridge, child = self.running()
        out = self.out.getvalue()
        err = self.err.getvalue()
        # First command after warm-up is not queued behind a task; second one is.
        self.assertEqual(out.count("BUBBLE Still working on the current task — queued that next."), 1)
        self.assertEqual(err.count("[brain] busy: queued behind current task"), 1)
        self.assertNotIn("STATE heard failed", out)
        self.voice.speak.assert_not_called()
        child.emit("TASK_OK")
        self.assertEqual(child.sent(), "second task")
        child.emit("TASK_OK")
        self.drain(bridge)

    def test_say_fallback_speaks_when_overlay_say_absent(self):
        bridge = self.bridge()
        child = self.child()
        child.emit("READY")
        bridge.handle_line("STATE heard do something")
        self.assertEqual(child.sent(), "do something")
        child.emit("say: Finished opening.", "TASK_OK")
        self.drain(bridge)
        self.assertEqual(self.out.getvalue().count("SAY Finished opening."), 1)
        self.voice.speak.assert_called_once_with("Finished opening.", interrupt=True)

    def test_say_fallback_does_not_double_speak_after_overlay_say(self):
        bridge = self.bridge()
        child = self.child()
        child.emit("READY")
        bridge.handle_line("STATE heard do something")
        self.assertEqual(child.sent(), "do something")
        child.emit("OVERLAY_SAY Already spoken.", "say: Already spoken.", "TASK_OK")
        self.drain(bridge)
        self.assertEqual(self.out.getvalue().count("SAY Already spoken."), 1)
        self.voice.speak.assert_called_once_with("Already spoken.", interrupt=True)

    def test_report_context_surfaces_unreported_tokens_and_brain_log_path(self):
        bridge = self.bridge()
        captured = {}

        def write(events, *, note="", context=None, out_dir=None):
            captured["context"] = dict(context or {})
            return Path("report.md"), Path("events.jsonl")

        log_path = r"D:\source\repos\freefall\.scratch\pip-logs\brain-1.log"
        with (
            patch.dict(vtb.os.environ, {"FREEFALL_BRAIN_LOG": log_path}),
            patch.object(vtb.pip_report, "write_report_bundle", side_effect=write),
            patch.object(vtb.pip_report, "build_triage_prompt", return_value="prompt"),
            patch.object(
                vtb.pip_report,
                "launch_t3_report_thread",
                return_value={"launched": False, "reason": "dry_run"},
            ),
        ):
            bridge._handle_report("stalled")
        context = captured["context"]
        self.assertEqual(context["session_tokens"], 0)
        self.assertIn("activity.log", context["session_tokens_note"])
        self.assertEqual(context["brain_log"], log_path)


class ClientCommandTests(unittest.TestCase):
    def test_persistent_drive_auto_omits_private_and_window(self):
        for app in ("auto", "AUTO", "screen", "all", "", None):
            with self.subTest(app=app):
                cmd = vtb.build_persistent_client_command(
                    "freefall-windows.exe", port=8765, app=app, mode="drive", window="Work",
                )
                self.assertNotIn("--private", cmd)
                self.assertNotIn("--window", cmd)
                self.assertEqual(cmd[cmd.index("--mode") + 1], "drive")
                self.assertIn("--stdin", cmd)

    def test_persistent_background_explicit_app_keeps_private(self):
        cmd = vtb.build_persistent_client_command(
            "freefall-windows.exe", port=8765, app="brave", mode="background", window="Work",
        )
        self.assertEqual(cmd[cmd.index("--private") + 1], "brave")
        self.assertEqual(cmd[cmd.index("--window") + 1], "Work")

    def test_persistent_drive_explicit_app_keeps_private(self):
        cmd = vtb.build_persistent_client_command(
            "freefall-windows.exe", port=8765, app="brave", mode="drive",
        )
        self.assertEqual(cmd[cmd.index("--mode") + 1], "drive")
        self.assertEqual(cmd[cmd.index("--private") + 1], "brave")

    def test_one_shot_drive_auto_omits_private_but_keeps_text(self):
        cmd = vtb.build_client_command(
            "freefall-windows.exe", port=8765, app="auto", text="open brave", mode="drive",
        )
        self.assertNotIn("--private", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "drive")
        self.assertEqual(cmd[cmd.index("--text") + 1], "open brave")

    def test_drive_bridge_auto_binds_fullscreen_without_window_resolution(self):
        with patch.object(vtb, "open_app_windows") as windows:
            bridge = vtb.VoiceToBrain(client_exe=Path(__file__), app="auto", mode="drive")
            self.addCleanup(bridge.finish)
            self.assertEqual(bridge.app, "auto")
            self.assertFalse(bridge.auto_app)
            self.assertFalse(bridge.auto_window)
            cmd = bridge._client_command(
                vtb._Work(vtb._Target(1, bridge.app, None, None))
            )
            self.assertNotIn("--private", cmd)
            windows.assert_not_called()

    def test_backchannel_utterances_ignored_while_busy(self):
        for phrase in ("oof", "nice", "oh cool", "looking good", "whoa!", "hmm", "sweet", "perfect", "great"):
            self.assertTrue(vtb.is_backchannel_utterance(phrase), phrase)
        # Confirmation-adjacent phrases are NOT suppressed when a choice/reply is pending.
        for contextual in ("perfect", "great", "sounds good", "got it"):
            self.assertFalse(vtb.is_backchannel_utterance(contextual, pending_reply=True), contextual)
        for real_cmd in (
            "stop",
            "oh wait",
            "hey pip nice",
            "open brave and draw a house",
            "cancel",
            "yes",
        ):
            self.assertFalse(vtb.is_backchannel_utterance(real_cmd), real_cmd)

    def test_repeated_stop_phrases_match_mid_task_cancel(self):
        import pip_confirm as pc

        for phrase in ("Just stop, stop, stop, stop.", "Stop it. Stop.", "please stop it"):
            self.assertTrue(pc.is_mid_task_cancel(phrase), phrase)
        self.assertFalse(pc.is_mid_task_cancel("stop"))
        self.assertFalse(pc.is_mid_task_cancel("stop the music on YouTube"))
