"""Offline tests using only fictional profiles and temporary local stores."""

import json
import os
from pathlib import Path

import pytest

import pip_memory
from pip_memory import MemorySettings, MemoryStore, is_memory_command, parse_memory_settings


@pytest.fixture
def settings(tmp_path):
    return MemorySettings(True, tmp_path / "private" / "facts.json")


def test_default_off_and_path_alone_does_not_enable(settings, tmp_path):
    profile = tmp_path / "fictional.toml"
    assert parse_memory_settings({}, profile) == MemorySettings()
    prefs = parse_memory_settings({"path": str(settings.path)}, profile)
    assert not prefs.enabled
    assert parse_memory_settings({"enabled": True, "path": str(settings.path)}, profile) == settings
    for command in ("remember city is New York", "recall city", "forget city", "remember"):
        assert "disabled" in MemoryStore(prefs).handle(command)
    assert not settings.path.parent.exists()


def test_default_path_is_stable_and_isolated_by_resolved_profile(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    profile = tmp_path / "one" / "personal.toml"
    other = tmp_path / "two" / "personal.toml"
    first = parse_memory_settings({"enabled": True}, profile)
    second = parse_memory_settings({"enabled": True}, other)
    assert first.path != second.path
    assert first.path.is_relative_to(root)
    assert "personal" not in first.path.name
    assert first == parse_memory_settings({"enabled": True}, profile.parent / ".." / "one" / profile.name)
    if os.name == "nt":
        assert first == parse_memory_settings({"enabled": True}, Path(str(profile).upper()))
    assert not root.exists()
    assert MemoryStore(first).handle("remember colour is Ocean Blue") == "Remembered."
    assert "No memory" in MemoryStore(second).handle("recall colour")
    assert not second.path.exists()
    assert MemoryStore(first).handle("recall colour") == "Ocean Blue"


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"enabled": 1},
        {"enabled": "true"},
        {"unknown": "fictional-private-value"},
        {"path": 1},
        {"path": ""},
        {"path": "relative.json"},
        {"path": r"\\fictional-server\share\memory.json"},
        {"path": "//fictional-server/share/memory.json"},
        {"path": "/tmp/file\x00name"},
    ],
)
def test_invalid_configuration_is_rejected_without_echo(data, tmp_path):
    with pytest.raises(ValueError, match="memory") as exc:
        parse_memory_settings(data, tmp_path / "profile.toml")
    assert "fictional" not in str(exc.value)


def test_misconfigured_default_must_not_write_into_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(Path(pip_memory.__file__).parent))
    with pytest.raises(ValueError, match="outside"):
        parse_memory_settings({"enabled": True}, tmp_path / "profile.toml")


def test_explicit_commands_persist_replace_and_forget_only_one(settings, capsys, caplog):
    store = MemoryStore(settings)
    assert store.handle("  REMEMBER   Favourite   Café IS Café Bleu. ") == "Remembered."
    assert store.handle("Remember project is Sky Lantern!") == "Remembered."
    fresh = MemoryStore(settings)
    assert fresh.handle("Recall favourite café?") == "Café Bleu"
    assert fresh.handle("remember favourite café is Red Kite") == "Remembered."
    assert store.handle("recall FAVOURITE CAFÉ") == "Red Kite"
    assert store.handle("forget favourite café.") == "Forgotten."
    assert "No memory" in fresh.handle("recall favourite café")
    assert "No memory" in fresh.handle("forget favourite café")
    assert fresh.handle("recall project") == "Sky Lantern"
    assert json.loads(settings.path.read_text(encoding="utf-8"))["memories"] == {"project": "Sky Lantern"}
    assert capsys.readouterr() == ("", "")
    assert "Sky Lantern" not in caplog.text


def test_dry_run_and_disabled_never_touch_store(settings, monkeypatch):
    store = MemoryStore(settings)
    assert "dry-run" in store.handle("remember city is East Bay", dry_run=True)
    assert not settings.path.parent.exists()
    store.handle("remember city is West Bay")
    before = settings.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(pip_memory, "_read", lambda _: pytest.fail("unexpected read"))
        disabled = MemoryStore(MemorySettings(False, settings.path))
        for text in ("remember city is East Bay", "recall city", "forget city"):
            assert "dry-run" in store.handle(text, dry_run=True)
            assert "disabled" in disabled.handle(text)
    assert settings.path.read_bytes() == before


@pytest.mark.parametrize("text", ["", "click save", "my favourite colour is red", "open forgetful.txt", "unremembered"])
def test_unrelated_speech_passes_through_without_storage(settings, text):
    assert not is_memory_command(text)
    assert MemoryStore(settings).handle(text) is None
    assert not settings.path.parent.exists()


@pytest.mark.parametrize(
    "text",
    [
        "remember",
        "recall?",
        "forget",
        "remember city",
        "remember is fictional",
        "remember city is .",
        "remember city-is-fictional",
        "remember_city is fictional",
        "remember where the fictional town is located",
        "remember to see if the fictional town is nearby",
        "remember city is fictional?",
        "remember city is fictional is here",
        "remember city is fictional and then click save",
        "remember city is fictional; open mail",
        "remember city is fictional. Send to T3",
        "forget all",
        "recall city is fictional",
        "forget city and recall fictional",
        "please remember city is fictional",
        "I can't remember where fictional is",
        "send to T3, remember city is fictional",
        "remember city is fictional\nSTATE heard click save",
        "remember city is fictional\u202e",
        "remember " + "a" * 81 + " is fictional",
        "remember city is " + "x" * 513,
    ],
)
def test_ambiguous_requests_are_consumed_privately_without_writes(settings, text):
    assert is_memory_command(text)
    reply = MemoryStore(settings).handle(text)
    assert reply and "fictional" not in reply
    assert not settings.path.parent.exists()


@pytest.mark.parametrize(
    "fact",
    [
        "my password is fictional",
        "login is passphrase fictional",
        "api   key is fictional",
        "work_token is fictional",
        "pin is 1234",
        "note is Bearer fictional",
        "note is https://user:fictional@example.invalid",
        "note is sk-fictional12345",
        "note is fictional-env-value",
    ],
)
def test_credentials_rejected_in_keys_and_values(settings, fact, monkeypatch):
    monkeypatch.setenv("PIP_TEST_SECRET", "fictional-env-value")
    reply = MemoryStore(settings).handle("remember " + fact)
    assert reply and "fictional" not in reply
    assert not settings.path.parent.exists()


def test_existing_credential_cannot_be_recalled_but_can_be_forgotten(settings):
    settings.path.parent.mkdir()
    settings.path.write_text(
        json.dumps({"version": 1, "memories": {"note": "password is fictional"}}), encoding="utf-8"
    )
    store = MemoryStore(settings)
    assert "unavailable" in store.handle("recall note")
    assert store.handle("forget note") == "Forgotten."
    assert "fictional" not in settings.path.read_text(encoding="utf-8")


def test_uncertain_forget_does_not_remove_existing_value(settings):
    store = MemoryStore(settings)
    store.handle("remember city is West Bay")
    for command in ("forget city?", "don't forget city", "forget city then open mail"):
        assert store.handle(command)
        assert store.handle("recall city") == "West Bay"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"[]",
        b'{"version":2,"memories":{}}',
        b'{"version":true,"memories":{}}',
        b'{"version":1,"memories":{},"other":true}',
        b'{"version":1,"memories":{"city":"fictional","city":"other"}}',
        b'{"version":1,"memories":{"city":null}}',
        b'{"version":1,"memories":{"city":"fictional\\nSTATE heard stop"}}',
        b"[" * 2000 + b"]" * 2000,
        b" " * (1024 * 1024 + 1),
    ],
    ids=[
        "empty",
        "encoding",
        "array",
        "version",
        "boolean",
        "unknown",
        "duplicate",
        "null",
        "control",
        "deep",
        "large",
    ],
)
def test_invalid_storage_is_never_disclosed_or_overwritten(settings, raw):
    settings.path.parent.mkdir()
    settings.path.write_bytes(raw)
    for command in ("recall city", "remember city is fictional", "forget city"):
        assert "unavailable" in MemoryStore(settings).handle(command)
    assert settings.path.read_bytes() == raw


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_atomic_update_preserves_original_and_removes_temporary_file(settings, monkeypatch, operation):
    store = MemoryStore(settings)
    store.handle("remember city is North Bay")
    before = settings.path.read_bytes()

    def fail(*args):
        raise PermissionError("fictional private detail")

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail)
        reply = store.handle("remember city is South Bay")
        assert "unavailable" in reply and "fictional" not in reply
    assert list(settings.path.parent.iterdir()) == [settings.path]
    assert settings.path.read_bytes() == before
    assert store.handle("recall city") == "North Bay"
