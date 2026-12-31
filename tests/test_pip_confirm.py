#!/usr/bin/env python3
"""Unit tests for pip_confirm (confirmation pill + mid-task cancel helpers)."""

from __future__ import annotations

import threading
import unittest

import pip_confirm as pc


class TestClassifyConfirmReply(unittest.TestCase):
    def test_approve_phrases(self) -> None:
        cases = [
            "yes",
            "Yeah!",
            "yep",
            "YUP",
            "allow",
            "allow it",
            "allow that",
            "approve",
            "Approve it.",
            "go ahead",
            "do it",
            "now",
            "confirm",
            "sure",
            "ok",
            "okay",
            "yes, please!",
            "yes go ahead",
            "yeah do it",
            "please allow it",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(pc.classify_confirm_reply(text), "approve")

    def test_deny_phrases(self) -> None:
        cases = [
            "no",
            "nope",
            "nah",
            "deny",
            "deny it",
            "cancel",
            "cancel it",
            "cancel that",
            "don't",
            "don\u2019t",
            "don't do it",
            "do not allow",
            "stop it",
            "stop that",
            "never mind",
            "nevermind",
            "abort",
            "reject it",
            "block",
            "skip it",
            "no thanks",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(pc.classify_confirm_reply(text), "deny")

    def test_wake_prefix_stripping(self) -> None:
        self.assertEqual(pc.classify_confirm_reply("Hey Pip, yes!"), "approve")
        self.assertEqual(pc.classify_confirm_reply("hi pip allow it"), "approve")
        self.assertEqual(pc.classify_confirm_reply("ok pip go ahead"), "approve")
        self.assertEqual(pc.classify_confirm_reply("okay pip don't"), "deny")
        self.assertEqual(pc.classify_confirm_reply("hey pip, cancel that."), "deny")
        # Bare wake phrases must NOT auto-approve!
        for bare in ("hey pip", "hi pip", "ok pip", "okay pip"):
            with self.subTest(bare=bare):
                self.assertIsNone(pc.classify_confirm_reply(bare))

    def test_non_matching_and_ambiguous_inputs(self) -> None:
        cases = [
            "",
            "   ",
            "!!!",
            "maybe",
            "yes or no",
            "open a new tab",
            "click the allow button",
            "don't know",
            "not sure",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(pc.classify_confirm_reply(text))


class TestMidTaskCancel(unittest.TestCase):
    def test_matches_mid_task_cancel_phrases(self) -> None:
        cases = [
            "cancel that",
            "cancel",
            "cancel it",
            "wait",
            "Wait a second!",
            "hold on",
            "hold up",
            "never mind",
            "nevermind",
            "abort",
            "stop that",
            "stop it",
            "stop pip",
            "pause",
            "hey pip cancel that",
            "okay pip, hold on!",
            "hi pip wait",
            "scratch that",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(pc.is_mid_task_cancel(text))

    def test_does_not_match_quit_or_regular_commands(self) -> None:
        cases = [
            "",
            "exit",
            "stop",
            "Stop!",
            "hey pip exit",
            "hey pip stop",
            "open calculator",
            "stop sign",
            "please pause the video in youtube",
            "go to sleep pip",
            "hey pip",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(pc.is_mid_task_cancel(text))


class TestProtocolParsingAndFormatting(unittest.TestCase):
    def test_parse_overlay_confirm_valid_and_sanitized(self) -> None:
        c = pc.parse_overlay_confirm("OVERLAY_CONFIRM k_1 5 send   email\tnow", now=100.0)
        self.assertIsNotNone(c)
        assert c is not None
        self.assertEqual(c.confirm_id, "k_1")
        self.assertEqual(c.summary, "send email now")
        self.assertEqual(c.timeout_s, 5.0)
        self.assertEqual(c.created_at, 100.0)
        self.assertEqual(c.expires_at, 105.0)
        self.assertAlmostEqual(c.remaining_s(now=101.4), 3.6)
        self.assertEqual(c.remaining_secs_int(now=101.4), 4)
        self.assertFalse(c.is_expired(now=104.9))
        self.assertTrue(c.is_expired(now=105.0))
        self.assertEqual(c.remaining_s(now=120.0), 0.0)

    def test_parse_overlay_confirm_rejects_malformed(self) -> None:
        bad = [
            "",
            "CONFIRM k_1 5 send",
            "OVERLAY_CONFIRM k_1",
            "OVERLAY_CONFIRM k_1 5",
            "OVERLAY_CONFIRM k_1 abc send",
            "OVERLAY_CONFIRM k_1 -1 send",
            "OVERLAY_CONFIRM k_1 nan send",
            "OVERLAY_CONFIRM k_1 inf send",
            "OVERLAY_CONFIRM k_1 5    ",
        ]
        for line in bad:
            with self.subTest(line=line):
                self.assertIsNone(pc.parse_overlay_confirm(line, now=0.0))

    def test_parse_overlay_confirm_clear(self) -> None:
        self.assertEqual(pc.parse_overlay_confirm_clear("OVERLAY_CONFIRM_CLEAR k_42"), "k_42")
        self.assertEqual(pc.parse_overlay_confirm_clear("  OVERLAY_CONFIRM_CLEAR k_9  "), "k_9")
        self.assertIsNone(pc.parse_overlay_confirm_clear("OVERLAY_CONFIRM_CLEAR"))
        self.assertIsNone(pc.parse_overlay_confirm_clear("OVERLAY_CONFIRM_CLEAR a b"))
        self.assertIsNone(pc.parse_overlay_confirm_clear("CONFIRM_CLEAR k_1"))

    def test_format_overlay_and_client_reply(self) -> None:
        c = pc.PendingConfirmation(
            confirm_id="k 1",
            summary="delete\nfile\tnow",
            timeout_s=5.0,
            created_at=10.0,
            expires_at=15.0,
        )
        self.assertEqual(pc.format_confirm_overlay(c), "CONFIRM k_1 5 delete file now")
        self.assertEqual(pc.format_confirm_overlay(c, remaining_s=2.1), "CONFIRM k_1 3 delete file now")
        self.assertEqual(pc.format_confirm_overlay(c, remaining_s=-3.0), "CONFIRM k_1 0 delete file now")
        self.assertEqual(pc.format_confirm_clear_overlay("k 1"), "CONFIRM_CLEAR k_1")
        self.assertEqual(pc.format_client_confirm_reply("k_1", "approve"), "APPROVE k_1")
        self.assertEqual(pc.format_client_confirm_reply("k_1", "deny"), "DENY k_1")


class TestConfirmCoordinator(unittest.TestCase):
    def _make(self, confirm_id: str, timeout_s: float = 5.0, now: float = 10.0) -> pc.PendingConfirmation:
        return pc.PendingConfirmation(
            confirm_id=confirm_id,
            summary=f"action {confirm_id}",
            timeout_s=timeout_s,
            created_at=now,
            expires_at=now + timeout_s,
        )

    def test_register_supersede_and_clear(self) -> None:
        coord = pc.ConfirmCoordinator()
        self.assertFalse(coord.has_pending)
        self.assertIsNone(coord.clear())

        c1, sup1 = coord.register(self._make("k_1"))
        self.assertIsNone(sup1)
        self.assertTrue(coord.has_pending)
        self.assertEqual(coord.current(now=11.0), c1)

        c2, sup2 = coord.register(self._make("k_2"))
        self.assertEqual(sup2, c1)
        self.assertIsNone(coord.clear("k_1"))
        self.assertEqual(coord.current(now=11.0), c2)
        self.assertEqual(coord.clear("k_2"), c2)
        self.assertFalse(coord.has_pending)

    def test_resolve_reply_once_and_reject_duplicate(self) -> None:
        coord = pc.ConfirmCoordinator()
        coord.register(self._make("k_1", timeout_s=5.0, now=10.0))

        # Unrelated speech leaves it pending.
        self.assertIsNone(coord.resolve_reply("what time is it", now=11.0))
        self.assertTrue(coord.has_pending)

        # First matching reply wins.
        self.assertEqual(coord.resolve_reply("Hey Pip, go ahead!", now=12.0), ("k_1", "approve"))
        self.assertFalse(coord.has_pending)

        # Duplicate reply is ignored.
        self.assertIsNone(coord.resolve_reply("no", now=12.5))
        self.assertFalse(coord.resolve_by_id("k_1", "deny", now=12.5))

    def test_expiry_blocks_late_reply_and_reports_expired(self) -> None:
        coord = pc.ConfirmCoordinator()
        c = self._make("k_exp", timeout_s=3.0, now=10.0)
        coord.register(c)

        self.assertIsNone(coord.expire(now=12.9))
        self.assertEqual(coord.current(now=12.9), c)
        self.assertIsNone(coord.current(now=13.0))
        self.assertEqual(coord.expire(now=13.0), c)
        self.assertIsNone(coord.expire(now=14.0))

        # Late reply after expiry is dropped and clears stale slot.
        coord.register(self._make("k_late", timeout_s=2.0, now=20.0))
        self.assertIsNone(coord.resolve_reply("yes", now=22.0))
        self.assertFalse(coord.has_pending)

    def test_thread_safety_single_winner(self) -> None:
        coord = pc.ConfirmCoordinator()
        coord.register(self._make("k_race", timeout_s=10.0, now=0.0))
        barrier = threading.Barrier(8)
        winners: list[tuple[str, str]] = []
        lock = threading.Lock()

        def worker(phrase: str) -> None:
            barrier.wait()
            res = coord.resolve_reply(phrase, now=1.0)
            if res is not None:
                with lock:
                    winners.append(res)

        threads = [
            threading.Thread(target=worker, args=("yes" if i % 2 == 0 else "no",))
            for i in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0][0], "k_race")

    def test_unrecognized_speech_during_pending_confirm_is_not_queued_to_brain(self) -> None:
        import io
        from pathlib import Path
        import voice_to_brain as vtb

        out = io.StringIO()
        err = io.StringIO()
        bridge = vtb.VoiceToBrain(
            client_exe=Path("freefall-windows.exe"),
            app="brave",
            dry_run=True,
            out=out,
            err=err,
        )
        bridge.awake = True
        self.assertTrue(bridge._handle_client_control("OVERLAY_CONFIRM k_1 60 press enter"))
        # Misheard "Allow." as "Hello." while confirmation is pending must NOT queue a command.
        bridge.handle_line("STATE heard Hello.")
        self.assertEqual(bridge.session_commands, 0)
        self.assertTrue(bridge._confirm.has_pending)
        self.assertIn("ignored 'Hello.'", out.getvalue())

        # Valid "Allow." resolves the pending confirmation without queuing a command.
        bridge.handle_line("STATE heard Allow.")
        self.assertEqual(bridge.session_commands, 0)
        self.assertFalse(bridge._confirm.has_pending)


if __name__ == "__main__":
    unittest.main()
