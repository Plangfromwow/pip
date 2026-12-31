#!/usr/bin/env python3
"""Pip local faster-whisper live microphone listener.

Speaks the same line-flushed UTF-8 stdout protocol as listen_win.ps1:
    READY faster-whisper:<model>
    LEVEL <0.00..1.00>
    HEARD <text>
    ERROR <message>

Stops cleanly on stdin EOF, "quit"/"exit", or Ctrl+C.
"""

from __future__ import annotations

import argparse
from collections import deque
import os
import queue
import re
import sys
import threading
import time
from typing import List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 16000
CHUNK_MS = 50
DEFAULT_MODEL = "tiny.en"
DEFAULT_LANGUAGE = "en"
DEFAULT_DEVICE = "auto"
DEFAULT_COMPUTE_TYPE = "auto"
DEFAULT_THRESHOLD = 0.015
DEFAULT_END_SILENCE_MS = 650
DEFAULT_PRE_ROLL_MS = 200
DEFAULT_MIN_UTTERANCE_MS = 250
DEFAULT_MAX_UTTERANCE_MS = 15000
DEFAULT_LEVEL_INTERVAL_MS = 100
INITIAL_PROMPT = (
    "Hey Pip. Go to sleep Pip. Excalidraw. "
    "Draw a house, circle, box, arrow, highlight, clear."
)

# Common Whisper hallucinations emitted on near-silent audio.
_SILENCE_HALLUCINATIONS = {
    "thank you",
    "thanks for watching",
    "thank you for watching",
    "you",
    "bye",
    "goodbye",
    "okay",
}
_PUNCT_RE = re.compile(r"[^\w\s]")


def compute_rms(samples: np.ndarray) -> float:
    """Return root-mean-square energy of a float audio buffer."""
    if samples.size == 0:
        return 0.0
    arr = np.asarray(samples, dtype=np.float32)
    return float(np.sqrt(np.mean(np.square(arr, dtype=np.float32))))


def rms_to_level(rms: float) -> float:
    """Map raw float32 RMS (~0.00..0.10+ for typical mic speech) to 0.00..1.00."""
    return max(0.0, min(1.0, rms * 10.0))


def is_likely_hallucination(text: str, rms: float, threshold: float) -> bool:
    """Return True when text is blank or common silence junk on quiet audio."""
    stripped = text.strip()
    if not stripped:
        return True
    normalized = " ".join(_PUNCT_RE.sub("", stripped.lower()).split())
    if not normalized:
        return True
    near_silent_ceiling = max(threshold * 1.5, 0.025)
    return normalized in _SILENCE_HALLUCINATIONS and rms < near_silent_ceiling


def emit(line: str) -> None:
    """Write a single UTF-8 protocol line and flush immediately."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


class UtteranceSegmenter:
    """Pure numpy VAD segmenter with pre-roll, silence hangover, and length caps."""

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        threshold: float = DEFAULT_THRESHOLD,
        end_silence_ms: int = DEFAULT_END_SILENCE_MS,
        pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
        min_utterance_ms: int = DEFAULT_MIN_UTTERANCE_MS,
        max_utterance_ms: int = DEFAULT_MAX_UTTERANCE_MS,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.threshold = float(threshold)
        self.end_silence_samples = max(0, int(round(end_silence_ms * self.sample_rate / 1000.0)))
        self.pre_roll_samples = max(0, int(round(pre_roll_ms * self.sample_rate / 1000.0)))
        self.min_utterance_samples = max(0, int(round(min_utterance_ms * self.sample_rate / 1000.0)))
        self.max_utterance_samples = max(
            1, int(round(max_utterance_ms * self.sample_rate / 1000.0))
        )

        self._pre_roll: deque[np.ndarray] = deque()
        self._pre_roll_len = 0

        self._in_speech = False
        self._chunks: List[np.ndarray] = []
        self._total_samples = 0
        self._active_samples = 0
        self._silence_samples = 0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pre_roll_len = 0
        self._in_speech = False
        self._chunks.clear()
        self._total_samples = 0
        self._active_samples = 0
        self._silence_samples = 0

    def _push_pre_roll(self, chunk: np.ndarray) -> None:
        if self.pre_roll_samples <= 0 or chunk.size == 0:
            return
        self._pre_roll.append(chunk)
        self._pre_roll_len += chunk.size
        while self._pre_roll_len > self.pre_roll_samples and self._pre_roll:
            overflow = self._pre_roll_len - self.pre_roll_samples
            head = self._pre_roll[0]
            if head.size <= overflow:
                self._pre_roll.popleft()
                self._pre_roll_len -= head.size
            else:
                self._pre_roll[0] = head[overflow:]
                self._pre_roll_len -= overflow

    def _finalize(self, *, capped: bool = False) -> Optional[np.ndarray]:
        if not self._chunks:
            self._clear_speech()
            return None

        active = self._active_samples
        audio = np.concatenate(self._chunks).astype(np.float32, copy=False)
        self._clear_speech()

        if active < self.min_utterance_samples:
            return None

        if capped and audio.size > self.max_utterance_samples:
            audio = audio[: self.max_utterance_samples]

        return audio

    def _clear_speech(self) -> None:
        self._in_speech = False
        self._chunks.clear()
        self._total_samples = 0
        self._active_samples = 0
        self._silence_samples = 0

    def feed(self, chunk: np.ndarray) -> List[np.ndarray]:
        """Feed one mono float32 audio chunk and return any completed utterances."""
        audio = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return []

        rms = compute_rms(audio)
        is_speech = rms >= self.threshold
        completed: List[np.ndarray] = []

        if not self._in_speech:
            if is_speech:
                # Start utterance with pre-roll chunks already buffered.
                self._in_speech = True
                if self._pre_roll:
                    self._chunks.extend(self._pre_roll)
                    self._total_samples += self._pre_roll_len
                    self._pre_roll.clear()
                    self._pre_roll_len = 0
                self._chunks.append(audio)
                self._total_samples += audio.size
                self._active_samples += audio.size
                self._silence_samples = 0
            else:
                self._push_pre_roll(audio)
                return completed
        else:
            self._chunks.append(audio)
            self._total_samples += audio.size
            if is_speech:
                self._active_samples += audio.size
                self._silence_samples = 0
            else:
                self._silence_samples += audio.size

        if self._total_samples >= self.max_utterance_samples:
            utterance = self._finalize(capped=True)
            if utterance is not None:
                completed.append(utterance)
        elif self._silence_samples >= self.end_silence_samples:
            utterance = self._finalize(capped=False)
            if utterance is not None:
                completed.append(utterance)

        return completed

    def flush(self) -> Optional[np.ndarray]:
        """Flush any in-progress utterance (e.g., on clean shutdown)."""
        if not self._in_speech:
            return None
        return self._finalize(capped=True)


def _start_stdin_watcher(stop_event: threading.Event) -> None:
    def _watch() -> None:
        try:
            for line in sys.stdin:
                cmd = line.strip().lower()
                if cmd in ("q", "quit", "exit"):
                    stop_event.set()
                    return
            # EOF on stdin means the parent closed our pipe.
            stop_event.set()
        except Exception:
            stop_event.set()

    thread = threading.Thread(target=_watch, name="whisper-stdin-watcher", daemon=True)
    thread.start()


def _trim_trailing_silence(
    audio: np.ndarray,
    threshold: float,
    sample_rate: int = SAMPLE_RATE,
    keep_tail_ms: int = 100,
) -> np.ndarray:
    """Trim dead trailing silence (leaving a small tail) so Whisper encodes fewer frames."""
    step = max(1, sample_rate * 20 // 1000)  # 20 ms windows
    if audio.size <= step * 4:
        return audio
    last_active = audio.size
    for end in range(audio.size, step, -step):
        win = audio[max(0, end - step) : end]
        if compute_rms(win) >= threshold * 0.6:
            last_active = end
            break
    keep_tail = int(round(keep_tail_ms * sample_rate / 1000.0))
    trimmed_end = min(audio.size, last_active + keep_tail)
    return audio[:trimmed_end]


def _transcribe_utterance(
    model: object,
    audio: np.ndarray,
    language: str,
    threshold: float,
) -> Optional[str]:
    utterance_rms = compute_rms(audio)
    trimmed = _trim_trailing_silence(audio, threshold)
    segments, _info = model.transcribe(  # type: ignore[attr-defined]
        trimmed,
        language=language,
        initial_prompt=INITIAL_PROMPT,
        vad_filter=False,
        beam_size=1,
        best_of=1,
        condition_on_previous_text=False,
        without_timestamps=True,
    )
    text = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
    if is_likely_hallucination(text, utterance_rms, threshold):
        return None
    return text


# Keep os.add_dll_directory() handles alive for the lifetime of the process;
# closing/garbage-collecting them removes the directory from the DLL search path.
_DLL_DIR_HANDLES: List[object] = []


def _register_cuda_dll_dirs() -> List[str]:
    """Register NVIDIA cuBLAS/cuDNN DLL dirs for CTranslate2 (Windows).

    The ``nvidia-*-cu12`` pip packages ship DLLs under
    ``site-packages/nvidia/<pkg>/bin`` which are not on the default DLL search
    path. Adds them with ``os.add_dll_directory`` and prepends them to PATH.
    Returns the directories that were registered.
    """
    import pathlib

    roots: List[pathlib.Path] = []
    try:
        import nvidia  # type: ignore[import-not-found]

        for entry in getattr(nvidia, "__path__", []) or []:
            roots.append(pathlib.Path(entry))
    except Exception:
        pass
    if not roots:
        try:
            import site

            for entry in list(site.getsitepackages()):
                roots.append(pathlib.Path(entry) / "nvidia")
        except Exception:
            pass
        for entry in sys.path:
            if entry:
                roots.append(pathlib.Path(entry) / "nvidia")

    candidates: List[pathlib.Path] = []
    seen_roots = set()
    for root in roots:
        try:
            root_key = os.path.normcase(os.path.abspath(str(root)))
        except Exception:
            continue
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        for pkg in ("cublas", "cudnn", "cuda_nvrtc"):
            candidates.append(root / pkg / "bin")

    path_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    known_path = {os.path.normcase(os.path.abspath(p)) for p in path_parts}
    registered: List[str] = []
    for candidate in candidates:
        try:
            if not candidate.is_dir():
                continue
            if not any(candidate.glob("*.dll")):
                continue
            resolved = str(candidate.resolve())
        except Exception:
            continue
        key = os.path.normcase(os.path.abspath(resolved))
        if os.name == "nt" and hasattr(os, "add_dll_directory"):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(resolved))
            except OSError:
                pass
        if key not in known_path:
            path_parts.insert(0, resolved)
            known_path.add(key)
        if resolved not in registered:
            registered.append(resolved)
    os.environ["PATH"] = os.pathsep.join(path_parts)
    return registered


def _warmup_model(model: object, language: str) -> None:
    """Run a tiny silent transcribe so kernels load and CUDA libs are validated."""
    warm_segs, _ = model.transcribe(  # type: ignore[attr-defined]
        np.zeros(SAMPLE_RATE // 2, dtype=np.float32),
        language=language,
        vad_filter=False,
        beam_size=1,
        condition_on_previous_text=False,
        without_timestamps=True,
    )
    list(warm_segs)


def _configure_stdout_utf8() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pip faster-whisper microphone listener")
    parser.add_argument("--model", default=os.environ.get("FREEFALL_WHISPER_MODEL", DEFAULT_MODEL))
    parser.add_argument("--language", default=DEFAULT_LANGUAGE)
    parser.add_argument(
        "--device",
        default=os.environ.get("FREEFALL_WHISPER_DEVICE", DEFAULT_DEVICE),
        choices=("auto", "cuda", "cpu"),
        help="Whisper device: auto (CUDA with CPU fallback), cuda, or cpu.",
    )
    parser.add_argument(
        "--compute-type",
        default=os.environ.get("FREEFALL_WHISPER_COMPUTE_TYPE", DEFAULT_COMPUTE_TYPE),
        help="CTranslate2 compute type (auto, float16, int8, float32, ...).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=float(os.environ.get("FREEFALL_WHISPER_THRESHOLD", DEFAULT_THRESHOLD)),
    )
    parser.add_argument(
        "--end-silence-ms",
        type=int,
        default=int(os.environ.get("FREEFALL_WHISPER_END_SILENCE_MS", DEFAULT_END_SILENCE_MS)),
        help="Quiet time before finalizing speech (default: %(default)s ms).",
    )
    parser.add_argument("--pre-roll-ms", type=int, default=DEFAULT_PRE_ROLL_MS)
    parser.add_argument("--min-utterance-ms", type=int, default=DEFAULT_MIN_UTTERANCE_MS)
    parser.add_argument("--max-utterance-ms", type=int, default=DEFAULT_MAX_UTTERANCE_MS)
    parser.add_argument("--level-interval-ms", type=int, default=DEFAULT_LEVEL_INTERVAL_MS)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify faster_whisper, sounddevice, and numpy import cleanly without opening the mic.",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Download/warm-cache the Whisper model and exit without opening the mic.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdout_utf8()
    args = parse_args(argv)

    try:
        import faster_whisper  # noqa: F401
        import sounddevice as sd
    except Exception as exc:
        emit(f"ERROR Failed to import required packages: {exc}")
        return 1

    if args.check:
        dll_dirs = _register_cuda_dll_dirs()
        try:
            import ctranslate2

            cuda_count = int(ctranslate2.get_cuda_device_count())
        except Exception:
            cuda_count = 0
        emit(
            f"CHECK_OK backend=faster-whisper model={args.model} "
            f"device={args.device} cuda_devices={cuda_count} dll_dirs={len(dll_dirs)}"
        )
        return 0

    # Must happen before WhisperModel/CTranslate2 loads its CUDA libraries.
    _register_cuda_dll_dirs()
    try:
        import ctranslate2
        from faster_whisper import WhisperModel
    except Exception as exc:
        emit(f"ERROR Failed to load Whisper model '{args.model}': {exc}")
        return 1

    cpu_threads = min(8, os.cpu_count() or 4)

    def _load_cpu() -> Tuple[object, str, str]:
        compute_type = args.compute_type if args.compute_type != "auto" else "int8"
        loaded = WhisperModel(
            args.model,
            device="cpu",
            compute_type=compute_type,
            cpu_threads=cpu_threads,
            num_workers=1,
        )
        if not args.download_only:
            _warmup_model(loaded, args.language)
        return loaded, "cpu", compute_type

    def _load_cuda() -> Tuple[object, str, str]:
        compute_type = args.compute_type if args.compute_type != "auto" else "float16"
        loaded = WhisperModel(
            args.model,
            device="cuda",
            compute_type=compute_type,
            num_workers=1,
        )
        # Tiny silent warmup validates cuBLAS/cuDNN are loadable and fails
        # cleanly here so auto mode can fall back to CPU before READY.
        _warmup_model(loaded, args.language)
        return loaded, "cuda", compute_type

    model: Optional[object] = None
    selected_device = "cpu"
    selected_compute_type = "int8"
    cuda_fallback_reason: Optional[str] = None

    if args.device in ("auto", "cuda"):
        try:
            cuda_count = int(ctranslate2.get_cuda_device_count())
        except Exception as exc:
            cuda_count = 0
            cuda_fallback_reason = f"CUDA device query failed: {exc}"
        if cuda_count > 0:
            try:
                model, selected_device, selected_compute_type = _load_cuda()
            except Exception as exc:
                cuda_fallback_reason = " ".join(str(exc).split()) or type(exc).__name__
        elif cuda_fallback_reason is None:
            cuda_fallback_reason = "no CUDA devices detected"

        if model is None and args.device == "cuda":
            emit(
                f"ERROR Failed to load Whisper model '{args.model}' on CUDA: "
                f"{cuda_fallback_reason}"
            )
            return 1

    if model is None:
        try:
            model, selected_device, selected_compute_type = _load_cpu()
        except Exception as exc:
            emit(f"ERROR Failed to load Whisper model '{args.model}': {exc}")
            return 1

    device_line = (
        f"DEVICE faster-whisper:{args.model} device={selected_device} "
        f"compute_type={selected_compute_type}"
    )
    if cuda_fallback_reason and args.device == "auto":
        device_line += f" cuda_fallback={cuda_fallback_reason}"
    emit(device_line)

    if args.download_only:
        emit(
            f"DOWNLOAD_OK model={args.model} device={selected_device} "
            f"compute_type={selected_compute_type}"
        )
        return 0

    blocksize = max(1, int(round(SAMPLE_RATE * CHUNK_MS / 1000.0)))
    audio_queue: "queue.Queue[np.ndarray]" = queue.Queue()
    stop_event = threading.Event()
    _start_stdin_watcher(stop_event)

    segmenter = UtteranceSegmenter(
        sample_rate=SAMPLE_RATE,
        threshold=args.threshold,
        end_silence_ms=args.end_silence_ms,
        pre_roll_ms=args.pre_roll_ms,
        min_utterance_ms=args.min_utterance_ms,
        max_utterance_ms=args.max_utterance_ms,
    )

    def _callback(
        indata: np.ndarray,
        _frames: int,
        _time_info: object,
        status: object,
    ) -> None:
        if status:
            # Keep callback lightweight and non-blocking.
            pass
        audio_queue.put(indata[:, 0].copy())

    min_level_interval_s = max(0.02, args.level_interval_ms / 1000.0)
    last_level_ts = 0.0
    emit_lock = threading.Lock()
    utt_queue: "queue.Queue[Optional[np.ndarray]]" = queue.Queue(maxsize=4)

    def _emit_safe(line: str) -> None:
        with emit_lock:
            emit(line)

    def _transcribe_worker() -> None:
        while not stop_event.is_set():
            try:
                utterance = utt_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if utterance is None:
                break
            try:
                text = _transcribe_utterance(model, utterance, args.language, args.threshold)
            except Exception as exc:
                _emit_safe(f"ERROR Transcription failed: {exc}")
                continue
            if text:
                _emit_safe(f"HEARD {text}")

    worker = threading.Thread(target=_transcribe_worker, name="whisper-transcribe", daemon=True)
    worker.start()

    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=blocksize,
            callback=_callback,
        ):
            _emit_safe(f"READY faster-whisper:{args.model}")

            while not stop_event.is_set():
                try:
                    chunk = audio_queue.get(timeout=0.05)
                except queue.Empty:
                    continue

                now = time.monotonic()
                if now - last_level_ts >= min_level_interval_s:
                    last_level_ts = now
                    level = rms_to_level(compute_rms(chunk))
                    _emit_safe(f"LEVEL {level:.2f}")

                for utterance in segmenter.feed(chunk):
                    if stop_event.is_set():
                        break
                    try:
                        utt_queue.put_nowait(utterance)
                    except queue.Full:
                        pass
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        _emit_safe(f"ERROR Audio stream failed: {exc}")
        return 1
    finally:
        stop_event.set()
        try:
            utt_queue.put_nowait(None)
        except queue.Full:
            pass
        worker.join(timeout=1.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
