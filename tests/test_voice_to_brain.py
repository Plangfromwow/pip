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
