import asyncio
import threading
import time

from py_crow_tool.services.whisper_runtime import DownloadCancelled, RuntimeDownloadError
from py_crow_tool.config import AppSettings, SettingsStore
from py_crow_tool.core.captions import CaptionEvent
from py_crow_tool.core.models import TranslationResult
from py_crow_tool.providers.manager import ProviderManager
from py_crow_tool.services.async_runner import AsyncLoopRunner
from py_crow_tool.viewmodels import CaptionsViewModel


class FakeRuntime:
    """The local engine's downloaded files: the test decides what is on disk and how a download ends."""

    def __init__(self, gpu=True, ready=False):
        self.gpu = gpu
        self.is_ready = ready
        self.outcome: Exception | None = None
        self.release = threading.Event()
        self.release.set()
        self.cancelled_seen = False
        self.removed = 0
        self.remove_error: Exception | None = None

    def gpu_present(self):
        return self.gpu

    def ready(self):
        return self.is_ready

    def download(self, progress, cancel):
        progress(0.25, "Downloading the speech model… 25%")
        self.release.wait(2)
        if cancel.is_set():
            self.cancelled_seen = True
            raise DownloadCancelled()
        if self.outcome is not None:
            raise self.outcome
        progress(1.0, "Done")
        self.is_ready = True

    def remove(self):
        if self.remove_error is not None:
            raise self.remove_error
        self.removed += 1
        self.is_ready = False


class FakeService:
    """Stands in for the audio + recogniser; the test plays the recogniser's part."""

    def __init__(self, configured=True, runtime=None):
        self.configured = configured
        self.runtime = runtime or FakeRuntime()
        self.started: list[tuple[str, str]] = []
        self.engines: list[str] = []
        self.stopped = 0
        self.callbacks: dict = {}

    def engine_problem(self, engine):
        if engine == "whisper":
            if not self.runtime.gpu_present():
                return "Local captions need an NVIDIA graphics card. Use Google instead."
            return "" if self.runtime.ready() else "Download the local speech model once to caption on this PC."
        return "" if self.configured else "Add your Google Cloud API key in Settings to use live captions."

    def start(self, source, language, engine="google", **callbacks):
        self.started.append((source, language))
        self.engines.append(engine)
        self.callbacks = callbacks

    def stop(self, wait=False):
        self.stopped += 1


class FakeTranslator:
    id = "fake"
    display_name = "Fake"
    configured = True

    def __init__(self, fail=False):
        self.fail = fail
        self.requests: list[tuple[str, str, str]] = []

    async def translate(self, request):
        self.requests.append((request.text, request.target_language, request.source_language))
        await asyncio.sleep(0.02)
        if self.fail:
            raise RuntimeError("quota exceeded")
        return TranslationResult(f"vi:{request.text}", "en", request.target_language, self.id)

    async def detect_language(self, text):
        raise NotImplementedError

    def supported_languages(self):
        return []

    def cancel(self, request_id):
        pass

    async def close(self):
        pass


def pump(qapp, predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def make(qapp, tmp_path, *, configured=True, translator=None, settings=None, runtime=None):
    runner = AsyncLoopRunner()
    service = FakeService(configured, runtime)
    translator = translator or FakeTranslator()
    settings = settings or AppSettings()
    store = SettingsStore(tmp_path / "settings.toml")
    vm = CaptionsViewModel(service, ProviderManager([translator]), settings, store, runner)
    return vm, service, translator, settings, runner


def finish(runner):
    async def drain():
        pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    runner.run_sync(drain(), timeout=2)
    runner.stop()


def test_idle_status_asks_for_a_key_when_there_is_none(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path, configured=False)
    try:
        assert "API key" in vm.status and not vm.configured
    finally:
        finish(runner)


def test_start_passes_the_saved_source_and_language_and_reports_connecting(qapp, tmp_path):
    settings = AppSettings(captions_source="mic", captions_language="en-GB")
    vm, service, translator, _, runner = make(qapp, tmp_path, settings=settings)
    try:
        vm.start()
        assert service.started == [("mic", "en-GB")]
        assert vm.running and vm.connecting and vm.status == "Connecting…"
        service.callbacks["on_listening"]()
        assert pump(qapp, lambda: not vm.connecting)
        assert vm.status == "Listening to microphone"
    finally:
        finish(runner)


def test_events_become_done_and_live_lines(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    settings.captions_show_translation = False
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("partial", "can you hear", "me"))
        assert pump(qapp, lambda: vm.hasLines)
        assert vm.liveLines[0]["stable"] == "can you hear" and vm.liveLines[0]["tentative"] == "me"
        service.callbacks["on_event"](CaptionEvent("final", "Can you hear me?"))
        assert pump(qapp, lambda: len(vm.doneLines) == 1)
        assert vm.liveLines == [] and vm.doneLines[0]["stable"] == "Can you hear me?"
    finally:
        finish(runner)


def test_stop_ends_the_session_and_ignores_late_messages(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    settings.captions_show_translation = False
    try:
        vm.start()
        callbacks = service.callbacks
        vm.stop()
        assert not vm.running and vm.status == "Stopped" and service.stopped == 1
        callbacks["on_event"](CaptionEvent("final", "Too late to show."))
        callbacks["on_error"]("late failure")
        callbacks["on_stopped"]()
        qapp.processEvents()
        assert not vm.hasLines and vm.error == "" and vm.status == "Stopped"
    finally:
        finish(runner)


def test_a_failure_stops_captions_and_shows_the_message(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        service.callbacks["on_error"]("Google refused the key.")
        assert pump(qapp, lambda: not vm.running)
        assert vm.error == "Google refused the key." and vm.status == "Captions stopped"
        vm.start()  # "Try again" works
        assert vm.running and vm.error == ""
    finally:
        finish(runner)


def test_an_error_reported_while_starting_leaves_captions_off(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    service.start = lambda *args, **kwargs: kwargs["on_error"]("No default speakers found.")
    try:
        vm.start()
        assert not vm.running and vm.error == "No default speakers found."
    finally:
        finish(runner)


def test_changing_the_source_while_running_restarts_and_saves(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        vm.source = "mic"
        assert service.started == [("loopback", "en-US"), ("mic", "en-US")]
        assert settings.captions_source == "mic" and vm.running
        assert pump(qapp, lambda: (tmp_path / "settings.toml").exists())
        vm.source = "nonsense"
        assert settings.captions_source == "mic"
    finally:
        finish(runner)


def test_toggle_starts_and_stops(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.toggle()
        assert vm.running
        vm.toggle()
        assert not vm.running
    finally:
        finish(runner)


def test_finished_lines_get_a_translated_line(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("final", "Good morning everyone."))
        assert pump(qapp, lambda: vm.doneLines and vm.doneLines[0]["translation"] != "")
        assert vm.doneLines[0]["translation"] == "vi:Good morning everyone."
        assert translator.requests == [("Good morning everyone.", "vi", "en")]
    finally:
        finish(runner)


def test_nothing_is_sent_for_translation_when_the_line_is_off(qapp, tmp_path):
    settings = AppSettings(captions_show_translation=False)
    vm, service, translator, _, runner = make(qapp, tmp_path, settings=settings)
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("final", "Good morning everyone."))
        assert pump(qapp, lambda: vm.hasLines)
        time.sleep(0.1)
        qapp.processEvents()
        assert translator.requests == []
        vm.showTranslation = True  # turning it on translates what is already there
        assert pump(qapp, lambda: vm.doneLines[0]["translation"] != "")
    finally:
        finish(runner)


def test_a_translation_failure_does_not_stop_captions_and_pauses_retries(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path, translator=FakeTranslator(fail=True))
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("final", "Good morning everyone."))
        assert pump(qapp, lambda: vm.note != "")
        assert "quota exceeded" in vm.note and vm.running and vm.error == ""
        service.callbacks["on_event"](CaptionEvent("final", "Second sentence is here."))
        pump(qapp, lambda: False, timeout=0.15)
        assert len(translator.requests) == 1  # paused, not hammering the service
    finally:
        finish(runner)


def test_the_line_being_spoken_is_translated_at_most_once_a_second(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("partial", "so basically what", "we"))
        assert pump(qapp, lambda: len(translator.requests) == 1)
        assert pump(qapp, lambda: not vm._inflight)
        service.callbacks["on_event"](CaptionEvent("partial", "so basically what we", "are"))
        pump(qapp, lambda: False, timeout=0.15)
        assert len(translator.requests) == 1  # too soon for another live translation
    finally:
        finish(runner)


def test_clear_empties_the_page_but_keeps_running(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    settings.captions_show_translation = False
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("final", "Something was said here."))
        assert pump(qapp, lambda: vm.hasLines)
        vm.clear()
        assert not vm.hasLines and vm.running
    finally:
        finish(runner)


def test_copy_transcript_puts_all_lines_on_the_clipboard(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    settings.captions_show_translation = False
    try:
        vm.start()
        service.callbacks["on_event"](CaptionEvent("final", "First sentence here."))
        service.callbacks["on_event"](CaptionEvent("partial", "second one", "now"))
        assert pump(qapp, lambda: vm.liveLines)
        vm.copyTranscript()
        assert qapp.clipboard().text() == "First sentence here.\nsecond one now"
    finally:
        finish(runner)


def test_a_session_nobody_uses_stops_itself_so_google_stops_billing(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    settings.captions_show_translation = False
    try:
        vm.start()
        vm._check_idle()
        assert vm.running  # only just started
        vm.IDLE_STOP_SECONDS = 0.05
        service.callbacks["on_event"](CaptionEvent("partial", "still", "talking"))
        assert pump(qapp, lambda: vm.hasLines)
        vm._check_idle()
        assert vm.running  # speech counts as use
        time.sleep(0.08)
        vm._check_idle()
        assert not vm.running and service.stopped == 1
        assert vm.status.startswith("Stopped after")
        assert not vm._idle_timer.isActive()
    finally:
        finish(runner)


def test_shutdown_waits_for_the_audio_device_to_close(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        vm.shutdown()
        assert service.stopped == 1
    finally:
        finish(runner)


# ---- the local (Whisper) engine ---------------------------------------------------------


def test_engine_choice_is_saved_and_start_passes_it_on(qapp, tmp_path):
    runtime = FakeRuntime(ready=True)
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        assert vm.engine == "google"
        vm.engine = "bogus"
        assert vm.engine == "google"
        vm.engine = "whisper"
        assert settings.captions_engine == "whisper"
        assert vm.canStart and "stays on this PC" not in vm.privacyNote  # worded as processed locally
        assert "on this PC" in vm.privacyNote
        vm.start()
        assert service.engines == ["whisper"]
    finally:
        finish(runner)


def test_privacy_note_follows_the_engine_and_the_translated_line(qapp, tmp_path):
    runtime = FakeRuntime(ready=True)
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        assert "Google" in vm.privacyNote
        vm.engine = "whisper"
        assert "Google" in vm.privacyNote  # the translated line still sends text out
        vm.showTranslation = False
        assert "Google" not in vm.privacyNote
    finally:
        finish(runner)


def test_local_engine_without_the_download_cannot_start(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=FakeRuntime(ready=False))
    try:
        vm.engine = "whisper"
        assert not vm.canStart
        assert vm.localState == "missing"
        assert "Download" in vm.status
    finally:
        finish(runner)


def test_local_engine_without_an_nvidia_card_is_unsupported(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=FakeRuntime(gpu=False))
    try:
        vm.engine = "whisper"
        assert vm.localState == "unsupported" and not vm.canStart
        assert "NVIDIA" in vm.engineProblem
        vm.downloadLocal()  # nothing to download without a card
        assert vm.localState == "unsupported"
    finally:
        finish(runner)


def test_engine_status_text_shows_while_the_model_loads(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        vm.start()
        service.callbacks["on_status"]("Loading the speech model…")
        assert pump(qapp, lambda: vm.status == "Loading the speech model…")
        service.callbacks["on_listening"]()
        assert pump(qapp, lambda: not vm.connecting)
        service.callbacks["on_status"]("late status")  # audio is flowing: Listening owns the line
        qapp.processEvents()
        assert vm.status.startswith("Listening")
    finally:
        finish(runner)


def test_switching_engine_while_running_restarts_with_the_new_one(qapp, tmp_path):
    runtime = FakeRuntime(ready=True)
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.start()
        vm.engine = "whisper"
        assert service.engines == ["google", "whisper"]
        assert vm.running
    finally:
        finish(runner)


def test_download_runs_in_the_background_then_makes_the_engine_ready(qapp, tmp_path):
    runtime = FakeRuntime()
    runtime.release.clear()  # hold the download open so the progress state can be seen
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.downloadLocal()
        assert vm.localState == "downloading"
        assert pump(qapp, lambda: vm.downloadProgress == 0.25)
        assert "25%" in vm.downloadMessage
        runtime.release.set()
        assert pump(qapp, lambda: vm.localState == "ready")
        assert vm.canStart and not vm.downloadError
        assert "Download" not in vm.status
    finally:
        finish(runner)


def test_cancelling_a_download_returns_to_missing_without_an_error(qapp, tmp_path):
    runtime = FakeRuntime()
    runtime.release.clear()
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.downloadLocal()
        vm.cancelDownload()
        runtime.release.set()
        assert pump(qapp, lambda: vm.localState == "missing")
        assert runtime.cancelled_seen and vm.downloadError == ""
    finally:
        finish(runner)


def test_a_failed_download_shows_its_message_and_can_be_retried(qapp, tmp_path):
    runtime = FakeRuntime()
    runtime.outcome = RuntimeDownloadError("Not enough free disk space.")
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.downloadLocal()
        assert pump(qapp, lambda: vm.downloadError != "")
        assert vm.downloadError == "Not enough free disk space." and vm.localState == "missing"
        runtime.outcome = None
        vm.downloadLocal()
        assert pump(qapp, lambda: vm.localState == "ready")
        assert vm.downloadError == ""
    finally:
        finish(runner)


def test_an_unexpected_download_crash_does_not_leave_the_page_stuck(qapp, tmp_path):
    runtime = FakeRuntime()
    runtime.outcome = OSError("disk unplugged")
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.downloadLocal()
        assert pump(qapp, lambda: vm.localState == "missing")
        assert "disk unplugged" in vm.downloadError
    finally:
        finish(runner)


def test_removing_the_download_stops_captions_first(qapp, tmp_path):
    runtime = FakeRuntime(ready=True)
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.start()
        vm.removeLocal()
        assert not vm.running and service.stopped >= 1
        assert runtime.removed == 1 and vm.localState == "missing"
    finally:
        finish(runner)


def test_a_locked_download_reports_why_it_could_not_be_removed(qapp, tmp_path):
    runtime = FakeRuntime(ready=True)
    runtime.remove_error = RuntimeDownloadError("A file is still in use.")
    vm, service, translator, settings, runner = make(qapp, tmp_path, runtime=runtime)
    try:
        vm.engine = "whisper"
        vm.removeLocal()
        assert vm.downloadError == "A file is still in use." and vm.localState == "ready"
    finally:
        finish(runner)


def test_text_size_defaults_to_medium_is_saved_and_rejects_unknown_values(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path)
    try:
        assert vm.textSize == "medium" and 0.8 < vm.textScale < 0.9
        names = [item["name"] for item in vm.textSizes]
        assert names == ["Tiny", "Small", "Medium", "Large", "Extra large", "Huge"]
        vm.textSize = "huge"
        assert settings.captions_text_size == "huge" and vm.textScale > 1.5
        vm.textSize = "enormous"
        assert vm.textSize == "huge"
        sizes = []
        for code in ("tiny", "small", "medium", "large", "xlarge", "huge"):
            vm.textSize = code
            sizes.append(vm.textScale)
        assert sizes == sorted(sizes) and len(set(sizes)) == 6  # each step is larger than the one before
    finally:
        finish(runner)


def test_an_unknown_saved_text_size_falls_back_to_medium(qapp, tmp_path):
    vm, service, translator, settings, runner = make(qapp, tmp_path, settings=AppSettings(captions_text_size="gigantic"))
    try:
        assert vm.textSize == "medium"
    finally:
        finish(runner)
