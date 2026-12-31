"""Unit tests for UtteranceSegmenter and helpers in whisper_listener.py."""

from __future__ import annotations

import pathlib
import sys
import unittest

import numpy as np

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LISTENER_DIR = REPO_ROOT / "clients" / "windows-voice"
if str(LISTENER_DIR) not in sys.path:
    sys.path.insert(0, str(LISTENER_DIR))

from whisper_listener import UtteranceSegmenter, is_likely_hallucination  # noqa: E402

SAMPLE_RATE = 16000
CHUNK_MS = 100
CHUNK_SAMPLES = SAMPLE_RATE * CHUNK_MS // 1000


def make_chunk(ms: int, amplitude: float, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Create a constant-amplitude float32 chunk whose RMS equals abs(amplitude)."""
    n = sample_rate * ms // 1000
    return np.full(n, amplitude, dtype=np.float32)


def feed_chunks(seg: UtteranceSegmenter, chunks: list[np.ndarray]) -> list[np.ndarray]:
    out: list[np.ndarray] = []
    for chunk in chunks:
        out.extend(seg.feed(chunk))
    return out


class TestUtteranceSegmenter(unittest.TestCase):
    def setUp(self) -> None:
        self.seg = UtteranceSegmenter(
            sample_rate=SAMPLE_RATE,
            threshold=0.015,
            end_silence_ms=1200,
            pre_roll_ms=300,
            min_utterance_ms=300,
            max_utterance_ms=15000,
        )

    def test_ignores_pure_silence(self) -> None:
        chunks = [make_chunk(CHUNK_MS, 0.0) for _ in range(30)]
        self.assertEqual(feed_chunks(self.seg, chunks), [])
        self.assertFalse(self.seg.in_speech)

    def test_ignores_tiny_noise_spike_under_min_utterance(self) -> None:
        # 200 ms spike (< 300 ms min_utterance_ms) followed by 1500 ms silence.
        chunks = [make_chunk(CHUNK_MS, 0.0) for _ in range(5)]
        chunks += [make_chunk(CHUNK_MS, 0.05) for _ in range(2)]
        chunks += [make_chunk(CHUNK_MS, 0.0) for _ in range(15)]
        self.assertEqual(feed_chunks(self.seg, chunks), [])
        self.assertFalse(self.seg.in_speech)

    def test_includes_pre_roll_audio_before_trigger(self) -> None:
        # Distinct quiet pre-roll marker (below threshold 0.015) so we can verify it is prepended.
        marker = make_chunk(CHUNK_MS, 0.005)
        pre_roll = [
            make_chunk(CHUNK_MS, 0.001),
            make_chunk(CHUNK_MS, 0.002),
            marker,
        ]
        speech = [make_chunk(CHUNK_MS, 0.08) for _ in range(4)]
        silence = [make_chunk(CHUNK_MS, 0.0) for _ in range(12)]

        emitted = feed_chunks(self.seg, pre_roll + speech + silence)
        self.assertEqual(len(emitted), 1)
        utt = emitted[0]
        # Total = 300 ms pre-roll + 400 ms speech + 1200 ms trailing silence = 1900 ms.
        self.assertEqual(utt.size, (300 + 400 + 1200) * SAMPLE_RATE // 1000)
        # First 300 ms match the exact pre-roll chunks.
        np.testing.assert_allclose(utt[:CHUNK_SAMPLES], 0.001, atol=1e-6)
        np.testing.assert_allclose(utt[CHUNK_SAMPLES : 2 * CHUNK_SAMPLES], 0.002, atol=1e-6)
        np.testing.assert_allclose(utt[2 * CHUNK_SAMPLES : 3 * CHUNK_SAMPLES], 0.005, atol=1e-6)

    def test_does_not_split_on_500ms_mid_sentence_pause(self) -> None:
        part1 = [make_chunk(CHUNK_MS, 0.08) for _ in range(5)]
        mid_pause = [make_chunk(CHUNK_MS, 0.0) for _ in range(5)]  # 500 ms < 1200 ms
        part2 = [make_chunk(CHUNK_MS, 0.08) for _ in range(5)]
        trailing = [make_chunk(CHUNK_MS, 0.0) for _ in range(11)]  # 1100 ms: still open

        self.assertEqual(feed_chunks(self.seg, part1 + mid_pause + part2 + trailing), [])
        self.assertTrue(self.seg.in_speech)

        # One more 100 ms silence hits 1200 ms and closes the single utterance.
        emitted = self.seg.feed(make_chunk(CHUNK_MS, 0.0))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].size, (500 + 500 + 500 + 1200) * SAMPLE_RATE // 1000)

    def test_splits_into_two_utterances_after_end_silence(self) -> None:
        utt1_speech = [make_chunk(CHUNK_MS, 0.08) for _ in range(4)]
        gap = [make_chunk(CHUNK_MS, 0.0) for _ in range(13)]  # 1300 ms > 1200 ms
        utt2_speech = [make_chunk(CHUNK_MS, 0.09) for _ in range(4)]
        end = [make_chunk(CHUNK_MS, 0.0) for _ in range(12)]

        emitted = feed_chunks(self.seg, utt1_speech + gap + utt2_speech + end)
        self.assertEqual(len(emitted), 2)
        self.assertGreater(emitted[0].size, 0)
        self.assertGreater(emitted[1].size, 0)

    def test_caps_long_continuous_speech_at_max_utterance_ms(self) -> None:
        # 16 seconds of continuous speech with max_utterance_ms=15000.
        chunks = [make_chunk(CHUNK_MS, 0.08) for _ in range(160)]
        emitted = feed_chunks(self.seg, chunks)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].size, 15000 * SAMPLE_RATE // 1000)
        # Remaining 1s of speech continues cleanly in a new utterance.
        self.assertTrue(self.seg.in_speech)

    def test_hallucination_filter_only_drops_quiet_junk(self) -> None:
        self.assertTrue(is_likely_hallucination("", 0.08, 0.015))
        self.assertTrue(is_likely_hallucination("Thank you.", 0.018, 0.015))
        self.assertFalse(is_likely_hallucination("Thank you.", 0.08, 0.015))
        self.assertFalse(is_likely_hallucination("Hey Pip", 0.018, 0.015))


if __name__ == "__main__":
    unittest.main()
