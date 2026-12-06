from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import asdict

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot, Qt, QKeyCombination
from PySide6.QtGui import QKeySequence

from py_crow_tool.bootstrap import build_providers
from py_crow_tool.config import AppSettings, SettingsStore
from py_crow_tool.core.captions import CaptionComposer
from py_crow_tool.core.languages import LANGUAGES
from py_crow_tool.core.models import TranslationException, TranslationRequest
from py_crow_tool.core.refine_models import DEFAULT_REFINE_TONE, REFINE_TONES, RefineRequest
from py_crow_tool.providers.google_tts import VOICE_TYPES
from py_crow_tool.providers.manager import ProviderManager
from py_crow_tool.services.async_runner import AsyncLoopRunner
from py_crow_tool.services.captions import LANGUAGES as CAPTION_LANGUAGES
from py_crow_tool.services.captions import ENGINES as CAPTION_ENGINES
from py_crow_tool.services.captions import SOURCES as CAPTION_SOURCES
from py_crow_tool.services.captions import TEXT_SIZES as CAPTION_TEXT_SIZES
from py_crow_tool.services.whisper_runtime import DownloadCancelled, RuntimeDownloadError
from py_crow_tool.services.history import HistoryStore
from py_crow_tool.services.refine import RefineService
from py_crow_tool.services.refine_history import RefineHistoryStore


class TranslationViewModel(QObject):
    sourceTextChanged = Signal()
    translatedTextChanged = Signal()
    sourceLanguageChanged = Signal()
    targetLanguageChanged = Signal()
    busyChanged = Signal()
    stageChanged = Signal()
    statusChanged = Signal()
    historyChanged = Signal()
    detectedSourceLanguageChanged = Signal()
    _resultReady = Signal(object, object)
    errorChanged = Signal()
    _errorReady = Signal(str, object)

    def __init__(
        self,
        manager: ProviderManager,
        settings: AppSettings,
        settings_store: SettingsStore,
        history: HistoryStore,
        loop_runner: AsyncLoopRunner,
        parent=None,
        *,
        quick: bool = False,
    ):
        super().__init__(parent)
        # The quick-translate popup's model: it always auto-detects, translates into
        # quick_translate_target, and never writes its languages back into the main
        # window's settings.
        self._quick = quick
        self._manager = manager
        self._settings = settings
        self._settings_store = settings_store
        self._history = history
        self._loop_runner = loop_runner
        self._source_text = ""
        self._translated_text = ""
        self._source_language = "auto" if quick else settings.source_language
        self._target_language = settings.quick_translate_target if quick else settings.target_language
        self._busy = False
        self._reading_image = False
        self._revision = 0
        self._pending = False
        self._error = ""
        self._detected_source_language = ""
        self._status = self._provider_status()
        self._resultReady.connect(self._apply_result)
        self._errorReady.connect(self._apply_error)

    def _provider_status(self) -> str:
        try:
            return self._manager.active_provider.display_name
        except TranslationException:
            return "Configure a translation service in Settings"

    @Property(str, notify=sourceTextChanged)
    def sourceText(self): return self._source_text

    @sourceText.setter
    def sourceText(self, value):
        if value != self._source_text:
            self._input_changed()
            self._source_text = value
            self.sourceTextChanged.emit()

    @Property(str, notify=translatedTextChanged)
    def translatedText(self): return self._translated_text

    @Property(str, notify=sourceLanguageChanged)
    def sourceLanguage(self): return self._source_language

    @sourceLanguage.setter
    def sourceLanguage(self, value):
        if value != self._source_language:
            self._input_changed()
            self._source_language = value
            if not self._quick:
                self._settings.source_language = value
            self.sourceLanguageChanged.emit()

    @Property(str, notify=targetLanguageChanged)
    def targetLanguage(self): return self._target_language

    @targetLanguage.setter
    def targetLanguage(self, value):
        if value != self._target_language:
            self._input_changed()
            self._target_language = value
            if not self._quick:
                self._settings.target_language = value
            self.targetLanguageChanged.emit()

    @Property(bool, notify=busyChanged)
    def busy(self): return self._busy

    @Property(str, notify=stageChanged)
    def stage(self):
        # What the popup is waiting on, so it can say so instead of sitting there
        # looking frozen: "reading" while a screenshot is being OCR'd, "translating"
        # while the translation is in flight, "" when idle. OCR is a separate service,
        # so without this the popup had nothing to show for the first (longer) wait.
        if self._reading_image:
            return "reading"
        return "translating" if self._busy else ""

    @Property(str, notify=statusChanged)
    def status(self): return self._status

    @Property(str, notify=detectedSourceLanguageChanged)
    def detectedSourceLanguage(self): return self._detected_source_language

    @Property("QVariantList", constant=True)
    def languages(self):
        return [{"code": code, "name": name} for code, name in LANGUAGES]

    @Property("QVariantList", notify=historyChanged)
    def history(self):
        return [asdict(item) for item in self._history.load()]

    @Property(str, notify=errorChanged)
    def error(self): return self._error

    @Slot(str)
    def reportError(self, message):
        self._error = message
        self.errorChanged.emit()

    def beginImageRead(self):
        """A screenshot region is on its way to OCR: drop whatever the popup showed
        last time so a stale translation does not sit there for the whole wait."""
        self.clearAll()
        self._set_reading_image(True)

    def endImageRead(self):
        self._set_reading_image(False)

    def _set_reading_image(self, value):
        if value != self._reading_image:
            self._reading_image = value
            self.stageChanged.emit()

    def _input_changed(self):
        self._revision += 1
        if self._translated_text:
            self._set_status("Text changed — translate to update")
        self.reportError("")
        if self._busy and self._settings.auto_translate:
            self._pending = True
        if self._detected_source_language:
            self._detected_source_language = ""
            self.detectedSourceLanguageChanged.emit()

    @Slot()
    def translate(self):
        text = self._source_text.strip()
        if not text:
            return
        if self._busy:
            self._pending = True
            return
        self._pending = False
        self.reportError("")
        self._set_busy(True)
        self._set_status("Translating…")
        request = TranslationRequest(text, self._target_language, self._source_language)
        revision = self._revision
        future = self._loop_runner.submit(self._manager.translate(request))
        future.add_done_callback(lambda done: self._translation_done(done, (request, revision)))

    def _translation_done(self, future, context):
        try:
            result = future.result()
        except Exception as error:
            self._errorReady.emit(str(error), context)
        else:
            self._resultReady.emit(result, context)

    def _finish_request(self, revision):
        self._set_busy(False)
        pending = self._pending and revision != self._revision
        self._pending = False
        if pending:
            self.translate()

    @Slot(object, object)
    def _apply_result(self, result, context):
        request, revision = context
        if revision == self._revision:
            self._translated_text = result.translated_text
            self.translatedTextChanged.emit()
            self._set_status(result.provider_id)
            self._detected_source_language = result.source_language if request.source_language == "auto" else ""
            self.detectedSourceLanguageChanged.emit()
            self._history.add(request.text, result.translated_text, result.source_language, result.target_language, result.provider_id)
            self.historyChanged.emit()
            self._loop_runner.submit(asyncio.to_thread(self._history.flush))
        else:
            self._set_status("Text changed — translate to update")
        self._finish_request(revision)

    @Slot()
    def clearSource(self):
        self.sourceText = ""

    @Slot()
    def clearAll(self):
        self.sourceText = ""
        self._pending = False
        self.reportError("")
        if self._translated_text:
            self._translated_text = ""
            self.translatedTextChanged.emit()

    @Slot()
    def copyTranslated(self):
        from PySide6.QtGui import QGuiApplication

        if self._translated_text:
            QGuiApplication.clipboard().setText(self._translated_text)

    @Slot()
    def copySource(self):
        from PySide6.QtGui import QGuiApplication

        if self._source_text:
            QGuiApplication.clipboard().setText(self._source_text)

    @Slot()
    def pasteSource(self):
        from PySide6.QtGui import QGuiApplication

        text = QGuiApplication.clipboard().text()
        if text:
            self.sourceText = text

    @Slot(str, object)
    def _apply_error(self, message, context):
        _, revision = context
        if revision == self._revision:
            self.reportError(message)
            self._set_status("Translation failed")
        self._finish_request(revision)

    @Slot(str, str, str, str)
    def restoreHistory(self, source, translation, source_language, target_language):
        self.sourceLanguage = source_language
        self.targetLanguage = target_language
        self.sourceText = source
        self._translated_text = translation
        self.translatedTextChanged.emit()
        self._pending = False
        self._set_status("Restored from history")

    @Slot()
    def swapLanguages(self):
        resolved_source = self._detected_source_language if self._source_language == "auto" else self._source_language
        if not resolved_source or resolved_source == self._target_language:
            return
        self.sourceLanguage, self.targetLanguage = self._target_language, resolved_source
        self._source_text, self._translated_text = self._translated_text, self._source_text
        self.sourceTextChanged.emit()
        self.translatedTextChanged.emit()
        if self._detected_source_language:
            self._detected_source_language = ""
            self.detectedSourceLanguageChanged.emit()

    @Slot()
    def clearHistory(self):
        self._history.clear()
        self.historyChanged.emit()

    @Slot()
    def savePreferences(self):
        self._loop_runner.submit(asyncio.to_thread(self._settings_store.save, self._settings))
        old_providers = self._manager.replace(
            build_providers(self._settings), preferred=self._settings.preferred_provider
        )
        self._loop_runner.submit(ProviderManager.close_providers(old_providers))
        self._set_status(self._provider_status())

    def _set_busy(self, value):
        self._busy = value
        self.busyChanged.emit()
        self.stageChanged.emit()

    def _set_status(self, value):
        self._status = value
        self.statusChanged.emit()


class RefineViewModel(QObject):
    """The Refine tab: a draft in, two or three English rewrites and notes out."""

    sourceTextChanged = Signal()
    toneChanged = Signal()
    busyChanged = Signal()
    statusChanged = Signal()
    errorChanged = Signal()
    resultChanged = Signal()
    historyChanged = Signal()
    _resultReady = Signal(object, int)
    _errorReady = Signal(str, int)

    def __init__(
        self,
        service: RefineService,
        settings: AppSettings,
        settings_store: SettingsStore,
        loop_runner: AsyncLoopRunner,
        parent=None,
        *,
        history: RefineHistoryStore | None = None,
    ):
        super().__init__(parent)
        self._service = service
        self._history = history or RefineHistoryStore(limit=settings.history_limit)
        self._settings = settings
        self._settings_store = settings_store
        self._loop_runner = loop_runner
        self._source_text = ""
        known = {code for code, _ in REFINE_TONES}
        self._tone = settings.refine_tone if settings.refine_tone in known else DEFAULT_REFINE_TONE
        self._busy = False
        self._error = ""
        self._options: list[dict[str, str]] = []
        self._notes: list[str] = []
        self._revision = 0
        self._status = self._idle_status()
        self._resultReady.connect(self._apply_result)
        self._errorReady.connect(self._apply_error)

    def _idle_status(self) -> str:
        if self._service.configured:
            return "Write your idea in Vietnamese or rough English, then refine"
        return "Refine needs Azure OpenAI or an OpenAI key in Settings"

    @Property(str, notify=sourceTextChanged)
    def sourceText(self): return self._source_text

    @sourceText.setter
    def sourceText(self, value):
        if value != self._source_text:
            self._source_text = value
            self._revision += 1
            if self._options:
                self._set_status("Draft changed — refine to update")
            self.reportError("")
            self.sourceTextChanged.emit()

    @Property(str, notify=toneChanged)
    def tone(self): return self._tone

    @tone.setter
    def tone(self, value):
        if value != self._tone:
            self._tone = value
            self._settings.refine_tone = value
            self.toneChanged.emit()
            self._loop_runner.submit(asyncio.to_thread(self._settings_store.save, self._settings))
            if self._options:
                self._set_status("Tone changed — refine to update")

    @Property("QVariantList", constant=True)
    def tones(self):
        return [{"code": code, "name": name} for code, name in REFINE_TONES]

    @Property(bool, notify=busyChanged)
    def busy(self): return self._busy

    @Property(str, notify=statusChanged)
    def status(self): return self._status

    @Property(str, notify=errorChanged)
    def error(self): return self._error

    @Property("QVariantList", notify=resultChanged)
    def options(self): return self._options

    @Property("QVariantList", notify=resultChanged)
    def notes(self): return self._notes

    @Slot(str)
    def reportError(self, message):
        if message != self._error:
            self._error = message
            self.errorChanged.emit()

    @Slot()
    def refine(self):
        text = self._source_text.strip()
        if not text or self._busy:
            return
        self.reportError("")
        self._set_busy(True)
        self._set_status("Refining…")
        request = RefineRequest(text, self._tone)
        revision = self._revision
        future = self._loop_runner.submit(self._service.refine(request))
        future.add_done_callback(lambda done: self._refine_done(done, request, revision))

    def _refine_done(self, future, request, revision):
        try:
            result = future.result()
        except Exception as error:
            self._errorReady.emit(str(error), revision)
        else:
            self._resultReady.emit((request, result), revision)

    @Slot(object, int)
    def _apply_result(self, payload, revision):
        request, result = payload
        self._set_busy(False)
        # Recorded even when the draft has moved on since: the request was paid for and
        # its versions are still good answers to the text that was sent.
        self._history.add(request.text, request.tone, result)
        self.historyChanged.emit()
        self._loop_runner.submit(asyncio.to_thread(self._history.flush))
        self._options = [{"label": option.label, "text": option.text} for option in result.options]
        self._notes = list(result.notes)
        self.resultChanged.emit()
        names = {"azure-openai": "Azure OpenAI", "openai": "OpenAI"}
        status = "Refined with " + names.get(result.provider_id, result.provider_id)
        if result.fallback_from:
            status += " (" + ", ".join(result.fallback_from) + " failed)"
        if revision != self._revision:
            status = "Draft changed — refine to update"
        self._set_status(status)

    @Slot(str, int)
    def _apply_error(self, message, revision):
        self._set_busy(False)
        self.reportError(message)
        self._set_status("Refine failed")

    @Property("QVariantList", notify=historyChanged)
    def history(self):
        return [asdict(item) for item in self._history.load()]

    @Slot(str)
    def restoreHistory(self, item_id):
        """Bring back a past result as it was, without spending another request."""
        item = self._history.find(item_id)
        if item is None:
            return
        self.sourceText = item.source
        if item.tone in {code for code, _ in REFINE_TONES}:
            self.tone = item.tone
        self._options = [dict(option) for option in item.options]
        self._notes = list(item.notes)
        self.resultChanged.emit()
        self.reportError("")
        self._set_status("Restored from history")

    @Slot()
    def clearHistory(self):
        self._history.clear()
        self.historyChanged.emit()

    @Slot(int)
    def copyOption(self, index):
        from PySide6.QtGui import QGuiApplication

        if 0 <= index < len(self._options):
            QGuiApplication.clipboard().setText(self._options[index]["text"])

    @Slot()
    def pasteSource(self):
        from PySide6.QtGui import QGuiApplication

        text = QGuiApplication.clipboard().text()
        if text:
            self.sourceText = text

    @Slot()
    def clearAll(self):
        self.sourceText = ""
        self.reportError("")
        if self._options or self._notes:
            self._options, self._notes = [], []
            self.resultChanged.emit()
        self._set_status(self._idle_status())

    @Slot()
    def applySettings(self):
        self._service.apply_settings()
        if not self._busy and not self._options:
            self._set_status(self._idle_status())

    def _set_busy(self, value):
        self._busy = value
        self.busyChanged.emit()

    def _set_status(self, value):
        self._status = value
        self.statusChanged.emit()


class CaptionsViewModel(QObject):
    """The Captions tab: live English captions for what this PC plays or hears, with a
    translated line under each. Captioning is a session -- start, listen, stop -- and every
    callback from the worker thread carries the session it belongs to, so a late message
    from a session the user already stopped can never repaint the screen."""

    runningChanged = Signal()
    listeningChanged = Signal()
    statusChanged = Signal()
    errorChanged = Signal()
    linesChanged = Signal()
    settingsChanged = Signal()
    noteChanged = Signal()
    # Anything about whether an engine can start: which one is chosen, the local download.
    engineChanged = Signal()
    _event = Signal(object, int)
    _failed = Signal(str, int)
    _listeningNow = Signal(int)
    _statusNow = Signal(str, int)
    _stopped = Signal(int)
    _translated = Signal(str, str)
    _translationFailed = Signal(str)
    _downloadProgress = Signal(float, str)
    _downloadDone = Signal(str, bool)

    # How many finished lines the window keeps on screen; the full transcript is kept anyway.
    VISIBLE_LINES = 60
    LIVE_TRANSLATION_INTERVAL = 1.0
    TRANSLATION_RETRY_DELAY = 10.0
    # Google bills for every minute a stream is open, speech or not, so a session nobody is
    # using -- a call that ended, a video left paused -- must not run on forever.
    IDLE_STOP_SECONDS = 600.0
    IDLE_CHECK_MS = 30_000

    def __init__(
        self,
        service,
        manager: ProviderManager,
        settings: AppSettings,
        settings_store: SettingsStore,
        loop_runner: AsyncLoopRunner,
        parent=None,
    ):
        super().__init__(parent)
        self._service = service
        self._manager = manager
        self._settings = settings
        self._settings_store = settings_store
        self._loop_runner = loop_runner
        self._composer = CaptionComposer()
        self._session = 0
        self._running = False
        self._listening = False
        self._error = ""
        self._note = ""
        self._status = self._idle_status()
        self._inflight: set[str] = set()
        self._last_live_translation = 0.0
        self._translation_paused_until = 0.0
        self._last_activity = time.monotonic()
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(self.IDLE_CHECK_MS)
        self._idle_timer.timeout.connect(self._check_idle)
        # The local engine's one-time download of the GPU libraries and the model.
        self._gpu_present = service.runtime.gpu_present()
        self._downloading = False
        self._download_fraction = 0.0
        self._download_message = ""
        self._download_error = ""
        self._download_cancel: threading.Event | None = None
        self._last_progress_emit = 0.0
        self._event.connect(self._apply_event)
        self._failed.connect(self._apply_failure)
        self._listeningNow.connect(self._apply_listening)
        self._statusNow.connect(self._apply_status)
        self._stopped.connect(self._apply_stopped)
        self._translated.connect(self._apply_translation)
        self._translationFailed.connect(self._apply_translation_failure)
        self._downloadProgress.connect(self._apply_download_progress)
        self._downloadDone.connect(self._apply_download_done)

    # ---- state -------------------------------------------------------------------------

    def _idle_status(self) -> str:
        return self._service.engine_problem(self._settings.captions_engine) or "Start captions to read what you hear"

    @Property(bool, notify=runningChanged)
    def running(self): return self._running

    @Property(bool, notify=listeningChanged)
    def connecting(self): return self._running and not self._listening

    @Property(str, notify=statusChanged)
    def status(self): return self._status

    @Property(str, notify=errorChanged)
    def error(self): return self._error

    @Property(str, notify=noteChanged)
    def note(self): return self._note

    @Property("QVariantList", notify=linesChanged)
    def doneLines(self):
        return [line.as_dict() for line in self._composer.done_lines(self.VISIBLE_LINES)]

    @Property("QVariantList", notify=linesChanged)
    def liveLines(self):
        return [line.as_dict() for line in self._composer.live_lines()]

    @Property(bool, notify=linesChanged)
    def hasLines(self):
        return bool(self._composer.done_lines(1) or self._composer.live_lines())

    @Property("QVariantList", constant=True)
    def sources(self):
        return [{"code": code, "name": name} for code, name in CAPTION_SOURCES]

    @Property("QVariantList", constant=True)
    def languages(self):
        return [{"code": code, "name": name} for code, name in CAPTION_LANGUAGES]

    @Property(bool, notify=settingsChanged)
    def configured(self): return self._service.configured

    @Property("QVariantList", constant=True)
    def engines(self):
        return [{"code": code, "name": name} for code, name in CAPTION_ENGINES]

    @Property(str, notify=engineChanged)
    def engineProblem(self):
        return self._service.engine_problem(self._settings.captions_engine)

    @Property(bool, notify=engineChanged)
    def canStart(self):
        return self._running or not self._service.engine_problem(self._settings.captions_engine)

    @Property(str, notify=engineChanged)
    def privacyNote(self):
        if self._settings.captions_engine == "whisper":
            note = "speech is processed on this PC"
            return note + (", the translated line sends text to Google" if self._settings.captions_show_translation else "")
        return "audio goes to Google while captions are on"

    # ---- the local engine's one-time download ------------------------------------------

    @Property(str, notify=engineChanged)
    def localState(self):
        """"unsupported" (no NVIDIA card), "missing", "downloading" or "ready"."""
        if not self._gpu_present:
            return "unsupported"
        if self._downloading:
            return "downloading"
        return "ready" if self._service.runtime.ready() else "missing"

    @Property(float, notify=engineChanged)
    def downloadProgress(self): return self._download_fraction

    @Property(str, notify=engineChanged)
    def downloadMessage(self): return self._download_message

    @Property(str, notify=engineChanged)
    def downloadError(self): return self._download_error

    @Slot()
    def downloadLocal(self):
        """Fetch the GPU libraries and speech model. Only ever started by the user's click."""
        if self._downloading or not self._gpu_present or self._service.runtime.ready():
            return
        cancel = threading.Event()
        self._download_cancel = cancel
        self._downloading = True
        self._download_fraction = 0.0
        self._download_message = "Starting…"
        self._download_error = ""
        self.engineChanged.emit()
        runtime = self._service.runtime

        def progress(fraction: float, message: str) -> None:
            now = time.monotonic()
            if fraction >= 1.0 or now - self._last_progress_emit >= 0.25:
                self._last_progress_emit = now
                self._downloadProgress.emit(fraction, message)

        def work() -> None:
            try:
                runtime.download(progress, cancel)
            except DownloadCancelled:
                self._downloadDone.emit("", True)
            except RuntimeDownloadError as error:
                self._downloadDone.emit(str(error), False)
            except Exception as error:  # noqa: BLE001 - never leave the page stuck on "downloading"
                self._downloadDone.emit(f"The download failed: {error}", False)
            else:
                self._downloadDone.emit("", False)

        threading.Thread(target=work, daemon=True, name="py-crow-captions-download").start()

    @Slot()
    def cancelDownload(self):
        if self._download_cancel is not None:
            self._download_cancel.set()

    @Slot()
    def removeLocal(self):
        """Delete the downloaded libraries and model (about 3 GB)."""
        if self._downloading:
            return
        self.stop()
        self._service.stop(wait=True)  # Windows will not delete files the engine still has loaded
        try:
            self._service.runtime.remove()
        except RuntimeDownloadError as error:
            self._download_error = str(error)
        else:
            self._download_error = ""
        self.engineChanged.emit()
        if not self._running:
            self._set_status(self._idle_status())

    @Slot(float, str)
    def _apply_download_progress(self, fraction, message):
        if not self._downloading:
            return
        self._download_fraction = fraction
        self._download_message = message
        self.engineChanged.emit()

    @Slot(str, bool)
    def _apply_download_done(self, error, cancelled):
        self._downloading = False
        self._download_cancel = None
        self._download_fraction = 0.0
        self._download_message = ""
        self._download_error = error
        self.engineChanged.emit()
        if not self._running:
            self._set_status(self._idle_status())

    def _set_status(self, value):
        if value != self._status:
            self._status = value
            self.statusChanged.emit()

    def _set_running(self, value):
        if value != self._running:
            self._running = value
            self._last_activity = time.monotonic()
            if value:
                self._idle_timer.start()
            else:
                self._idle_timer.stop()
            self.runningChanged.emit()
            self.listeningChanged.emit()

    def _check_idle(self):
        if self._running and time.monotonic() - self._last_activity >= self.IDLE_STOP_SECONDS:
            self.stop()
            self._set_status(f"Stopped after {int(self.IDLE_STOP_SECONDS // 60)} minutes of silence")

    def _save_settings(self):
        self._loop_runner.submit(asyncio.to_thread(self._settings_store.save, self._settings))

    # ---- settings the page edits -------------------------------------------------------

    @Property(str, notify=settingsChanged)
    def source(self): return self._settings.captions_source

    @source.setter
    def source(self, value):
        if value in {code for code, _ in CAPTION_SOURCES} and value != self._settings.captions_source:
            self._settings.captions_source = value
            self._save_settings()
            self.settingsChanged.emit()
            self._restart_if_running()

    @Property(str, notify=settingsChanged)
    def engine(self): return self._settings.captions_engine

    @engine.setter
    def engine(self, value):
        if value in {code for code, _ in CAPTION_ENGINES} and value != self._settings.captions_engine:
            self._settings.captions_engine = value
            self._save_settings()
            self.settingsChanged.emit()
            self.engineChanged.emit()
            if self._running:
                self._restart_if_running()
            else:
                self._set_status(self._idle_status())

    @Property("QVariantList", constant=True)
    def textSizes(self):
        return [{"code": code, "name": name} for code, name, _ in CAPTION_TEXT_SIZES]

    @Property(str, notify=settingsChanged)
    def textSize(self):
        known = {code for code, _, _ in CAPTION_TEXT_SIZES}
        return self._settings.captions_text_size if self._settings.captions_text_size in known else "medium"

    @textSize.setter
    def textSize(self, value):
        if value in {code for code, _, _ in CAPTION_TEXT_SIZES} and value != self._settings.captions_text_size:
            self._settings.captions_text_size = value
            self._save_settings()
            self.settingsChanged.emit()

    @Property(float, notify=settingsChanged)
    def textScale(self):
        return {code: scale for code, _, scale in CAPTION_TEXT_SIZES}[self.textSize]

    @Property(str, notify=settingsChanged)
    def language(self): return self._settings.captions_language

    @language.setter
    def language(self, value):
        if value in {code for code, _ in CAPTION_LANGUAGES} and value != self._settings.captions_language:
            self._settings.captions_language = value
            self._save_settings()
            self.settingsChanged.emit()
            self._restart_if_running()

    @Property(bool, notify=settingsChanged)
    def showTranslation(self): return self._settings.captions_show_translation

    @showTranslation.setter
    def showTranslation(self, value):
        if bool(value) != self._settings.captions_show_translation:
            self._settings.captions_show_translation = bool(value)
            self._save_settings()
            self.settingsChanged.emit()
            self.engineChanged.emit()  # the privacy note mentions the translated line
            self._set_note("")
            self._schedule_translation()

    def _restart_if_running(self):
        if self._running:
            self.stop()
            self.start()

    # ---- running -----------------------------------------------------------------------

    @Slot()
    def start(self):
        if self._running:
            return
        self._session += 1
        session = self._session
        self._composer.clear()
        self._inflight.clear()
        self.linesChanged.emit()
        self.reportError("")
        self._set_note("")
        self._listening = False
        self._set_running(True)
        self._set_status("Connecting…")
        self._service.start(
            self._settings.captions_source,
            self._settings.captions_language,
            engine=self._settings.captions_engine,
            on_event=lambda event: self._event.emit(event, session),
            on_error=lambda message: self._failed.emit(message, session),
            on_listening=lambda: self._listeningNow.emit(session),
            on_stopped=lambda: self._stopped.emit(session),
            on_status=lambda text: self._statusNow.emit(text, session),
        )

    @Slot()
    def stop(self):
        if not self._running:
            return
        self._session += 1  # anything still in flight from this session is now stale
        self._service.stop()
        self._set_running(False)
        self._set_status("Stopped")

    @Slot()
    def toggle(self):
        self.stop() if self._running else self.start()

    def shutdown(self):
        self._session += 1
        self._service.stop(wait=True)

    @Slot()
    def clear(self):
        self._composer.clear()
        self.linesChanged.emit()

    @Slot()
    def copyTranscript(self):
        from PySide6.QtGui import QGuiApplication

        text = self._composer.transcript()
        if text:
            QGuiApplication.clipboard().setText(text)

    @Slot(str)
    def reportError(self, message):
        if message != self._error:
            self._error = message
            self.errorChanged.emit()

    @Slot()
    def applySettings(self):
        self.settingsChanged.emit()
        self.engineChanged.emit()
        if not self._running:
            self._set_status(self._idle_status())

    @Slot(str, int)
    def _apply_status(self, text, session):
        # Progress words from the engine ("Loading the speech model…"); once audio is flowing
        # the "Listening to…" line owns the status.
        if session == self._session and self._running and not self._listening:
            self._set_status(text)

    @Slot(object, int)
    def _apply_event(self, event, session):
        if session != self._session or not self._running:
            return
        if not self._listening:
            self._apply_listening(session)
        self._last_activity = time.monotonic()
        self._composer.apply(event)
        self.linesChanged.emit()
        self._schedule_translation()

    @Slot(int)
    def _apply_listening(self, session):
        if session != self._session or not self._running or self._listening:
            return
        self._listening = True
        self.listeningChanged.emit()
        names = dict(CAPTION_SOURCES)
        self._set_status("Listening to " + names.get(self._settings.captions_source, "audio").lower())

    @Slot(str, int)
    def _apply_failure(self, message, session):
        if session != self._session:
            return
        self._session += 1
        self.reportError(message)
        self._set_running(False)
        self._set_status("Captions stopped")

    @Slot(int)
    def _apply_stopped(self, session):
        if session != self._session or not self._running:
            return
        self._set_running(False)
        self._set_status("Stopped")

    # ---- translated line ---------------------------------------------------------------

    def _set_note(self, value):
        if value != self._note:
            self._note = value
            self.noteChanged.emit()

    def _schedule_translation(self):
        """Translate what has not been translated yet, one request at a time."""
        if not self._settings.captions_show_translation or self._inflight:
            return
        now = time.monotonic()
        if now < self._translation_paused_until:
            return
        due = now - self._last_live_translation >= self.LIVE_TRANSLATION_INTERVAL
        texts = self._composer.untranslated(include_current=due)
        if not texts:
            return
        text = texts[0]
        # Only the line still being spoken is throttled; finished lines go out at once.
        live = self._composer.live_lines()
        if live and not live[-1].done and text == live[-1].text:
            self._last_live_translation = now
        self._inflight.add(text)
        request = TranslationRequest(text, self._settings.captions_target, "en")
        try:
            future = self._loop_runner.submit(self._manager.translate(request))
        except Exception as error:  # noqa: BLE001
            self._inflight.discard(text)
            self._translationFailed.emit(str(error))
            return
        future.add_done_callback(lambda done, text=text: self._translation_done(done, text))

    def _translation_done(self, future, text):
        try:
            result = future.result()
        except Exception as error:  # noqa: BLE001
            self._inflight.discard(text)
            self._translationFailed.emit(str(error))
        else:
            self._translated.emit(text, result.translated_text)

    @Slot(str, str)
    def _apply_translation(self, text, translation):
        self._inflight.discard(text)
        self._composer.set_translation(text, translation)
        self._set_note("")
        self.linesChanged.emit()
        self._schedule_translation()

    @Slot(str)
    def _apply_translation_failure(self, message):
        # Captions matter more than the translated line: keep going, say what is wrong, and
        # try again shortly instead of hammering a service that just refused.
        self._translation_paused_until = time.monotonic() + self.TRANSLATION_RETRY_DELAY
        self._set_note(f"Translated line paused: {message}")


THEMES = ("system", "light", "dark")


def apply_theme(mode: str) -> None:
    """Pin or release the application's colour scheme.

    Set on QStyleHints rather than in Theme.qml so that one switch reaches everything:
    Theme.dark is bound to styleHints.colorScheme, the FluentWinUI3 controls read the
    same hint, and the quick-translate popup and capture overlay -- separate windows --
    follow it without being told.
    """
    from PySide6.QtGui import QGuiApplication

    hints = QGuiApplication.styleHints()
    if mode == "light":
        hints.setColorScheme(Qt.ColorScheme.Light)
    elif mode == "dark":
        hints.setColorScheme(Qt.ColorScheme.Dark)
    else:
        hints.unsetColorScheme()


class SettingsViewModel(QObject):
    saved = Signal()
    settingsChanged = Signal()
    recordingHotkeyChanged = Signal()

    def __init__(self, settings: AppSettings, store: SettingsStore, loop_runner: AsyncLoopRunner | None = None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.store = store
        self._loop_runner = loop_runner
        self._recording_hotkey = False

    @Property(bool, notify=recordingHotkeyChanged)
    def recordingHotkey(self): return self._recording_hotkey

    @recordingHotkey.setter
    def recordingHotkey(self, value):
        if value != self._recording_hotkey:
            self._recording_hotkey = value
            self.recordingHotkeyChanged.emit()

    @Slot(int, int, result=str)
    def captureHotkey(self, key, modifiers):
        from py_crow_tool.services.desktop import _windows_hotkey

        allowed = Qt.ControlModifier | Qt.AltModifier | Qt.ShiftModifier | Qt.MetaModifier
        mods = Qt.KeyboardModifier(modifiers) & allowed
        # Plain typing keys must remain available to other applications.
        if not mods and not Qt.Key_F1 <= key <= Qt.Key_F24:
            return ""
        sequence = QKeySequence(QKeyCombination(mods, Qt.Key(key)))
        text = sequence.toString(QKeySequence.PortableText)
        try:
            _windows_hotkey(text)
        except ValueError:
            return ""
        return text

    @Slot(str, str, result=bool)
    def hotkeyConflicts(self, sequence, excluding=""):
        candidates = {
            "quick-translate": self.settings.quick_translate_hotkey,
            "screenshot": self.settings.screenshot_hotkey,
            "captions": self.settings.captions_hotkey,
        }
        candidates.pop(excluding, None)
        wanted = QKeySequence(sequence)
        if wanted == QKeySequence(self.settings.clipboard_hotkey):
            return True
        return any(wanted == QKeySequence(other) for other in candidates.values())

    @Property(str, notify=settingsChanged)
    def apiKey(self): return self.settings.google_v2.api_key

    @apiKey.setter
    def apiKey(self, value):
        if value != self.settings.google_v2.api_key:
            self.settings.google_v2.api_key = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def azureApiKey(self): return self.settings.azure_openai.api_key

    @azureApiKey.setter
    def azureApiKey(self, value):
        if value != self.settings.azure_openai.api_key:
            self.settings.azure_openai.api_key = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def azureEndpoint(self): return self.settings.azure_openai.endpoint

    @azureEndpoint.setter
    def azureEndpoint(self, value):
        if value != self.settings.azure_openai.endpoint:
            self.settings.azure_openai.endpoint = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def azureDeployment(self): return self.settings.azure_openai.deployment

    @azureDeployment.setter
    def azureDeployment(self, value):
        if value != self.settings.azure_openai.deployment:
            self.settings.azure_openai.deployment = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def quickTranslateTarget(self): return self.settings.quick_translate_target

    @quickTranslateTarget.setter
    def quickTranslateTarget(self, value):
        if value and value != self.settings.quick_translate_target:
            self.settings.quick_translate_target = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def theme(self): return self.settings.theme

    @theme.setter
    def theme(self, value):
        value = value if value in THEMES else "system"
        if value != self.settings.theme:
            self.settings.theme = value
            # Applied as soon as it is chosen, not on Save: a scheme is judged by looking
            # at it, and the header toggle has no dialog to confirm.
            apply_theme(value)
            self.settingsChanged.emit()

    @Property("QVariantList", constant=True)
    def themes(self):
        return [{"code": "system", "name": "Follow system"}, {"code": "light", "name": "Light"}, {"code": "dark", "name": "Dark"}]

    @Property(bool, notify=settingsChanged)
    def autoTranslate(self): return self.settings.auto_translate

    @autoTranslate.setter
    def autoTranslate(self, value):
        if value != self.settings.auto_translate:
            self.settings.auto_translate = value
            self.settingsChanged.emit()

    @Property(bool, notify=settingsChanged)
    def startWithSystem(self): return self.settings.start_with_system

    @startWithSystem.setter
    def startWithSystem(self, value):
        if value != self.settings.start_with_system:
            self.settings.start_with_system = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def quickTranslateHotkey(self): return self.settings.quick_translate_hotkey

    @quickTranslateHotkey.setter
    def quickTranslateHotkey(self, value):
        if value != self.settings.quick_translate_hotkey:
            self.settings.quick_translate_hotkey = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def screenshotHotkey(self): return self.settings.screenshot_hotkey

    @screenshotHotkey.setter
    def screenshotHotkey(self, value):
        if value != self.settings.screenshot_hotkey:
            self.settings.screenshot_hotkey = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def openaiApiKey(self): return self.settings.openai.api_key

    @openaiApiKey.setter
    def openaiApiKey(self, value):
        if value != self.settings.openai.api_key:
            self.settings.openai.api_key = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def ocrLanguage(self): return self.settings.ocr_language

    @ocrLanguage.setter
    def ocrLanguage(self, value):
        if value != self.settings.ocr_language:
            self.settings.ocr_language = value
            self.settingsChanged.emit()

    @Property(str, notify=settingsChanged)
    def ocrEngine(self): return self.settings.ocr_engine

    @ocrEngine.setter
    def ocrEngine(self, value):
        if value != self.settings.ocr_engine:
            self.settings.ocr_engine = value
            self.settingsChanged.emit()

    @Property("QVariantList", constant=True)
    def ocrEngines(self):
        return [
            {"code": "openai", "name": "OpenAI Vision"},
            {"code": "azure-openai", "name": "Azure OpenAI Vision"},
        ]

    @Property(str, notify=settingsChanged)
    def ttsVoice(self): return self.settings.tts_voice

    @ttsVoice.setter
    def ttsVoice(self, value):
        value = value if value in VOICE_TYPES else "chirp-hd"
        if value != self.settings.tts_voice:
            self.settings.tts_voice = value
            self.settingsChanged.emit()

    @Property("QVariantList", constant=True)
    def ttsVoices(self):
        return [
            {"code": "chirp-hd", "name": "Chirp HD (most natural)"},
            {"code": "neural2", "name": "Neural2"},
            {"code": "wavenet", "name": "WaveNet"},
            {"code": "standard", "name": "Standard (most robotic)"},
        ]

    @Property(int, notify=settingsChanged)
    def ocrResizeResolution(self): return self.settings.openai.ocr_resize_resolution

    @ocrResizeResolution.setter
    def ocrResizeResolution(self, value):
        value = max(256, int(value))
        if value != self.settings.openai.ocr_resize_resolution:
            self.settings.openai.ocr_resize_resolution = value
            self.settingsChanged.emit()

    @Slot()
    def save(self):
        if self._loop_runner is not None:
            self._loop_runner.submit(asyncio.to_thread(self.store.save, self.settings))
        else:
            self.store.save(self.settings)
        self.saved.emit()
