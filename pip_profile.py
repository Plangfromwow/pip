"""Local, explicitly selected preferences for the Windows Pip launcher and voice bridge."""

from __future__ import annotations

import argparse
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pip_memory import MemorySettings, parse_memory_settings
from pip_voice import ALL_BACKENDS
from pip_workflows import Workflow, parse_workflows


@dataclass(frozen=True)
class T3Settings:
    project: Path | None = None
    model: str = "gemini-helium"
    effort: str = "medium"
    send_reports: bool = False

    def cli_options(self) -> dict[str, str]:
        if self.model.startswith("gemini-"):
            provider, key = "antigravity", "thought_level"
        elif self.model.startswith("gpt-"):
            provider, key = "codex", "reasoningEffort"
        else:
            provider, key = "opencode", "variant"
        return {"provider": provider, "model": self.model, "option": f"{key}={self.effort}"}


@dataclass(frozen=True)
class PipProfile:
    name: str = "pip"
    app: str = "chrome"
    aliases: dict[str, str] = field(default_factory=dict)
    tts_backend: str | None = None
    tts_voice: str | None = None
    t3: T3Settings = field(default_factory=T3Settings)
    memory: MemorySettings = field(default_factory=MemorySettings)
    workflows: tuple[Workflow, ...] = ()
    visual_windows: bool = False


def _table(data: object, section: str, allowed: set[str]) -> dict:
    if not isinstance(data, dict):
        raise ValueError(f"{section} must be a table")
    unknown = data.keys() - allowed
    if unknown:
        raise ValueError(f"unknown {section} setting: {sorted(unknown)[0]}")
    return data


def _string(value: object, key: str, pattern: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"invalid {key}")
    return value


def _process(value: object) -> str:
    return _string(value, "process stem (omit .exe)", r"[A-Za-z0-9][A-Za-z0-9_+.-]{0,79}(?<!\.[eE][xX][eE])")


def load_profile(path: str | Path | None = None) -> PipProfile:
    """No implicit project file. Only a named profile may change local routing."""
    path = path or os.environ.get("PIP_PROFILE")
    if not path:
        return PipProfile()
    profile_path = Path(path).expanduser()
    with profile_path.open("rb") as stream:
        data = _table(
            tomllib.load(stream),
            "profile",
            {"name", "app", "aliases", "tts_backend", "tts_voice", "t3", "memory", "workflows", "visual_windows"},
        )
    name = _string(data.get("name", "pip"), "assistant name", "[A-Za-z]{2,24}").lower()
    aliases = data.get("aliases", {})
    if not isinstance(aliases, dict):
        raise ValueError("aliases must be a table")
    targets = {}
    for phrase, process in aliases.items():
        key = _string(phrase, "app alias", r"[\w-]+(?: [\w-]+)*").lower()
        if key in targets:
            raise ValueError("duplicate app alias")
        targets[key] = _process(process)

    backend = data.get("tts_backend")
    if backend is not None and backend not in ("auto", *ALL_BACKENDS):
        raise ValueError("invalid tts_backend")
    voice = data.get("tts_voice")
    if voice is not None:
        _string(voice, "tts_voice", r"[^\x00-\x1f\x7f]{1,128}")

    t3 = _table(data.get("t3", {}), "t3", {"project", "model", "effort", "send_reports"})
    project = None
    if "project" in t3:
        # t3 may be a Windows .cmd shim. Keep shell metacharacters out of argv.
        project = Path(_string(t3["project"], "t3.project", r'[^\x00-\x1f"&|<>^%!]+')).expanduser()
        if not project.is_absolute() or not project.is_dir():
            raise ValueError("t3.project must point to an existing absolute directory")
    model = _string(t3.get("model", T3Settings.model), "t3.model", r"(?:gemini-|gpt-|openrouter/)[\w./-]+")
    effort = _string(t3.get("effort", "medium"), "t3.effort", "low|medium|high")
    send_reports = t3.get("send_reports", False)
    if not isinstance(send_reports, bool):
        raise ValueError("t3.send_reports must be a boolean")
    visual_windows = data.get("visual_windows", False)
    if not isinstance(visual_windows, bool):
        raise ValueError("visual_windows must be a boolean")
    return PipProfile(
        name=name,
        app=_process(data.get("app", "chrome")),
        aliases=targets,
        tts_backend=backend,
        tts_voice=voice,
        t3=T3Settings(project, model, effort, send_reports),
        memory=parse_memory_settings(data.get("memory", {}), profile_path),
        workflows=parse_workflows(data.get("workflows", {}), aliases=targets),
        visual_windows=visual_windows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Validate Pip preferences and print launcher defaults.")
    parser.add_argument("path", nargs="?")
    try:
        profile = load_profile(parser.parse_args().path)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            {
                "name": profile.name,
                "app": profile.app,
                "tts_backend": profile.tts_backend,
                "workflows": len(profile.workflows),
                "memory": profile.memory.enabled,
                "visual_windows": profile.visual_windows,
            }
        )
    )
