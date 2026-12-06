"""The local engine's streaming logic, with a scripted model: no GPU, no download, no audio device."""
import queue
import threading
import time

import numpy as np

from py_crow_tool.config import AppSettings, SettingsStore
from py_crow_tool.core.captions import CaptionEvent
from py_crow_tool.services.captions import CaptionError, CaptionService, TARGET_RATE
from py_crow_tool.services.captions_whisper import WhisperStream, _ModelCache

SECOND = TARGET_RATE


def seconds(n: float):
    return np.zeros(int(n * SECOND), dtype=np.float32)


class FakeEngine:
    """Reports the speech spans and text the test scripts."""

    def __init__(self):
        self.spans: list[tuple[float, float]] = []  # seconds
        self.text = ""
        self.transcribed: list[int] = []
        self.closed = False
        self.fail = False

    def speech_segments(self, audio):
        return [{"start": int(a * SECOND), "end": int(b * SECOND)} for a, b in self.spans]

    def transcribe(self, audio):
        if self.fail:
            raise RuntimeError("CUDA out of memory\nmore detail")
        self.transcribed.append(len(audio))
        return self.text

    def close(self):
        self.closed = True


def make_stream(engine=None, **options):
    engine = engine or FakeEngine()
    events, errors, statuses = [], [], []
    stream = WhisperStream(
        capture=None,
        runtime=None,
        on_event=events.append,
        on_error=errors.append,
        on_status=statuses.append,
        engine_factory=lambda runtime, language: engine,
        **options,
    )
    stream._engine = engine
    return stream, engine, events, errors, statuses


# ---- one step of the sliding window ---------------------------------------------------------


def test_silence_emits_nothing_and_keeps_only_a_short_lead_in():
    stream, engine, events, *_ = make_stream()
    left = stream._step(seconds(3))
    assert events == [] and engine.transcribed == []
    assert len(left) == int(0.4 * SECOND)


def test_speech_in_progress_is_a_partial_and_an_unchanged_one_is_not_repeated():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.1, 1.9)], "can you hear"
    buffer = stream._step(seconds(2.0))  # still talking: the tail is only 0.1 s
    assert len(buffer) == 2 * SECOND  # nothing is dropped while a sentence is open
    assert events == [CaptionEvent("partial", "", "can you hear")]
    stream._step(buffer)
    assert len(events) == 1  # same words again: no flicker


def test_words_that_survive_two_runs_become_stable():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.1, 1.9)], "can you hear"
    buffer = stream._step(seconds(2.0))
    engine.text = "can you hear me now"
    stream._step(buffer)
    assert events[-1] == CaptionEvent("partial", "can you hear", "me now")


def test_a_changed_word_is_compared_without_punctuation_or_case():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.1, 1.9)], "Hello, there"
    buffer = stream._step(seconds(2.0))
    engine.text = "hello there friend"
    stream._step(buffer)
    assert events[-1].stable == "hello there" and events[-1].tentative == "friend"


def test_a_pause_ends_the_sentence_with_a_final_and_empties_the_buffer():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.1, 1.5)], "Can you hear me?"
    left = stream._step(seconds(2.0))  # 0.5 s of silence after the speech: past the 400 ms endpoint
    assert events == [CaptionEvent("final", "Can you hear me?")]
    assert len(left) == 0
    assert engine.transcribed == [int((1.5 + 0.2) * SECOND)]  # only the speech, plus a little tail
    assert stream._prev_words == []


def test_a_very_long_sentence_is_cut_even_without_a_pause():
    stream, engine, events, *_ = make_stream(max_utterance_s=5.0)
    engine.spans, engine.text = [(0.1, 5.9)], "going on and on"
    stream._step(seconds(6.0))
    assert events == [CaptionEvent("final", "going on and on")]


def test_a_click_shorter_than_a_word_is_dropped_without_asking_the_model():
    stream, engine, events, *_ = make_stream()
    engine.spans = [(0.5, 0.6)]
    left = stream._step(seconds(2.0))
    assert events == [] and engine.transcribed == [] and len(left) == 0


def test_hallucinated_thank_you_on_a_blip_of_noise_is_discarded():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.5, 0.9)], "Thank you."
    stream._step(seconds(2.0))
    assert events == []


def test_a_real_thank_you_after_a_longer_utterance_is_kept():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(0.2, 1.8)], "Thank you."
    stream._step(seconds(3.0))
    assert events == [CaptionEvent("final", "Thank you.")]


def test_long_leading_silence_is_dropped_before_transcribing():
    stream, engine, events, *_ = make_stream()
    engine.spans, engine.text = [(4.0, 4.5)], "Hi."
    stream._step(seconds(5.2))
    assert engine.transcribed[0] < 2 * SECOND  # not the full five seconds


# ---- the loop -------------------------------------------------------------------------------


class FakeCapture:
    def __init__(self, chunks=()):
        self.chunks: queue.Queue = queue.Queue()
        for chunk in chunks:
            self.chunks.put(chunk)
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def run_in_thread(stream):
    thread = threading.Thread(target=stream.run, daemon=True)
    thread.start()
    return thread


def test_the_loop_reports_loading_then_listening_then_captions_and_cleans_up():
    engine = FakeEngine()
    engine.spans, engine.text = [(0.1, 0.9)], "hello there"
    capture = FakeCapture([np.zeros(SECOND, dtype=np.float32)])
    events, errors, statuses, listening = [], [], [], threading.Event()
    stream = WhisperStream(
        capture, None, on_event=events.append, on_error=errors.append, on_status=statuses.append,
        on_listening=listening.set, step_s=0.05, engine_factory=lambda runtime, language: engine,
    )
    thread = run_in_thread(stream)
    assert listening.wait(2)
    deadline = time.monotonic() + 3
    while not events and time.monotonic() < deadline:
        time.sleep(0.02)
    stream.stop()
    thread.join(2)
    assert not thread.is_alive() and not errors
    assert statuses[0] == "Loading the speech model…"
    assert events and events[0].kind in {"partial", "final"}
    assert capture.started and capture.stopped and engine.closed


def test_a_model_that_cannot_load_is_reported_and_no_audio_is_opened():
    capture = FakeCapture()
    errors = []

    def broken(runtime, language):
        raise CaptionError("The local speech engine could not start on your graphics card.")

    stream = WhisperStream(capture, None, on_event=print, on_error=errors.append, engine_factory=broken)
    stream.run()
    assert errors == ["The local speech engine could not start on your graphics card."]
    assert not capture.started


def test_a_gpu_failure_mid_session_stops_with_a_readable_message():
    engine = FakeEngine()
    engine.spans, engine.text, engine.fail = [(0.1, 0.9)], "x", True
    capture = FakeCapture([np.zeros(SECOND, dtype=np.float32)])
    errors = []
    stream = WhisperStream(
        capture, None, on_event=print, on_error=errors.append, step_s=0.05,
        engine_factory=lambda runtime, language: engine,
    )
    thread = run_in_thread(stream)
    thread.join(3)
    assert not thread.is_alive()
    assert errors == ["The local speech engine stopped: CUDA out of memory"]
    assert capture.stopped and engine.closed


def test_stopping_while_the_model_loads_never_opens_the_audio():
    capture = FakeCapture()
    holder = {}

    def slow(runtime, language):
        holder["stream"].stop()  # the user pressed Stop during the load
        return FakeEngine()

    stream = WhisperStream(capture, None, on_event=print, on_error=print, engine_factory=slow)
    holder["stream"] = stream
    stream.run()
    assert not capture.started


# ---- the shared model -----------------------------------------------------------------------


def test_the_model_is_shared_between_sessions_and_released_after_a_quiet_spell():
    cache = _ModelCache(keep_alive=0.05)
    loads = []

    def load():
        loads.append(1)
        return object()

    first = cache.acquire(load)
    assert cache.acquire(load) is first and len(loads) == 1
    cache.release()
    cache.release()
    time.sleep(0.3)
    assert cache._model is None  # dropped: its GPU memory is free again
    cache.acquire(load)
    assert len(loads) == 2


def test_a_session_started_inside_the_keep_alive_window_reuses_the_loaded_model():
    cache = _ModelCache(keep_alive=0.2)
    loads = []
    cache.acquire(lambda: loads.append(1) or object())
    cache.release()
    cache.acquire(lambda: loads.append(1) or object())
    time.sleep(0.4)
    assert len(loads) == 1 and cache._model is not None  # still in use, so never unloaded
    cache.release()
    cache.unload()


# ---- service and settings -------------------------------------------------------------------


class FakeRuntime:
    def __init__(self, gpu=True, ready=True):
        self.gpu, self._ready = gpu, ready

    def gpu_present(self):
        return self.gpu

    def ready(self):
        return self._ready


class _Settings:
    def __init__(self, key):
        self.v2_api_key = key


def test_engine_problem_names_what_is_missing_for_each_engine():
    service = CaptionService(_Settings(""), runtime=FakeRuntime(gpu=False))
    assert "API key" in service.engine_problem("google")
    assert "NVIDIA" in service.engine_problem("whisper")
    service = CaptionService(_Settings("k"), runtime=FakeRuntime(ready=False))
    assert service.engine_problem("google") == ""
    assert "Download" in service.engine_problem("whisper")
    service = CaptionService(_Settings(""), runtime=FakeRuntime())
    assert service.engine_problem("whisper") == ""  # the local engine does not need a Google key


def test_the_local_engine_is_refused_without_the_download():
    errors = []
    service = CaptionService(_Settings("k"), runtime=FakeRuntime(ready=False))
    service.start("mic", "en-US", engine="whisper", on_event=print, on_error=errors.append, on_listening=print, on_stopped=print)
    assert errors and "Download" in errors[0] and not service.running


def test_the_service_builds_the_local_stream_for_the_whisper_engine():
    built, stopped = {}, threading.Event()

    class Stream:
        def __init__(self, capture, runtime, **kwargs):
            built.update(runtime=runtime, **kwargs)

        def run(self):
            built["on_status"]("Loading the speech model…")

        def stop(self):
            pass

    runtime = FakeRuntime()
    service = CaptionService(
        _Settings(""), capture_factory=lambda device: None, device_finder=lambda source: "device",
        whisper_factory=Stream, runtime=runtime,
    )
    statuses = []
    service.start(
        "loopback", "en-GB", engine="whisper", on_event=print, on_error=print, on_listening=print,
        on_stopped=stopped.set, on_status=statuses.append,
    )
    assert stopped.wait(2)
    assert built["runtime"] is runtime and built["language"] == "en-GB"
    assert statuses == ["Loading the speech model…"]
    service.stop(wait=True)


def test_the_engine_choice_survives_a_save_and_load(tmp_path):
    store = SettingsStore(tmp_path / "settings.toml")
    store.save(AppSettings(captions_engine="whisper"))
    assert store.load().captions_engine == "whisper"
    assert AppSettings().captions_engine == "google"  # local is opt-in
