"""Offline, 100%-silent unit tests for pip_voice.py."""

from __future__ import annotations

import base64
import contextlib
import io
import struct
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

import pip_voice


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, content: bytes = b"", json_data=None) -> None:
        self.status_code = status_code
        self.content = content
        self._json = json_data

    def json(self):
        return self._json


class _FakeHttpClient:
    def __init__(self, response: _FakeResponse | list[_FakeResponse]) -> None:
        self.responses = response if isinstance(response, list) else [response]
        self.calls: list[dict] = []

    def post(self, url, *, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json, "timeout": timeout})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]

    def close(self) -> None:
        pass


def _make_sample_wav(samples: int = 240, sample_rate: int = 24_000) -> bytes:
    pcm = struct.pack(f"<{samples}h", *([1000] * samples))
    return pip_voice.pcm16_to_wav(pcm, sample_rate=sample_rate)


class EarconTests(unittest.TestCase):
    def test_all_earcons_valid_wav_bounds_and_no_clipping(self) -> None:
        bank = pip_voice.build_earcon_bank()
        self.assertEqual(set(bank.keys()), set(pip_voice.EARCON_NAMES))
        for name, wav_bytes in bank.items():
            with self.subTest(earcon=name):
                self.assertTrue(pip_voice.is_wav_bytes(wav_bytes))
                with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertEqual(wf.getframerate(), pip_voice.DEFAULT_SAMPLE_RATE)
                    n_frames = wf.getnframes()
                    dur_ms = (n_frames / wf.getframerate()) * 1000.0
                    self.assertGreaterEqual(dur_ms, 30.0)
                    self.assertLessEqual(dur_ms, 350.0)
                    raw = wf.readframes(n_frames)
                ints = struct.unpack(f"<{len(raw) // 2}h", raw)
                peak = max(abs(x) for x in ints) / 32767.0
                self.assertGreater(peak, 0.05)
                self.assertLessEqual(peak, 0.40)

    def test_earcon_player_silent_dispatches_nothing_to_winsound(self) -> None:
        with mock.patch.object(pip_voice, "winsound", create=True) as ws:
            ep = pip_voice.EarconPlayer(dry_run=True)
            self.assertFalse(ep.play("wake"))
            self.assertEqual(ep.last_played, "wake")
            ws.PlaySound.assert_not_called()

    def test_earcon_player_unknown_raises(self) -> None:
        ep = pip_voice.EarconPlayer(mute=True)
        with self.assertRaises(KeyError):
            ep.play("nope")


class SanitizerTests(unittest.TestCase):
    def test_strips_markdown_urls_code_and_paths(self) -> None:
        raw = (
            "## Heading\n"
            "Check [the docs](https://example.com/a/b) and https://foo.bar/baz!\n"
            "```python\nprint('secret code')\n```\n"
            "Updated `D:\\source\\repos\\freefall\\pip_voice.py` **successfully**!!!"
        )
        cleaned = pip_voice.sanitize_for_speech(raw, max_sentences=5)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("print", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("D:\\source", cleaned)
        self.assertIn("pip_voice.py", cleaned)
        self.assertIn("the docs", cleaned)
        self.assertNotIn("!!!", cleaned)

    def test_caps_sentences_and_length(self) -> None:
        long_text = "One short line. Two short lines. Three short lines. Four short lines."
        self.assertEqual(
            pip_voice.sanitize_for_speech(long_text, max_sentences=2),
            "One short line. Two short lines.",
        )
        capped = pip_voice.sanitize_for_speech("word " * 100, max_chars=60)
        self.assertLessEqual(len(capped), 61)
        self.assertTrue(capped.endswith("."))

    def test_empty_after_strip(self) -> None:
        self.assertEqual(pip_voice.sanitize_for_speech("https://example.com ```x```"), "")


class CacheTests(unittest.TestCase):
    def test_cache_key_isolated_by_backend_and_voice_and_normalizes_text(self) -> None:
        k1 = pip_voice.PhraseCache.make_key("gemini", "Kore", "  Done. ")
        k2 = pip_voice.PhraseCache.make_key("gemini", "Kore", "done.")
        k3 = pip_voice.PhraseCache.make_key("cartesia", "Kore", "done.")
        k4 = pip_voice.PhraseCache.make_key("gemini", "Puck", "done.")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertNotEqual(k1, k4)

    def test_disk_and_memory_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav = _make_sample_wav()
            c1 = pip_voice.PhraseCache(cache_dir=tmp)
            self.assertIsNone(c1.get("gemini", "Kore", "Ready."))
            saved = c1.put("gemini", "Kore", "Ready.", wav)
            self.assertIsNotNone(saved)
            self.assertTrue(Path(saved).is_file())
            self.assertEqual(c1.count_disk_entries(), 1)
            # Fresh cache instance hits disk and populates RAM.
            c2 = pip_voice.PhraseCache(cache_dir=tmp)
            self.assertEqual(c2.get("gemini", "Kore", "ready."), wav)
            self.assertEqual(c2.get("gemini", "Kore", "READY."), wav)


class BackendSelectionTests(unittest.TestCase):
    def test_priority_order(self) -> None:
        sel = lambda env, edge=False, ff=False: pip_voice.select_backend(
            env=env, check_registry=False, edge_available=edge, ffmpeg_ok=ff
        )
        self.assertEqual(sel({}), "none")
        self.assertEqual(sel({}, edge=True, ff=False), "none")
        self.assertEqual(sel({}, edge=True, ff=True), "edge")
        self.assertEqual(sel({"GEMINI_API_KEY": "g"}, edge=True, ff=True), "gemini")
        self.assertEqual(sel({"GEMINI_API_KEY": "g", "OPENAI_API_KEY": "o"}), "openai")
        self.assertEqual(sel({"OPENAI_API_KEY": "o", "DEEPGRAM_API_KEY": "d"}), "deepgram")
        self.assertEqual(sel({"DEEPGRAM_API_KEY": "d", "ELEVENLABS_API_KEY": "e"}), "elevenlabs")
        self.assertEqual(sel({"ELEVENLABS_API_KEY": "e", "CARTESIA_API_KEY": "c"}), "cartesia")

    def test_explicit_override_and_sapi_opt_in(self) -> None:
        self.assertEqual(
            pip_voice.select_backend("sapi", env={}, check_registry=False),
            "sapi",
        )
        self.assertEqual(
            pip_voice.select_backend(env={"PIP_TTS_BACKEND": "none", "GEMINI_API_KEY": "g"}, check_registry=False),
            "none",
        )
        with self.assertRaises(ValueError):
            pip_voice.select_backend("bogus", env={}, check_registry=False)


class HttpSynthesisTests(unittest.TestCase):
    def test_cartesia_request(self) -> None:
        wav = _make_sample_wav()
        client = _FakeHttpClient(_FakeResponse(content=wav))
        out = pip_voice.synthesize_cartesia("Hi", api_key="sk_test", client=client)
        self.assertEqual(out, wav)
        call = client.calls[0]
        self.assertEqual(call["url"], pip_voice.CARTESIA_ENDPOINT)
        self.assertEqual(call["headers"]["Authorization"], "Bearer sk_test")
        self.assertEqual(call["headers"]["Cartesia-Version"], pip_voice.CARTESIA_API_VERSION)
        self.assertEqual(call["json"]["model_id"], pip_voice.DEFAULT_CARTESIA_MODEL)
        self.assertEqual(call["json"]["output_format"]["container"], "wav")

    def test_elevenlabs_wraps_raw_pcm_in_wav(self) -> None:
        pcm = struct.pack("<100h", *([500] * 100))
        client = _FakeHttpClient(_FakeResponse(content=pcm))
        out = pip_voice.synthesize_elevenlabs("Hi", api_key="el_test", client=client)
        self.assertTrue(pip_voice.is_wav_bytes(out))
        call = client.calls[0]
        self.assertIn("output_format=pcm_24000", call["url"])
        self.assertEqual(call["headers"]["xi-api-key"], "el_test")
        self.assertEqual(call["json"]["model_id"], pip_voice.DEFAULT_ELEVENLABS_MODEL)

    def test_deepgram_request(self) -> None:
        wav = _make_sample_wav()
        client = _FakeHttpClient(_FakeResponse(content=wav))
        out = pip_voice.synthesize_deepgram("Hi", api_key="dg_test", client=client)
        self.assertEqual(out, wav)
        call = client.calls[0]
        self.assertIn("encoding=linear16", call["url"])
        self.assertIn("container=wav", call["url"])
        self.assertEqual(call["headers"]["Authorization"], "Token dg_test")

    def test_openai_request(self) -> None:
        wav = _make_sample_wav()
        client = _FakeHttpClient(_FakeResponse(content=wav))
        out = pip_voice.synthesize_openai("Hi", api_key="oa_test", client=client)
        self.assertEqual(out, wav)
        call = client.calls[0]
        self.assertEqual(call["url"], pip_voice.OPENAI_ENDPOINT)
        self.assertEqual(call["json"]["model"], pip_voice.DEFAULT_OPENAI_MODEL)
        self.assertEqual(call["json"]["response_format"], "wav")

    def test_gemini_request_and_wav_and_pcm_decoding(self) -> None:
        wav = _make_sample_wav()
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/wav",
                                    "data": base64.b64encode(wav).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
        client = _FakeHttpClient(_FakeResponse(json_data=payload))
        out = pip_voice.synthesize_gemini("Hello", api_key="gm_test", client=client)
        self.assertEqual(out, wav)
        call = client.calls[0]
        self.assertIn(f"/models/{pip_voice.DEFAULT_GEMINI_TTS_MODEL}:generateContent", call["url"])
        self.assertEqual(call["headers"]["x-goog-api-key"], "gm_test")
        self.assertEqual(call["json"]["generationConfig"]["responseModalities"], ["AUDIO"])

        # Raw PCM fallback with rate=24000 mime parameter.
        pcm = struct.pack("<80h", *([250] * 80))
        pcm_payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inline_data": {
                                    "mime_type": "audio/l16;rate=24000",
                                    "data": base64.b64encode(pcm).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
        out2 = pip_voice.synthesize_gemini(
            "Hello",
            api_key="gm_test",
            client=_FakeHttpClient(_FakeResponse(json_data=pcm_payload)),
        )
        self.assertTrue(pip_voice.is_wav_bytes(out2))

    def test_http_error_does_not_leak_key(self) -> None:
        secret = "SUPER_SECRET_KEY_12345"
        client = _FakeHttpClient(_FakeResponse(status_code=401, content=secret.encode()))
        with self.assertRaises(pip_voice.TTSError) as ctx:
            pip_voice.synthesize_cartesia("Hi", api_key=secret, client=client)
        self.assertNotIn(secret, str(ctx.exception))


class QueueAndBargeInTests(unittest.TestCase):
    def test_cache_hit_skips_second_http_call(self) -> None:
        wav = _make_sample_wav()
        played: list[bytes] = []
        client = _FakeHttpClient(_FakeResponse(content=wav))
        with tempfile.TemporaryDirectory() as tmp:
            player = pip_voice.AudioPlayer(play_fn=played.append, stop_fn=lambda: None)
            with pip_voice.PipVoice(
                backend="cartesia",
                cache_dir=tmp,
                http_client=client,
                player=player,
                env={"CARTESIA_API_KEY": "sk_test"},
                check_registry=False,
            ) as voice:
                voice.speak("Done.", wait=True)
                voice.speak("done.", wait=True)
                self.assertEqual(len(client.calls), 1)
                self.assertEqual(voice.synth_calls, 1)
                self.assertEqual(voice.cache_hits, 1)
                self.assertEqual(len(played), 2)

    def test_barge_in_cancels_inflight_speech(self) -> None:
        wav = _make_sample_wav()
        started = threading.Event()
        release = threading.Event()
        played: list[bytes] = []
        stops: list[int] = []

        class _SlowClient:
            def post(self, *args, **kwargs):
                started.set()
                release.wait(timeout=2.0)
                return _FakeResponse(content=wav)

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            player = pip_voice.AudioPlayer(play_fn=played.append, stop_fn=lambda: stops.append(1))
            with pip_voice.PipVoice(
                backend="cartesia",
                cache_dir=tmp,
                http_client=_SlowClient(),
                player=player,
                env={"CARTESIA_API_KEY": "sk_test"},
                check_registry=False,
            ) as voice:
                voice.speak("Long first reply.", interrupt=False)
                self.assertTrue(started.wait(timeout=1.0))
                voice.stop()
                release.set()
                # Wait briefly for worker to finish discarding stale reply.
                voice.speak("Short second reply.", interrupt=True, wait=True)
                self.assertEqual(len(played), 1)
                self.assertGreaterEqual(len(stops), 2)

    def test_warm_phrases_and_dry_run_mode(self) -> None:
        wav = _make_sample_wav()
        client = _FakeHttpClient(_FakeResponse(content=wav))
        with tempfile.TemporaryDirectory() as tmp:
            with pip_voice.PipVoice(
                backend="cartesia",
                cache_dir=tmp,
                http_client=client,
                mute=True,
                env={"CARTESIA_API_KEY": "sk_test"},
                check_registry=False,
            ) as voice:
                warmed = voice.warm_phrases(("Ready.", "Done."), background=False)
                self.assertEqual(warmed, 2)
                warmed_again = voice.warm_phrases(("Ready.", "Done."), background=False)
                self.assertEqual(warmed_again, 0)
                self.assertEqual(len(client.calls), 2)

        with (
            mock.patch.object(pip_voice, "winsound", create=True) as ws,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = pip_voice.main(["--demo-dry-run", "--backend", "none"])
            self.assertEqual(rc, 0)
            ws.PlaySound.assert_not_called()

    def test_winsound_async_uses_temp_wav_file_and_cleans_up_on_stop(self) -> None:
        wav = _make_sample_wav()
        seen_paths: list[str] = []

        class _FakeWinsound:
            SND_FILENAME = 0x20000
            SND_MEMORY = 0x4
            SND_NODEFAULT = 0x2
            SND_ASYNC = 0x1
            SND_PURGE = 0x40

            def __init__(self) -> None:
                self.calls: list[tuple[object, int]] = []

            def PlaySound(self, sound: object, flags: int) -> None:
                self.calls.append((sound, flags))
                if isinstance(sound, str):
                    seen_paths.append(sound)
                    assert Path(sound).is_file()

        fake_ws = _FakeWinsound()
        with mock.patch.object(pip_voice, "winsound", fake_ws):
            player = pip_voice.AudioPlayer(backend="winsound")
            self.assertTrue(player.play_wav(wav, block=False))
            self.assertEqual(len(seen_paths), 1)
            first_path = Path(seen_paths[0])
            self.assertTrue(first_path.is_file())
            self.assertEqual(
                fake_ws.calls[-1][1],
                fake_ws.SND_FILENAME | fake_ws.SND_NODEFAULT | fake_ws.SND_ASYNC,
            )

            # Playing a second async WAV replaces and removes the first temp file.
            self.assertTrue(player.play_wav(wav, block=False))
            self.assertFalse(first_path.exists())
            second_path = Path(seen_paths[1])
            self.assertTrue(second_path.is_file())

            # stop() purges winsound and deletes the active temp file.
            player.stop()
            self.assertFalse(second_path.exists())
            self.assertEqual(fake_ws.calls[-1], (None, fake_ws.SND_PURGE))


if __name__ == "__main__":
    unittest.main()
