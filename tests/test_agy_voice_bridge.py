"""Unit tests for the live voice -> agy -> overlay bridge."""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import agy_voice_bridge as b


class _FakeProvider:
    """Minimal stand-in for AgyProvider with scripted replies and usage."""

    def __init__(self, replies=()) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.messages: list[list[tuple[str, str]]] = []
        self.timing = SimpleNamespace(input_tokens=None, output_tokens=None)
        self.name = "agy:fake"

    async def stream(self, messages, **kwargs):
        del kwargs
        self.messages.append([(m.role, m.content) for m in messages])
        self.prompts.append(messages[-1].content)
        if not self._replies:
            raise AssertionError("unexpected provider call")
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            self.timing.input_tokens = None
            self.timing.output_tokens = None
            raise reply
        text, in_tok, out_tok = reply
        self.timing.input_tokens = in_tok
        self.timing.output_tokens = out_tok
        yield text


def _run(lines, replies=(), **kwargs):
    provider = _FakeProvider(replies)
    out = io.StringIO()
    err = io.StringIO()
    bridge = b.run_stream(lines, provider, out=out, err=err, **kwargs)
    return bridge, provider, out.getvalue(), err.getvalue()


class TestClassification(unittest.TestCase):
    def test_needs_model_skips_wake_sleep_quit_and_shortcuts(self) -> None:
        for phrase in (
            "hey pip",
            "Hey, Pip!",
            "ok pip",
            "okay pip",
            "go to sleep pip",
            "please go to sleep pip",
            "pip go to sleep",
            "sleep pip",
            "exit",
            "Stop!",
            "draw a circle",
            "circle",
            "draw a box",
            "box",
            "draw an arrow",
            "arrow",
            "highlight",
            "clear",
            "clear screen",
            "hey pip draw a circle",
            "hey pip exit",
            "",
            "   ",
        ):
            with self.subTest(phrase=phrase):
                self.assertFalse(b.needs_model(phrase))

        for phrase in (
            "open the pod bay doors",
            "what is on the screen",
            "highlight the center of the screen",
            "hey pip what is this",
            "hey pip, highlight the center",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(b.needs_model(phrase))

    def test_all_commands_sends_shortcuts_to_model_but_not_wake_sleep_quit(self) -> None:
        self.assertTrue(b.needs_model("draw a circle", all_commands=True))
        self.assertTrue(b.needs_model("clear", all_commands=True))
        self.assertFalse(b.needs_model("hey pip", all_commands=True))
        self.assertFalse(b.needs_model("go to sleep pip", all_commands=True))
        self.assertFalse(b.needs_model("exit", all_commands=True))
        self.assertTrue(b.needs_model("hey pip draw a circle", all_commands=True))
        self.assertFalse(b.needs_model("hey pip exit", all_commands=True))

    def test_strip_wake_prefix(self) -> None:
        self.assertEqual(b.strip_wake_prefix("hey pip what is this"), "what is this")
        self.assertEqual(b.strip_wake_prefix("Hey, Pip, what is this?"), "what is this?")
        self.assertEqual(b.strip_wake_prefix("what is this"), "what is this")
        self.assertEqual(b.strip_wake_prefix("hey pip"), "hey pip")


class TestParseModelReply(unittest.TestCase):
    def test_parse_model_reply_cases(self) -> None:
        cases = [
            ("SHOW circle", ("SHOW circle", "")),
            ("SHOW box\nlook here", ("SHOW box", "look here")),
            ("```\nSHOW box\nlook here\n```", ("SHOW box", "look here")),
            ("```text\nSHOW arrow\nArrow points there\n```", ("SHOW arrow", "Arrow points there")),
            ("Sure! **SHOW arrow** please", ("SHOW arrow", "Sure! please")),
            ("show: highlight\nThis area shows the trend", ("SHOW highlight", "This area shows the trend")),
            ("SHOW clear", ("SHOW clear", "")),
            ("SHOW none", (None, "SHOW none")),
            ("No command here just a friendly reply with many extra words", (None, "No command here just a")),
            ("", (None, "")),
            ("   \n  ", (None, "")),
        ]
        for reply, expected in cases:
            with self.subTest(reply=reply):
                self.assertEqual(b.parse_model_reply(reply), expected)


class TestBridgeStream(unittest.TestCase):
    def test_passthrough_lines_and_model_only_for_unhandled_commands(self) -> None:
        lines = [
            "LEVEL 0.42\n",
            "STATE asleep\n",
            "STATE heard hey pip\n",
            "STATE awake\n",
            "STATE listening\n",
            "STATE heard draw a circle\n",
            "SHOW circle\n",
            "STATE heard open the pod bay doors\n",
            "STATE heard go to sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        bridge, provider, out, err = _run(
            lines,
            [("SHOW box\nBox is around the button", 800, 20)],
        )
        self.assertEqual(
            out.splitlines(),
            [
                "LEVEL 0.42",
                "STATE asleep",
                "STATE heard hey pip",
                "STATE awake",
                "STATE listening",
                "STATE heard draw a circle",
                "SHOW circle",
                "STATE heard open the pod bay doors",
                "SHOW box",
                "STATE heard Box is around the button",
                "STATE heard go to sleep pip",
                "STATE asleep",
                "QUIT",
            ],
        )
        self.assertEqual(err, "")
        self.assertEqual(provider.prompts, ["open the pod bay doors"])
        self.assertEqual(provider.messages[0][0][0], "system")
        self.assertIn("SHOW circle", provider.messages[0][0][1])
        # STATE asleep at the end of the stream resets the wake-to-sleep totals.
        self.assertEqual((bridge.calls, bridge.total_tokens), (0, 0))
        self.assertNotIn("tok", out.lower())

    def test_wake_with_inline_command_sends_remainder_to_model(self) -> None:
        lines = [
            "STATE heard hey pip what is this\n",
            "STATE awake\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        bridge, provider, out, _ = _run(lines, [("SHOW arrow\nArrow points here", 50, 5)])
        self.assertEqual(provider.prompts, ["what is this"])
        self.assertEqual(
            out.splitlines(),
            [
                "STATE heard hey pip what is this",
                "SHOW arrow",
                "STATE heard Arrow points here",
                "STATE awake",
                "STATE asleep",
                "QUIT",
            ],
        )
        self.assertEqual((bridge.calls, bridge.total_tokens), (0, 0))

    def test_show_extraction_in_stream(self) -> None:
        lines = [
            "STATE heard highlight the chart please\n",
            "STATE heard sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        _, provider, out, _ = _run(
            lines,
            [("```\nSHOW highlight\nHere is the highlighted area\n```", 300, 20)],
        )
        self.assertEqual(provider.prompts, ["highlight the chart please"])
        self.assertEqual(
            out.splitlines(),
            [
                "STATE heard highlight the chart please",
                "SHOW highlight",
                "STATE heard Here is the highlighted area",
                "STATE heard sleep pip",
                "STATE asleep",
                "QUIT",
            ],
        )

    def test_all_commands_sends_shortcut_to_model(self) -> None:
        lines = [
            "STATE heard draw a circle\n",
            "STATE heard go to sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        _, provider, out, _ = _run(
            lines,
            [("SHOW circle\nCircle is up", 100, 10)],
            all_commands=True,
        )
        self.assertEqual(provider.prompts, ["draw a circle"])
        self.assertEqual(
            out.splitlines(),
            [
                "STATE heard draw a circle",
                "SHOW circle",
                "STATE heard Circle is up",
                "STATE heard go to sleep pip",
                "STATE asleep",
                "QUIT",
            ],
        )

    def test_lines_after_quit_are_not_processed(self) -> None:
        lines = [
            "QUIT\n",
            "STATE heard should not reach model\n",
            "SHOW box\n",
        ]
        _, provider, out, _ = _run(lines, [])
        self.assertEqual(out.splitlines(), ["QUIT"])
        self.assertEqual(provider.prompts, [])

    def test_provider_error_is_logged_and_stream_continues(self) -> None:
        lines = [
            "STATE heard do something\n",
            "STATE heard sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        bridge, _, out, err = _run(
            lines,
            [RuntimeError("agy requires sign-in. Run `agy login` in your terminal")],
            show_tokens=True,
        )
        self.assertEqual(
            out.splitlines(),
            [
                "STATE heard do something (0 tok)",
                "STATE heard sleep pip (0 tok)",
                "STATE asleep",
                "QUIT",
            ],
        )
        self.assertIn("provider error", err)
        self.assertIn("agy login", err)
        self.assertNotIn("session:", err)
        self.assertEqual((bridge.calls, bridge.total_tokens), (0, 0))

    def test_show_tokens_off_emits_no_token_text(self) -> None:
        lines = [
            "STATE asleep\n",
            "STATE heard hey pip\n",
            "STATE awake\n",
            "STATE heard first question\n",
            "STATE heard second question\n",
            "STATE heard go to sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        bridge, provider, out, err = _run(
            lines,
            [("SHOW box\nFirst reply", 1000, 200), ("SHOW circle\nSecond reply", 30, 10)],
            show_tokens=False,
        )
        self.assertNotIn("tok", out.lower())
        self.assertNotIn("session", err.lower())
        self.assertEqual(err, "")
        self.assertEqual(len(provider.prompts), 2)
        self.assertEqual((bridge.calls, bridge.total_tokens), (0, 0))
        self.assertIn("STATE asleep", out.splitlines())
        self.assertNotIn("STATE asleep 1,240 tok (2 calls)", out)

    def test_show_tokens_on_shows_totals_sleep_summary_and_resets(self) -> None:
        lines = [
            "STATE asleep\n",
            "STATE heard hey pip\n",
            "STATE awake\n",
            "STATE heard first question\n",
            "STATE heard second question\n",
            "STATE heard go to sleep pip\n",
            "STATE asleep\n",
            "STATE heard hey pip\n",
            "STATE awake\n",
            "STATE heard third question\n",
            "STATE heard sleep pip\n",
            "STATE asleep\n",
            "QUIT\n",
        ]
        replies = [
            ("SHOW box\nFirst reply", 1000, 200),
            ("SHOW circle\nSecond reply", 30, 10),
            ("SHOW arrow\nThird reply", 50, 5),
        ]
        bridge, provider, out, err = _run(lines, replies, show_tokens=True)
        self.assertEqual(
            out.splitlines(),
            [
                "STATE asleep",
                "STATE heard hey pip (0 tok)",
                "STATE awake (0 tok)",
                "STATE heard first question (0 tok)",
                "SHOW box",
                "STATE heard First reply (1,200 tok)",
                "STATE heard second question (1,200 tok)",
                "SHOW circle",
                "STATE heard Second reply (1,240 tok)",
                "STATE heard go to sleep pip (1,240 tok)",
                "STATE asleep 1,240 tok (2 calls)",
                "STATE heard hey pip (0 tok)",
                "STATE awake (0 tok)",
                "STATE heard third question (0 tok)",
                "SHOW arrow",
                "STATE heard Third reply (55 tok)",
                "STATE heard sleep pip (55 tok)",
                "STATE asleep 55 tok (1 call)",
                "QUIT",
            ],
        )
        self.assertEqual(len(provider.prompts), 3)
        self.assertIn("session: 2 calls, 1,240 tokens (1,030 in / 210 out) [agy:gemini-helium-low]", err)
        self.assertIn("session: 1 call, 55 tokens (50 in / 5 out) [agy:gemini-helium-low]", err)
        self.assertEqual(err.count("session:"), 2)
        # After the second sleep reset, the session totals start from zero again.
        self.assertEqual((bridge.calls, bridge.input_tokens, bridge.output_tokens), (0, 0, 0))

    def test_show_tokens_on_quit_before_sleep_logs_pending_summary(self) -> None:
        lines = [
            "STATE heard hey pip\n",
            "STATE awake\n",
            "STATE heard something\n",
            "QUIT\n",
        ]
        _, _, out, err = _run(lines, [("SHOW box\nDone", 70, 7)], show_tokens=True, model="M")
        self.assertEqual(out.splitlines()[-1], "QUIT")
        self.assertIn("session ended before sleep: 1 call, 77 tokens (70 in / 7 out)", err)
        self.assertIn("[agy:M]", err)


class TestCli(unittest.TestCase):
    def test_cli_defaults(self) -> None:
        args = b.build_parser().parse_args([])
        self.assertEqual(args.model, "gemini-helium-low")
        self.assertFalse(args.show_tokens)
        self.assertFalse(args.all_commands)
        self.assertFalse(args.dry_run)

    def test_dry_run_uses_mock_provider_and_prints_protocol_lines(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with patch.object(b, "make_provider", side_effect=AssertionError("dry-run must not build a real provider")):
            rc = b.main(
                ["--dry-run"],
                stdin=io.StringIO("STATE heard real stdin should be ignored\n"),
                stdout=out,
                stderr=err,
            )
        self.assertEqual(rc, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "STATE asleep")
        self.assertEqual(lines[-1], "QUIT")
        self.assertIn("SHOW circle", lines)
        self.assertIn("SHOW highlight", lines)
        self.assertIn("SHOW box", lines)
        self.assertIn("STATE awake", lines)
        self.assertIn("STATE asleep", lines)
        self.assertNotIn("tok", out.getvalue().lower())
        self.assertIn("dry-run", err.getvalue())
        self.assertIn("dry-run: OK", err.getvalue())

    def test_dry_run_show_tokens_summarizes_and_resets(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        rc = b.main(["--dry-run", "--show-tokens"], stdout=out, stderr=err)
        self.assertEqual(rc, 0)
        lines = out.getvalue().splitlines()
        self.assertIn("STATE awake (0 tok)", lines)
        self.assertIn("STATE asleep 866 tok (2 calls)", lines)
        self.assertIn("STATE asleep 433 tok (1 call)", lines)
        self.assertIn("session: 2 calls, 866 tokens (824 in / 42 out)", err.getvalue())
        self.assertIn("session: 1 call, 433 tokens (412 in / 21 out)", err.getvalue())

    def test_dry_run_with_model_argument(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        rc = b.main(["--dry-run", "--model", "gemini-helium-high"], stdout=out, stderr=err)
        self.assertEqual(rc, 0)
        self.assertIn("agy:gemini-helium-high", err.getvalue())


if __name__ == "__main__":
    unittest.main()
