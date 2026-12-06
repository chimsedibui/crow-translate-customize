"""Live captions: capture audio on this PC and stream it to Google Cloud Speech-to-Text.

Nothing here touches Qt. :class:`CaptionService` runs one worker thread and reports through
plain callbacks, so the view model decides how to get back onto the GUI thread.

Heavy modules (grpc, google-cloud-speech, the audio library) are imported only when captions
are started, so an idle app pays nothing for them.

What the stream has to cope with:

* One streaming call is limited to about five minutes, so it is reopened before then.
* WASAPI loopback sends *nothing* while the PC is silent, and Google drops a stream that gets
  no audio, so gaps are filled with zeros to keep the stream alive.
* Google bills per minute of open stream, silence included, so stopping must really stop.
"""
from __future__ import annotations

import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from py_crow_tool.core.captions import CaptionEvent
from py_crow_tool.services.whisper_runtime import WhisperRuntime

# numpy is imported inside the functions that need it, not here: this module is imported
# when the app starts, and numpy alone costs tens of MB nobody asked for until captions run.

TARGET_RATE = 16_000  # what the recogniser wants: 16 kHz, mono, 16-bit
STREAM_LIMIT_S = 270  # Google's limit per stream is ~305 s; reopen well before it
SEND_MS = 100  # Google recommends about 100 ms per audio frame

SOURCES = (("loopback", "PC sound"), ("mic", "Microphone"))
# (code, label, scale of the page's base caption size). "large" is what the tab used to show;
# "medium", the default, is a step smaller because most people read captions beside a call.
TEXT_SIZES = (
    ("tiny", "Tiny", 0.6),
    ("small", "Small", 0.72),
    ("medium", "Medium", 0.85),
    ("large", "Large", 1.0),
    ("xlarge", "Extra large", 1.3),
    ("huge", "Huge", 1.7),
)
ENGINES = (("google", "Google (cloud)"), ("whisper", "This PC (NVIDIA GPU)"))
LANGUAGES = (("en-US", "English (US)"), ("en-GB", "English (UK)"), ("en-AU", "English (Australia)"), ("en-IN", "English (India)"))


class CaptionError(Exception):
    """Something the user can act on, already worded for them."""


# ---- audio -------------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str
    rate: int
    channels: int


def _pyaudio():
    try:
        import pyaudiowpatch as pyaudio
    except ImportError as error:  # pragma: no cover - only without the Windows audio library
        raise CaptionError("Live captions need Windows audio capture, which is not available here.") from error
    return pyaudio


def default_device(source: str) -> AudioDevice:
    """The device Windows uses right now: the default speakers (as loopback) or default mic."""
    pyaudio = _pyaudio()
    audio = pyaudio.PyAudio()
    try:
        try:
            if source == "loopback":
                info = audio.get_default_wasapi_loopback()
            else:
                wasapi = audio.get_host_api_info_by_type(pyaudio.paWASAPI)
                info = audio.get_device_info_by_index(wasapi["defaultInputDevice"])
        except (OSError, LookupError) as error:
            what = "speakers" if source == "loopback" else "microphone"
            raise CaptionError(f"No default {what} found. Check Windows sound settings.") from error
        return AudioDevice(info["index"], info["name"], int(info["defaultSampleRate"]), int(info["maxInputChannels"]))
    finally:
        audio.terminate()


def to_16k_mono(raw: bytes, channels: int, rate: int) -> np.ndarray:
    """Interleaved int16 bytes at any rate -> float32 mono at 16 kHz."""
    import numpy as np

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples[: len(samples) - len(samples) % channels].reshape(-1, channels).mean(axis=1)
    if rate == TARGET_RATE:
        return samples
    if rate % TARGET_RATE == 0:
        factor = rate // TARGET_RATE  # 48 kHz -> 16 kHz: averaging threes is a cheap low-pass
        return samples[: len(samples) - len(samples) % factor].reshape(-1, factor).mean(axis=1)
    target = int(len(samples) * TARGET_RATE / rate)  # 44.1 kHz and friends
    if target == 0:
        return np.zeros(0, dtype=np.float32)
    return np.interp(np.linspace(0, len(samples) - 1, target), np.arange(len(samples)), samples).astype(np.float32)


class AudioCapture:
    """Opens one device and puts 16 kHz mono float32 chunks on ``chunks``."""

    def __init__(self, device: AudioDevice, chunk_ms: int = 30):
        self.device = device
        self.chunks: queue.Queue[np.ndarray] = queue.Queue()
        self._chunk_ms = chunk_ms
        self._audio = None
        self._stream = None

    def start(self) -> None:
        pyaudio = _pyaudio()
        device = self.device
        self._audio = pyaudio.PyAudio()

        def on_audio(data, frame_count, time_info, status):
            self.chunks.put(to_16k_mono(data, device.channels, device.rate))
            return (None, pyaudio.paContinue)

        try:
            self._stream = self._audio.open(
                format=pyaudio.paInt16,
                channels=device.channels,
                rate=device.rate,
                input=True,
                input_device_index=device.index,
                frames_per_buffer=int(device.rate * self._chunk_ms / 1000),
                stream_callback=on_audio,
            )
            self._stream.start_stream()
        except OSError as error:
            self.stop()
            raise CaptionError(f"Could not open {device.name}: {error}") from error

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except OSError:
                pass
            self._stream = None
        if self._audio is not None:
            self._audio.terminate()
            self._audio = None


# ---- recogniser --------------------------------------------------------------------------


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word.lower())


class GoogleSpeechStream:
    """Streams audio from ``capture`` to Google and reports :class:`CaptionEvent`s."""

    def __init__(
        self,
        capture,
        api_key: str,
        *,
        on_event: Callable[[CaptionEvent], None],
        on_error: Callable[[str], None],
        on_listening: Callable[[], None] = lambda: None,
        on_status: Callable[[str], None] = lambda text: None,  # accepted for parity; Google has nothing to load
        language: str = "en-US",
        model: str = "latest_long",
        client=None,
        speech=None,
    ):
        self._capture = capture
        self._api_key = api_key.strip()
        self._on_event = on_event
        self._on_error = on_error
        self._on_listening = on_listening
        self._language = language
        self._model = model
        self._client = client
        self._speech = speech
        self._stop = threading.Event()
        self._prev_words: list[str] = []
        self._announced = False

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        """Blocking: call from a worker thread. Returns after ``stop()`` or a fatal error."""
        try:
            if self._speech is None:
                from google.cloud import speech

                self._speech = speech
            if self._client is None:
                self._client = self._speech.SpeechClient(client_options={"api_key": self._api_key})
            self._capture.start()
        except CaptionError as error:
            self._on_error(str(error))
            return
        except ImportError:  # pragma: no cover - dependency missing from the install
            self._on_error("Live captions need the google-cloud-speech package, which is not installed.")
            return
        failures = 0
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                try:
                    self._one_stream()
                    failures = 0
                except Exception as error:  # noqa: BLE001 - gRPC raises many types; all are reported
                    message = self._fatal_message(error)
                    if message:
                        self._on_error(message)
                        return
                    failures += 1
                    if failures >= 3:
                        self._on_error(f"The captions connection keeps failing: {_short(error)}")
                        return
                    self._stop.wait(max(0.0, 1.0 - (time.monotonic() - started)))
        finally:
            self._capture.stop()

    # ---- audio going up ----------------------------------------------------------------

    def _requests(self, deadline: float):
        import numpy as np

        speech = self._speech
        pending: list[np.ndarray] = []
        pending_samples = 0
        frame = TARGET_RATE * SEND_MS // 1000
        origin = time.monotonic()
        sent_s = 0.0
        while not self._stop.is_set() and time.monotonic() < deadline:
            try:
                chunk = self._capture.chunks.get(timeout=0.05)
                pending.append(chunk)
                pending_samples += len(chunk)
            except queue.Empty:
                pass
            wall = time.monotonic() - origin
            covered = sent_s + pending_samples / TARGET_RATE
            if covered > wall:
                origin -= covered - wall  # the device delivered a burst; re-sync the clock
            elif wall - covered > 0.3:  # the PC went silent and loopback stopped sending
                gap = int((wall - covered) * TARGET_RATE)
                pending.append(np.zeros(gap, dtype=np.float32))
                pending_samples += gap
            if pending_samples >= frame:
                audio = np.concatenate(pending)
                pending, pending_samples = [], 0
                sent_s += len(audio) / TARGET_RATE
                pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                if not self._announced:
                    self._announced = True
                    self._on_listening()
                yield speech.StreamingRecognizeRequest(audio_content=pcm)

    # ---- text coming down --------------------------------------------------------------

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
        self._prev_words = []
        for response in self._client.streaming_recognize(config=config, requests=self._requests(deadline)):
            self._handle(response)

    def _handle(self, response) -> None:
        # One response can carry several non-final results: an older, stable chunk and a newer,
        # volatile tail. Together they are ONE caption, in order. Treating each as the whole
        # caption makes the text flip between the two.
        interim: list[str] = []
        for result in response.results:
            if not result.alternatives:
                continue
            text = result.alternatives[0].transcript.strip()
            if not text:
                continue
            if result.is_final:
                self._prev_words = []
                interim = []  # anything listed before a final belongs to that final
                self._on_event(CaptionEvent("final", text))
            else:
                interim.append(text)
        if interim:
            self._emit_partial(" ".join(interim))

    def _emit_partial(self, text: str) -> None:
        words = text.split()
        agree = 0
        for old, new in zip(self._prev_words, words):
            if _norm(old) != _norm(new):
                break
            agree += 1
        if words != self._prev_words:
            self._on_event(CaptionEvent("partial", " ".join(words[:agree]), " ".join(words[agree:])))
        self._prev_words = words

    def _fatal_message(self, error: Exception) -> str:
        """A message for errors that retrying cannot fix; empty when a retry is reasonable."""
        try:
            from google.api_core import exceptions
        except ImportError:  # pragma: no cover
            return ""
        if isinstance(error, exceptions.PermissionDenied):
            return (
                "Google refused the key for Speech-to-Text. In Google Cloud Console, enable "
                "\"Cloud Speech-to-Text API\" for the project that owns this key, and allow it "
                "in the key's API restrictions."
            )
        if isinstance(error, exceptions.Unauthenticated):
            return "Google did not accept the API key. Check it in Settings."
        if isinstance(error, exceptions.InvalidArgument):
            return f"Google rejected the captions request: {_short(error)}"
        if isinstance(error, exceptions.ResourceExhausted):
            return "Google Speech-to-Text quota is used up for this project."
        return ""


def _short(error: Exception) -> str:
    return str(error).replace("\n", " ")[:300]


# ---- service -----------------------------------------------------------------------------


class CaptionService:
    """Owns the worker thread for one captioning session at a time."""

    def __init__(
        self,
        settings,
        *,
        capture_factory=AudioCapture,
        device_finder=default_device,
        stream_factory=GoogleSpeechStream,
        whisper_factory=None,
        runtime: WhisperRuntime | None = None,
    ):
        self._settings = settings
        self._capture_factory = capture_factory
        self._device_finder = device_finder
        self._stream_factory = stream_factory
        self._whisper_factory = whisper_factory
        self.runtime = runtime or WhisperRuntime()
        self._thread: threading.Thread | None = None
        self._stream = None
        self._stopping = False

    @property
    def configured(self) -> bool:
        """True when the Google engine has a key."""
        return bool(self._settings.v2_api_key.strip())

    def engine_problem(self, engine: str) -> str:
        """Why ``engine`` cannot start right now, worded for the user; empty when it can."""
        if engine == "whisper":
            if not self.runtime.gpu_present():
                return "Local captions need an NVIDIA graphics card. Use Google instead."
            if not self.runtime.ready():
                return "Download the local speech model once to caption on this PC."
            return ""
        if not self.configured:
            return "Add your Google Cloud API key in Settings to use live captions."
        return ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stopping

    def start(
        self,
        source: str,
        language: str,
        *,
        engine: str = "google",
        on_event: Callable[[CaptionEvent], None],
        on_error: Callable[[str], None],
        on_listening: Callable[[], None],
        on_stopped: Callable[[], None],
        on_status: Callable[[str], None] = lambda text: None,
    ) -> None:
        """Begin captioning. Problems opening the device or key are reported via ``on_error``."""
        problem = self.engine_problem(engine)
        if problem:
            on_error(problem)
            return
        self.stop(wait=True)  # a previous session may still be closing its audio device
        try:
            device = self._device_finder(source)
        except CaptionError as error:
            on_error(str(error))
            return
        callbacks = dict(on_event=on_event, on_error=on_error, on_listening=on_listening, on_status=on_status)
        if engine == "whisper":
            from py_crow_tool.services.captions_whisper import WhisperStream  # heavy, and imports this module

            stream = (self._whisper_factory or WhisperStream)(
                self._capture_factory(device), self.runtime, language=language, **callbacks
            )
        else:
            stream = self._stream_factory(
                self._capture_factory(device), self._settings.v2_api_key, language=language, **callbacks
            )

        def work() -> None:
            try:
                stream.run()
            finally:
                on_stopped()

        self._stream = stream
        self._stopping = False
        self._thread = threading.Thread(target=work, daemon=True, name="py-crow-captions")
        self._thread.start()

    def stop(self, *, wait: bool = False, timeout: float = 3.0) -> None:
        """Ask the session to end. The window thread does not wait unless ``wait`` is set."""
        stream, thread = self._stream, self._thread
        if stream is not None:
            stream.stop()
        self._stopping = True
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        if thread is not None and not thread.is_alive():
            self._stream = None
            self._thread = None
