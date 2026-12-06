"""Live captions through Google Cloud Speech-to-Text (v1 streaming, gRPC).

Same events as engine.LiveCaptioner, so the CLI and the future Captions tab can swap engines.
Google does the voice detection and sentence endpointing on its side, so there is no VAD,
no model and no GPU here: we only stream 16 kHz mono audio and read back interim/final text.

Things this has to handle:
* One streaming call is limited to about 5 minutes -> we reopen it every STREAM_LIMIT_S.
* Google closes a stream that gets no audio for a while, and WASAPI loopback sends nothing
  while the PC is silent -> we fill gaps with zeros so the stream stays alive.
* Cost: billed per audio minute while a stream is open (silence included), so the app should
  stop the stream when the user stops captions.

No Qt in here, so this can move into src/py_crow_tool/services/ later.
"""
from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

import numpy as np

from audio_sources import TARGET_RATE, AudioCapture
from engine import CaptionEvent, _norm

STREAM_LIMIT_S = 270  # Google's hard limit per stream is 305 s; stay well under it
SEND_MS = 100  # Google recommends ~100 ms audio frames


class GoogleCaptioner:
    def __init__(
        self,
        capture: AudioCapture,
        on_event: Callable[[CaptionEvent], None],
        api_key: str,
        *,
        language: str = "en-US",
        model: str = "latest_long",
        on_error: Callable[[str], None] | None = None,
    ):
        self._capture = capture
        self._on_event = on_event
        self._api_key = api_key.strip()
        self._language = language
        self._model = model
        self._on_error = on_error or (lambda message: print(f"\n[error] {message}"))
        self._stop = threading.Event()
        self._client = None
        self._speech = None
        self._prev_words: list[str] = []
        self._last_sent = time.monotonic()

    def load(self) -> float:
        started = time.perf_counter()
        from google.cloud import speech

        self._speech = speech
        self._client = speech.SpeechClient(client_options={"api_key": self._api_key})
        return time.perf_counter() - started

    def stop(self) -> None:
        self._stop.set()

    # ---- audio going up ----------------------------------------------------------------

    def _requests(self, deadline: float):
        speech = self._speech
        pending: list[np.ndarray] = []
        pending_samples = 0
        send_samples = TARGET_RATE * SEND_MS // 1000
        t0 = time.monotonic()
        sent_s = 0.0
        while not self._stop.is_set() and time.monotonic() < deadline:
            try:
                chunk = self._capture.chunks.get(timeout=0.05)
                pending.append(chunk)
                pending_samples += len(chunk)
            except queue.Empty:
                pass
            wall = time.monotonic() - t0
            covered = sent_s + pending_samples / TARGET_RATE
            if covered > wall:
                t0 -= covered - wall  # device delivered a burst; re-sync the clock
            elif wall - covered > 0.3:  # PC went silent and loopback stopped sending
                gap = int((wall - covered) * TARGET_RATE)
                pending.append(np.zeros(gap, dtype=np.float32))
                pending_samples += gap
            if pending_samples >= send_samples:
                audio = np.concatenate(pending)
                pending, pending_samples = [], 0
                sent_s += len(audio) / TARGET_RATE
                pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                self._last_sent = time.monotonic()
                yield speech.StreamingRecognizeRequest(audio_content=pcm)

    # ---- text coming down --------------------------------------------------------------

    def run(self) -> None:
        """Blocking. Call from a worker thread; `stop()` ends it."""
        if self._client is None:
            self.load()
        self._capture.start()
        failures = 0
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                try:
                    self._one_stream()
                    failures = 0
                except Exception as error:  # noqa: BLE001 - report anything gRPC raises
                    if self._fatal(error):
                        return
                    failures += 1
                    if failures >= 3:
                        self._on_error(f"Streaming failed 3 times in a row: {error}")
                        return
                    time.sleep(max(0.0, 1.0 - (time.monotonic() - started)))
        finally:
            self._capture.stop()

    def _fatal(self, error: Exception) -> bool:
        from google.api_core import exceptions

        hint = ""
        text = str(error)
        if isinstance(error, exceptions.PermissionDenied):
            hint = (
                "\nFix: in Google Cloud Console, enable 'Cloud Speech-to-Text API' for the project that "
                "owns this key, and make sure the key's API restrictions allow it."
            )
        elif isinstance(error, (exceptions.Unauthenticated, exceptions.InvalidArgument)):
            hint = "\nCheck the Google API key in PyCrow Settings, and that billing is on for the project."
        else:
            return False
        self._on_error(text[:600] + hint)
        return True

    def _one_stream(self) -> None:
        speech = self._speech
        config = speech.StreamingRecognitionConfig(
            config=speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=TARGET_RATE,
                language_code=self._language,
                model=self._model,
                enable_automatic_punctuation=True,
            ),
            interim_results=True,
        )
        deadline = time.monotonic() + STREAM_LIMIT_S
        responses = self._client.streaming_recognize(config=config, requests=self._requests(deadline))
        self._prev_words = []
        for response in responses:
            # One response can carry several non-final results: an older, stable chunk and a
            # newer, volatile tail. Together they are ONE caption, in order. Treating each as
            # the whole caption makes the text flip between the two.
            interim_parts: list[str] = []
            for result in response.results:
                if not result.alternatives:
                    continue
                text = result.alternatives[0].transcript.strip()
                if not text:
                    continue
                if result.is_final:
                    self._prev_words = []
                    interim_parts = []  # anything before a final belongs to that final
                    latency_ms = (time.monotonic() - self._last_sent) * 1000
                    self._on_event(CaptionEvent("final", text, "", 0.0, 0.0, latency_ms))
                else:
                    interim_parts.append(text)
            if interim_parts:
                self._emit_partial(" ".join(interim_parts))

    def _emit_partial(self, text: str) -> None:
        words = text.split()
        agree = 0
        for old, new in zip(self._prev_words, words):
            if _norm(old) != _norm(new):
                break
            agree += 1
        if words != self._prev_words:
            latency_ms = (time.monotonic() - self._last_sent) * 1000
            self._on_event(
                CaptionEvent("partial", " ".join(words[:agree]), " ".join(words[agree:]), 0.0, 0.0, latency_ms)
            )
        self._prev_words = words
