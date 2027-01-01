"""FastDriveLoop: a clean, unbridled Windows drive loop for vision models.

The model replies with one JSON plan per turn. Actions are compiled to ordinary
Freefall command lines and executed directly (no SafetyGate confirmations).
Completion is never trusted from the model's text alone: a local pixel-diff
check and a compact vision verification decide whether the task is really done.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from ..commands import MUTATING, Command, parse_line
from ..providers.base import Message
from ..types import Frame
from .drive_plan import (
    FAST_DRIVE_SYSTEM_PROMPT,
    ParsedPlan,
    browser_navigation,
    build_turn_prompt,
    compile_turn,
    parse_plan_response,
)
from .drive_verify import verify_completion
from .loop import BrainConfig, RunResult

ACTION_WAIT_S = 1.3
OPEN_WAIT_S = 1.5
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


class FastDriveBrain:
    """Minimal brain contract used by ``Session.plan`` with a JSON planner."""

    def __init__(
        self,
        provider,
        executor,
        ring,
        clock,
        *,
        escalation_provider=None,
        config: BrainConfig | None = None,
        telemetry=None,
        frame_ready=None,
        say_fn=None,
        stopping=None,
        active_destination=None,
        expected_layout_epoch=None,
        expected_target_epoch=None,
    ):
        self.active_destination = active_destination
        self.expected_layout_epoch = expected_layout_epoch
        self.expected_target_epoch = expected_target_epoch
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
    def _log(self, event: str, **fields: Any) -> None:
        if self.telemetry:
            try:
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
    def _accept_destination(self, result):
        obs = getattr(result, "observed", None) or {}
        if any(type(obs.get(k)) is not int for k in ("layout_epoch", "target_epoch")):
            raise ValueError("Unverified display change")
        self.active_destination = obs
        self.expected_layout_epoch = obs["layout_epoch"]
        self.expected_target_epoch = obs["target_epoch"]

    async def _execute_commands(self, commands: list[Command], frame: Frame) -> list[str] | None:
        """Run commands directly (no SafetyGate). Return errors, or None on stop."""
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
                if commands[0].args.get("destination") and not _result_error(results[0]):
                    self._accept_destination(results[0])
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
                self._accept_destination(result)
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
        max_turns = max(1, int(getattr(self.cfg, "max_turns", 6)))
        max_seconds = float(getattr(self.cfg, "max_seconds", 120.0))
        max_tokens = max(900, int(getattr(self.cfg, "max_tokens", 600)))

        history: list[str] = []
        feedback: list[str] = []
        turns = 0
        consecutive_failures = 0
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

                if (
                    self.escalation_provider is not None
                    and (self._use_escalation or consecutive_failures >= 2)
                ):
                    self._use_escalation = True
                    active = self.escalation_provider
                else:
                    active = self.provider
                self._active_provider = active

                prompt = build_turn_prompt(
                    task,
                    frame,
                    turn,
                    max_turns,
                    history,
                    feedback,
                    [*self.hints, *self.private_hints] if self.private_hints else self.hints,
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
                    escalated=self._use_escalation,
                    actions=len(plan.actions),
                    fallback_commands=len(plan.commands),
                    done=plan.done,
                    in_tokens=int(getattr(timing, "input_tokens", 0) or 0),
                    out_tokens=int(getattr(timing, "output_tokens", 0) or 0),
                )

                say = plan.say.strip()
                if say:
                    self.said.append(say)
                    await self._say(say)

                destination = None
                if plan.actions:
                    actions = browser_navigation(plan.actions, task)
                    command_lines, destination = compile_turn(actions, frame.width, frame.height)
                else:
                    command_lines = list(plan.commands)

                commands: list[Command] = []
                compile_feedback = ""
                for line in command_lines:
                    parsed = parse_line(line, width=frame.width, height=frame.height)
                    if isinstance(parsed, Command):
                        if destination:
                            parsed.args["destination"] = destination
                        commands.append(parsed)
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
                    if destination:
                        feedback.append("Stay on the already focused target.")
                        continue
                before_seq = before_frame.seq
                self._last_receipt = None
                sent_at = self.clock.now()

                errors = await self._execute_commands(commands, frame)
                ack_at = self.clock.now()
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
                if had_visual_action or any(cmd.verb == "wait" for cmd in commands):
                    timeout = OPEN_WAIT_S if had_open else ACTION_WAIT_S
                    fresh = await self._wait_fresh(before_seq, timeout)
                    got_fresh_frame = fresh is not None
                    after_frame = fresh
                    self._log(
                        "fast_drive_batch", turn=turn, commands=len(commands),
                        verbs=[cmd.verb for cmd in commands],
                        exec_ms=round((ack_at - sent_at) * 1000),
                        frame_ms=round((self.clock.now() - ack_at) * 1000),
                        before_seq=before_seq, after_seq=fresh.seq if fresh else None,
                        failed=exec_failed, errors=errors,
                    )
                    if self._is_stopping():
                        return self._stopped_result(turns, USER_STOPPED)

                if not got_fresh_frame:
                    # Do not re-plan or retry a destructive operation against
                    # the same pixels when capture stopped after dispatch.
                    return RunResult(status="unverified", summary="No fresh post-action screenshot arrived",
                                     turns=turn, commands=self._commands_run, verified_p=0.0)
                command_text = "; ".join(cmd.raw for cmd in commands)
                if command_text:
                    entry = f"Turn {turn}: ran {command_text}"
                    if say:
                        entry = f"Turn {turn}: said {say!r}; ran {command_text}"
                else:
                    entry = f"Turn {turn}: said {say!r}; no actions" if say else f"Turn {turn}: no actions"
                history.append(entry[:500])

                if plan.done and not exec_failed:
                    summary = plan.summary.strip() or say or " ".join(self.said[-2:]) or "done"
                    verify_at = self.clock.now()
                    verified = await verify_completion(
                        active, task, summary, before_frame, after_frame, commands, had_visual_action,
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
                        in_tokens=int(getattr(v_timing, "input_tokens", 0) or 0),
                        out_tokens=int(getattr(v_timing, "output_tokens", 0) or 0),
                    )
                    if verified.verified:
                        return RunResult(
                            status="done",
                            summary=summary,
                            turns=turn,
                            commands=self._commands_run,
                            verified_p=verified.confidence,
                        )
                    last_claim = summary
                    last_missing = verified.missing or "The screen did not show the task finished."
                    last_claim_turn = turn
                    feedback.append(last_missing)
                    history.append(f"Turn {turn}: claimed done but verification failed: {last_missing}")
                    consecutive_failures += 1
                    continue

                if exec_failed:
                    consecutive_failures += 1
                    if compile_feedback:
                        feedback.append(compile_feedback)
                elif not commands:
                    message = (
                        compile_feedback
                        or "You returned no actions. Return one or more actions, or done=true when finished."
                    )
                    feedback.append(message)
                    consecutive_failures += 1
                else:
                    consecutive_failures = 0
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
