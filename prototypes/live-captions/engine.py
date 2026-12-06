"""Streaming caption engine: VAD cuts speech into utterances, Whisper re-reads the growing one.

How a live caption is produced
------------------------------
Whisper is not a streaming model, so we fake streaming:

1. Audio arrives continuously and is kept in one growing buffer (the current utterance).
2. Every `step_s` seconds, Silero VAD (shipped inside faster-whisper) says where speech is.
3. While the speaker keeps talking, the whole buffer is transcribed again -> a PARTIAL event.
   Words that stayed the same between two consecutive runs are `stable`; the rest are
   `tentative` (the UI should draw them in grey, they may still change).
4. When the VAD sees `endpoint_ms` of silence (or the utterance gets too long), the buffer is
   transcribed one last time -> a FINAL event, and the buffer is cleared.

If the GPU is slower than real time the loop never queues work: the next step simply reads
whatever audio is newest, so latency stops growing instead of piling up.

No Qt in here, so this can move into src/py_crow_tool/services/ later.
"""
from __future__ import annotations

import glob
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from audio_sources import TARGET_RATE, AudioCapture


def setup_cuda_dlls() -> None:
    """Make the pip-installed cuBLAS / cuDNN DLLs findable by CTranslate2 (Windows)."""
    if sys.platform != "win32":
        return
    for root in sys.path:
        for bin_dir in glob.glob(os.path.join(root, "nvidia", "*", "bin")):
            os.add_dll_directory(bin_dir)
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")


@dataclass(frozen=True)
class CaptionEvent:
    kind: str  # "partial" | "final"
    stable: str  # words that survived two runs in a row
    tentative: str  # newest words, may still change
    audio_s: float  # length of audio that was transcribed
    infer_ms: float  # how long Whisper took
    latency_ms: float  # newest audio heard -> this event emitted

    @property
    def text(self) -> str:
        return (self.stable + " " + self.tentative).strip()

    @property
    def rtf(self) -> float:
        """Real-time factor: below 1.0 keeps up with speech; aim for below 0.3."""
        return (self.infer_ms / 1000) / self.audio_s if self.audio_s else 0.0


# Whisper tends to invent these when it is handed near-silence.
_HALLUCINATIONS = {
    "thank you", "thank you.", "thanks for watching", "thanks for watching!",
    "you", "bye.", "bye", ".", "thank you for watching",
}


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word.lower())


class LiveCaptioner:
    def __init__(
        self,
        capture: AudioCapture,
        on_event: Callable[[CaptionEvent], None],
        *,
        model: str = "large-v3-turbo",
        device: str = "cuda",
        compute_type: str = "int8_float16",
        language: str = "en",
        step_s: float = 0.6,
        endpoint_ms: int = 500,
        max_utterance_s: float = 12.0,
        min_speech_ms: int = 250,
    ):
        self._capture = capture
        self._on_event = on_event
        self._model_name = model
        self._device = device
        self._compute_type = compute_type
        self._language = language
        self._step_s = step_s
        self._endpoint_ms = endpoint_ms
        self._max_utterance_s = max_utterance_s
        self._min_speech_ms = min_speech_ms
        self._stop = threading.Event()
        self._model = None
        self._vad_options = None
        self._prev_words: list[str] = []

    # ---- model -------------------------------------------------------------------------

    def load(self) -> float:
        """Load the model into VRAM and warm it up. Returns seconds taken."""
        started = time.perf_counter()
        setup_cuda_dlls()
        from faster_whisper import WhisperModel
        from faster_whisper.vad import VadOptions

        self._model = WhisperModel(self._model_name, device=self._device, compute_type=self._compute_type)
        self._vad_options = VadOptions(
            min_silence_duration_ms=100,  # we judge the endpoint ourselves, from the tail
            speech_pad_ms=100,
        )
        # The first call is always slow (CUDA kernels, caches). Pay for it now, not on the
        # first sentence the user is trying to follow.
        noise = (np.random.default_rng(0).standard_normal(TARGET_RATE * 2) * 0.01).astype(np.float32)
        self._transcribe(noise)
        self._speech_segments(noise)
        return time.perf_counter() - started

    def _speech_segments(self, audio: np.ndarray) -> list[dict]:
        from faster_whisper.vad import get_speech_timestamps

        return get_speech_timestamps(audio, self._vad_options, sampling_rate=TARGET_RATE)

    def _transcribe(self, audio: np.ndarray) -> str:
        segments, _ = self._model.transcribe(
            audio,
            language=self._language,  # fixed language: no per-chunk language detection
            beam_size=1,  # greedy decoding: much faster, tiny accuracy cost for speech
            temperature=0.0,  # one pass, no slow temperature fallback
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=False,  # we already did VAD
            no_speech_threshold=0.6,
        )
        parts = [s.text.strip() for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)]
        return " ".join(p for p in parts if p).strip()

    # ---- main loop ---------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        """Blocking. Call from a worker thread; `stop()` ends it."""
        if self._model is None:
            self.load()
        self._capture.start()
        buffer = np.zeros(0, dtype=np.float32)
        t0 = time.monotonic()  # wall clock matching the audio we have fed in
        covered = 0.0  # seconds of audio fed in
        last_real_audio = time.monotonic()
        last_step = time.monotonic()
        try:
            while not self._stop.is_set():
                try:
                    chunks = [self._capture.chunks.get(timeout=0.05)]
                except queue.Empty:
                    chunks = []
                while True:
                    try:
                        chunks.append(self._capture.chunks.get_nowait())
                    except queue.Empty:
                        break
                if chunks:
                    new = np.concatenate(chunks)
                    buffer = np.concatenate([buffer, new])
                    covered += len(new) / TARGET_RATE
                    last_real_audio = time.monotonic()

                # WASAPI loopback sends NOTHING while the PC is silent, so the VAD would
                # never see the silence that ends a sentence. Fill gaps with zeros.
                wall = time.monotonic() - t0
                if covered > wall:
                    t0 -= covered - wall  # device delivered a burst; re-sync the clock
                elif wall - covered > 0.3:
                    gap = wall - covered
                    buffer = np.concatenate([buffer, np.zeros(int(gap * TARGET_RATE), dtype=np.float32)])
                    covered = wall

                if time.monotonic() - last_step < self._step_s or len(buffer) < 0.3 * TARGET_RATE:
                    continue
                last_step = time.monotonic()
                buffer = self._step(buffer, last_real_audio)
        finally:
            self._capture.stop()

    def _step(self, buffer: np.ndarray, last_real_audio: float) -> np.ndarray:
        speech = self._speech_segments(buffer)
        if not speech:
            self._prev_words = []
            return buffer[-int(0.4 * TARGET_RATE):]  # keep a little lead-in for the next word

        preroll = int(0.3 * TARGET_RATE)
        first = speech[0]["start"]
        if first > preroll:  # drop long leading silence
            buffer = buffer[first - preroll:]
            speech = [{"start": s["start"] - (first - preroll), "end": s["end"] - (first - preroll)} for s in speech]
        speech_end = speech[-1]["end"]
        tail_ms = (len(buffer) - speech_end) / TARGET_RATE * 1000
        utter_s = len(buffer) / TARGET_RATE
        speech_ms = (speech_end - speech[0]["start"]) / TARGET_RATE * 1000
        endpoint = tail_ms >= self._endpoint_ms or utter_s >= self._max_utterance_s

        if endpoint and speech_ms < self._min_speech_ms:
            self._prev_words = []
            return buffer[:0]  # a click or breath, not a word

        audio = buffer[: speech_end + int(0.2 * TARGET_RATE)] if endpoint else buffer
        started = time.perf_counter()
        text = self._transcribe(audio)
        infer_ms = (time.perf_counter() - started) * 1000

        if endpoint:
            if text.lower() in _HALLUCINATIONS and speech_ms < 1000:
                text = ""
            if text:
                self._emit("final", text, "", audio, infer_ms, last_real_audio)
            self._prev_words = []
            return buffer[:0]

        words = text.split()
        agree = 0
        for old, new in zip(self._prev_words, words):
            if _norm(old) != _norm(new):
                break
            agree += 1
        changed = words != self._prev_words
        self._prev_words = words
        if text and changed:
            self._emit("partial", " ".join(words[:agree]), " ".join(words[agree:]), audio, infer_ms, last_real_audio)
        return buffer

    def _emit(self, kind, stable, tentative, audio, infer_ms, last_real_audio) -> None:
        self._on_event(
            CaptionEvent(
                kind=kind,
                stable=stable,
                tentative=tentative,
                audio_s=len(audio) / TARGET_RATE,
                infer_ms=infer_ms,
                latency_ms=(time.monotonic() - last_real_audio) * 1000,
            )
        )
