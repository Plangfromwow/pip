"""Offline tests for Drive-mode Live prompt autonomy and duplex delegation."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from freefall.brain.prompt import system_prompt
from freefall.live.agent import LIVE_PROMPT, LiveAgent, live_system_prompt
from freefall.live.resolve import Resolver


class FakeClock:
    def now(self) -> float:
        return 10.0


class FakeBackend:
    name = "gemini-duplex:gemini-live-duplex-1"
    model = "gemini-live-duplex-1"
    max_fps = 1.0
    audio_rate = 16000
    prefers_crops = False
    full_duplex = True
    text_turns = False

    def __init__(self) -> None:
        self.connected_prompt = ""
        self.sent_text: list[str] = []

    async def connect(self, system: str, tools) -> None:
        self.connected_prompt = system

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)

    async def events(self):
        if False:
            yield None

    async def close(self) -> None:
        pass


class LivePromptDriveTests(unittest.TestCase):
    def test_drive_prompt_grants_full_autonomy_and_delegates_canvas_drawing(self) -> None:
        prompt = live_system_prompt("drive", speak=True, backend_name="gemini-duplex:gemini-live-duplex-1", platform="windows")
        self.assertTrue(prompt.startswith(LIVE_PROMPT))
        self.assertIn("Session mode: DRIVE", prompt)
        self.assertIn("full autonomous mouse and keyboard control authorized", prompt)
        self.assertIn('task(op="delegate"', prompt)
        self.assertIn("Excalidraw", prompt)
        self.assertIn("Never use draw(lines) to draw inside an app or canvas", prompt)
        self.assertIn("press ctrl+t", prompt)

    def test_guide_prompt_stays_read_only(self) -> None:
        prompt = live_system_prompt("guide", speak=True, backend_name="gemini-duplex:gemini-live-duplex-1", platform="windows")
        self.assertIn("Session mode: GUIDE", prompt)
        self.assertNotIn("Session mode: DRIVE", prompt)

    def test_windows_planner_prompt_explains_opening_new_browser_tab_and_autonomous_drawing(self) -> None:
        prompt = system_prompt(platform="windows", app_client=True)
        self.assertIn("https://excalidraw.com", prompt)
        self.assertIn("press ctrl+t", prompt)
        self.assertIn('open "Name"', prompt)
        self.assertIn('open "https://example.com"', prompt)
        self.assertIn("keep going autonomously across turns", prompt)

    def test_drive_prompt_forbids_false_done_and_mentions_windows_open(self) -> None:
        prompt = live_system_prompt("drive", speak=True, backend_name="gemini-duplex:gemini-live-duplex-1", platform="windows")
        self.assertIn("NEVER tell the user a delegated task finished", prompt)
        self.assertIn('open "T3"', prompt)
        self.assertIn('open "https://excalidraw.com"', prompt)

    def test_duplex_delegate_waits_for_real_end_state_and_reports_failure_honestly(self) -> None:
        async def run() -> None:
            emitted: list[tuple[str, dict]] = []
            release = asyncio.Event()
            task_state = {"state": "active", "notes": []}
            stopped_ids: set[int] = set()

            class FakeSession:
                mode = "drive"
                platform = "windows"
                clock = FakeClock()
                job = None
                list_job = None
                stopped = stopped_ids
                asked: set[int] = set()
                tasks = SimpleNamespace(get=lambda tid: SimpleNamespace(id=tid))

                async def start(self, text: str, user: bool = False) -> dict:
                    async def fake_job() -> None:
                        await release.wait()
                        task_state["state"] = "stopped"
                        task_state["notes"] = ["Stopped after 10 turns without finishing"]
                        stopped_ids.add(7)

                    self.job = asyncio.create_task(fake_job())
                    return {"task_id": 7, "state": "active"}

                async def emit(self, kind: str, **kw) -> None:
                    emitted.append((kind, kw))

                def describe(self, task) -> dict:
                    return {"task_id": task.id, "state": task_state["state"], "notes": list(task_state["notes"])}

            session = FakeSession()
            backend = FakeBackend()
            resolver = Resolver(None, None, lambda: None)
            agent = LiveAgent(session, backend, resolver, None, speak=True)

            await agent.start()
            try:
                call = asyncio.create_task(agent.tool_task("delegate", "Open Excalidraw and draw a house"))
                await asyncio.sleep(0.02)
                # Must NOT return ok=True immediately while the planner is still working!
                self.assertFalse(call.done())
                release.set()
                res = await asyncio.wait_for(call, 2.0)
            finally:
                await agent.close()

            self.assertFalse(res["ok"])
            self.assertFalse(res["completed"])
            self.assertEqual(res["state"], "stopped")
            self.assertIn("Stopped after 10 turns", res["error"])
            self.assertIn(("say", {"text": "Stopped after 10 turns without finishing"}), emitted)

        asyncio.run(run())

    def test_duplex_delegate_reports_ok_only_when_planner_actually_finishes_and_survives_barge_in(self) -> None:
        async def run() -> None:
            emitted: list[tuple[str, dict]] = []
            release = asyncio.Event()
            task_state = {"state": "active", "notes": []}

            class FakeSession:
                mode = "drive"
                platform = "windows"
                clock = FakeClock()
                job = None
                list_job = None
                stopped: set[int] = set()
                asked: set[int] = set()
                tasks = SimpleNamespace(get=lambda tid: SimpleNamespace(id=tid))

                async def start(self, text: str, user: bool = False) -> dict:
                    async def fake_job() -> None:
                        await release.wait()
                        task_state["state"] = "done"
                        task_state["notes"] = ["Drew a house on Excalidraw"]

                    self.job = asyncio.create_task(fake_job())
                    return {"task_id": 9, "state": "active"}

                async def emit(self, kind: str, **kw) -> None:
                    emitted.append((kind, kw))

                def describe(self, task) -> dict:
                    return {"task_id": task.id, "state": task_state["state"], "notes": list(task_state["notes"])}

            session = FakeSession()
            backend = FakeBackend()
            sent_results: list[tuple[str, str, dict]] = []

            async def send_tool_result(cid: str, name: str, result: dict) -> None:
                sent_results.append((cid, name, result))

            backend.send_tool_result = send_tool_result  # type: ignore[attr-defined]
            resolver = Resolver(None, None, lambda: None)
            agent = LiveAgent(session, backend, resolver, None, speak=True)

            from freefall.live.base import LiveEvent

            await agent.start()
            try:
                await agent._handle_event(
                    LiveEvent("tool_call", call_id="c_del", name="task", args={"op": "delegate", "text": "draw a house"})
                )
                await asyncio.sleep(0.02)
                # Casual user speech (barge-in) must NOT kill the autonomous delegated planner.
                await agent._barge_in()
                await asyncio.sleep(0.02)
                self.assertEqual(sent_results, [])
                self.assertFalse(session.job.done())
                release.set()
                await asyncio.sleep(0.05)
            finally:
                await agent.close()

            self.assertEqual(len(sent_results), 1)
            cid, name, res = sent_results[0]
            self.assertEqual((cid, name), ("c_del", "task"))
            self.assertTrue(res["ok"])
            self.assertTrue(res["completed"])
            self.assertEqual(res["state"], "done")
            self.assertEqual(res["summary"], "Drew a house on Excalidraw")

        asyncio.run(run())

    def test_fullscreen_empty_ax_query_returns_none_so_grounder_runs_without_1500ms_delay(self) -> None:
        async def run() -> None:
            import time
            from freefall.config import Config
            from freefall.server.session import Session
            from freefall.types import Frame

            s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
            s.capabilities = {"ax.query"}

            async def fake_request(key, kind, timeout, **data):
                return {"query_id": key, "app": None, "elements": [], "frame": None, "windows": None}

            s.request = fake_request  # type: ignore[method-assign]
            self.assertIsNone(await s.ax_query())

            grounder_calls = 0

            class FastGrounder:
                name = "fast-test"

                async def locate(self, target: str, frame: Frame):
                    nonlocal grounder_calls
                    grounder_calls += 1
                    return (640, 400)

            frame = Frame(b"jpg", 1280, 800, 1.0)
            resolver = Resolver(s.ax_query, FastGrounder(), lambda: frame)
            t0 = time.perf_counter()
            found = await resolver.find("T3 icon", wait_s=1.5)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertIsNotNone(found)
            self.assertEqual((found.x, found.y), (640, 400))
            self.assertEqual(grounder_calls, 1)
            self.assertLess(elapsed_ms, 500.0)

        asyncio.run(run())

    def test_live_agent_passes_mode_prompt_and_emits_say_on_duplex_delegate_finish(self) -> None:
        async def run() -> None:
            emitted: list[tuple[str, dict]] = []

            class FakeSession:
                mode = "drive"
                platform = "windows"
                clock = FakeClock()
                job = None
                list_job = None
                tasks = SimpleNamespace(get=lambda tid: SimpleNamespace(id=tid))

                async def emit(self, kind: str, **kw) -> None:
                    emitted.append((kind, kw))

                def describe(self, task) -> dict:
                    return {"task_id": task.id, "state": "done", "notes": ["Drew a house on Excalidraw"]}

            session = FakeSession()
            backend = FakeBackend()
            resolver = Resolver(None, None, lambda: None)
            agent = LiveAgent(session, backend, resolver, None, speak=True)

            await agent.start()
            try:
                self.assertIn("Session mode: DRIVE", backend.connected_prompt)
                await agent._watch_delegate(1)
            finally:
                await agent.close()

            self.assertEqual(len(backend.sent_text), 1)
            self.assertIn(("say", {"text": "Drew a house on Excalidraw"}), emitted)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
