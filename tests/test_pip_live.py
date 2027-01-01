"""Offline/headless tests for pip_live.py (no mic, window or websocket)."""

import base64
import io
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pip_live


class HelperTests(unittest.TestCase):
    def test_encode_audio_chunk_round_trips_pcm(self):
        pcm = bytes(range(256)) * 18 + bytes(192)  # 4800 bytes = 100 ms @ 24 kHz mono PCM16
        self.assertEqual(len(pcm), pip_live.LIVE_CHUNK_BYTES)
        line = pip_live.encode_audio_chunk(pcm)
        self.assertTrue(line.startswith("AUDIO "))
        payload = line[len("AUDIO ") :]
        self.assertEqual(base64.b64decode(payload), pcm)
        self.assertNotIn("\n", line)

    def test_parse_live_summary_takes_last_object(self):
        log = "\n".join(
            [
                "boot",
                'live summary: {"provider": "first", "cost_usd": 0.01}',
                "live summary unavailable: boom",
                "noise",
                'live summary: {"provider": "gemini-live:gemini-live-1", "audio_s": 12.3, "cost_usd": 0.01234}',
                "live summary: not-json",
            ]
        )
        summary = pip_live.parse_live_summary(log)
        self.assertEqual(summary["provider"], "gemini-live:gemini-live-1")
        self.assertEqual(summary["audio_s"], 12.3)
        self.assertEqual(summary["cost_usd"], 0.01234)

    def test_parse_live_summary_none_when_absent_or_malformed(self):
        self.assertIsNone(pip_live.parse_live_summary(""))
        self.assertIsNone(pip_live.parse_live_summary("live summary unavailable: nope"))
        self.assertIsNone(pip_live.parse_live_summary("live summary: {broken"))
        self.assertIsNone(pip_live.parse_live_summary('live summary: ["not", "dict"]'))

    def test_format_live_summary_contains_cost_fields(self):
        summary = {
            "provider": "gemini-live:gemini-live-1",
            "audio_s": 12.3,
            "frames_sent": 42,
            "tool_calls": 3,
            "usage": {
                "in_text": 10,
                "in_audio": 20,
                "in_image": 30,
                "out_text": 40,
                "out_audio": 50,
            },
            "cost_usd": 0.01234,
        }
        text = pip_live.format_live_summary(summary)
        for expected in (
            "gemini-live:gemini-live-1",
            "audio_s: 12.3",
            "frames_sent: 42",
            "tool_calls: 3",
            "in_text=10",
            "in_audio=20",
            "in_image=30",
            "out_text=40",
            "out_audio=50",
            "$0.01234",
        ):
            self.assertIn(expected, text)

    def test_translate_overlay_line_maps_all_verbs(self):
        cases = {
            "OVERLAY_POINTER 10 20 Moving": "POINTER 10 20 Moving",
            "OVERLAY_CLICK 10 20 Clicking": "CLICK 10 20 Clicking",
            "OVERLAY_SAY hello there": "SAY hello there",
            "OVERLAY_MONITOR 0 0 1920 1080": "MONITOR 0 0 1920 1080",
            "OVERLAY_DRAW move 10 20": "DRAW move 10 20",
            "OVERLAY_SHOW circle": "SHOW circle",
            "OVERLAY_CONFIRM k_1 5 send email": "CONFIRM k_1 5 send email",
            "OVERLAY_USAGE $0.01": "USAGE $0.01",
            "OVERLAY_DRAW_CLEAR": "DRAW_CLEAR",
            "OVERLAY_CONFIRM_CLEAR k_1": "CONFIRM_CLEAR k_1",
        }
        for src, expected in cases.items():
            self.assertEqual(pip_live.translate_overlay_line(src), expected)

    def test_translate_overlay_line_rejects_other_lines(self):
        self.assertIsNone(pip_live.translate_overlay_line("READY"))
        self.assertIsNone(pip_live.translate_overlay_line("OVERLAY_SAY "))
        self.assertIsNone(pip_live.translate_overlay_line("SAY hello"))

    def test_build_live_start_line_speak_flag(self):
        self.assertEqual(
            pip_live.build_live_start_line("gemini-live:gemini-live-1"),
            "LIVE_START gemini-live:gemini-live-1 speak",
        )
        self.assertEqual(
            pip_live.build_live_start_line("gemini-live:gemini-live-1", speak=False),
            "LIVE_START gemini-live:gemini-live-1",
        )

    def test_build_client_command_includes_live_flags(self):
        cmd = pip_live.build_client_command(
            "freefall-windows.exe",
            port=8765,
            app="brave",
            auto_approve=True,
            repaint_ms=500,
            max_edge=1280,
            mode="drive",
            display=2,
            window="Docs",
        )
        self.assertEqual(cmd[0], "freefall-windows.exe")
        for expected in (
            "--brain",
            "ws://127.0.0.1:8765/v1/session",
            "--stdin",
            "--private",
            "brave",
            "--repaint-ms",
            "500",
            "--max-edge",
            "1280",
            "--mode",
            "drive",
            "--display",
            "2",
            "--window",
            "Docs",
            "--auto-approve",
        ):
            self.assertIn(expected, cmd)

    def test_dry_run_prints_command_and_provider_without_opening_anything(self):
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"FREEFALL_BRAIN_LOG": ""}, clear=False),
            patch.object(pip_live.subprocess, "Popen", side_effect=AssertionError("must not spawn")),
            patch.object(pip_live, "_open_microphone", side_effect=AssertionError("must not open mic")),
            redirect_stdout(out),
        ):
            rc = pip_live.main(
                [
                    "--dry-run",
                    "--app",
                    "brave",
                    "--port",
                    "8765",
                    "--client-exe",
                    "clients/target-win/release/freefall-windows.exe",
                ]
            )
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("freefall-windows.exe", text)
        self.assertIn("--stdin", text)
        self.assertIn("gemini-duplex:gemini-live-duplex-1", text)
        self.assertIn("FREEFALL_BRAIN_LOG", text)

    def test_dry_run_supports_explicit_gemini_live_1_provider(self):
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"FREEFALL_BRAIN_LOG": ""}, clear=False),
            redirect_stdout(out),
        ):
            rc = pip_live.main(["--dry-run", "--live-provider", "gemini-live:gemini-live-1"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("LIVE_START gemini-live:gemini-live-1 speak\n", text)

    def test_dry_run_reports_brain_log_status(self):
        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / "brain.log"
            log_path.write_text("", encoding="utf-8")
            out = io.StringIO()
            with (
                patch.dict(os.environ, {"FREEFALL_BRAIN_LOG": str(log_path)}, clear=False),
                redirect_stdout(out),
            ):
                rc = pip_live.main(["--dry-run", "--no-voice"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn(str(log_path), text)
        self.assertIn("readable", text)
        self.assertIn("LIVE_START gemini-duplex:gemini-live-duplex-1\n", text)


class FakeProcess:
    """In-memory stand-in for freefall-windows --stdin."""

    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
        self.writes = []
        self.lines = queue.Queue()
        self.stdin = self
        self.stdout = iter(self.lines.get, None)
        self.returncode = None
        self._lock = threading.Lock()

    def write(self, data):
        line = data.rstrip("\r\n")
        with self._lock:
            self.writes.append(line)
        if line == "LIVE_STOP":
            self.emit("LIVE_STATE on=false provider=gemini-live:gemini-live-1")
        elif line == "QUIT":
            self.returncode = 0
            self.lines.put(None)

    def flush(self):
        pass

    def close(self):
        self.terminate()

    def terminate(self):
        self.returncode = -1
        self.lines.put(None)

    def kill(self):
        self.terminate()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def emit(self, *lines):
        for line in lines:
            self.lines.put(line + "\n")


class FakeMic:
    def __init__(self, on_chunk):
        self.on_chunk = on_chunk
        self.stopped = False
        self.closed = False

    def emit(self, pcm):
        self.on_chunk(pcm)

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class LiveRunnerTests(unittest.TestCase):
    def _run_runner(self, *, extra_lines=(), control=True, summary=True, emit_overlay=True, no_voice=True, stdin_control=True):
        proc_holder = {}
        mic_holder = {}
        out = io.StringIO()
        err = io.StringIO()
        control_q = queue.Queue()

        def stdin_iter():
            while True:
                item = control_q.get()
                if item is None:
                    return
                yield item

        def popen(cmd, **kwargs):
            proc = FakeProcess(cmd, **kwargs)
            proc_holder["proc"] = proc
            proc.emit("READY")
            return proc

        def open_mic(callback):
            mic = FakeMic(callback)
            mic_holder["mic"] = mic
            return mic

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        log_path = Path(temp.name) / "brain.log"
        if summary:
            log_path.write_text(
                "boot\n"
                + "live summary: "
                + json.dumps(
                    {
                        "provider": "gemini-live:gemini-live-1",
                        "audio_s": 1.5,
                        "frames_sent": 15,
                        "tool_calls": 1,
                        "usage": {
                            "in_text": 1,
                            "in_audio": 2,
                            "in_image": 3,
                            "out_text": 4,
                            "out_audio": 5,
                        },
                        "cost_usd": 0.005,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        env = {"FREEFALL_BRAIN_LOG": str(log_path)}
        runner = pip_live.LiveRunner(
            cmd=["freefall-windows.exe", "--stdin"],
            live_provider="gemini-live:gemini-live-1",
            speak=not no_voice,
            emit_overlay=emit_overlay,
            no_voice=no_voice,
            out=out,
            err=err,
            stdin=stdin_iter() if stdin_control else None,
            env=env,
            popen=popen,
            open_mic=open_mic,
            ready_timeout_s=2.0,
            stop_wait_s=1.0,
        )

        pcm = b"\x01\x02" * 2400

        def drive():
            self.assertTrue(wait_for(lambda: "proc" in proc_holder and "mic" in mic_holder))
            proc = proc_holder["proc"]
            mic = mic_holder["mic"]
            self.assertTrue(wait_for(lambda: any(w.startswith("LIVE_START ") for w in proc.writes)))
            for line in extra_lines:
                proc.emit(line)
            mic.emit(pcm)
            if control:
                control_q.put("quit\n")

        driver = threading.Thread(target=drive, daemon=True)
        driver.start()
        rc = runner.run()
        driver.join(timeout=2.0)
        control_q.put(None)
        return rc, proc_holder.get("proc"), mic_holder.get("mic"), out.getvalue(), err.getvalue()

    def test_full_live_protocol_and_cost_report(self):
        rc, proc, mic, out, err = self._run_runner(extra_lines=("OVERLAY_SAY hello",), no_voice=False)
        self.assertEqual(rc, 0)
        self.assertIsNotNone(proc)
        self.assertIsNotNone(mic)
        self.assertEqual(proc.writes[0], "LIVE_START gemini-live:gemini-live-1 speak")
        self.assertTrue(proc.writes[1].startswith("AUDIO "))
        self.assertIn("LIVE_STOP", proc.writes)
        self.assertEqual(proc.writes[-1], "QUIT")
        self.assertLess(proc.writes.index("LIVE_STOP"), proc.writes.index("QUIT"))
        self.assertEqual(out, "SAY hello\n")
        self.assertTrue(mic.stopped and mic.closed)
        self.assertIn("Live cost summary:", err)
        self.assertIn("$0.00500", err)
        self.assertIn("in_audio=2", err)

    def test_say_line_prints_to_stderr_and_skips_tts_with_no_voice(self):
        rc, proc, _, out, err = self._run_runner(extra_lines=("say: hello there",), emit_overlay=False, no_voice=True)
        self.assertEqual(rc, 0)
        self.assertIn("say: hello there", err)
        self.assertEqual(out, "")

    def test_say_line_suppressed_when_overlay_say_fired(self):
        rc, _, _, out, err = self._run_runner(
            extra_lines=("OVERLAY_SAY hello", "say: hello"),
            emit_overlay=True,
            no_voice=False,
        )
        self.assertEqual(rc, 0)
        self.assertIn("SAY hello\n", out)
        self.assertIn("say: hello", err)
        self.assertNotIn("voice error", err)

    def test_start_failure_returns_nonzero_and_quits(self):
        rc, proc, mic, out, err = self._run_runner(
            extra_lines=("LIVE_STATE on=false provider=gemini-live:gemini-live-1 error=no key",),
            control=False,
            summary=False,
            stdin_control=False,
        )
        self.assertEqual(rc, 1)
        self.assertIn("no key", err)
        self.assertIn("LIVE_STOP", proc.writes)
        self.assertIn("QUIT", proc.writes)
        self.assertIsNotNone(mic)
        self.assertIn("cost summary unavailable", err)

    def test_missing_brain_log_reports_unavailable(self):
        rc, _, _, _, err = self._run_runner(summary=False)
        self.assertEqual(rc, 0)
        self.assertIn("cost summary unavailable", err)

    def test_voice_out_plays_and_barge_in_flushes_speaker(self):
        import base64

        class FakeSpeaker:
            def __init__(self):
                self.chunks = []
                self.flushed = 0
                self.closed = False

            def write(self, pcm):
                self.chunks.append(pcm)

            def flush(self):
                self.flushed += 1

            def close(self):
                self.closed = True

        proc_holder = {}
        spk = FakeSpeaker()
        control_q = queue.Queue()
        out = io.StringIO()
        err = io.StringIO()

        def stdin_iter():
            while True:
                item = control_q.get()
                if item is None:
                    return
                yield item

        def popen(cmd, **kwargs):
            proc = FakeProcess(cmd, **kwargs)
            proc_holder["proc"] = proc
            proc.emit("READY")
            return proc

        runner = pip_live.LiveRunner(
            cmd=["freefall-windows.exe", "--stdin"],
            live_provider="gemini-live:gemini-live-1",
            speak=True,
            wake_gated=False,
            emit_overlay=False,
            no_voice=False,
            out=out,
            err=err,
            stdin=stdin_iter(),
            env={},
            popen=popen,
            open_mic=lambda cb: FakeMic(cb),
            open_speaker=lambda: spk,
        )
        pcm = b"\x03\x04" * 100
        b64 = base64.b64encode(pcm).decode("ascii")

        def drive():
            self.assertTrue(wait_for(lambda: "proc" in proc_holder))
            proc = proc_holder["proc"]
            self.assertTrue(wait_for(lambda: any(w.startswith("LIVE_START ") for w in proc.writes)))
            proc.emit(f"VOICE_OUT {b64}")
            proc.emit("LIVE_ACTIVITY agent active=false interrupted=true")
            time.sleep(0.05)
            control_q.put("quit\n")

        t = threading.Thread(target=drive, daemon=True)
        t.start()
        rc = runner.run()
        t.join(timeout=2.0)
        control_q.put(None)
        self.assertEqual(rc, 0)
        self.assertEqual(spk.chunks, [pcm])
        self.assertGreaterEqual(spk.flushed, 1)
        self.assertTrue(spk.closed)

    def test_wake_gated_holds_live_start_until_wake_and_stops_on_sleep(self):
        proc_holder = {}
        mic_holder = []
        control_q = queue.Queue()
        out = io.StringIO()
        err = io.StringIO()

        def stdin_iter():
            while True:
                item = control_q.get()
                if item is None:
                    return
                yield item

        def popen(cmd, **kwargs):
            proc = FakeProcess(cmd, **kwargs)
            proc_holder["proc"] = proc
            proc.emit("READY")
            return proc

        def open_mic(cb):
            mic = FakeMic(cb)
            mic_holder.append(mic)
            return mic

        runner = pip_live.LiveRunner(
            cmd=["freefall-windows.exe", "--stdin"],
            live_provider="gemini-live:gemini-live-1",
            speak=True,
            wake_gated=True,
            emit_overlay=True,
            no_voice=False,
            out=out,
            err=err,
            stdin=stdin_iter(),
            env={},
            popen=popen,
            open_mic=open_mic,
            open_speaker=lambda: None,
        )

        def drive():
            self.assertTrue(wait_for(lambda: "proc" in proc_holder))
            proc = proc_holder["proc"]
            time.sleep(0.08)
            # While asleep, no LIVE_START and no mic opened.
            self.assertFalse(any(w.startswith("LIVE_START ") for w in proc.writes))
            self.assertEqual(len(mic_holder), 0)
            control_q.put("HEARD wake up pip\n")
            self.assertTrue(wait_for(lambda: any(w.startswith("LIVE_START ") for w in proc.writes)))
            self.assertEqual(len(mic_holder), 1)
            control_q.put("HEARD sleep pip\n")
            self.assertTrue(wait_for(lambda: "LIVE_STOP" in proc.writes))
            self.assertTrue(mic_holder[0].stopped and mic_holder[0].closed)
            control_q.put("quit\n")

        t = threading.Thread(target=drive, daemon=True)
        t.start()
        rc = runner.run()
        t.join(timeout=2.0)
        control_q.put(None)
        self.assertEqual(rc, 0)
        self.assertIn("STATE asleep\n", out.getvalue())
        self.assertIn("STATE awake\n", out.getvalue())
        self.assertIn("0 Gemini Live tokens", err.getvalue())

    def test_auto_window_mode_omits_private_and_extracts_query(self):
        cmd = pip_live.build_client_command("freefall-windows.exe", port=8765, app=None)
        self.assertNotIn("--private", cmd)
        # Full-screen without --private must not pass --mode background (client rejects it).
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "guide")
        drive_cmd = pip_live.build_client_command("freefall-windows.exe", port=8765, app=None, mode="drive")
        self.assertEqual(drive_cmd[drive_cmd.index("--mode") + 1], "drive")
        self.assertEqual(pip_live.extract_window_query("Can you look at Excalidraw?"), "excalidraw")
        self.assertEqual(pip_live.extract_window_query("switch to the Discord window"), "discord")
        self.assertEqual(pip_live.extract_window_query("switch to T3"), "t3")
        self.assertEqual(pip_live.extract_window_query("go to T3 Code"), "t3 code")
        self.assertEqual(pip_live.extract_window_query("find Calculator"), "Calculator")
        self.assertIsNone(pip_live.extract_window_query("okay cool"))
        self.assertIsNone(pip_live.extract_window_query("cat3 is fine"))

    def test_state_heard_wake_and_transcript_sleep_and_agent_overlay(self):
        proc_holder = {}
        control_q = queue.Queue()
        out = io.StringIO()
        err = io.StringIO()

        def stdin_iter():
            while True:
                item = control_q.get()
                if item is None:
                    return
                yield item

        def popen(cmd, **kwargs):
            proc = FakeProcess(cmd, **kwargs)
            proc_holder["proc"] = proc
            proc.emit("READY")
            return proc

        runner = pip_live.LiveRunner(
            cmd=["freefall-windows.exe", "--stdin"],
            live_provider="gemini-duplex:gemini-live-duplex-1",
            speak=True,
            wake_gated=True,
            emit_overlay=True,
            no_voice=False,
            out=out,
            err=err,
            stdin=stdin_iter(),
            env={},
            popen=popen,
            open_mic=lambda cb: FakeMic(cb),
            open_speaker=lambda: None,
        )

        def drive():
            self.assertTrue(wait_for(lambda: "proc" in proc_holder))
            proc = proc_holder["proc"]
            # freefall-windows-voice emits `STATE heard ...` lines.
            control_q.put("STATE heard wake up pip\n")
            self.assertTrue(
                wait_for(lambda: "LIVE_START gemini-duplex:gemini-live-duplex-1 speak" in proc.writes)
            )
            proc.emit("LIVE_STATE on=true provider=gemini-duplex:gemini-live-duplex-1")
            proc.emit("LIVE_ACTIVITY user active=true")
            proc.emit("LIVE_TRANSCRIPT agent final Looking at Excalidraw now.")
            proc.emit("LIVE_ACTIVITY user active=false")
            # Saying "sleep pip" directly into Gemini Live also puts Pip to sleep.
            proc.emit("LIVE_TRANSCRIPT user final sleep pip")
            self.assertTrue(wait_for(lambda: "LIVE_STOP" in proc.writes))
            control_q.put("quit\n")

        t = threading.Thread(target=drive, daemon=True)
        t.start()
        rc = runner.run()
        t.join(timeout=2.0)
        control_q.put(None)
        self.assertEqual(rc, 0)
        rendered = out.getvalue()
        self.assertIn("STATE listening\n", rendered)
        self.assertIn("SAY Looking at Excalidraw now.\n", rendered)
        self.assertIn("STATE asleep\n", rendered)

    def test_wake_gated_auto_sleeps_after_idle_timeout(self):
        proc_holder = {}
        control_q = queue.Queue()
        out = io.StringIO()
        err = io.StringIO()

        def stdin_iter():
            while True:
                item = control_q.get()
                if item is None:
                    return
                yield item

        def popen(cmd, **kwargs):
            proc = FakeProcess(cmd, **kwargs)
            proc_holder["proc"] = proc
            proc.emit("READY")
            return proc

        runner = pip_live.LiveRunner(
            cmd=["freefall-windows.exe", "--stdin"],
            live_provider="gemini-live:gemini-live-1",
            speak=False,
            wake_gated=True,
            emit_overlay=True,
            no_voice=True,
            idle_sleep_s=0.15,
            out=out,
            err=err,
            stdin=stdin_iter(),
            env={},
            popen=popen,
            open_mic=lambda cb: FakeMic(cb),
            open_speaker=lambda: None,
        )

        def drive():
            self.assertTrue(wait_for(lambda: "proc" in proc_holder))
            proc = proc_holder["proc"]
            control_q.put("STATE awake\n")
            self.assertTrue(wait_for(lambda: "LIVE_START gemini-live:gemini-live-1" in proc.writes))
            proc.emit("LIVE_STATE on=true provider=gemini-live:gemini-live-1")
            self.assertTrue(wait_for(lambda: "LIVE_STOP" in proc.writes, timeout=2.0))
            control_q.put("quit\n")

        t = threading.Thread(target=drive, daemon=True)
        t.start()
        rc = runner.run()
        t.join(timeout=2.0)
        control_q.put(None)
        self.assertEqual(rc, 0)
        self.assertIn("auto-sleeping", err.getvalue())
        self.assertIn("STATE asleep\n", out.getvalue())


if __name__ == "__main__":
    unittest.main()
