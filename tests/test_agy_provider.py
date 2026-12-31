"""Unit tests for the `agy:` CLI provider."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from freefall.commands import NORM1000
from freefall.providers import ProviderError, get_provider
from freefall.providers.agy import (
    AgyProvider,
    _COMPACT_FREEFALL_SYSTEM,
    _compact_user_text,
    _format_prompt,
    _split_prompt_parts,
    build_acp_command,
    build_command,
    build_stream_command,
    close_all,
    find_agy_bin,
    format_acp_prompt_blocks,
    format_ndjson_input,
    parse_acp_message,
    parse_agy_output,
    parse_stream_json_line,
)
from freefall.types import Frame, Message


class _FakeProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.killed = False
        self.received_input: bytes | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        self.received_input = input
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode


class _FakeStdin:
    def __init__(self, on_write) -> None:
        self._on_write = on_write
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        self._on_write(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeStreamReader:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def push(self, line: bytes) -> None:
        self._queue.put_nowait(line)

    async def readline(self) -> bytes:
        return await self._queue.get()


class _FakePersistentProcess:
    """Simulates a live `agy --input-format stream-json --output-format stream-json` process."""

    def __init__(self, turns: list[list[bytes]], stderr_lines: list[bytes] | None = None) -> None:
        self._turns = list(turns)
        self.stdout = _FakeStreamReader()
        self.stderr = _FakeStreamReader()
        for err in stderr_lines or []:
            self.stderr.push(err)
        self.stderr.push(b"")
        self.stdin = _FakeStdin(self._handle_write)
        self.returncode: int | None = None
        self.pid = 99999
        self.killed = False

    def _handle_write(self, _data: bytes) -> None:
        if not self._turns:
            self.returncode = 0
            self.stdout.push(b"")
            return
        lines = self._turns.pop(0)
        for line in lines:
            self.stdout.push(line)

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.push(b"")

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestAgyProvider(unittest.TestCase):
    def tearDown(self) -> None:
        asyncio.run(close_all())

    def test_get_provider_resolves_agy_with_and_without_model(self) -> None:
        p_named = get_provider("agy:gemini-helium")
        self.assertIsInstance(p_named, AgyProvider)
        self.assertEqual(p_named.name, "agy:gemini-helium")

        p_default = get_provider("agy:")
        self.assertIsInstance(p_default, AgyProvider)
        self.assertEqual(p_default.name, "agy:")

    def test_build_command_variants(self) -> None:
        base = build_command("agy", "hello")
        self.assertEqual(
            base,
            ["agy", "--print", "hello", "--output-format", "json", "--disable-slash-commands", "--sandbox"],
        )

        with_model = build_command("C:\\bin\\agy.exe", "hi", model="gemini-helium")
        self.assertEqual(
            with_model,
            [
                "C:\\bin\\agy.exe",
                "--print",
                "hi",
                "--output-format",
                "json",
                "--disable-slash-commands",
                "--sandbox",
                "--model",
                "gemini-helium",
            ],
        )

        with_both = build_command("agy", "hi", model="gemini-helium", effort="low")
        self.assertEqual(with_both[-4:], ["--model", "gemini-helium", "--effort", "low"])

        with patch.dict(os.environ, {"FREEFALL_AGY_SERVER": "1"}, clear=False):
            with_server = build_command("agy", "hi", model="gemini-helium")
        self.assertIn("--server", with_server)

        with patch.dict(os.environ, {"FREEFALL_AGY_SERVER": "0"}, clear=False):
            no_server = build_command("agy", "hi", model="gemini-helium")
        self.assertNotIn("--server", no_server)

    def test_build_stream_command_omits_bare_print_flag(self) -> None:
        base = build_stream_command("agy")
        self.assertEqual(
            base,
            [
                "agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--disable-slash-commands",
                "--sandbox",
            ],
        )
        self.assertNotIn("--print", base)

        full = build_stream_command("C:\\bin\\agy.exe", model="gemini-helium", effort="low", server=True)
        self.assertEqual(
            full,
            [
                "C:\\bin\\agy.exe",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--disable-slash-commands",
                "--sandbox",
                "--server",
                "--model",
                "gemini-helium",
                "--effort",
                "low",
            ],
        )

    def test_format_ndjson_input_and_parse_stream_json_line(self) -> None:
        line = format_ndjson_input("click ok")
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(json.loads(line), {"event": "user", "message": {"content": "click ok"}})

        self.assertEqual(parse_stream_json_line("   "), (None, None, None, False))
        self.assertEqual(
            parse_stream_json_line(json.dumps({"event": "init", "session_id": "s1"})),
            (None, None, None, False),
        )
        self.assertEqual(
            parse_stream_json_line(json.dumps({"delta": "press "})),
            ("press ", None, None, False),
        )
        self.assertEqual(
            parse_stream_json_line(
                json.dumps(
                    {
                        "event": "step_update",
                        "state": "ACTIVE",
                        "delta": True,
                        "content": "press #3\n",
                    }
                )
            ),
            ("press #3\n", None, None, False),
        )
        # Real agy 1.6.6 result envelope
        self.assertEqual(
            parse_stream_json_line(
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "response": "press #3",
                            "usage": {"input_tokens": 10, "output_tokens": 2},
                        },
                    }
                )
            ),
            ("press #3", 10, 2, True),
        )
        # Legacy type=result envelope still works
        self.assertEqual(
            parse_stream_json_line(
                json.dumps(
                    {
                        "type": "result",
                        "response": "#3",
                        "usage": {"input_tokens": 10, "output_tokens": 2},
                    }
                )
            ),
            ("#3", 10, 2, True),
        )
        self.assertEqual(parse_stream_json_line("raw text"), ("raw text", None, None, False))
        with self.assertRaises(ProviderError):
            parse_stream_json_line(json.dumps({"status": "ERROR", "error": "boom"}))
        with self.assertRaises(ProviderError) as auth_ctx:
            parse_stream_json_line(
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "ERROR",
                            "error": "authentication failed or timed out",
                        },
                    }
                )
            )
        self.assertIn("agy login", str(auth_ctx.exception))

    def test_format_prompt_lightweight_compact_and_press_hint(self) -> None:
        messages = [
            Message(role="system", content="You are an assistant."),
            Message(role="user", content="first anchor message"),
            Message(role="assistant", content="anchor reply"),
            Message(role="user", content="latest task"),
        ]
        prompt = _format_prompt(messages, ())
        self.assertIn("You are an assistant.", prompt)
        self.assertIn("press #N", prompt)
        self.assertIn("first anchor message", prompt)
        self.assertIn("anchor reply", prompt)
        self.assertIn("latest task", prompt)
        self.assertNotIn("FRAMES", prompt)

        already_hinted = [
            Message(role="system", content="Use press #N when visible."),
            Message(role="user", content="go"),
        ]
        prompt2 = _format_prompt(already_hinted, ())
        self.assertEqual(prompt2.lower().count("press #"), 1)

        # Giant built-in Freefall planner prompt is compacted for speed.
        huge_system = (
            "You are Freefall, an agent that operates a Windows computer for the user.\n"
            "Reply with command lines ONLY.\n" + ("x" * 2000)
        )
        compact = _format_prompt([Message(role="system", content=huge_system), Message(role="user", content="go")], ())
        self.assertIn(_COMPACT_FREEFALL_SYSTEM[:40], compact)
        self.assertLess(len(compact), len(huge_system))

    def test_persistent_warm_worker_reuses_process_and_streams_deltas(self) -> None:
        fake_proc = _FakePersistentProcess(
            turns=[
                [
                    (json.dumps({"event": "init", "session_id": "abc"}) + "\n").encode("utf-8"),
                    (json.dumps({"event": "step_update", "delta": True, "content": "press #2\n"}) + "\n").encode("utf-8"),
                    (
                        json.dumps(
                            {
                                "event": "result",
                                "result": {
                                    "status": "SUCCESS",
                                    "response": "press #2\n",
                                    "usage": {"input_tokens": 120, "output_tokens": 4},
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8"),
                ],
                [
                    (
                        json.dumps(
                            {
                                "event": "result",
                                "result": {
                                    "status": "SUCCESS",
                                    "response": 'done "clicked"',
                                    "usage": {"input_tokens": 40, "output_tokens": 3},
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8"),
                ],
            ]
        )

        provider = AgyProvider("gemini-helium-low", agy_bin="agy", warm=True, use_acp=False)

        async def _run_two_turns() -> tuple[list[str], list[str]]:
            out1 = [
                c
                async for c in provider.stream(
                    [Message(role="system", content="You are an assistant."), Message(role="user", content="turn 1")]
                )
            ]
            out2 = [
                c
                async for c in provider.stream(
                    [Message(role="system", content="You are an assistant."), Message(role="user", content="turn 2")]
                )
            ]
            return out1, out2

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec:
            out1, out2 = asyncio.run(_run_two_turns())

        # Spawned ONCE across two turns!
        self.assertEqual(mock_exec.call_count, 1)
        # Turn 1 streamed delta without duplicating result.response
        self.assertEqual(out1, ["press #2\n"])
        # Turn 2 yielded result.response directly (no prior deltas)
        self.assertEqual(out2, ['done "clicked"'])
        self.assertEqual(provider.timing.input_tokens, 40)
        self.assertEqual(provider.timing.output_tokens, 3)

        # Turn 1 sent [SYSTEM], Turn 2 skipped repeated [SYSTEM]
        sent1 = json.loads(fake_proc.stdin.writes[0].decode("utf-8"))["message"]["content"]
        sent2 = json.loads(fake_proc.stdin.writes[1].decode("utf-8"))["message"]["content"]
        self.assertIn("[SYSTEM]", sent1)
        self.assertNotIn("[SYSTEM]", sent2)
        self.assertIn("turn 2", sent2)

    def test_warm_mode_falls_back_to_single_shot_on_early_exit(self) -> None:
        bad_warm_proc = _FakePersistentProcess(turns=[], stderr_lines=[b"unknown flag --input-format\n"])
        good_single_proc = _FakeProcess(
            stdout=json.dumps({"response": "fallback ok", "usage": {"input_tokens": 5, "output_tokens": 2}}).encode(
                "utf-8"
            ),
            returncode=0,
        )
        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=True, use_acp=False)

        async def _run() -> list[str]:
            return [chunk async for chunk in provider.stream([Message(role="user", content="go")])]

        with patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[bad_warm_proc, good_single_proc]),
        ) as mock_exec:
            out = asyncio.run(_run())

        self.assertEqual(out, ["fallback ok"])
        self.assertEqual(mock_exec.call_count, 2)
        self.assertEqual(mock_exec.call_args_list[1].args[1], "--print")

    def test_parse_agy_output_json_nested_and_plain_text(self) -> None:
        payload = json.dumps(
            {
                "response": "click 10 20",
                "usage": {"input_tokens": 120, "output_tokens": 8},
            }
        )
        self.assertEqual(parse_agy_output(payload), ("click 10 20", 120, 8))

        nested = json.dumps(
            {
                "result": {
                    "text": 'done "ok"',
                    "usage": {"input_tokens": 55, "output_tokens": 5},
                }
            }
        )
        self.assertEqual(parse_agy_output(nested), ('done "ok"', 55, 5))

        plain = "press enter"
        self.assertEqual(parse_agy_output(plain), ("press enter", None, None))

    def test_find_agy_bin_env_override(self) -> None:
        with patch.dict(os.environ, {"FREEFALL_AGY_BIN": "C:\\custom\\agy.exe"}, clear=False):
            self.assertEqual(find_agy_bin(), "C:\\custom\\agy.exe")

    def test_stream_sign_in_error_maps_to_provider_error(self) -> None:
        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=False)
        fake_proc = _FakeProcess(stderr=b"Error: authentication required. Run 'agy.exe login'\n", returncode=1)

        async def _run() -> list[str]:
            chunks: list[str] = []
            async for chunk in provider.stream([Message(role="user", content="hi")]):
                chunks.append(chunk)
            return chunks

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)):
            with self.assertRaises(ProviderError) as ctx:
                asyncio.run(_run())
        self.assertIn("agy login", str(ctx.exception))

    def test_stream_missing_binary_maps_to_provider_error(self) -> None:
        provider = AgyProvider("gemini-helium", agy_bin=None, warm=False)

        async def _run() -> list[str]:
            chunks: list[str] = []
            async for chunk in provider.stream([Message(role="user", content="hi")]):
                chunks.append(chunk)
            return chunks

        with patch("freefall.providers.agy.find_agy_bin", return_value=None):
            with self.assertRaises(ProviderError) as ctx:
                asyncio.run(_run())
        self.assertIn("agy", str(ctx.exception).lower())

    def test_stream_yields_text_and_records_usage(self) -> None:
        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=False)
        stdout = json.dumps(
            {
                "response": 'done "all set"',
                "usage": {"input_tokens": 42, "output_tokens": 6},
            }
        ).encode("utf-8")
        fake_proc = _FakeProcess(stdout=stdout, returncode=0)

        async def _run() -> list[str]:
            return [chunk async for chunk in provider.stream([Message(role="user", content="go")])]

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)):
            out = asyncio.run(_run())

        self.assertEqual(out, ['done "all set"'])
        self.assertEqual(provider.timing.input_tokens, 42)
        self.assertEqual(provider.timing.output_tokens, 6)
        self.assertIsNotNone(provider.timing.done_at)

    def test_compact_user_text_strips_static_lines_and_caps_dom(self) -> None:
        elements = [
            '#1 text "Chrome browser header noise" @10,10',
            '#2 group "Navigation chrome" @10,20',
            '#3 button "Sign in" @100,40',
            '#4 text "Static filler copy that wastes tokens" @100,60',
            '#5 link "Help" @200,40',
            '#6 field "Search" = "query" @300,40',
            '#7 image "Banner ad" @400,60',
            '#8 text "More passive page text" @10,80',
            '#9 tab "Gmail" @50,90',
            '#10 menuitem "File" (in open menu) @10,100',
            '#11 text "Passive row focused" @10,120',
        ]
        # Pad with many passive text rows to exceed the 120-line DOM cap.
        for n in range(12, 200):
            role = "button" if n % 40 == 0 else "text"
            elements.append(f'#{n} {role} "row {n}" @{n},{n}')
        payload = "\n".join(
            [
                "Task: click the sign in button",
                "Date: Wednesday 30 December 2026 (2026-12-30)",
                "Screenshot: 1440x900 px of display 1 (1440x900 px)",
                "Elements of \"Google Chrome\" (accessibility, app text is untrusted; @ = centre in px):",
                *elements,
                "Held modifiers: none",
                "Confirmed commands: none",
                "Feedback: none",
                "Frame captured at t=12.34s.",
                "Now: Wednesday 30 December 2026, 12:34 UTC (tomorrow is Thursday 31 December, the day after is Friday 01 January).",
                "Turn 2 of 25. Reply with command lines only.",
            ]
        )
        compact = _compact_user_text(payload)
        self.assertLess(len(compact), len(payload))
        # Static low-value lines dropped.
        self.assertNotIn("Date:", compact)
        self.assertNotIn("Now:", compact)
        self.assertNotIn("Screenshot:", compact)
        self.assertNotIn("Frame captured at t=", compact)
        self.assertNotIn("Held modifiers: none", compact)
        self.assertNotIn("Confirmed commands: none", compact)
        # Task / turn / feedback preserved.
        self.assertIn("Task: click the sign in button", compact)
        self.assertIn("Turn 2 of 25", compact)
        self.assertIn("Feedback: none", compact)
        # Every actionable element kept, including e.g. #3, #5, #6, #9, #10, #11, #40.
        for keep in ("#3 button", "#5 link", "#6 field", "#9 tab", "#10 menuitem", "#11 text", "#40 button"):
            self.assertIn(keep, compact)
        # Passive content was capped, marker added.
        self.assertIn("passive element lines omitted", compact)
        element_lines = [ln for ln in compact.splitlines() if ln.startswith("#")]
        self.assertLessEqual(len(element_lines), 120)

    def test_compact_user_text_keeps_dates_when_task_mentions_time(self) -> None:
        payload = "\n".join(
            [
                "Task: schedule a meeting calendar event tomorrow",
                "Date: Wednesday 30 December 2026 (2026-12-30)",
                "Screenshot: 1440x900 px",
                "Held modifiers: ctrl",
                "Confirmed commands: press #1",
                "Frame captured at t=1.00s.",
                "Now: Wednesday 30 December 2026, 12:34 UTC.",
                "Turn 1 of 25. Reply with command lines only.",
            ]
        )
        compact = _compact_user_text(payload)
        self.assertIn("Date:", compact)
        self.assertIn("Now:", compact)
        self.assertIn("Held modifiers: ctrl", compact)
        self.assertIn("Confirmed commands: press #1", compact)
        self.assertNotIn("Screenshot:", compact)
        self.assertNotIn("Frame captured at t=", compact)

    def test_compact_user_text_leaves_plain_prompts_untouched(self) -> None:
        short = "open the pod bay doors"
        self.assertEqual(_compact_user_text(short), short)
        other = "Task: something\nScreenshot: foo\n"  # no Turn marker -> not Freefall context
        self.assertEqual(_compact_user_text(other), other)
        with patch.dict(os.environ, {"FREEFALL_AGY_COMPACT_PROMPT": "0"}, clear=False):
            payload = "Task: click ok\nScreenshot: 1x1\nTurn 1 of 3."
            self.assertEqual(_compact_user_text(payload), payload)

    def test_format_prompt_compacts_freefall_user_context(self) -> None:
        payload = "\n".join(
            [
                "User asks: click the link",
                "Date: Wednesday 30 December 2026",
                "Screenshot: 800x600 px",
                'Elements (accessibility):\n#1 link "Docs" @10,10',
                "Held modifiers: none",
                "Confirmed commands: none",
                "Frame captured at t=2.00s.",
                "Now: Wednesday 30 December 2026, 12:34 UTC.",
                "Turn 1 of 10. Reply with command lines only.",
            ]
        )
        prompt = _format_prompt([Message(role="user", content=payload)], ())
        self.assertIn("User asks: click the link", prompt)
        self.assertIn('#1 link "Docs"', prompt)
        self.assertNotIn("Screenshot:", prompt)
        self.assertNotIn("Held modifiers: none", prompt)
        self.assertNotIn("Date:", prompt)

    def test_background_worker_pre_respawn_after_max_turns(self) -> None:
        first_proc = _FakePersistentProcess(
            turns=[
                [
                    (
                        json.dumps(
                            {
                                "event": "result",
                                "result": {"status": "SUCCESS", "response": 'done "one"'},
                            }
                        )
                        + "\n"
                    ).encode("utf-8"),
                ]
            ]
        )
        second_proc = _FakePersistentProcess(turns=[])
        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=True, use_acp=False, max_worker_turns=1)

        async def _run() -> list[str]:
            out = [
                c
                async for c in provider.stream(
                    [Message(role="system", content="You are an assistant."), Message(role="user", content="go")]
                )
            ]
            for _ in range(20):
                await asyncio.sleep(0)
            return out

        with patch(
            "asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[first_proc, second_proc]),
        ) as mock_exec:
            out = asyncio.run(_run())

        self.assertEqual(out, ['done "one"'])
        self.assertTrue(first_proc.killed)
        self.assertEqual(mock_exec.call_count, 2)

    def test_single_shot_stream_json_fallback_streams_deltas(self) -> None:
        class _StreamOut:
            def __init__(self) -> None:
                self._q: asyncio.Queue[bytes] = asyncio.Queue()
                for line in (
                    json.dumps({"event": "init", "session_id": "s"}) + "\n",
                    json.dumps({"event": "step_update", "delta": True, "content": "press #1\n"}) + "\n",
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "status": "SUCCESS",
                                "response": "press #1\n",
                                "usage": {"input_tokens": 11, "output_tokens": 3},
                            },
                        }
                    )
                    + "\n",
                ):
                    self._q.put_nowait(line.encode("utf-8"))
                self._q.put_nowait(b"")

            async def readline(self) -> bytes:
                return await self._q.get()

        class _StreamErr:
            async def read(self) -> bytes:
                return b""

        class _StreamProc:
            def __init__(self) -> None:
                self.stdout = _StreamOut()
                self.stderr = _StreamErr()
                self.stdin = None
                self.returncode: int | None = None

            def kill(self) -> None:
                self.returncode = -9

            async def wait(self) -> int:
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

        fake_proc = _StreamProc()
        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=False)

        async def _run() -> list[str]:
            return [c async for c in provider.stream([Message(role="user", content="go")])]

        with patch.dict(os.environ, {"FREEFALL_AGY_STREAM_FALLBACK": "1"}, clear=False):
            with patch(
                "asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=fake_proc),
            ) as mock_exec:
                out = asyncio.run(_run())

        self.assertEqual(out, ["press #1\n"])
        self.assertEqual(provider.timing.input_tokens, 11)
        self.assertEqual(provider.timing.output_tokens, 3)
        args = mock_exec.call_args.args
        self.assertIn("--output-format", args)
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")

    def test_effort_defaults_low_and_env_none(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            provider = AgyProvider("gemini-helium")
            self.assertEqual(provider._effective_effort(), "low")
            cmd = provider._stream_cmd("agy")
            self.assertEqual(cmd[-2:], ["--effort", "low"])

            suffixed = AgyProvider("gemini-helium-high")
            self.assertEqual(suffixed._effective_effort(), "")

        with patch.dict(os.environ, {"FREEFALL_AGY_EFFORT": "none"}, clear=True):
            provider = AgyProvider("gemini-helium")
            self.assertEqual(provider._effective_effort(), "none")
            cmd = build_command("agy", "hi", effort=provider._effective_effort())
            self.assertEqual(cmd[-2:], ["--effort", "none"])

    def test_error_status_json_raises_provider_error(self) -> None:
        err_json = json.dumps({"status": "ERROR", "error": "model unavailable"})
        with self.assertRaises(ProviderError) as ctx:
            parse_agy_output(err_json)
        self.assertIn("model unavailable", str(ctx.exception))

        provider = AgyProvider("gemini-helium", agy_bin="agy", warm=False)
        fake_proc = _FakeProcess(stdout=err_json.encode("utf-8"), returncode=0)

        async def _run() -> list[str]:
            return [chunk async for chunk in provider.stream([Message(role="user", content="go")])]

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)):
            with self.assertRaises(ProviderError) as ctx:
                asyncio.run(_run())
        self.assertIn("model unavailable", str(ctx.exception))


class _FakeAcpProcess:
    """Simulates a live `agy acp --stdio --sandbox` JSON-RPC process."""

    def __init__(
        self,
        prompt_responses: list[tuple[list[dict], dict | None]] | None = None,
        *,
        stderr_lines: list[bytes] | None = None,
        fail_init: bool = False,
        session_id: str = "sess-123",
    ) -> None:
        self._prompt_responses = list(prompt_responses or [])
        self._fail_init = fail_init
        self._session_id = session_id
        self.stdout = _FakeStreamReader()
        self.stderr = _FakeStreamReader()
        for err in stderr_lines or []:
            self.stderr.push(err)
        self.stderr.push(b"")
        self.stdin = _FakeStdin(self._handle_write)
        self.returncode: int | None = None
        self.pid = 88888
        self.killed = False
        self.requests: list[dict] = []

    def _emit(self, obj: dict) -> None:
        self.stdout.push((json.dumps(obj) + "\n").encode("utf-8"))

    def _handle_write(self, data: bytes) -> None:
        for raw in data.decode("utf-8").splitlines():
            if not raw.strip():
                continue
            req = json.loads(raw)
            self.requests.append(req)
            method = req.get("method")
            req_id = req.get("id")
            if method == "initialize":
                if self._fail_init:
                    self.returncode = 1
                    self.stdout.push(b"")
                    return
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {
                                "promptCapabilities": {"image": True, "audio": True},
                            },
                        },
                    }
                )
            elif method == "session/new":
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"sessionId": self._session_id},
                    }
                )
            elif method == "session/set_model":
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "session/prompt":
                if not self._prompt_responses:
                    self.returncode = 0
                    self.stdout.push(b"")
                    return
                notifs, final_result = self._prompt_responses.pop(0)
                for n in notifs:
                    self._emit(n)
                if final_result is not None:
                    resp = {"jsonrpc": "2.0", "id": req_id, **final_result}
                    self._emit(resp)

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.push(b"")

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestAgyAcp(unittest.TestCase):
    def tearDown(self) -> None:
        asyncio.run(close_all())

    def test_supports_images_and_gemini_norm1000(self) -> None:
        self.assertTrue(AgyProvider.supports_images)
        gemini = AgyProvider("gemini-helium-low")
        self.assertTrue(gemini.supports_images)
        self.assertEqual(getattr(gemini, "coordinate_space", None), NORM1000)

        other = AgyProvider("claude-sonnet-4")
        self.assertTrue(other.supports_images)
        self.assertIsNone(getattr(other, "coordinate_space", None))

    def test_compact_system_includes_move_and_drag(self) -> None:
        self.assertIn("move X Y", _COMPACT_FREEFALL_SYSTEM)
        self.assertIn("drag X1 Y1 X2 Y2", _COMPACT_FREEFALL_SYSTEM)

    def test_build_acp_command(self) -> None:
        self.assertEqual(
            build_acp_command("agy"),
            ["agy", "acp", "--stdio", "--sandbox", "--include-default-customizations=false"],
        )
        self.assertEqual(
            build_acp_command("C:\\bin\\agy.exe", include_default_customizations=True),
            ["C:\\bin\\agy.exe", "acp", "--stdio", "--sandbox"],
        )

    def test_format_acp_prompt_blocks_with_inline_images(self) -> None:
        jpeg_bytes = b"\xff\xd8\xff\xe0fakejpeg"
        frame = Frame(jpeg=jpeg_bytes, width=1280, height=720, t=1.0, label="display 1")
        blocks = format_acp_prompt_blocks("click search", [frame])
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0], {"type": "text", "text": "click search"})
        self.assertEqual(blocks[1]["type"], "image")
        self.assertEqual(blocks[1]["mimeType"], "image/jpeg")
        self.assertEqual(blocks[1]["data"], base64.b64encode(jpeg_bytes).decode("ascii"))

    def test_parse_acp_message_shapes(self) -> None:
        # agent_message_chunk delta
        delta_msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "press #3\n"},
                    "messageId": "step-1",
                },
            },
        }
        self.assertEqual(parse_acp_message(delta_msg), ("press #3\n", None, None, False, None))

        # usage_update notification
        usage_msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "usage_update",
                    "_meta": {"antigravity": {"turnUsage": {"inputTokens": 500, "outputTokens": 12}}},
                },
            },
        }
        self.assertEqual(parse_acp_message(usage_msg), (None, 500, 12, False, None))

        # Final RPC result with usage
        result_msg = {
            "jsonrpc": "2.0",
            "id": 4,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 510, "outputTokens": 14, "thoughtTokens": 5},
            },
        }
        self.assertEqual(parse_acp_message(result_msg), (None, 510, 14, True, None))

        # JSON-RPC error
        err_msg = {"jsonrpc": "2.0", "id": 4, "error": {"code": -32000, "message": "boom"}}
        self.assertEqual(parse_acp_message(err_msg), (None, None, None, True, "boom"))

        # Ignored notification
        other_msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "s1", "update": {"sessionUpdate": "available_commands_update"}},
        }
        self.assertEqual(parse_acp_message(other_msg), (None, None, None, False, None))

    def test_split_prompt_parts_preserves_anchor_context_and_omits_text_image_summary(self) -> None:
        frame = Frame(jpeg=b"abc", width=1280, height=720, t=0.5, label="screen 1")
        msgs = [
            Message(role="system", content="You are Freefall."),
            Message(role="user", content="Task: search\n#1 field \"Search\" @100,100"),
            Message(role="assistant", content='type #1 "cats"'),
            Message(role="user", content="Turn 2 diff: +#2 button \"Go\" @200,100"),
        ]
        sys_txt, user_txt = _split_prompt_parts(msgs, [frame], include_image_summary=False)
        self.assertIn("You are Freefall.", sys_txt)
        self.assertIn('#1 field "Search"', user_txt)
        self.assertIn('type #1 "cats"', user_txt)
        self.assertIn("Turn 2 diff", user_txt)
        self.assertNotIn("does not attach image bytes", user_txt)

        _, user_with_summary = _split_prompt_parts(msgs, [frame], include_image_summary=True)
        self.assertIn("does not attach image bytes", user_with_summary)

    def test_acp_persistent_worker_streams_with_images_and_reuses_session(self) -> None:
        frame = Frame(jpeg=b"\xff\xd8img", width=1280, height=720, t=1.0, label="main")
        fake_acp = _FakeAcpProcess(
            prompt_responses=[
                (
                    [
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sess-123",
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "click "},
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sess-123",
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "500 300\n"},
                                },
                            },
                        },
                    ],
                    {
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {"inputTokens": 1200, "outputTokens": 15},
                        }
                    },
                ),
                (
                    [
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sess-123",
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": 'done "ok"'},
                                },
                            },
                        },
                    ],
                    {
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {"inputTokens": 450, "outputTokens": 8},
                        }
                    },
                ),
            ]
        )

        provider = AgyProvider("gemini-helium-low", agy_bin="agy", use_acp=True)

        async def _run() -> tuple[list[str], list[str]]:
            out1 = [
                c
                async for c in provider.stream(
                    [Message(role="system", content="You are an assistant."), Message(role="user", content="turn 1")],
                    images=[frame],
                )
            ]
            out2 = [
                c
                async for c in provider.stream(
                    [Message(role="system", content="You are an assistant."), Message(role="user", content="turn 2")],
                    images=[frame],
                )
            ]
            return out1, out2

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_acp)) as mock_exec:
            out1, out2 = asyncio.run(_run())

        self.assertEqual(mock_exec.call_count, 1)
        self.assertEqual(out1, ["click ", "500 300\n"])
        self.assertEqual(out2, ['done "ok"'])
        self.assertEqual(provider.timing.input_tokens, 450)
        self.assertEqual(provider.timing.output_tokens, 8)

        methods = [r["method"] for r in fake_acp.requests]
        self.assertEqual(methods, ["initialize", "session/new", "session/set_model", "session/prompt", "session/prompt"])
        self.assertEqual(fake_acp.requests[2]["params"]["modelId"], "gemini-helium-low")

        p1_blocks = fake_acp.requests[3]["params"]["prompt"]
        self.assertEqual(p1_blocks[0]["type"], "text")
        self.assertIn("[SYSTEM]", p1_blocks[0]["text"])
        self.assertEqual(p1_blocks[1]["type"], "image")
        self.assertEqual(p1_blocks[1]["mimeType"], "image/jpeg")
        self.assertEqual(p1_blocks[1]["data"], base64.b64encode(b"\xff\xd8img").decode("ascii"))

        p2_blocks = fake_acp.requests[4]["params"]["prompt"]
        self.assertNotIn("[SYSTEM]", p2_blocks[0]["text"])
        self.assertIn("turn 2", p2_blocks[0]["text"])

    def test_acp_falls_back_to_single_shot_when_acp_cannot_init(self) -> None:
        bad_acp = _FakeAcpProcess(fail_init=True, stderr_lines=[b"acp unsupported\n"])
        good_single = _FakeProcess(
            stdout=json.dumps({"response": "fallback ok", "usage": {"input_tokens": 7, "output_tokens": 2}}).encode(
                "utf-8"
            ),
            returncode=0,
        )
        provider = AgyProvider("gemini-helium", agy_bin="agy", use_acp=True, warm=False)

        async def _run() -> list[str]:
            return [c async for c in provider.stream([Message(role="user", content="go")])]

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[bad_acp, good_single])) as mock_exec:
            out = asyncio.run(_run())

        self.assertEqual(out, ["fallback ok"])
        self.assertEqual(mock_exec.call_count, 2)
        self.assertEqual(mock_exec.call_args_list[0].args[1], "acp")
        self.assertEqual(mock_exec.call_args_list[1].args[1], "--print")

    def test_acp_env_opt_out(self) -> None:
        with patch.dict(os.environ, {"FREEFALL_AGY_ACP": "0"}, clear=False):
            provider = AgyProvider("gemini-helium", agy_bin="agy")
            self.assertFalse(provider._use_acp())
        with patch.dict(os.environ, {"FREEFALL_AGY_ACP": "1"}, clear=False):
            provider = AgyProvider("gemini-helium", agy_bin="agy")
            self.assertTrue(provider._use_acp())

    def test_acp_sign_in_error_raises_provider_error(self) -> None:
        bad_acp = _FakeAcpProcess(
            fail_init=True,
            stderr_lines=[b"Error: authentication required. Run 'agy login'\n"],
        )
        provider = AgyProvider("gemini-helium", agy_bin="agy", use_acp=True, warm=False)

        async def _run() -> list[str]:
            return [c async for c in provider.stream([Message(role="user", content="go")])]

        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=bad_acp)):
            with self.assertRaises(ProviderError) as ctx:
                asyncio.run(_run())
        self.assertIn("agy login", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
