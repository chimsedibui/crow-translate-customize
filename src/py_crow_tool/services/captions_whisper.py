"""Live captions on this PC: Silero voice detection plus Whisper (faster-whisper) on the GPU.

Whisper is not a streaming model, so it is made to look like one:

1. Audio piles up in one buffer: the sentence being spoken.
2. Every ``step_s`` seconds the voice detector says where speech is.
3. While the speaker keeps talking, the whole buffer is transcribed again -> a ``partial``
   event. Words that stayed the same between two runs are ``stable``; the newest are
   ``tentative``.
4. After ``endpoint_ms`` of silence (or a very long sentence) the buffer is transcribed one
   last time -> a ``final`` event, and the buffer is emptied.

If the GPU falls behind, nothing queues up: the next step simply reads the newest audio, so
the delay stops growing instead of piling up.

Heavy modules (faster-whisper, CTranslate2, numpy) are imported only when a session starts.
The CUDA libraries and the model are not in the app: :class:`WhisperRuntime` downloads them
once, on the user's say-so.
"""
from __future__ import annotations

import gc
import queue
import re
import threading
import time
from collections.abc import Callable

from py_crow_tool.core.captions import CaptionEvent
from py_crow_tool.services.captions import CaptionError, TARGET_RATE
from py_crow_tool.services.whisper_runtime import WhisperRuntime

# Whisper tends to invent these when it is handed near-silence.
_HALLUCINATIONS = {
    "thank you", "thank you.", "thanks for watching", "thanks for watching!",
    "you", "bye.", "bye", ".", "thank you for watching",
}

# Kept loaded for a while after captions stop, so pressing the hotkey again is instant
# instead of a 5-10 second model load, but released after that: it holds 1-2 GB of GPU memory.
MODEL_KEEP_ALIVE_S = 300.0


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word.lower())


class _FasterWhisper:
    """The two things the stream needs from the model: speech spans, and text."""

    def __init__(self, runtime: WhisperRuntime, language: str):
        runtime.activate()  # the downloaded CUDA DLLs must be findable before CTranslate2 loads
        try:
            from faster_whisper import WhisperModel
            from faster_whisper.vad import VadOptions
        except ImportError as error:  # pragma: no cover - dependency missing from the install
            raise CaptionError("Local captions need the faster-whisper package, which is not installed.") from error
        try:
            self._model = _MODELS.acquire(lambda: WhisperModel(str(runtime.model_dir), device="cuda", compute_type="int8_float16"))
        except Exception as error:  # noqa: BLE001 - CTranslate2 raises plain RuntimeError for most GPU problems
            raise CaptionError(
                "The local speech engine could not start on your graphics card "
                f"({str(error).splitlines()[0][:200]}). Update the NVIDIA driver, or use Google instead."
            ) from error
        self._language = language
        self._vad_options = VadOptions(
            min_silence_duration_ms=100,  # sentence ends are judged from the tail, not by the VAD
            speech_pad_ms=100,
        )

    def speech_segments(self, audio) -> list[dict]:
        from faster_whisper.vad import get_speech_timestamps

        return get_speech_timestamps(audio, self._vad_options, sampling_rate=TARGET_RATE)

    def transcribe(self, audio) -> str:
        segments, _ = self._model.transcribe(
            audio,
            language=self._language,  # fixed language: no per-chunk language detection
            beam_size=1,  # greedy decoding: much faster, tiny accuracy cost for speech
            temperature=0.0,  # one pass, no slow temperature fallback
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=False,  # voice detection is already done
            no_speech_threshold=0.6,
        )
        parts = [s.text.strip() for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)]
        return " ".join(p for p in parts if p).strip()

    def warm_up(self) -> None:
        # The first call is always slow (CUDA kernels, caches). Pay for it before the user is listening.
        import numpy as np

        noise = (np.random.default_rng(0).standard_normal(TARGET_RATE * 2) * 0.01).astype(np.float32)
        self.transcribe(noise)
        self.speech_segments(noise)

    def close(self) -> None:
        self._model = None
        _MODELS.release()


class _ModelCache:
    """One loaded model shared between sessions, dropped after a quiet spell."""

    def __init__(self, keep_alive: float = MODEL_KEEP_ALIVE_S):
        self._lock = threading.Lock()
        self._model = None
        self._users = 0
        self._timer: threading.Timer | None = None
        self.keep_alive = keep_alive

    def acquire(self, load: Callable[[], object]):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._model is None:
                self._model = load()
            self._users += 1
            return self._model

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)
            if self._users == 0 and self._model is not None:
                self._timer = threading.Timer(self.keep_alive, self.unload)
                self._timer.daemon = True
                self._timer.start()

    def unload(self) -> None:
        with self._lock:
            if self._users == 0:
                self._model = None
                self._timer = None
                gc.collect()  # lets CTranslate2 hand the GPU memory back now, not at some later collection


_MODELS = _ModelCache()


class WhisperStream:
    """Streams audio from ``capture`` through the local model, reporting :class:`CaptionEvent`s."""

    def __init__(
        self,
        capture,
        runtime: WhisperRuntime,
        *,
        on_event: Callable[[CaptionEvent], None],
        on_error: Callable[[str], None],
        on_listening: Callable[[], None] = lambda: None,
        on_status: Callable[[str], None] = lambda text: None,
        language: str = "en-US",
        step_s: float = 0.6,
        endpoint_ms: int = 400,
        max_utterance_s: float = 12.0,
        min_speech_ms: int = 250,
        engine_factory: Callable[[WhisperRuntime, str], object] | None = None,
    ):
        self._capture = capture
        self._runtime = runtime
        self._on_event = on_event
        self._on_error = on_error
        self._on_listening = on_listening
        self._on_status = on_status
        self._language = language.split("-")[0].lower()  # "en-US" -> "en"
        self._step_s = step_s
        self._endpoint_ms = endpoint_ms
        self._max_utterance_s = max_utterance_s
        self._min_speech_ms = min_speech_ms
        self._engine_factory = engine_factory or _FasterWhisper
        self._stop = threading.Event()
        self._engine = None
        self._prev_words: list[str] = []

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        """Blocking: call from a worker thread. Returns after ``stop()`` or a fatal error."""
        import numpy as np

        try:
            self._on_status("Loading the speech model…")
            self._engine = self._engine_factory(self._runtime, self._language)
            if hasattr(self._engine, "warm_up"):
                self._engine.warm_up()
            if self._stop.is_set():
                return
            self._capture.start()
        except CaptionError as error:
            self._on_error(str(error))
            self._close_engine()
            return
        self._on_listening()
        buffer = np.zeros(0, dtype=np.float32)
        origin = time.monotonic()  # wall clock matching the audio fed in so far
        covered = 0.0  # seconds of audio fed in
        last_step = time.monotonic()
        try:
            while not self._stop.is_set():
                chunks = []
                try:
                    chunks.append(self._capture.chunks.get(timeout=0.05))
                except queue.Empty:
                    pass
                while True:
                    try:
                        chunks.append(self._capture.chunks.get_nowait())
                    except queue.Empty:
                        break
                if chunks:
                    new = np.concatenate(chunks)
                    buffer = np.concatenate([buffer, new])
                    covered += len(new) / TARGET_RATE
                # WASAPI loopback sends NOTHING while the PC is silent, so the voice detector would
                # never see the silence that ends a sentence. Fill the gaps with zeros.
                wall = time.monotonic() - origin
                if covered > wall:
                    origin -= covered - wall  # the device delivered a burst; re-sync the clock
                elif wall - covered > 0.3:
                    buffer = np.concatenate([buffer, np.zeros(int((wall - covered) * TARGET_RATE), dtype=np.float32)])
                    covered = wall
                if time.monotonic() - last_step < self._step_s or len(buffer) < 0.3 * TARGET_RATE:
                    continue
                last_step = time.monotonic()
                try:
                    buffer = self._step(buffer)
                except Exception as error:  # noqa: BLE001 - a failure on the GPU mid-session
                    self._on_error(f"The local speech engine stopped: {str(error).splitlines()[0][:200]}")
                    return
        finally:
            self._capture.stop()
            self._close_engine()

    def _close_engine(self) -> None:
        engine, self._engine = self._engine, None
        if engine is not None and hasattr(engine, "close"):
            engine.close()

    def _step(self, buffer):
        import numpy as np

        speech = self._engine.speech_segments(buffer)
        if not speech:
            self._prev_words = []
            return buffer[-int(0.4 * TARGET_RATE):]  # keep a little lead-in for the next word

        preroll = int(0.3 * TARGET_RATE)
        first = speech[0]["start"]
        if first > preroll:  # drop long leading silence
            shift = first - preroll
            buffer = buffer[shift:]
            speech = [{"start": s["start"] - shift, "end": s["end"] - shift} for s in speech]
        speech_end = speech[-1]["end"]
        tail_ms = (len(buffer) - speech_end) / TARGET_RATE * 1000
        utterance_s = len(buffer) / TARGET_RATE
        speech_ms = (speech_end - speech[0]["start"]) / TARGET_RATE * 1000
        endpoint = tail_ms >= self._endpoint_ms or utterance_s >= self._max_utterance_s

        if endpoint and speech_ms < self._min_speech_ms:
            self._prev_words = []
            return np.zeros(0, dtype=np.float32)  # a click or a breath, not a word

        audio = buffer[: speech_end + int(0.2 * TARGET_RATE)] if endpoint else buffer
        text = self._engine.transcribe(audio)

        if endpoint:
            if text.lower() in _HALLUCINATIONS and speech_ms < 1000:
                text = ""
            if text:
                self._on_event(CaptionEvent("final", text))
            self._prev_words = []
            return np.zeros(0, dtype=np.float32)

        words = text.split()
        agree = 0
        for old, new in zip(self._prev_words, words):
            if _norm(old) != _norm(new):
                break
            agree += 1
        changed = words != self._prev_words
        self._prev_words = words
        if text and changed:
            self._on_event(CaptionEvent("partial", " ".join(words[:agree]), " ".join(words[agree:])))
        return buffer


def selftest() -> dict:
    """What a frozen build needs to run local captions, checked without a model or a GPU.

    Run through ``PyCrowTool.exe --captions-selftest <file>``: imports the heavy packages and runs
    the voice detector on a second of noise, which loads the ONNX model bundled with faster-whisper.
    """
    result: dict[str, object] = {}
    import numpy as np

    result["numpy"] = np.__version__
    import ctranslate2

    result["ctranslate2"] = ctranslate2.__version__
    import faster_whisper
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    result["faster_whisper"] = faster_whisper.__version__
    noise = (np.random.default_rng(0).standard_normal(TARGET_RATE) * 0.01).astype(np.float32)
    result["vad_segments_on_noise"] = len(get_speech_timestamps(noise, VadOptions(), sampling_rate=TARGET_RATE))
    try:
        result["cuda_devices"] = ctranslate2.get_cuda_device_count()
    except Exception as error:  # noqa: BLE001
        result["cuda_devices"] = f"error: {error}"
    return result
