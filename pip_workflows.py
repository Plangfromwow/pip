"""Parse app-scoped desktop tasks and resolve wake-stripped speech without executing it."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from pip_confirm import classify_confirm_reply, is_mid_task_cancel
from pip_memory import is_memory_command
from pip_report import parse_report_command
from pip_win_actions import parse_media_or_volume, parse_switch_app

MAX_WORKFLOWS = 64
MAX_STEPS = 12
MAX_STEP_CHARS = 500
MAX_NAME_CHARS = 64

# Same process-stem syntax as pip_profile. Importing the profile here would cycle.
_PROCESS = re.compile(r"[a-z0-9][a-z0-9_+.-]{0,79}(?<!\.exe)(?<!\.)", re.ASCII | re.I)
# Recognize malformed invocations too, but only execute the strict grammar below.
_INTENT = re.compile(r"\brun[\W_]*(?:(?:my|the|a)[\W_]+)?work[\W_]*flow", re.I)
_COMMAND = re.compile(r"run +workflow +(.+?)[.!?]?", re.I)
# Client stdin controls and reserved response/overlay lines. Ordinary tasks
# can still mention these words, e.g. "Click Allow" or "Type APPROVE 42".
_CONTROL = re.compile(
    r"^(?:approve|deny|cancel task|quit|exit$|stop$|sleep|go to sleep|pip go to sleep|"
    r"(?:cancel|pause|resume|stop) (?:the )?workflow|(?:hey|hi|ok|okay) pip|"
    r"state|level|ready|task (?:ok|err|verified)|overlay|confirm|say|bubble)\b"
)
_HANDOFF = re.compile(r"\b(?:send(?: this)? to|pass(?: this)? to|ask) t ?(?:3|three)\b|\bconfirm handoff\b")


@dataclass(frozen=True, slots=True)
class Workflow:
    app: str
    name: str
    steps: tuple[str, ...]


def _name(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_NAME_CHARS or not value.isprintable():
        return None
    words = value.lower().split()
    if not words or not all(word.isalnum() for word in words):
        return None
    return " ".join(words)


def _reserved(text: str, aliases: Mapping[str, str] | None) -> bool:
    # Only call pure classifiers here. Profile loading must never dispatch a command.
    words = " ".join(re.findall(r"[^\W_]+", text.lower()))
    return (
        not words
        or _CONTROL.match(words) is not None
        or _INTENT.search(text) is not None
        or _HANDOFF.search(words) is not None
        or is_memory_command(text)
        or parse_report_command(text) is not None
        or classify_confirm_reply(text) is not None
        or is_mid_task_cancel(text)
        or parse_switch_app(text, aliases=aliases) is not None
        or parse_media_or_volume(text) is not None
    )


def parse_workflows(data: object, *, aliases: Mapping[str, str] | None = None) -> tuple[Workflow, ...]:
    """Validate the [workflows] table atomically. Errors never echo private step text."""
    if not isinstance(data, dict) or len(data) > MAX_WORKFLOWS:
        raise ValueError(f"workflows must be a table with at most {MAX_WORKFLOWS} apps")
    workflows = []
    apps = set()
    for process, entries in data.items():
        if not isinstance(process, str) or not _PROCESS.fullmatch(process):
            raise ValueError("invalid workflow process stem (omit .exe)")
        app = process.lower()
        if app in apps:
            raise ValueError("duplicate workflow app")
        apps.add(app)
        if not isinstance(entries, dict) or not entries:
            raise ValueError("each workflow app must contain a non-empty table")
        if len(workflows) + len(entries) > MAX_WORKFLOWS:
            raise ValueError(f"at most {MAX_WORKFLOWS} workflows allowed")
        names = set()
        for phrase, tasks in entries.items():
            name = _name(phrase)
            if name is None or _reserved(name, aliases):
                raise ValueError("invalid or reserved workflow name")
            if name in names:
                raise ValueError("duplicate workflow name for app")
            names.add(name)
            if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_STEPS:
                raise ValueError(f"workflow must be an array of 1 to {MAX_STEPS} steps")
            steps = []
            for index, task in enumerate(tasks, 1):
                if (
                    not isinstance(task, str)
                    or len(task) > MAX_STEP_CHARS
                    or not task.isprintable()
                    or _reserved(task.strip(), aliases)
                ):
                    raise ValueError(f"invalid or reserved workflow step {index}")
                steps.append(task.strip())
            workflows.append(Workflow(app, name, tuple(steps)))
    return tuple(workflows)


def lookup_workflow(command: str, app: str | None, workflows: tuple[Workflow, ...]) -> Workflow | str | None:
    """Return an exact match, a spoken refusal to consume, or None for unrelated speech."""
    if not _INTENT.search(command):
        return None
    match = _COMMAND.fullmatch(command.strip()) if command.isprintable() else None
    name = _name(match[1]) if match else None
    if name is None:
        return "Say run workflow followed by its name."
    if app is None or not _PROCESS.fullmatch(app):
        return "Select an app before running a workflow."
    current = app.lower()
    for workflow in workflows:
        if workflow.app == current and workflow.name == name:
            return workflow
    return "No workflow with that name for the current app."
