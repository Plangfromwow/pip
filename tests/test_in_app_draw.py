"""Tests for drawing inside canvas/whiteboard apps (e.g. Excalidraw)."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_ROOT = _TESTS_DIR.parent
for p in (str(_ROOT / "src"), str(_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import in_app_draw_task, show_task
from freefall.brain.prompt import DRAW_IN_APP, system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore, ElementTable
from freefall.providers.agy import _COMPACT_FREEFALL_SYSTEM
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

_DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def _make_live_brain(script: list[str], *, max_turns: int = 3):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg0", 1280, 831, clock.now(), display=_DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=0.0)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, platform="windows"),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(dry_run=False, max_turns=max_turns, app_response_timeout_s=0.02),
        printer=lambda _msg: None,
    )
    orig_execute = brain.executor.execute
    counter = [0]

    async def execute_with_repaint(cmd, frame):
        res = await orig_execute(cmd, frame)
        if cmd.verb in ("drag", "click", "move", "hold", "release"):
            counter[0] += 1
            ring.push(Frame(f"\xff\xd8jpeg{counter[0]}".encode(), 1280, 831, clock.now(), display=_DISPLAY))
        return res

    brain.executor.execute = execute_with_repaint
    return brain, provider, backend


class TestInAppDraw(unittest.TestCase):
    def test_in_app_draw_task_detects_excalidraw_and_canvas_phrases(self) -> None:
        self.assertTrue(in_app_draw_task("draw a house in Excalidraw"))
        self.assertTrue(in_app_draw_task("Draw a house on the canvas"))
        self.assertTrue(in_app_draw_task("sketch a house in Paint"))
        self.assertFalse(show_task("draw a house in Excalidraw"))
        self.assertFalse(show_task("draw a house on the whiteboard"))

        # Plain "draw a house" when Excalidraw is in the element table or app name
        rows = [{"role": "document", "title": "Excalidraw — Hand-drawn look & feel"}]
        self.assertTrue(in_app_draw_task("draw a house", app="chrome", rows=rows))
        self.assertTrue(in_app_draw_task("draw a house", app="mspaint"))

        # Overlay annotation requests still stay show tasks
        self.assertFalse(in_app_draw_task("highlight the search box", app="chrome", rows=rows))
        self.assertFalse(in_app_draw_task("circle the rectangle button", app="chrome", rows=rows))
        self.assertTrue(show_task("Can you show me where the Gmail icon is? Circle it."))

    def test_overlay_only_done_is_refused_for_excalidraw_house(self) -> None:
        script = [
            'box 300 300 200 200\ndone "Drew a house"\n',
            'drag 300 300 500 500\ndone "Drew a house on canvas"\n',
        ]
        brain, provider, backend = _make_live_brain(script, max_turns=3)
        brain.table = ElementTable(
            table="t1",
            frame_seq=1,
            width=1280,
            height=831,
            app="chrome",
            elements={1: {"role": "document", "title": "Excalidraw"}},
        )
        result = asyncio.run(brain.run("draw a house in Excalidraw"))
        self.assertEqual(result.status, "done")
        self.assertEqual(result.turns, 2)
        turn2_user_msg = provider.calls[1]["messages"][1].content
        self.assertIn("temporary screen overlay", turn2_user_msg)
        self.assertIn("drag X1 Y1 X2 Y2", turn2_user_msg)
        self.assertTrue(any(e.kind == "mouse_drag" for e in backend.posted))

    def test_overlay_only_done_is_refused_for_plain_draw_a_house_when_excalidraw_open(self) -> None:
        script = [
            'box 300 300 200 200\ndone "Drew a house"\n',
            'drag 300 300 500 500\ndone "Drew a house on canvas"\n',
        ]
        brain, provider, backend = _make_live_brain(script, max_turns=3)
        table = ElementTable(
            table="t1",
            frame_seq=1,
            width=1280,
            height=831,
            app="chrome",
            elements={
                1: {
                    "role": "document",
                    "title": "Excalidraw — Hand-drawn look & feel",
                    "x": 0,
                    "y": 0,
                    "w": 1280,
                    "h": 831,
                }
            },
        )
        store = ElementStore()
        store.put(table)
        brain.elements = store
        result = asyncio.run(brain.run("draw a house"))
        self.assertEqual(result.status, "done", msg=f"unexpected error: {result.error!r}")
        self.assertEqual(result.turns, 2)
        turn2_user_msg = provider.calls[1]["messages"][-1].content
        self.assertIn("temporary screen overlay", turn2_user_msg)
        self.assertTrue(any(e.kind == "mouse_drag" for e in backend.posted))

    def test_prompts_teach_excalidraw_tool_reset_and_no_overlay_cheat(self) -> None:
        full_prompt = system_prompt("pixels", platform="windows", app_client=True, draw=True)
        self.assertIn(DRAW_IN_APP, full_prompt)
        self.assertIn("Excalidraw", full_prompt)
        self.assertIn("Keep selected tool active", full_prompt)
        self.assertIn("Never use overlay markup commands", full_prompt)

        self.assertIn("hold mouse left", _COMPACT_FREEFALL_SYSTEM)
        self.assertIn("Excalidraw", _COMPACT_FREEFALL_SYSTEM)
        self.assertIn("NEVER use overlay", _COMPACT_FREEFALL_SYSTEM)


if __name__ == "__main__":
    unittest.main()
