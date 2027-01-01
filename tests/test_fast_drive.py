"""Offline tests for the FastDriveLoop planner, compiler and verifier.

No network, no real screen, no OS input: fake frame ring, executor and
scripted vision providers only.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

from freefall.brain.drive_plan import (
    FAST_DRIVE_SYSTEM_PROMPT,
    MAX_BATCH_COMMANDS,
    browser_navigation,
    build_turn_prompt,
    compile_actions,
    parse_plan_response,
)
from freefall.brain.drive_verify import (
    VERIFY_SYSTEM_PROMPT,
    VerifyOutcome,
    frame_diff_fraction,
    verify_completion,
)
from freefall.brain.fast_drive import FastDriveBrain
from freefall.brain.loop import BrainConfig
from freefall.clock import SessionClock
from freefall.commands import Command, parse_line
from freefall.types import Frame


def _frame(jpeg: bytes = b"frame-0", width: int = 1280, height: int = 720, t: float = 0.0) -> Frame:
    return Frame(jpeg, width, height, t)


class FakeRing:
    def __init__(self, frame: Frame | None = None):
        self._frames: list[Frame] = []
        self._seq = 0
        self._waiters: list[tuple] = []
        if frame is not None:
            self.push(frame)

    def push(self, frame: Frame) -> Frame:
        self._seq += 1
        frame.seq = self._seq
        self._frames.append(frame)
        waiters, self._waiters = self._waiters, []
        for predicate, event in waiters:
            try:
                if predicate(frame):
                    event.set()
            except Exception:
                pass
        return frame

    def newest(self) -> Frame | None:
        return self._frames[-1] if self._frames else None

    def latest(self, n: int = 1) -> list[Frame]:
        return list(self._frames[-n:]) if n > 0 else []

    async def wait_for(self, predicate, timeout: float, poll=None):
        current = self.newest()
        if current is not None and predicate(current):
            return current
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            current = self.newest()
            if current is not None and predicate(current):
                return current
            event = asyncio.Event()
            entry = (predicate, event)
            self._waiters.append(entry)
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except asyncio.TimeoutError:
                return None
            finally:
                if entry in self._waiters:
                    self._waiters.remove(entry)


class BaseExecutor:
    def __init__(self, ring: FakeRing, *, same_bytes: bool = False, push_fresh: bool = True):
        self.ring = ring
        self.same_bytes = same_bytes
        self.push_fresh = push_fresh
        self.executed: list[str] = []
        self.batches: list[list[str]] = []
        self._image = 0

    def _push_after(self) -> None:
        if not self.push_fresh:
            return
        prev = self.ring.newest()
        if prev is None:
            return
        if self.same_bytes:
            jpeg = prev.jpeg
        else:
            self._image += 1
            jpeg = f"frame-after-{self._image}".encode()
        self.ring.push(Frame(jpeg, prev.width, prev.height, prev.t + 0.1))

    @staticmethod
    def _ok(cmd: Command):
        return SimpleNamespace(command=cmd, error=None, refusal_detail=None)


class BatchExecutor(BaseExecutor):
    async def execute(self, cmd, frame):
        self.executed.append(cmd.raw)
        self._push_after()
        return self._ok(cmd)

    async def execute_batch(self, commands, frame):
        lines = [cmd.raw for cmd in commands]
        self.batches.append(lines)
        self.executed.extend(lines)
        self._push_after()
        return [self._ok(cmd) for cmd in commands]


class SequentialExecutor(BaseExecutor):
    async def execute(self, cmd, frame):
        self.executed.append(cmd.raw)
        self._push_after()
        return self._ok(cmd)


class NackBatchExecutor(BatchExecutor):
    def __init__(self, ring: FakeRing, stop_error: str = "user-input"):
        super().__init__(ring)
        self.stop_error = stop_error

    async def execute_batch(self, commands, frame):
        self.batches.append([cmd.raw for cmd in commands])
        results = []
        for index, cmd in enumerate(commands):
            self.executed.append(cmd.raw)
            if index == 1:
                results.append(SimpleNamespace(command=cmd, error=self.stop_error, refusal_detail=None))
                break
            results.append(self._ok(cmd))
        return results


class NackSequentialExecutor(SequentialExecutor):
    def __init__(self, ring: FakeRing, fail_index: int, stop_error: str = "escape"):
        super().__init__(ring)
        self.fail_index = fail_index
        self.stop_error = stop_error

    async def execute(self, cmd, frame):
        index = len(self.executed)
        self.executed.append(cmd.raw)
        if index == self.fail_index:
            return SimpleNamespace(command=cmd, error=self.stop_error, refusal_detail=None)
        return self._ok(cmd)


class ScriptedProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, name: str, plans=(), verifications=()):
        self.name = name
        self.plans = list(plans)
        self.verifications = list(verifications) or ['{"verified": true, "confidence": 0.9, "missing": ""}']
        self.plan_calls: list[dict] = []
        self.verify_calls: list[dict] = []
        self.calls: list[dict] = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens: int = 800):
        record = {"messages": list(messages), "images": list(images), "max_tokens": max_tokens}
        self.calls.append(record)
        is_verify = max_tokens == 120 or (bool(messages) and messages[0].content == VERIFY_SYSTEM_PROMPT)
        if is_verify:
            self.verify_calls.append(record)
            index = min(len(self.verify_calls) - 1, len(self.verifications) - 1)
            text = self.verifications[index]
        else:
            self.plan_calls.append(record)
            if not self.plans:
                text = '{"say": "", "actions": [], "done": true, "summary": "done"}'
            else:
                index = min(len(self.plan_calls) - 1, len(self.plans) - 1)
                text = self.plans[index]
        for start in range(0, len(text), 23):
            yield text[start : start + 23]


def plan_json(*, say: str = "", actions=None, done: bool = False, summary: str = "") -> str:
    return json.dumps({"say": say, "actions": actions or [], "done": done, "summary": summary})


def house_scene(*, click_canvas: bool = True, with_roof: bool = True, with_door: bool = True):
    shapes = [
        {"kind": "rect", "x1": 0.25, "y1": 0.55, "x2": 0.75, "y2": 0.85},  # walls
        {"kind": "rect", "x1": 0.58, "y1": 0.62, "x2": 0.68, "y2": 0.72},  # window 1
        {"kind": "rect", "x1": 0.32, "y1": 0.62, "x2": 0.42, "y2": 0.72},  # window 2
        {"kind": "rect", "x1": 0.62, "y1": 0.3, "x2": 0.7, "y2": 0.52},  # chimney
    ]
    if with_roof:
        shapes.append({"kind": "polyline", "points": [[0.25, 0.55], [0.5, 0.3], [0.75, 0.55]]})
    if with_door:
        shapes.append({"kind": "rect", "x1": 0.45, "y1": 0.68, "x2": 0.55, "y2": 0.85})
    return {
        "op": "draw_scene",
        "app": "excalidraw",
        "canvas": [120, 120, 880, 920],
        "click_canvas": click_canvas,
        "shapes": shapes,
    }


class DrivePlanTests(unittest.TestCase):
    def test_navigation_replaces_blank_in_active_profile(self):
        for new in (False, True):
            cmds = compile_actions([{"op": "navigate_url", "url": "example.com", "new_tab": new}], 1280, 720)
            self.assertEqual(cmds, (["press ctrl+t", "wait 100"] if new else []) + [
                "press ctrl+l", "press backspace", 'type "https://example.com"', "press enter", "wait 2400",
            ])
            for line in cmds:
                self.assertIsInstance(parse_line(line, width=1280, height=720), Command)
        self.assertFalse(compile_actions([{"op": "navigate_url", "url": "not a url"}], 1280, 720))

    def test_address_bar_repair_preserves_non_navigation_typing(self):
        actions = [{"op": "click", "x": 500, "y": 58}, {"op": "type", "text": "https://example.com"},
                   {"op": "press", "key": "enter"}, {"op": "wait", "ms": 2000}]
        repaired = browser_navigation(actions, "Go to example.com using the address bar")
        self.assertEqual(repaired, [{"op": "navigate_url", "url": "https://example.com", "new_tab": False}])
        self.assertEqual(browser_navigation(actions, "Send this link in chat"), actions)
        self.assertTrue(browser_navigation([{"op": "open", "target": "example.com"}], "Open a new tab")[0]["new_tab"])
        actions[0]["y"] = 700
        self.assertEqual(browser_navigation(actions, "Paste below the address bar"), actions)

    def test_compact_scene_shares_endpoints(self):
        cmds = compile_actions([{"op": "draw_scene", "app": "excalidraw", "shapes": [
            ["rect", .2, .4, .8, .9], ["line", .2, .4, .5, .1],
        ]}], 1280, 720)
        rect, line = [line.split() for line in cmds if line.startswith("drag ")]
        self.assertEqual(rect[1:3], line[1:3])
        self.assertEqual(cmds[-1], "press escape")

    def test_compact_polyline_triangle_and_circle_compile(self):
        cmds = compile_actions([{"op": "draw_scene", "app": "excalidraw", "shapes": [
            ["polyline", [[0.2, 0.4], [0.5, 0.1], [0.8, 0.4]]],
            ["triangle", [[0.1, 0.8], [0.5, 0.2], [0.9, 0.8]]],
            ["circle", 0.5, 0.5, 0.1],
        ]}], 1280, 720)
        drags = [c for c in cmds if c.startswith("drag ")]
        # polyline = 2 drags, closed triangle = 3 drags, circle = 1 drag -> 6 drags
        self.assertEqual(len(drags), 6, cmds)
        self.assertIn("press 6", cmds)
        self.assertIn("press 4", cmds)

    def test_draw_scene_excalidraw_tool_keys_and_freehand(self):
        actions = [
            {
                "op": "draw_scene",
                "app": "excalidraw",
                "canvas": [100, 100, 900, 900],
                "click_canvas": False,
                "shapes": [
                    {"kind": "rect", "x1": 0.1, "y1": 0.1, "x2": 0.3, "y2": 0.3},
                    {"kind": "diamond", "x1": 0.4, "y1": 0.1, "x2": 0.6, "y2": 0.3},
                    {"kind": "ellipse", "x1": 0.7, "y1": 0.1, "x2": 0.9, "y2": 0.3},
                    {"kind": "arrow", "x1": 0.1, "y1": 0.4, "x2": 0.3, "y2": 0.4},
                    {"kind": "line", "x1": 0.4, "y1": 0.4, "x2": 0.6, "y2": 0.4},
                    {"kind": "polyline", "points": [[0.1, 0.6], [0.3, 0.5], [0.5, 0.6]]},
                    {"kind": "freehand", "points": [[0.6, 0.6], [0.7, 0.7], [0.8, 0.6]]},
                ],
            }
        ]
        cmds = compile_actions(actions, 1280, 720)
        self.assertEqual(cmds[0], "press 2")
        self.assertTrue(cmds[1].startswith("drag "))
        self.assertEqual(cmds[2], "press 3")
        self.assertTrue(cmds[3].startswith("drag "))
        self.assertEqual(cmds[4], "press 4")
        self.assertTrue(cmds[5].startswith("drag "))
        self.assertEqual(cmds[6], "press 5")  # arrow
        self.assertTrue(cmds[7].startswith("drag "))
        self.assertEqual(cmds[8], "press 6")  # line, never 5
        self.assertTrue(cmds[9].startswith("drag "))
        # polyline: two consecutive segments, each press 6 then drag
        self.assertEqual(cmds[10], "press 6")
        self.assertTrue(cmds[11].startswith("drag "))
        self.assertEqual(cmds[12], "press 6")
        self.assertTrue(cmds[13].startswith("drag "))
        # Arrow is the only thing that may use tool 5; line + polyline use 6.
        self.assertEqual(cmds.count("press 5"), 1)
        self.assertEqual(cmds.count("press 6"), 3)
        # freehand -> press 7, move, hold, moves, release
        self.assertEqual(cmds[14], "press 7")
        self.assertTrue(cmds[15].startswith("move "))
        self.assertEqual(cmds[16], "hold mouse left")
        self.assertTrue(cmds[17].startswith("move "))
        self.assertTrue(cmds[18].startswith("move "))
        self.assertEqual(cmds[19], "release mouse")
        self.assertEqual(cmds[20], "press escape")
        self.assertEqual(len(cmds), 21)
        for line in cmds:
            self.assertIsInstance(parse_line(line, width=1280, height=720), Command, line)

    def test_house_scene_compiles_in_one_batch_and_clamps_pixels(self):
        cmds = compile_actions([house_scene()], 1000, 600)
        self.assertEqual(cmds[:4], ["press escape", "click 788 417", "press escape", "wait 70"])
        self.assertEqual(cmds[-1], "press escape")
        self.assertLessEqual(len(cmds), MAX_BATCH_COMMANDS)
        self.assertNotIn("press 5", cmds)
        self.assertGreaterEqual(cmds.count("press 2"), 5)  # walls, 2 windows, chimney, door
        self.assertGreaterEqual(cmds.count("press 6"), 2)  # pitched roof polyline segments
        for line in cmds:
            self.assertIsInstance(parse_line(line, width=1000, height=600), Command, line)

        clamped = compile_actions(
            [
                {"op": "click", "x": -500, "y": 5000, "button": "left", "count": 1},
                {"op": "drag", "x1": -100, "y1": -100, "x2": 5000, "y2": 5000},
                {
                    "op": "draw_scene",
                    "app": "excalidraw",
                    "click_canvas": False,
                    "shapes": [{"kind": "line", "x1": -2, "y1": -2, "x2": 3, "y2": 3}],
                },
            ],
            1000,
            600,
        )
        for line in clamped:
            parsed = parse_line(line, width=1000, height=600)
            self.assertIsInstance(parsed, Command, line)
            for key, value in parsed.args.items():
                if key in ("x", "x1", "x2"):
                    self.assertGreaterEqual(value, 1, line)
                    self.assertLessEqual(value, 998, line)
                if key in ("y", "y1", "y2"):
                    self.assertGreaterEqual(value, 1, line)
                    self.assertLessEqual(value, 598, line)

    def test_batch_cap_keeps_freehand_release_and_never_exceeds_limit(self):
        shapes = [{"kind": "freehand", "points": [[i / 200, i / 200] for i in range(200)]}]
        cmds = compile_actions(
            [{"op": "draw_scene", "app": "excalidraw", "click_canvas": False, "shapes": shapes}],
            1280,
            720,
        )
        self.assertEqual(len(cmds), MAX_BATCH_COMMANDS)
        self.assertEqual(cmds[-2:], ["release mouse", "press escape"])
        for line in cmds:
            self.assertIsInstance(parse_line(line, width=1280, height=720), Command, line)

    def test_parse_plan_response_handles_fences_prose_and_raw_fallback(self):
        fenced = 'Here you go:\n```json\n{"say":"hi","actions":[{"op":"wait","ms":10}],"done":false,"summary":""}\n```\nthanks'
        plan = parse_plan_response(fenced)
        self.assertEqual(plan.say, "hi")
        self.assertEqual(plan.actions, [{"op": "wait", "ms": 10}])
        self.assertFalse(plan.done)

        prose = 'sure! {"done": true, "summary": "ok"} trailing'
        plan2 = parse_plan_response(prose)
        self.assertTrue(plan2.done)
        self.assertEqual(plan2.summary, "ok")

        malformed = 'not json { broken\nclick 10 10\ntype "hello"\nsay "working"\ndone "finished"\n'
        plan3 = parse_plan_response(malformed)
        self.assertTrue(plan3.done)
        self.assertEqual(plan3.summary, "finished")
        self.assertEqual(plan3.say, "working")
        self.assertIn("click 10 10", plan3.commands)
        self.assertIn('type "hello"', plan3.commands)

    def test_prompt_is_compact_and_starts_with_stable_prefix(self):
        task = "Draw a house"
        frame = _frame()
        first = build_turn_prompt(task, frame, 1, 4, history=[], feedback=[], hints=["Be neat"])
        second = build_turn_prompt(
            task,
            frame,
            2,
            4,
            history=["Turn 1: ran click 10 10"],
            feedback=["roof missing"],
            hints=["Be neat"],
        )
        stable_prefix = first.split("\n\nTurn ")[0]
        self.assertTrue(first.startswith(stable_prefix))
        self.assertTrue(second.startswith(stable_prefix))
        self.assertIn("Draw a house", first)
        self.assertIn("0-1000", first)
        self.assertIn("roof missing", second)


class DriveVerifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_after_only_without_distinct_before(self):
        after = _frame(b"focused")
        for before in (None, _frame(b"focused")):
            provider = ScriptedProvider("vision")
            outcome = await verify_completion(provider, "Open Brave", "", before, after, [], False)
            self.assertTrue(outcome.verified)
            call = provider.verify_calls[0]
            self.assertEqual(call["images"], [after])
            self.assertNotIn("BEFORE", call["messages"][-1].content)

    def test_frame_diff_fraction_identical_and_dummy_bytes(self):
        self.assertEqual(frame_diff_fraction(_frame(b"same"), _frame(b"same", t=1.0)), 0.0)
        self.assertEqual(frame_diff_fraction(_frame(b"a"), _frame(b"b", t=1.0)), 1.0)
        self.assertEqual(frame_diff_fraction(None, _frame(b"a")), 1.0)
        self.assertEqual(frame_diff_fraction(_frame(b"a"), None), 1.0)

    async def test_stage1_unchanged_screen_blocks_candidate_done_without_vision_call(self):
        provider = ScriptedProvider("vision", verifications=['{"verified": true, "confidence": 1.0}'])
        outcome = await verify_completion(
            provider,
            "Draw a house",
            "Drew it",
            _frame(b"same"),
            _frame(b"same", t=1.0),
            [],
            True,
        )
        self.assertIsInstance(outcome, VerifyOutcome)
        self.assertFalse(outcome.verified)
        self.assertEqual(outcome.confidence, 0.0)
        self.assertIn("did not change at all", outcome.missing)
        self.assertEqual(provider.calls, [])

    async def test_stage2_fail_closed_on_false_bad_text_and_exception(self):
        provider = ScriptedProvider(
            "vision",
            verifications=['{"verified": false, "confidence": 0.0, "missing": "roof and door missing"}'],
        )
        outcome = await verify_completion(
            provider, "Draw", "Drew", _frame(b"a"), _frame(b"b", t=1.0), [], True
        )
        self.assertFalse(outcome.verified)
        self.assertEqual(outcome.missing, "roof and door missing")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(provider.calls[0]["max_tokens"], 220)
        self.assertEqual([f.jpeg for f in provider.calls[0]["images"]], [b"a", b"b"])
        self.assertIn("Image 1 is BEFORE the actions; Image 2 is AFTER the actions",
                      provider.calls[0]["messages"][-1].content)

        bad = ScriptedProvider("vision", verifications=["not json at all"])
        outcome2 = await verify_completion(
            bad, "Draw", "Drew", _frame(b"a"), _frame(b"b", t=1.0), [], True
        )
        self.assertFalse(outcome2.verified)
        self.assertEqual(outcome2.missing, "Could not visually verify completion.")

        class Raises:
            name = "boom"
            supports_images = True
            supports_audio_in = False

            async def stream(self, *args, **kwargs):
                raise RuntimeError("network down")
                yield ""  # pragma: no cover

        outcome3 = await verify_completion(
            Raises(), "Draw", "Drew", _frame(b"a"), _frame(b"b", t=1.0), [], True
        )
        self.assertFalse(outcome3.verified)
        self.assertEqual(outcome3.missing, "Could not visually verify completion.")


class FastDriveLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_clear_shortcuts_execute_in_one_batch(self):
        for key in ("delete", "del", "backspace", "bksp"):
            with self.subTest(key=key):
                ring = FakeRing(_frame())
                executor = BatchExecutor(ring)
                actions = [{"op": "press", "key": k} for k in ("ctrl+a", key)]
                provider = ScriptedProvider("primary", plans=[plan_json(actions=actions, done=True)])
                brain = FastDriveBrain(provider, executor, ring, SessionClock())
                self.assertEqual((await brain.run("Clear the canvas")).status, "done")
                self.assertEqual(executor.batches, [["press ctrl+a", f"press {key}"]])

    async def test_batch_reports_all_nonempty_refusals(self):
        ring = FakeRing(_frame())
        events = []
        errors = ["benchmark: shortcut outside disposable browser", "skipped: earlier command in batch failed"]

        class Refused(BatchExecutor):
            async def execute_batch(self, commands, frame):
                self._push_after()
                return [self._ok(commands[0]), *[{"error": e} for e in errors]]

        actions = [{"op": "press", "key": k} for k in ("ctrl+a", "delete", "escape")]
        provider = ScriptedProvider("primary", plans=[plan_json(actions=actions, done=True)])
        brain = FastDriveBrain(provider, Refused(ring), ring, SessionClock(),
                               config=BrainConfig(max_turns=1),
                               telemetry=SimpleNamespace(event=lambda name, **kw: events.append((name, kw))))
        await brain.run("Clear the canvas")
        batch = dict(events)["fast_drive_batch"]
        self.assertTrue(batch["failed"])
        self.assertEqual(batch["errors"], errors)
        self.assertFalse(provider.verify_calls)

    async def test_verifier_gets_latest_pre_dispatch_and_final_frames(self):
        ring = FakeRing(_frame())

        class DuringPlanning(ScriptedProvider):
            async def stream(self, *args, **kwargs):
                if not self.calls:
                    ring.push(_frame(b"pre"))
                async for chunk in super().stream(*args, **kwargs):
                    yield chunk

        class MidBatch(BatchExecutor):
            async def execute_batch(self, commands, frame):
                ring.push(Frame(b"modal", 1280, 720, 5, meta={"client_ts": 1.9}))
                asyncio.get_running_loop().call_soon(
                    ring.push, Frame(b"final", 1280, 720, 6, meta={"client_ts": 2.1})
                )
                return [SimpleNamespace(error=None, posted_client_t=2.0) for _ in commands]

        provider = DuringPlanning("primary", plans=[plan_json(actions=[house_scene()], done=True)])
        brain = FastDriveBrain(provider, MidBatch(ring), ring, SessionClock())
        result = await brain.run("draw")
        self.assertEqual(result.status, "done")
        self.assertEqual([f.jpeg for f in provider.verify_calls[0]["images"]], [b"pre", b"final"])

    async def test_receipt_boundary_rejects_stale_and_missing_timestamps(self):
        ring = FakeRing(_frame())
        brain = FastDriveBrain(ScriptedProvider("primary"), BatchExecutor(ring), ring, SessionClock())
        brain._last_receipt = 2.0
        for meta in ({}, {"client_ts": 1.9}, {"client_ts": 2.0}):
            ring.push(Frame(b"old", 1280, 720, 10, meta=meta))
            self.assertIsNone(await brain._wait_fresh(1, 0))
        ring.push(Frame(b"fresh", 1280, 720, 11, meta={"client_ts": 2.001}))
        self.assertEqual((await brain._wait_fresh(1, 0)).jpeg, b"fresh")

    async def test_no_new_pixels_no_vision_tokens(self):
        ring = FakeRing(_frame())
        events = []
        provider = ScriptedProvider("primary", plans=[plan_json(actions=[house_scene()], done=True)])
        provider.timing = SimpleNamespace(input_tokens=1200, output_tokens=123)
        brain = FastDriveBrain(provider, BatchExecutor(ring, same_bytes=True), ring, SessionClock(),
                               config=BrainConfig(max_turns=1),
                               telemetry=SimpleNamespace(event=lambda name, **kw: events.append((name, kw))))
        self.assertEqual((await brain.run("draw")).status, "unverified")
        verify = dict(events)["fast_drive_verify"]
        self.assertEqual((verify["in_tokens"], verify["out_tokens"]), (0, 0))
        self.assertFalse(verify["vision_called"])

    async def test_happy_path_house_in_two_turns_one_batch_and_no_confirmations(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = BatchExecutor(ring)
        provider = ScriptedProvider(
            "primary",
            plans=[
                plan_json(
                    say="Opening Excalidraw",
                    actions=[{"op": "open", "target": "https://excalidraw.com"}],
                ),
                plan_json(
                    say="Drawing the house",
                    actions=[house_scene()],
                    done=True,
                    summary="Drew a house on Excalidraw",
                ),
            ],
            verifications=['{"verified": true, "confidence": 0.92, "missing": ""}'],
        )
        shown: list[str] = []

        async def say_fn(text: str):
            shown.append(text)

        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=4, max_seconds=30),
            say_fn=say_fn,
        )
        result = await brain.run("Draw a house on Excalidraw")

        self.assertEqual(result.status, "done")
        self.assertEqual(result.verified_p, 0.92)
        self.assertLessEqual(result.turns, 3)
        self.assertEqual(result.turns, 2)
        self.assertEqual(brain.said, ["Opening Excalidraw", "Drawing the house"])
        self.assertEqual(shown, brain.said)
        self.assertEqual(brain.typed_task, False)
        self.assertIsNone(brain.drive_grant)

        # Turn 1 is one open batch; turn 2 is ONE batch for the entire house.
        self.assertEqual(len(executor.batches), 2)
        self.assertEqual(executor.batches[0], ['open "https://excalidraw.com"'])
        house_batches = [b for b in executor.batches if any("press 2" in line for line in b)]
        self.assertEqual(len(house_batches), 1)
        house_lines = house_batches[0]
        self.assertNotIn("press 5", house_lines)
        self.assertGreaterEqual(sum(1 for line in house_lines if line == "press 2"), 5)
        self.assertGreaterEqual(sum(1 for line in house_lines if line == "press 6"), 2)
        self.assertLessEqual(len(house_lines), MAX_BATCH_COMMANDS)
        # No confirmation step can appear: every run line is an ordinary command.
        self.assertEqual(result.commands, sum(len(b) for b in executor.batches))
        self.assertEqual(len(provider.verify_calls), 1)
        self.assertEqual([f.jpeg for f in provider.verify_calls[0]["images"]],
                         [b"frame-after-1", b"frame-after-2"])
        verify_user = provider.verify_calls[0]["messages"][-1].content
        self.assertIn("Draw a house on Excalidraw", verify_user)
        self.assertIn("Task: Draw a house on Excalidraw", verify_user)
        self.assertNotIn("Drew a house on Excalidraw", verify_user)

    async def test_unchanged_canvas_cannot_be_done_stage1_repairs_then_unverified(self):
        ring = FakeRing(_frame(b"same-pixels"))
        executor = BatchExecutor(ring, same_bytes=True)
        provider = ScriptedProvider(
            "primary",
            plans=[
                plan_json(actions=[house_scene(with_roof=True, with_door=True)], done=True, summary="Drew house"),
            ],
            verifications=['{"verified": true, "confidence": 1.0}'],
        )
        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=2, max_seconds=30),
        )
        result = await brain.run("Draw a house")
        self.assertEqual(result.status, "unverified")
        self.assertNotEqual(result.status, "done")
        self.assertFalse(result.verified_p)
        # Stage 1 blocked both attempts; the vision verifier was never consulted.
        self.assertEqual(provider.verify_calls, [])
        self.assertEqual(len(provider.plan_calls), 2)
        second_prompt = provider.plan_calls[1]["messages"][-1].content
        self.assertIn("The screen did not change at all after acting", second_prompt)

    async def test_verifier_missing_roof_triggers_repair_and_succeeds(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = BatchExecutor(ring)
        provider = ScriptedProvider(
            "primary",
            plans=[
                plan_json(
                    actions=[{**house_scene(with_roof=False, with_door=False), "click_canvas": True}],
                    done=True,
                    summary="Drew a house",
                ),
                plan_json(
                    actions=[
                        {
                            "op": "draw_scene",
                            "app": "excalidraw",
                            "click_canvas": False,
                            "shapes": [
                                {"kind": "polyline", "points": [[0.25, 0.55], [0.5, 0.3], [0.75, 0.55]]},
                                {"kind": "rect", "x1": 0.45, "y1": 0.68, "x2": 0.55, "y2": 0.85},
                            ],
                        }
                    ],
                    done=True,
                    summary="Added the roof and door",
                ),
            ],
            verifications=[
                '{"verified": false, "confidence": 0.0, "missing": "roof and door missing"}',
                '{"verified": true, "confidence": 0.9, "missing": ""}',
            ],
        )
        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=4, max_seconds=30),
        )
        result = await brain.run("Draw a house with roof and door")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.turns, 2)
        self.assertEqual(result.verified_p, 0.9)
        self.assertEqual(len(provider.verify_calls), 2)
        second_prompt = provider.plan_calls[1]["messages"][-1].content
        self.assertIn("roof and door missing", second_prompt)
        self.assertEqual(executor.batches[1][0], "press 6")

    async def test_verifier_still_missing_never_false_done(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = BatchExecutor(ring)
        provider = ScriptedProvider(
            "primary",
            plans=[
                plan_json(
                    actions=[{**house_scene(with_roof=False, with_door=False), "click_canvas": False}],
                    done=True,
                    summary="Drew a house",
                )
            ],
            verifications=['{"verified": false, "confidence": 0.0, "missing": "roof and door missing"}'],
        )
        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=3, max_seconds=30),
        )
        result = await brain.run("Draw a house with roof and door")
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.turns, 3)
        self.assertEqual(len(provider.verify_calls), 3)
        self.assertEqual(result.verified_p, 0.0)
        self.assertIn("roof and door missing", result.summary)

    async def test_client_nack_mid_batch_stops_immediately(self):
        for stop_error in ("user-input", "escape", "stopped by the user"):
            with self.subTest(stop_error=stop_error):
                ring = FakeRing(_frame(b"frame-0"))
                executor = NackBatchExecutor(ring, stop_error=stop_error)
                provider = ScriptedProvider(
                    "primary",
                    plans=[
                        plan_json(
                            actions=[house_scene(click_canvas=False)],
                            done=True,
                            summary="Drew house",
                        )
                    ],
                    verifications=['{"verified": true, "confidence": 1.0}'],
                )
                brain = FastDriveBrain(
                    provider,
                    executor,
                    ring,
                    SessionClock(),
                    config=BrainConfig(max_turns=3, max_seconds=30),
                )
                result = await brain.run("Draw a house")
                self.assertEqual(result.status, "stopped")
                self.assertEqual(result.summary, "User input interrupted the task")
                self.assertEqual(len(provider.plan_calls), 1)
                self.assertEqual(provider.verify_calls, [])
                self.assertEqual(len(executor.executed), 2)  # stopped on the second line

    async def test_sequential_nack_mid_batch_stops_immediately(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = NackSequentialExecutor(ring, fail_index=1, stop_error="escape")
        provider = ScriptedProvider(
            "primary",
            plans=[
                plan_json(
                    actions=[
                        {
                            "op": "draw_scene",
                            "app": "excalidraw",
                            "click_canvas": False,
                            "shapes": [
                                {"kind": "rect", "x1": 0.1, "y1": 0.1, "x2": 0.3, "y2": 0.3},
                                {"kind": "rect", "x1": 0.4, "y1": 0.4, "x2": 0.6, "y2": 0.6},
                            ],
                        }
                    ],
                    done=True,
                    summary="Drew shapes",
                )
            ]
        )
        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=3, max_seconds=30),
        )
        result = await brain.run("Draw shapes")
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.summary, "User input interrupted the task")
        self.assertEqual(len(executor.executed), 2)
        self.assertEqual(provider.verify_calls, [])

    async def test_escalates_to_escalation_provider_after_two_failed_attempts(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = BatchExecutor(ring)
        primary = ScriptedProvider(
            "primary",
            plans=[
                plan_json(actions=[house_scene(with_roof=False)], done=True, summary="Drew house"),
            ],
            verifications=['{"verified": false, "confidence": 0.0, "missing": "roof is still missing"}'],
        )
        escalation = ScriptedProvider(
            "escalation",
            plans=[
                plan_json(
                    actions=[
                        {
                            "op": "draw_scene",
                            "app": "excalidraw",
                            "click_canvas": False,
                            "shapes": [
                                {"kind": "polyline", "points": [[0.25, 0.55], [0.5, 0.3], [0.75, 0.55]]}
                            ],
                        }
                    ],
                    done=True,
                    summary="Drew the roof",
                )
            ],
            verifications=['{"verified": true, "confidence": 0.95, "missing": ""}'],
        )
        brain = FastDriveBrain(
            primary,
            executor,
            ring,
            SessionClock(),
            escalation_provider=escalation,
            config=BrainConfig(max_turns=4, max_seconds=30),
        )
        result = await brain.run("Draw a house with roof")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.turns, 3)
        self.assertEqual(result.verified_p, 0.95)
        self.assertEqual(len(primary.plan_calls), 2)
        self.assertEqual(len(primary.verify_calls), 2)
        self.assertEqual(len(escalation.plan_calls), 1)
        self.assertEqual(len(escalation.verify_calls), 1)
        escalated_prompt = escalation.plan_calls[0]["messages"][-1].content
        self.assertIn("roof is still missing", escalated_prompt)

    async def test_stopping_callback_stops_before_any_model_call(self):
        ring = FakeRing(_frame(b"frame-0"))
        executor = BatchExecutor(ring)
        provider = ScriptedProvider("primary", plans=[plan_json(done=True, summary="x")])
        brain = FastDriveBrain(
            provider,
            executor,
            ring,
            SessionClock(),
            config=BrainConfig(max_turns=2, max_seconds=30),
            stopping=lambda: True,
        )
        result = await brain.run("Anything")
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.turns, 0)
        self.assertEqual(provider.calls, [])

    async def test_session_wires_fast_drive_brain_and_sends_house_in_one_batch_without_confirmations(self):
        import os
        from unittest.mock import patch

        from freefall.config import Config
        from freefall.server import session as session_mod
        from freefall.server.session import Session

        sent_events: list[dict] = []
        seq = 1

        class FakeWS:
            async def send(self, payload: str) -> None:
                msg = json.loads(payload)
                sent_events.append(msg)
                if msg["type"] == "computer.commands":
                    cmds = msg["data"]["cmds"]
                    results = [
                        {"cmd_id": item["cmd_id"], "ok": True, "at": 1.0 + i * 0.01, "observed": {"via": "hid-events"}}
                        for i, item in enumerate(cmds)
                    ]

                    async def reply_and_push_frame():
                        nonlocal seq
                        await s.receive(
                            json.dumps(
                                {
                                    "type": "computer.command.results",
                                    "data": {"results": results},
                                }
                            )
                        )
                        seq += 1
                        s.ring.push(Frame(f"canvas-after-{seq}".encode(), 1280, 800, s.clock.now(), seq=seq,
                                          meta={"client_ts": results[-1]["at"] + 0.1}))

                    asyncio.create_task(reply_and_push_frame())

        provider = ScriptedProvider(
            "fake-vision",
            plans=[
                plan_json(
                    say="Opening Excalidraw.",
                    actions=[{"op": "open", "target": "https://excalidraw.com"}],
                    done=False,
                ),
                plan_json(
                    say="Drawing the house.",
                    actions=[house_scene()],
                    done=True,
                    summary="Opened Excalidraw and drew a house",
                ),
            ],
            verifications=['{"verified": true, "confidence": 0.94, "missing": ""}'],
        )

        cfg = Config(provider="openrouter:anthropic/claude-haiku-5.5", decider="local", grounder="", max_turns=6)
        s = Session(cfg, ws=FakeWS())
        s.local = False
        s.owner = True
        s.platform = "windows"
        s.modes = {"drive", "guide", "dry-run"}
        s.mode = "drive"
        s.consent = True
        s.ring.push(Frame(b"desktop-before", 1280, 800, s.clock.now(), seq=seq))

        with (
            patch.dict(os.environ, {"FREEFALL_FAST_DRIVE": "1", "FREEFALL_UNBRIDLED": "1"}),
            patch.object(session_mod, "get_provider", return_value=provider),
            patch.object(s, "require_key", return_value=None),
        ):
            t_info = await s.start("Open Excalidraw in a new tab and draw a house", mode="drive", user=True)
            await asyncio.wait_for(s.job, 5.0)
            desc = s.describe(s.tasks.get(t_info["task_id"]))

        self.assertEqual(desc["state"], "done")
        # Zero confirmation popups ever emitted!
        self.assertEqual([e for e in sent_events if e["type"] == "confirm.request"], [])
        cmd_msgs = [e["data"]["cmds"] for e in sent_events if e["type"] == "computer.commands"]
        # A request for a new tab stays in the browser. The entire house follows in one batch.
        self.assertEqual(len(cmd_msgs), 2)
        self.assertEqual([c["line"] for c in cmd_msgs[0]], [
            "press ctrl+t", "wait 100", "press ctrl+l", "press backspace",
            'type "https://excalidraw.com"', "press enter", "wait 2400",
        ])
        house_lines = [c["line"] for c in cmd_msgs[1]]
        self.assertGreaterEqual(len(house_lines), 12)
        self.assertIn("press 2", house_lines)
        self.assertIn("press 6", house_lines)
        self.assertNotIn("press 5", house_lines)


class DesktopTargetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from freefall.config import Config
        from freefall.server.session import Session

        self.events = []
        self.displays = [dict(id=1, spatial="left"), dict(id=2, spatial="right")]
        self.windows = [dict(window_id=f"w{i}", display_id=i, app="Brave", title="Excalidraw") for i in (1, 2)]
        s = self.session = Session(Config(decider="local", grounder=""), ws=self)
        s.local = False
        s.owner = s.consent = True
        s.mode, s.modes, s.platform = "drive", {"drive"}, "windows"
        s.capabilities = {"desktop.targets.v1"}
        s.displays = {d["id"]: d for d in self.displays}
        s.ring.push(_frame(b"decoy"), seq=1)

    async def send(self, payload):
        event = json.loads(payload)
        kind, data = event["type"], event["data"]
        self.events.append((kind, data))
        if kind == "desktop.query":
            windows = self.windows
            if data["include_tabs"]:
                windows = [dict(w, tabs=[dict(title="Excalidraw", tab_id="tab")]) for w in windows]
            await self.reply("client.targets", query_id=data["query_id"], layout_epoch=4, revision=7,
                             capture_display=2, foreground_window_id=None, displays=self.displays, windows=windows)
        elif kind == "target.choice":
            await self.reply("target.reply", request_id="stale", text="right")
            await self.reply("target.reply", request_id=data["request_id"], text="the left one")
        elif kind == "computer.commands":
            cmd, = data["cmds"]
            obs = dict(cmd["destination"], target_epoch=9)
            await self.reply("computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], ok=True, observed=obs)])

    async def reply(self, kind, **data):
        await self.session.receive(json.dumps(dict(type=kind, data=data)))

    async def test_pure_switch_and_ambiguous_choice_without_planner(self):
        from unittest.mock import patch

        s = self.session
        with patch.object(s, "planning_brain", side_effect=AssertionError):
            for task in ("look at my left monitor", "switch to Excalidraw"):
                info = await s.start(task, user=True)
                await asyncio.wait_for(s.job, 1)
                self.assertEqual(s.describe(s.tasks.get(info["task_id"]))["state"], "done")
        dests = [d["cmds"][0]["destination"] for k, d in self.events if k == "computer.commands"]
        self.assertEqual([d["op"] for d in dests], ["switch_display", "focus_window"])
        self.assertEqual(dests[-1]["window_id"], "w1")
        self.assertEqual([d["choices"] for k, d in self.events if k == "target.choice"], [["left", "right"]])
        self.assertIsNone(s.pending_target)

    async def test_single_monitor_and_legacy_client_skip_queries(self):
        import os
        from unittest.mock import patch

        from freefall.server import session as session_mod

        s = self.session
        s.cfg.provider = "openrouter:test"
        with (patch.dict(os.environ, FREEFALL_FAST_DRIVE="1"),
              patch.object(session_mod, "get_provider", return_value=ScriptedProvider("offline")),
              patch.object(s, "require_key")):
            s.displays.pop(2)
            await s.start("Draw a house in Excalidraw", user=True)
            await asyncio.wait_for(s.job, 1)
            s.capabilities.clear()
            await s.start("Draw a house on my left monitor", user=True)
            await asyncio.wait_for(s.job, 1)
        self.assertFalse(any(k == "desktop.query" for k, _ in self.events))

    async def test_targeted_planner_sees_only_the_focused_screen(self):
        import os
        from unittest.mock import patch

        from freefall.server import session as session_mod

        s = self.session
        s.cfg.provider = "openrouter:test"
        provider = ScriptedProvider("offline")
        with (patch.dict(os.environ, FREEFALL_FAST_DRIVE="1"),
              patch.object(session_mod, "get_provider", return_value=provider),
              patch.object(s, "require_key")):
            await s.start("Draw a house on the Excalidraw on my left monitor", user=True)
            for _ in range(20):
                await asyncio.sleep(0)
                if s.active_destination or s.job.done():
                    break
            self.assertEqual(s.active_destination["window_id"], "w1")
            self.assertFalse(provider.calls)
            s.ring.push(_frame(b"left"), seq=2)
            await self.reply("media.frame.meta", seq=2, **s.active_destination)
            await asyncio.wait_for(s.job, 1)
        first = provider.plan_calls[0]
        self.assertEqual(first["images"][0].jpeg, b"left")
        self.assertIn("already focused", first["messages"][-1].content)

    async def test_open_missing_app_on_numbered_screen(self):
        self.windows.clear()
        await self.session.start("open Brave on screen 2", user=True)
        await asyncio.wait_for(self.session.job, 1)
        dest, = [d["cmds"][0]["destination"] for k, d in self.events if k == "computer.commands"]
        self.assertEqual(dest, dict(op="open", target="Brave", display=2, layout_epoch=4, revision=7))

    async def test_benchmark_keeps_both_native_receipts(self):
        import os
        from unittest.mock import Mock, patch

        self.session.telemetry = Mock()
        with patch.dict(os.environ, FREEFALL_BENCH_WINDOWS="1"):
            await self.reply("computer.command.results", results=[
                dict(cmd_id=str(i), ok=True, observed=dict(target_hwnd=i, target_display=i)) for i in (1, 2)
            ])
        calls = self.session.telemetry.event.call_args_list
        self.assertEqual([c.kwargs["target_hwnd"] for c in calls], [1, 2])
        self.assertEqual([c.kwargs["target_display"] for c in calls], [1, 2])

    async def test_missing_display_never_posts(self):
        self.displays.pop()
        await self.session.start("look at my right monitor", user=True)
        await asyncio.wait_for(self.session.job, 1)
        self.assertTrue(any(k == "say" and "right" in d["text"] for k, d in self.events))
        self.assertFalse(any(k == "computer.commands" for k, _ in self.events))

    async def test_lazy_tabs_and_delayed_frame_metadata(self):
        from unittest.mock import AsyncMock
        from freefall.targeting import parse_target_request
        from freefall.server.dispatch import WireSink

        s = self.session
        self.windows[0]["title"] = "Other"
        brain = FastDriveBrain(None, WireSink(s), s.ring, s.clock)
        brain.run = AsyncMock()
        task = "Draw a house on the Excalidraw on my left monitor"
        job = asyncio.create_task(s._run_targeted(brain, task, parse_target_request(task)))
        for _ in range(20):
            await asyncio.sleep(0)
            if job.done() or s.active_destination:
                break
        self.assertEqual([d["include_tabs"] for k, d in self.events if k == "desktop.query"], [False, True])
        self.assertEqual(s.active_destination["tab_id"], "tab")
        s.ring.push(_frame(b"old"), seq=2)
        await self.reply("media.frame.meta", seq=2, layout_epoch=4, target_epoch=8, display=2)
        await asyncio.sleep(0)
        brain.run.assert_not_called()
        self.assertFalse(brain._frame_ready(s.ring.newest()))
        s.ring.push(_frame(b"left"), seq=3)
        await self.reply("media.frame.meta", seq=3, **s.active_destination)
        await asyncio.wait_for(job, 1)
        brain.run.assert_awaited_once_with(task)
        self.assertTrue(brain._frame_ready(s.ring.newest()))
        self.assertEqual(s.ring.newest().meta["window_id"], "w1")
        s.ring.push(_frame(b"wrong layout"), seq=4)
        await self.reply("media.frame.meta", seq=4, layout_epoch=5, target_epoch=9)
        self.assertIsNone(await brain._wait_fresh(3, 0.001))
        waiting = asyncio.create_task(brain._fresh_ready_frame())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        s.ring.push(_frame(b"left again"), seq=5)
        await self.reply("media.frame.meta", seq=5, **s.active_destination)
        self.assertEqual((await asyncio.wait_for(waiting, 1)).seq, 5)

    def test_display_actions_end_the_batch(self):
        from freefall.brain.drive_plan import compile_turn

        for action in [dict(op="open", target="Brave", display="left"), dict(op="switch_display", display="left")]:
            lines, dest = compile_turn([action, dict(op="click", x=1, y=2)], 800, 600)
            self.assertEqual(dest, action)
            self.assertEqual(lines, ["wait 0"])


if __name__ == "__main__":
    unittest.main()
