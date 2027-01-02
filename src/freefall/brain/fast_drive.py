"""FastDriveLoop: a Windows drive loop for vision models.

The model replies with one JSON plan per turn. Actions are compiled to ordinary
Freefall command lines and checked before the batch is dispatched.
Completion is never trusted from the model's text alone: a local pixel-diff
check and a compact vision verification decide whether the task is really done.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any

from ..commands import MUTATING, Command, parse_line
from ..providers.base import Message
from ..safety.gate import GATE_FLOOR, SafetyGate, Verdict, act_kinds, fires_at_point, is_focus_key, presses_return
from ..types import Frame
from .drive_plan import (
    FAST_DRIVE_SYSTEM_PROMPT,
    ParsedPlan,
    browser_navigation,
    build_turn_prompt,
    compile_turn,
    format_desktop_inventory,
    parse_plan_response,
)
from .drive_verify import frame_diff_fraction, verify_completion
from .loop import BrainConfig, RunResult

ACTION_WAIT_S = 1.3
OPEN_WAIT_S = 1.5
NO_PROGRESS_DIFF_THRESHOLD = 0.003
SETTLE_AFTER_ACK_S = 0.45
STUCK_SINGLE_CLICKS = 3
USER_INTERRUPTED = "User input interrupted the task"
USER_STOPPED = "User stopped the task"

_STOP_MARKERS = (
    "user-input",
    "escape",
    "stopped by the user",
    "user input interrupt",
    "typing interrupted by user input",
)
_VISUAL_VERBS = set(MUTATING) | {"double", "drag"}


def _is_stop_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _STOP_MARKERS)


def _result_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        parts = []
        for key in ("error", "refusal_detail", "status", "reason", "summary", "unverified", "detail"):
            value = result.get(key)
            if isinstance(value, str):
                parts.append(value)
        return " ".join(parts)
    parts = []
    for attr in ("error", "refusal_detail", "status", "reason", "summary", "unverified"):
        value = getattr(result, attr, None)
        if isinstance(value, str):
            parts.append(value)
    return " ".join(parts)


def _is_user_stop(result: Any) -> bool:
    return _is_stop_text(_result_text(result))


def _result_error(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        text = result.strip()
        return "" if text.lower() in ("", "ok", "done", "success", "true") else text
    if isinstance(result, dict):
        if result.get("ok") is True and not result.get("error"):
            return ""
        for key in ("error", "refusal_detail", "detail"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    for attr in ("error", "refusal_detail"):
        value = getattr(result, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_visual(cmd: Command) -> bool:
    return cmd.verb in _VISUAL_VERBS or cmd.verb in {"double", "drag", "click", "type", "press", "scroll", "hold", "open"}


def _near_click(a: tuple[int, int] | None, b: tuple[int, int] | None, radius: int = 24) -> bool:
    if a is None or b is None:
        return False
    return abs(a[0] - b[0]) <= radius and abs(a[1] - b[1]) <= radius


def _log_cmd_summary(cmd: Command) -> str:
    """Safe, diagnostic one-line command summary for JSONL logs (never leaks typed text)."""
    dest = cmd.args.get("destination")
    if isinstance(dest, dict):
        parts = [f"destination {dest.get('op', '')}".strip()]
        for key in ("display", "window_id", "tab_id"):
            if dest.get(key) is not None:
                parts.append(f"{key}={dest[key]}")
        return " ".join(parts)[:160]
    if cmd.verb in ("type", "write"):
        text = cmd.args.get("text", "")
        return f"{cmd.verb} [typed {len(text) if isinstance(text, str) else 0} chars]"
    return cmd.raw[:160]


class FastDriveBrain:
    """Minimal brain contract used by ``Session.plan`` with a JSON planner."""

    def __init__(
        self,
        provider,
        executor,
        ring,
        clock,
        *,
        gate: SafetyGate | None = None,
        escalation_provider=None,
        config: BrainConfig | None = None,
        telemetry=None,
        frame_ready=None,
        say_fn=None,
        stopping=None,
        active_destination=None,
        expected_layout_epoch=None,
        expected_target_epoch=None,
        verify_context: str = "",
        resolve_tab_fn=None,
        desktop_snapshot_fn=None,
        resolve_destination_fn=None,
        initial_snapshot=None,
    ):
        self.active_destination = active_destination
        self.expected_layout_epoch = expected_layout_epoch
        self.expected_target_epoch = expected_target_epoch
        self.verify_context = verify_context
        self.resolve_tab_fn = resolve_tab_fn
        self.desktop_snapshot_fn = desktop_snapshot_fn
        self.resolve_destination_fn = resolve_destination_fn
        self._snapshot: dict | None = initial_snapshot
        self._inventory_text: str = ""
        self._had_inventory = False
        self.provider = provider
        self.escalation_provider = escalation_provider
        self.executor = executor
        self.ring = ring
        self.clock = clock
        self.telemetry = telemetry
        self.frame_ready = frame_ready
        self.say_fn = say_fn
        self.stopping = stopping if callable(stopping) else (lambda: False)
        if config is None:
            config = BrainConfig()
        else:
            defaults = BrainConfig()
            for name, value in vars(defaults).items():
                if not hasattr(config, name):
                    try:
                        setattr(config, name, value)
                    except Exception:
                        pass
        self.cfg = config
        self.gate = gate or SafetyGate(live=not config.dry_run, platform="windows", profile=GATE_FLOOR)

        # Attributes read by Session.plan / routines / server bookkeeping.
        self.confirmed: list[str] = []
        self.said: list[str] = []
        self.hints: list[str] = []
        self.private_hints: list[str] = []
        self.typed_task = False
        self.drive_grant = None
        self.recording = None
        self.carry_sends = lambda other: None
        self.carry_not_found = lambda other: None
        self.carry_drive = lambda other: None
        self.note_draw_event = lambda *a, **k: None

        self._commands_run = 0
        self._last_receipt: float | None = None
        self._use_escalation = False
        self._active_provider = provider

    # ------------------------------------------------------------ bookkeeping
    @property
    def initial_snapshot(self):
        return self._snapshot

    @initial_snapshot.setter
    def initial_snapshot(self, snapshot):
        # Session may prefetch after constructing the brain, before run().
        self._snapshot = snapshot

    def _log(self, event: str, **fields: Any) -> None:
        if self.telemetry:
            try:
                # Model output and resolver errors can echo private titles, even after refresh.
                if self._had_inventory:
                    for key in ("say", "summary", "text", "claim", "missing", "error", "errors", "parse_error"):
                        if fields.get(key):
                            fields[key] = "[redacted]"
                self.telemetry.event(event, **fields)
            except Exception:
                pass

    def _is_stopping(self) -> bool:
        try:
            if self.stopping():
                return True
        except Exception:
            pass
        killswitch = getattr(self.executor, "killswitch", None)
        if killswitch is not None and getattr(killswitch, "stopped", False):
            return True
        return False

    def _stopped_result(self, turns: int, summary: str = USER_STOPPED) -> RunResult:
        return RunResult(status="stopped", summary=summary, turns=turns, commands=self._commands_run)

    async def _say(self, text: str) -> None:
        if self.say_fn is None or not text:
            return
        try:
            result = self.say_fn(text)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            self._log("fast_drive_say_error", error=str(exc))

    def _newest(self) -> Frame | None:
        ring = self.ring
        try:
            if hasattr(ring, "newest"):
                frame = ring.newest()
                if frame is not None:
                    return frame
            if hasattr(ring, "latest"):
                frames = ring.latest(1)
                if frames:
                    return frames[-1]
        except Exception:
            pass
        return None

    def _frame_ready(self, frame: Frame) -> bool:
        if self.expected_layout_epoch is not None and frame.meta.get("layout_epoch") != self.expected_layout_epoch:
            return False
        if self.expected_target_epoch is not None and frame.meta.get("target_epoch") != self.expected_target_epoch:
            return False
        if self.frame_ready is None:
            return True
        try:
            return bool(self.frame_ready(frame))
        except Exception:
            return True

    async def _fresh_ready_frame(self) -> Frame | None:
        frame = self._newest()
        if frame is None:
            wait_first = getattr(self.ring, "wait_first", None)
            if callable(wait_first):
                try:
                    result = wait_first(5.0)
                    if inspect.isawaitable(result):
                        result = await result
                    if result is not None and hasattr(result, "seq"):
                        frame = result
                except Exception:
                    pass
            if frame is None:
                frame = self._newest()
        if frame is not None and not self._frame_ready(frame):
            wait_for = getattr(self.ring, "wait_for", None)
            if callable(wait_for):
                try:
                    # FrameRing scans oldest first. A prior matching frame must
                    # never mask a newer JPEG waiting for its metadata.
                    minimum = frame.seq
                    result = wait_for(lambda f: f.seq >= minimum and self._frame_ready(f), 5.0)
                    if inspect.isawaitable(result):
                        result = await result
                    if result is not None and getattr(result, "seq", -1) >= minimum and self._frame_ready(result):
                        return result
                except Exception:
                    pass
            return None
        return frame

    async def _wait_fresh(self, before_seq: int, timeout: float) -> Frame | None:
        """Wait for a frame newer than ``before_seq`` (never judge stale pixels)."""
        if self._is_stopping():
            return None

        def ready(frame: Any) -> bool:
            if frame is None or getattr(frame, "seq", 0) <= before_seq:
                return False
            # Native frames and command receipts use the same monotonic clock.
            # Never compare either with the server clock or arrival time.
            if self._last_receipt is not None:
                ts = frame.meta.get("client_ts")
                if ts is None or not ts > self._last_receipt:
                    return False
            return self._frame_ready(frame)

        newest = self._newest()
        if newest is not None and ready(newest):
            return newest
        wait_for = getattr(self.ring, "wait_for", None)
        if callable(wait_for):
            try:
                result = wait_for(ready, timeout)
                if inspect.isawaitable(result):
                    result = await result
                if result is not None and ready(result):
                    return result
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        else:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while loop.time() < deadline:
                if self._is_stopping():
                    return None
                newest = self._newest()
                if newest is not None and ready(newest):
                    return newest
                await asyncio.sleep(0.02)
        newest = self._newest()
        return newest if newest is not None and ready(newest) else None

    # -------------------------------------------------------------- execution
    async def _refresh_snapshot(self):
        self._snapshot = None
        self._inventory_text = ""
        if self.desktop_snapshot_fn is None:
            return
        try:
            snapshot = self.desktop_snapshot_fn()
            if inspect.isawaitable(snapshot):
                snapshot = await snapshot
            if isinstance(snapshot, dict):
                self._snapshot = snapshot
                self._had_inventory = True
        except Exception as exc:
            self._log("fast_drive_inventory_error", error=type(exc).__name__)

    async def _resolve_destination(self, request):
        if self.resolve_destination_fn is not None:
            resolved = self.resolve_destination_fn(request, self._snapshot)
        elif request["op"] == "switch_tab" and request.get("title") and self.resolve_tab_fn:
            resolved = self.resolve_tab_fn(request["title"])
        elif request["op"] in ("open", "switch_display"):
            return request
        else:
            raise ValueError("Direct targeting unavailable for this request.")
        if inspect.isawaitable(resolved):
            resolved = await resolved
        if not isinstance(resolved, dict) or not resolved.get("op"):
            raise ValueError("No verified destination returned.")
        for key in ("window_id", "tab_id"):
            if key in request and request[key] != resolved.get(key):
                raise ValueError("Resolved destination changed a requested ID.")
        return resolved

    def _accept_destination(self, result, requested_dest):
        obs = getattr(result, "observed", None) or {}
        if any(type(obs.get(k)) is not int for k in ("layout_epoch", "target_epoch")):
            raise ValueError("Unverified display change")
        for key in ("layout_epoch", "target_epoch", "display", "window_id", "tab_id"):
            if requested_dest.get(key) is not None and obs.get(key) != requested_dest[key]:
                raise ValueError("Destination receipt did not match requested target")
        self.active_destination = obs
        self.expected_layout_epoch = obs["layout_epoch"]
        self.expected_target_epoch = obs["target_epoch"]

    async def _authorize(
        self, commands: list[Command], sources: list[dict], frame: Frame, task: str, plan: ParsedPlan,
    ) -> bool:
        """Check the whole batch before dispatch so refusal also stops its prefix."""
        # The general floor treats every reservation as a booking. Allocating
        # inventory by unit is not a purchase. Keep any other intent intact.
        request = re.sub(
            r"\breserv(?:e[ds]?|ing)\s+(?:one|an?|\d+)\s+units?\b", "allocate stock", task, flags=re.I,
        )
        intent = act_kinds(task) | act_kinds(plan.say) | act_kinds(plan.summary)
        for cmd, source in zip(commands, sources, strict=True):
            if self._is_stopping():
                return False
            # Only the compiler's fixed Ctrl+L / URL / Enter sequence supplies
            # known focus. Planner labels may add risk, never clear a blind ask.
            navigation = source.get("op") == "navigate_url"
            fields = ("label", "target", "intent", "name", "button", "button_label")
            if cmd.verb in ("click", "double"):
                fields += ("text",)
            label = " ".join(
                value for key in fields
                if isinstance(value := source.get(key), str)
            )
            kinds = act_kinds(label)
            v = await self.gate.assess(
                cmd, frame, request=request,
                under="Address bar" if navigation else (label if kinds else ""),
                focus=[{"role": "AXTextField"}] if navigation else (),
            )
            # The floor expects the brain to catch blind clicks on an already
            # composed draft (see Brain._blind_commit_verdict).
            activates = fires_at_point(cmd) or is_focus_key(cmd) or self.gate.submits(cmd)
            if not navigation and v.action != "deny" and (activates or cmd.verb in ("type", "write")):
                kinds |= intent
                forced = bool(kinds & {"credentials", "payment", "signature"})
                if kinds and (activates or forced):
                    what = ", ".join(sorted(kinds - {"risky"})) or "sensitive action"
                    if v.action == "allow":
                        v = Verdict("confirm", f"Planned action: {what}", force=forced)
                    else:
                        v.force |= forced
                        v.reason = f"Planned action: {what}. {v.reason}"
            verdict = await self.gate.finalize(cmd, v)
            # Dry runs report asks without prompting or injecting input.
            if verdict.action == "deny" or (verdict.action == "confirm" and self.gate.live):
                return False
        return not self._is_stopping()

    async def _execute_commands(self, commands: list[Command], frame: Frame) -> list[str] | None:
        """Dispatch an authorized batch. Return errors, or None on stop."""
        if not commands:
            return []
        if self._is_stopping():
            return None
        batch = getattr(self.executor, "execute_batch", None)
        if callable(batch):
            try:
                result = batch(commands, frame)
                if inspect.isawaitable(result):
                    result = await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_stop_text(str(exc)):
                    return None
                self._log("fast_drive_exec_error", error=str(exc))
                return [str(exc).strip() or type(exc).__name__]
            if self._is_stopping():
                return None
            if isinstance(result, (list, tuple)):
                results = list(result)
            elif result is None:
                results = []
            else:
                results = [result]
            if results:
                self._last_receipt = getattr(results[-1], "posted_client_t", None)
            stop_index: int | None = None
            for index, item in enumerate(results):
                if _is_user_stop(item):
                    stop_index = index
                    break
            if stop_index is not None:
                for cmd in commands[:stop_index]:
                    self.confirmed.append(cmd.raw)
                    self._commands_run += 1
                if stop_index < len(commands):
                    self.confirmed.append(f"{commands[stop_index].raw} (interrupted by user)")
                return None
            dest = commands[0].args.get("destination")
            if dest and (not results or not _result_error(results[0])):
                self._accept_destination(results[0] if results else None, dest)
            for idx, cmd in enumerate(commands):
                err = _result_error(results[idx]) if idx < len(results) else ""
                if not err:
                    self.confirmed.append(cmd.raw)
                    self._commands_run += 1
                else:
                    self.confirmed.append(f"{cmd.raw} (error: {err})")
            return [err for item in results if (err := _result_error(item))]

        for cmd in commands:
            if self._is_stopping():
                return None
            try:
                result = self.executor.execute(cmd, frame)
                if inspect.isawaitable(result):
                    result = await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_stop_text(str(exc)):
                    return None
                self._log("fast_drive_exec_error", error=str(exc))
                return [str(exc).strip() or type(exc).__name__]
            self._last_receipt = getattr(result, "posted_client_t", None)
            if _is_user_stop(result):
                self.confirmed.append(f"{cmd.raw} (interrupted by user)")
                return None
            err = _result_error(result)
            if not err and cmd.args.get("destination"):
                self._accept_destination(result, cmd.args["destination"])
            self.confirmed.append(cmd.raw if not err else f"{cmd.raw} (error: {err})")
            self._commands_run += 1
            if self._is_stopping():
                return None
            if err:
                return [err]
        return []

    async def _call_model(
        self, provider: Any, messages: list[Message], images: list[Frame], max_tokens: int
    ) -> tuple[str, bool]:
        """Collect one model reply. Returns (text, stopped_early)."""
        stream = provider.stream(messages, images=images, max_tokens=max_tokens)
        if not hasattr(stream, "__aiter__") and inspect.isawaitable(stream):
            stream = await stream
        if hasattr(stream, "__aiter__"):
            parts: list[str] = []
            async for chunk in stream:
                if self._is_stopping():
                    return "", True
                parts.append(str(chunk))
            return "".join(parts), False
        if inspect.isawaitable(stream):
            stream = await stream
        return ("" if stream is None else str(stream)), False

    # -------------------------------------------------------------------- run
    async def run(self, task: str) -> RunResult:
        started = self.clock.now()
        result = await self._run(task, started)
        self._log(
            "run_done",
            status=result.status,
            summary=(result.summary or "")[:240],
            claim=(result.claim or "")[:240],
            turns=result.turns,
            commands=result.commands,
            elapsed_ms=round((self.clock.now() - started) * 1000),
            verified_p=result.verified_p,
            error=(result.error or "")[:240],
        )
        return result

    async def _run(self, task: str, started: float) -> RunResult:
        max_turns = max(1, int(getattr(self.cfg, "max_turns", 6)))
        max_seconds = float(getattr(self.cfg, "max_seconds", 120.0))
        max_tokens = max(900, int(getattr(self.cfg, "max_tokens", 600)))

        history: list[str] = []
        feedback: list[str] = []
        turns = 0
        consecutive_failures = 0
        no_progress_turns = 0
        consecutive_single_clicks = 0
        last_click_xy: tuple[int, int] | None = None
        last_click_target = None
        escalated_reason = ""
        last_claim = ""
        last_missing = ""
        last_claim_turn = 0
        self._commands_run = 0
        self._use_escalation = False

        try:
            for turn in range(1, max_turns + 1):
                if self._is_stopping():
                    return self._stopped_result(turns, USER_STOPPED)
                if self.clock.now() - started >= max_seconds:
                    return RunResult(
                        status="timeout",
                        summary="Not finished: ran out of time before the task was done",
                        turns=turns,
                        commands=self._commands_run,
                    )
                frame = await self._fresh_ready_frame()
                if self._is_stopping():
                    return self._stopped_result(turns, USER_STOPPED)
                if frame is None:
                    error = "No screen frame arrived before planning; check screen capture"
                    return RunResult(
                        status="error",
                        summary="Task failed: no screen frame arrived",
                        turns=turns,
                        commands=self._commands_run,
                        error=error,
                    )
                turns = turn

                target = tuple(frame.meta.get(k, (self.active_destination or {}).get(k))
                               for k in ("display", "window_id", "tab_id"))
                if target != last_click_target:
                    no_progress_turns = consecutive_single_clicks = 0
                    last_click_xy = None
                    last_click_target = target

                if self.escalation_provider is not None and (
                    self._use_escalation or consecutive_failures >= 2 or no_progress_turns >= 2
                ):
                    if not self._use_escalation:
                        if consecutive_failures >= 2:
                            escalated_reason = "consecutive_failures"
                        elif consecutive_single_clicks >= STUCK_SINGLE_CLICKS:
                            escalated_reason = "stuck_clicks"
                        else:
                            escalated_reason = "no_progress"
                    self._use_escalation = True
                    active = self.escalation_provider
                else:
                    active = self.provider
                self._active_provider = active

                if turn == 1 and self._snapshot is None:
                    await self._refresh_snapshot()
                    if self._is_stopping():
                        return self._stopped_result(turns, USER_STOPPED)
                self._inventory_text = format_desktop_inventory(self._snapshot, current_display=frame.meta.get("display"))
                self._had_inventory |= bool(self._snapshot)
                windows = (self._snapshot or {}).get("windows") or []
                prompt = build_turn_prompt(
                    task,
                    frame,
                    turn,
                    max_turns,
                    history,
                    feedback,
                    [*self.hints, *self.private_hints] if self.private_hints else self.hints,
                    inventory=self._inventory_text,
                )
                messages = [
                    Message("system", FAST_DRIVE_SYSTEM_PROMPT),
                    Message("user", prompt),
                ]
                plan_at = self.clock.now()
                text, stopped_early = await self._call_model(active, messages, [frame], max_tokens)
                if stopped_early or self._is_stopping():
                    return self._stopped_result(turns, USER_STOPPED)

                plan: ParsedPlan = parse_plan_response(text)
                timing = getattr(active, "timing", None)
                self._log(
                    "fast_drive_turn",
                    turn=turn,
                    provider=str(getattr(active, "name", "")),
                    elapsed_ms=round((self.clock.now() - plan_at) * 1000),
                    frame_seq=frame.seq,
                    display=frame.meta.get("display"),
                    window_id=frame.meta.get("window_id"),
                    escalated=self._use_escalation,
                    escalated_reason=escalated_reason,
                    consecutive_failures=consecutive_failures,
                    no_progress_turns=no_progress_turns,
                    inventory_windows=len(windows),
                    inventory_tabs=sum(len(w.get("tabs") or []) for w in windows),
                    mode=plan.mode,
                    actions=len(plan.actions),
                    fallback_commands=len(plan.commands),
                    done=plan.done,
                    say=plan.say.strip()[:200],
                    summary=plan.summary.strip()[:200],
                    parse_error=plan.parse_error[:120],
                    in_tokens=int(getattr(timing, "input_tokens", 0) or 0),
                    out_tokens=int(getattr(timing, "output_tokens", 0) or 0),
                )

                # Hold `done=true` speech until visual verification succeeds so
                # Pip never speaks an unverified answer and then contradicts it.
                say = plan.say.strip()
                if plan.mode in ("ask", "answer"):
                    if plan.actions or plan.commands:
                        feedback.append(f"{plan.mode} must have no actions. Use act for commands.")
                        consecutive_failures += 1
                        continue
                    say = say or plan.summary.strip()
                    if plan.mode == "ask":
                        if say:
                            self.said.append(say)
                            await self._say(say)
                        return RunResult(status="asked", summary=say, turns=turn, commands=self._commands_run)
                    if not say:
                        feedback.append("Provide a concise answer in say.")
                        consecutive_failures += 1
                        continue
                    plan.done = True
                    plan.summary = say
                destination = None
                actions = []
                sources = []
                if plan.actions:
                    actions = browser_navigation(plan.actions, task)
                    try:
                        command_lines, destination = compile_turn(actions, frame.width, frame.height, sources=sources)
                    except ValueError as exc:
                        feedback.append(str(exc))
                        consecutive_failures += 1
                        continue
                else:
                    command_lines = list(plan.commands)
                    sources = [{} for _ in command_lines]

                if destination:
                    if destination["op"] == "refresh_desktop":
                        await self._refresh_snapshot()
                        feedback.append("Desktop inventory refreshed." if self._snapshot else "Desktop inventory unavailable.")
                        continue
                    try:
                        destination = await self._resolve_destination(destination)
                    except ValueError as exc:
                        await self._refresh_snapshot()
                        feedback.append(f"{exc} Recheck the latest inventory and replan using current IDs.")
                        consecutive_failures += 1
                        continue

                commands: list[Command] = []
                command_sources = []
                compile_feedback = ""
                for line, source in zip(command_lines, sources, strict=True):
                    parsed = parse_line(line, width=frame.width, height=frame.height)
                    if isinstance(parsed, Command):
                        if destination:
                            parsed.args["destination"] = destination
                        commands.append(parsed)
                        command_sources.append(source)
                    elif parsed is not None:
                        reason = getattr(parsed, "reason", "invalid command")
                        compile_feedback = f"Ignored an invalid command line: {reason}"

                if plan.parse_error:
                    if not plan.actions and not plan.commands and not plan.done:
                        feedback.append(
                            "Your reply was not a valid JSON plan. Reply with ONE JSON object only: "
                            '{"say": "...", "actions": [...], "done": false, "summary": ""}'
                        )
                        history.append(f"Turn {turn}: invalid reply")
                        consecutive_failures += 1
                        continue
                    if not commands and not plan.done:
                        compile_feedback = "No valid commands were found in your reply."
                if plan.actions and not commands:
                    feedback.append(compile_feedback or "No valid commands were compiled from your actions.")
                    consecutive_failures += 1
                    continue

                if commands and not await self._authorize(commands, command_sources, frame, task, plan):
                    return self._stopped_result(turns, "The requested action was not confirmed.")
                if say and not plan.done:
                    self.said.append(say)
                    self._log("fast_drive_say", turn=turn, text=say[:200], deferred=False)
                    await self._say(say)
                had_visual_action = any(_is_visual(cmd) for cmd in commands)
                had_open = any(cmd.verb == "open" for cmd in commands)
                # Planning can span several regular captures. Only a later
                # frame can represent the effects of this command batch.
                before_frame = self._newest() or frame
                if self.expected_target_epoch is not None or self.expected_layout_epoch is not None:
                    if not self._frame_ready(before_frame):
                        before_frame = await self._fresh_ready_frame()
                    if before_frame is None:
                        return RunResult("unverified", summary="The target changed before dispatch.", turns=turn)
                before_seq = before_frame.seq
                self._last_receipt = None
                sent_at = self.clock.now()

                try:
                    errors = await self._execute_commands(commands, frame)
                except ValueError as exc:
                    await self._refresh_snapshot()
                    return RunResult(status="unverified", summary=str(exc), error=str(exc),
                                     turns=turn, commands=self._commands_run, verified_p=0.0)
                ack_at = self.clock.now()
                last = next((c for c in reversed(commands) if c.verb != "wait"), None)
                activation = last if last and (last.verb in ("click", "double") or presses_return(last)) else None
                if errors is None:
                    return self._stopped_result(turns, USER_INTERRUPTED)
                exec_failed = bool(errors)
                if errors:
                    feedback.append(f"A command failed: {'; '.join(errors[:3])}")
                if self._is_stopping():
                    return self._stopped_result(turns, USER_STOPPED)

                # Wait for a post-action frame so the next turn and the verifier
                # never look at stale pre-action pixels.
                after_frame: Frame | None = before_frame
                got_fresh_frame = True
                diff_frac: float | None = None
                if had_visual_action or any(cmd.verb == "wait" for cmd in commands):
                    timeout = OPEN_WAIT_S if had_open else ACTION_WAIT_S
                    fresh = await self._wait_fresh(before_seq, timeout)
                    got_fresh_frame = fresh is not None
                    after_frame = fresh
                    if fresh is not None:
                        diff_frac = frame_diff_fraction(before_frame, fresh)
                        # A native receipt can predate an asynchronous DOM update.
                        # Spend only the remainder of the post-ack budget.
                        while activation and not exec_failed and diff_frac < NO_PROGRESS_DIFF_THRESHOLD:
                            remaining = SETTLE_AFTER_ACK_S - (self.clock.now() - ack_at)
                            if remaining <= 0 or self._is_stopping():
                                break
                            newer = await self._wait_fresh(fresh.seq, remaining)
                            if newer is None:
                                break
                            after_frame = fresh = newer
                            diff_frac = frame_diff_fraction(before_frame, fresh)
                    self._log(
                        "fast_drive_batch",
                        turn=turn,
                        commands=len(commands),
                        verbs=[cmd.verb for cmd in commands],
                        lines=[_log_cmd_summary(cmd) for cmd in commands],
                        exec_ms=round((ack_at - sent_at) * 1000),
                        frame_ms=round((self.clock.now() - ack_at) * 1000),
                        before_seq=before_seq,
                        after_seq=fresh.seq if fresh else None,
                        diff_fraction=round(diff_frac, 5) if diff_frac is not None else None,
                        display=frame.meta.get("display"),
                        failed=exec_failed,
                        errors=errors,
                    )
                    if self._is_stopping():
                        return self._stopped_result(turns, USER_STOPPED)

                if destination or had_open or any(a.get("op") == "navigate_url" for a in actions):
                    await self._refresh_snapshot()
                    self._inventory_text = format_desktop_inventory(
                        self._snapshot, current_display=after_frame.meta.get("display") if after_frame else None
                    )
                if not got_fresh_frame:
                    # Do not re-plan or retry a destructive operation against
                    # the same pixels when capture stopped after dispatch.
                    return RunResult(status="unverified", summary="No fresh post-action screenshot arrived",
                                     turns=turn, commands=self._commands_run, verified_p=0.0)
                command_text = "; ".join(_log_cmd_summary(cmd) if destination else cmd.raw for cmd in commands)
                if command_text:
                    entry = f"Turn {turn}: ran {command_text}"
                    if say:
                        entry = f"Turn {turn}: said {say!r}; ran {command_text}"
                else:
                    entry = f"Turn {turn}: said {say!r}; no actions" if say else f"Turn {turn}: no actions"
                history.append(entry[:500])
                if activation and not exec_failed:
                    history.append(
                        f"Turn {turn}: {activation.raw} already fired. Check for a success banner or pending update. "
                        "Do not reopen or repeat a submission that may have succeeded."
                    )

                if destination or had_open:
                    no_progress_turns = consecutive_single_clicks = 0
                    last_click_xy = last_click_target = None
                if plan.done and not exec_failed:
                    summary = plan.summary.strip() or say or " ".join(self.said[-2:]) or "done"
                    verify_at = self.clock.now()
                    verified = await verify_completion(
                        active,
                        task,
                        summary,
                        before_frame,
                        after_frame,
                        commands,
                        had_visual_action,
                        context=self.verify_context,
                        inventory=self._inventory_text,
                        mode=plan.mode,
                    )
                    if self._is_stopping():
                        return self._stopped_result(turns)
                    # The provider still holds the planner's usage on a local veto.
                    v_timing = getattr(active, "timing", None) if verified.vision_called else None
                    self._log(
                        "fast_drive_verify",
                        turn=turn,
                        provider=str(getattr(active, "name", "")),
                        vision_called=verified.vision_called,
                        elapsed_ms=round((self.clock.now() - verify_at) * 1000),
                        verified=verified.verified,
                        confidence=verified.confidence,
                        missing=verified.missing,
                        diff_fraction=round(diff_frac, 5) if diff_frac is not None else None,
                        in_tokens=int(getattr(v_timing, "input_tokens", 0) or 0),
                        out_tokens=int(getattr(v_timing, "output_tokens", 0) or 0),
                    )
                    if verified.verified:
                        if say:
                            self.said.append(say)
                            self._log("fast_drive_say", turn=turn, text=say[:200], deferred=True)
                            await self._say(say)
                        return RunResult(
                            status="done",
                            summary=summary,
                            turns=turn,
                            commands=self._commands_run,
                            verified_p=verified.confidence,
                        )
                    if say:
                        self._log("fast_drive_say_suppressed", turn=turn, text=say[:200], reason="unverified")
                    last_claim = summary
                    last_missing = verified.missing or "The screen did not show the task finished."
                    last_claim_turn = turn
                    feedback.append(last_missing)
                    history.append(f"Turn {turn}: claimed done but verification failed: {last_missing}")
                    consecutive_failures += 1
                    continue

                if exec_failed:
                    consecutive_failures += 1
                    consecutive_single_clicks = 0
                    if compile_feedback:
                        feedback.append(compile_feedback)
                elif not commands:
                    message = (
                        compile_feedback
                        or "You returned no actions. Return one or more actions, or done=true when finished."
                    )
                    feedback.append(message)
                    consecutive_failures += 1
                    consecutive_single_clicks = 0
                else:
                    consecutive_failures = 0
                    non_wait = [c for c in commands if c.verb != "wait"]
                    single_click = len(non_wait) == 1 and non_wait[0].verb == "click"
                    cur_click_xy = (
                        (int(non_wait[0].args.get("x", -1)), int(non_wait[0].args.get("y", -1)))
                        if single_click
                        else None
                    )
                    repeated_spot = single_click and _near_click(last_click_xy, cur_click_xy)
                    if single_click:
                        consecutive_single_clicks = consecutive_single_clicks + 1 if repeated_spot else 1
                        last_click_xy = cur_click_xy
                    elif non_wait:
                        consecutive_single_clicks = 0
                        last_click_xy = None
                    if had_visual_action and diff_frac is not None and diff_frac < NO_PROGRESS_DIFF_THRESHOLD:
                        no_progress_turns += 1
                        feedback.append("Almost no visible change. Check the target or try a different approach.")
                    elif repeated_spot:
                        no_progress_turns += 1
                        feedback.append("Repeated click at the same spot. Try a different approach.")
                    elif non_wait:
                        no_progress_turns = 0
                    if compile_feedback:
                        feedback.append(compile_feedback)
        except asyncio.CancelledError:
            return self._stopped_result(turns, USER_STOPPED)
        except Exception as exc:
            provider_name = str(getattr(self._active_provider, "name", "") or "")
            self._log("fast_drive_error", error=str(exc), provider=provider_name)
            return RunResult(
                status="error",
                summary=f"Task failed: {exc}",
                turns=turns,
                commands=self._commands_run,
                error=str(exc),
                failed_model=provider_name,
            )

        if last_claim_turn and last_claim_turn == turns:
            summary = f"Not finished: {last_missing}" if last_missing else "Not finished: could not confirm the task was done"
            return RunResult(
                status="unverified",
                summary=summary,
                turns=turns,
                commands=self._commands_run,
                error=last_missing or "could not verify completion",
                verified_p=0.0,
                claim=last_claim,
            )
        return RunResult(
            status="max_turns",
            summary="Not finished: ran out of steps before the task was done",
            turns=turns,
            commands=self._commands_run,
        )
