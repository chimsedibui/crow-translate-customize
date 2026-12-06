import time
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QObject, Property, Q_ARG, Signal, QUrl, QMetaObject
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from py_crow_tool.config import AppSettings, SettingsStore
from py_crow_tool.providers.manager import ProviderManager
from py_crow_tool.services.async_runner import AsyncLoopRunner
from py_crow_tool.services.captions import CaptionService
from py_crow_tool.services.history import HistoryStore
from py_crow_tool.services.refine import RefineService
from py_crow_tool.services.refine_history import RefineHistoryStore
from py_crow_tool.services.tts import TtsService
from py_crow_tool.services.updater import UpdateService
from py_crow_tool.viewmodels import CaptionsViewModel, RefineViewModel, TranslationViewModel, SettingsViewModel


class DesktopStub(QObject):
    failed = Signal(str)

    @Property(bool, constant=True)
    def speaking(self):
        return False


@pytest.fixture
def ui(qapp, tmp_path):
    runner = AsyncLoopRunner()
    settings = AppSettings()
    store = SettingsStore(tmp_path / "settings.toml")
    model = TranslationViewModel(ProviderManager([]), settings, store, HistoryStore(tmp_path / "history.json"), runner)
    settings_model = SettingsViewModel(settings, store)
    refine_model = RefineViewModel(
        RefineService(settings, refiners=[]), settings, store, runner,
        history=RefineHistoryStore(tmp_path / "refine_history.json"),
    )
    captions_model = CaptionsViewModel(CaptionService(settings), ProviderManager([]), settings, store, runner)
    service = DesktopStub()
    # The real service: it only reaches the network or the audio device when asked to
    # speak, and the QML depends on its signal signatures, which a stub could get wrong.
    tts = TtsService(settings)
    # Real as well, and for the same reason: it only goes online when asked to check.
    updater = UpdateService()
    engine = QQmlApplicationEngine()
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    for name, obj in [("translationModel", model), ("quickTranslateModel", model), ("settingsModel", settings_model), ("ttsService", tts), ("ocrService", service), ("refineModel", refine_model), ("captionsModel", captions_model), ("updateService", updater)]:
        engine.rootContext().setContextProperty(name, obj)
    qml_dir = Path(__file__).parents[1] / "src/py_crow_tool/qml"
    engine.load(QUrl.fromLocalFile(str(qml_dir / "Main.qml")))
    assert engine.rootObjects(), warnings
    window = engine.rootObjects()[0]
    qapp.processEvents()
    yield window, model, settings_model, service, engine, warnings, qml_dir
    shiboken6.delete(engine)
    runner.stop()


def test_language_selectors_track_model_and_swap(ui, qapp):
    window, model, *rest = ui
    source = window.findChild(QObject, "sourceLanguage")
    target = window.findChild(QObject, "targetLanguage")
    assert source.property("currentValue") == "auto"
    model.sourceLanguage = "en"
    model.targetLanguage = "vi"
    model.swapLanguages()
    qapp.processEvents()
    assert source.property("currentValue") == "vi"
    assert target.property("currentValue") == "en"
    assert not ui[5]


def test_settings_cancel_discards_draft(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    window.findChild(QObject, "apiKey").setProperty("text", "draft-secret")
    window.findChild(QObject, "startup").setProperty("checked", True)
    QMetaObject.invokeMethod(dialog, "reject")
    assert settings.apiKey == ""
    assert settings.startWithSystem is False
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    assert window.findChild(QObject, "apiKey").property("text") == ""
    assert not ui[5]


def test_hotkey_records_keys_and_cancel_discards_draft(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    hotkey = window.findChild(QObject, "hotkey")
    QMetaObject.invokeMethod(hotkey, "forceActiveFocus")
    hotkey.setProperty("recording", True)
    QTest.keyClick(window, Qt.Key_K, Qt.ControlModifier | Qt.ShiftModifier)
    assert hotkey.property("sequence") == "Ctrl+Shift+K"
    assert not settings.recordingHotkey
    assert settings.quickTranslateHotkey == "ctrl+alt+q"
    hotkey.setProperty("recording", True)
    QTest.keyClick(window, Qt.Key_Escape)
    assert dialog.property("visible")
    assert not hotkey.property("recording")
    assert hotkey.property("sequence") == "Ctrl+Shift+K"
    QMetaObject.invokeMethod(dialog, "reject")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    assert hotkey.property("sequence") == "ctrl+alt+q"
    assert not ui[5]


def test_hotkey_rejects_typing_and_conflicts_then_saves(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    hotkey = window.findChild(QObject, "hotkey")
    QMetaObject.invokeMethod(hotkey, "forceActiveFocus")
    hotkey.setProperty("recording", True)
    QTest.keyClick(window, Qt.Key_A)
    assert hotkey.property("recording")
    assert hotkey.property("error")
    QTest.keyClick(window, Qt.Key_T, Qt.ControlModifier | Qt.AltModifier)
    assert "already in use" in hotkey.property("error")
    assert hotkey.property("sequence") == "ctrl+alt+q"
    QTest.keyClick(window, Qt.Key_F8)
    assert hotkey.property("sequence") == "F8"
    assert not hotkey.property("error")
    QMetaObject.invokeMethod(dialog, "accept")
    assert settings.quickTranslateHotkey == "F8"
    assert settings.store.load().quick_translate_hotkey == "F8"
    assert not ui[5]


def _captions(engine):
    return engine.rootContext().contextProperty("captionsModel")


def test_captions_tab_shows_live_and_finished_lines(ui, qapp):
    from py_crow_tool.core.captions import CaptionEvent

    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    captions._settings.captions_show_translation = False
    tabs = window.findChild(QObject, "modeTabs")
    assert window.findChild(QObject, "captionsTab") is not None
    tabs.setProperty("currentIndex", 2)
    qapp.processEvents()
    # Play the worker thread's part: a running session and the events it would report.
    captions._session += 1
    captions._set_running(True)
    captions._event.emit(CaptionEvent("partial", "can you hear", "me"), captions._session)
    qapp.processEvents()
    assert window.findChild(QObject, "liveLines").property("count") == 1
    assert window.findChild(QObject, "doneLines").property("count") == 0
    captions._event.emit(CaptionEvent("final", "Can you hear me?"), captions._session)
    qapp.processEvents()
    assert window.findChild(QObject, "liveLines").property("count") == 0
    assert window.findChild(QObject, "doneLines").property("count") == 1
    assert window.findChild(QObject, "captionsButton").property("text") == "Stop"
    captions._set_running(False)
    assert not warnings


def test_starting_captions_brings_up_the_captions_tab(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    tabs = window.findChild(QObject, "modeTabs")
    assert tabs.property("currentIndex") == 0
    _captions(engine)._set_running(True)
    qapp.processEvents()
    assert tabs.property("currentIndex") == 2
    _captions(engine)._set_running(False)
    assert not warnings


def test_closing_the_window_ends_captions(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    captions._session += 1
    captions._set_running(True)
    qapp.processEvents()
    window.setProperty("visible", False)
    qapp.processEvents()
    assert not captions.running
    window.setProperty("visible", True)
    assert not warnings


def test_start_button_needs_a_key_and_pin_keeps_the_window_on_top(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    button = window.findChild(QObject, "captionsButton")
    assert button.property("enabled") is False  # no Google key in these settings
    assert not window.property("flags") & Qt.WindowStaysOnTopHint
    QMetaObject.invokeMethod(window, "setPinned", Qt.DirectConnection, Q_ARG("QVariant", True))
    qapp.processEvents()
    assert window.property("pinned") is True
    assert window.property("flags") & Qt.WindowStaysOnTopHint
    assert not warnings


def test_ocr_error_and_popup_load(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    model.sourceText = "Preserve me"
    service.failed.emit("No clipboard image")
    assert model.sourceText == "Preserve me"
    assert model.error == "No clipboard image"
    window.setProperty("width", 720)
    window.setProperty("height", 540)
    engine.load(QUrl.fromLocalFile(str(qml_dir / "QuickTranslatePopup.qml")))
    qapp.processEvents()
    assert len(engine.rootObjects()) == 2
    assert not warnings



def test_popup_move_hides_then_reshows_at_new_spot(ui, qapp, qtbot):
    # A visible popup cannot just be moved: its glass backdrop must be re-grabbed
    # while it is hidden, so moveTo hides it and pops it again a moment later.
    window, model, settings, service, engine, warnings, qml_dir = ui
    engine.load(QUrl.fromLocalFile(str(qml_dir / "QuickTranslatePopup.qml")))
    popup = engine.rootObjects()[-1]
    margin = popup.property("shadowMargin")
    popup.popAt(100, 100)
    qtbot.waitUntil(lambda: popup.property("visible"))
    popup.moveTo(300, 200)
    assert not popup.property("visible")
    qtbot.waitUntil(lambda: popup.property("visible"))
    assert (popup.property("x"), popup.property("y")) == (300 - margin, 200 - margin)
    popup.close()
    assert not warnings

def test_history_filter_and_restore(ui, qapp):
    window, model, *_ = ui
    model._history.add("hello", "xin chào", "en", "vi", "fake")
    model.historyChanged.emit()
    drawer = window.findChild(QObject, "historyDrawer")
    QMetaObject.invokeMethod(drawer, "open")
    qapp.processEvents()
    listing = window.findChild(QObject, "historyList")
    assert listing.property("count") == 1
    search = window.findChild(QObject, "historySearch")
    search.setProperty("text", "missing")
    qapp.processEvents()
    assert listing.property("count") == 0
    search.setProperty("text", "xin")
    qapp.processEvents()
    assert listing.property("count") == 1
    model.restoreHistory("hello", "xin chào", "en", "vi")
    assert model.sourceText == "hello"
    assert model.translatedText == "xin chào"
    assert model.targetLanguage == "vi"
    assert not ui[5]


def _select_engine(window, qapp, code):
    picker = window.findChild(QObject, "ocrEngine")
    picker.setProperty("currentIndex", 0 if code == "openai" else 1)
    qapp.processEvents()
    assert picker.property("currentValue") == code
    return picker


def test_only_the_selected_ocr_service_shows_its_fields(ui, qapp):
    """The two credential sets are mutually exclusive on screen.

    Both used to be visible at once, which is how an Azure key ended up in the OpenAI
    field and was sent to api.openai.com.
    """
    window, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()

    openai_only = ["openaiKey"]
    azure_only = ["azureEndpoint", "azureDeployment", "azureKey"]

    _select_engine(window, qapp, "openai")
    for name in openai_only:
        assert window.findChild(QObject, name).property("visible") is True, name
    for name in azure_only:
        assert window.findChild(QObject, name).property("visible") is False, name

    _select_engine(window, qapp, "azure-openai")
    for name in openai_only:
        assert window.findChild(QObject, name).property("visible") is False, name
    for name in azure_only:
        assert window.findChild(QObject, name).property("visible") is True, name
    assert not ui[5]


def test_an_incomplete_azure_form_names_what_is_missing(ui, qapp):
    """The exact failure that shipped: a key filled in, endpoint and deployment blank."""
    window, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    _select_engine(window, qapp, "azure-openai")
    warning = window.findChild(QObject, "ocrIncomplete")

    window.findChild(QObject, "azureKey").setProperty("text", "a-key")
    qapp.processEvents()
    assert warning.property("visible") is True
    assert "endpoint" in warning.property("text")
    assert "deployment name" in warning.property("text")
    assert "API key" not in warning.property("text")

    window.findChild(QObject, "azureEndpoint").setProperty("text", "https://r.openai.azure.com")
    window.findChild(QObject, "azureDeployment").setProperty("text", "gpt-4o")
    qapp.processEvents()
    assert warning.property("visible") is False
    assert not ui[5]


def test_the_openai_service_warns_about_its_own_missing_key(ui, qapp):
    window, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    _select_engine(window, qapp, "openai")
    warning = window.findChild(QObject, "ocrIncomplete")
    assert warning.property("visible") is True
    assert "OpenAI" in warning.property("text")
    window.findChild(QObject, "openaiKey").setProperty("text", "sk-test")
    qapp.processEvents()
    assert warning.property("visible") is False
    assert not ui[5]


def test_settings_dialog_round_trips_the_azure_fields(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    _select_engine(window, qapp, "azure-openai")
    window.findChild(QObject, "azureEndpoint").setProperty("text", "https://res.openai.azure.com/openai/v1")
    window.findChild(QObject, "azureDeployment").setProperty("text", "gpt-4o")
    window.findChild(QObject, "azureKey").setProperty("text", "azure-secret")
    QMetaObject.invokeMethod(dialog, "accept")
    # Saved verbatim; the provider is what reduces the endpoint to its resource root.
    assert settings.azureEndpoint == "https://res.openai.azure.com/openai/v1"
    assert settings.azureDeployment == "gpt-4o"
    assert settings.azureApiKey == "azure-secret"
    assert settings.ocrEngine == "azure-openai"
    assert not ui[5]


def test_settings_dialog_discards_an_azure_draft_on_cancel(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    _select_engine(window, qapp, "azure-openai")
    window.findChild(QObject, "azureKey").setProperty("text", "draft-secret")
    QMetaObject.invokeMethod(dialog, "reject")
    assert settings.azureApiKey == ""
    assert settings.ocrEngine == "openai"
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    assert window.findChild(QObject, "azureKey").property("text") == ""
    assert not ui[5]


def test_ocr_engine_picker_round_trips(ui, qapp):
    window, model, settings, *_ = ui
    dialog = window.findChild(QObject, "settingsDialog")
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    picker = window.findChild(QObject, "ocrEngine")
    assert picker.property("currentValue") == "openai"
    _select_engine(window, qapp, "azure-openai")
    QMetaObject.invokeMethod(dialog, "accept")
    assert settings.ocrEngine == "azure-openai"
    # Reopening seeds the draft from the saved value rather than resetting to the first.
    QMetaObject.invokeMethod(dialog, "open")
    qapp.processEvents()
    assert window.findChild(QObject, "ocrEngine").property("currentValue") == "azure-openai"
    assert not ui[5]


class _ScriptedRefiner:
    """Stands in for Azure: answers with fixed versions so the page has cards to show."""

    id = "azure-openai"
    display_name = "Azure OpenAI"
    configured = True

    async def refine(self, request):
        from py_crow_tool.core.refine_models import RefineOption, RefineResult

        return RefineResult(
            options=(RefineOption("Concise", "We fixed the login bug."), RefineOption("Detailed", "We have fixed the login bug and will deploy tomorrow.")),
            notes=("Gộp hai ý thành một câu",),
            provider_id=self.id,
        )

    def cancel(self, request_id):
        pass

    async def close(self):
        pass


def test_refine_tab_shows_one_card_per_version_and_copies_the_chosen_one(ui, qapp):
    window, model, settings, service, engine, warnings, _ = ui
    refine = engine.rootContext().contextProperty("refineModel")
    refine._service._refiners = [_ScriptedRefiner()]
    window.findChild(QObject, "modeTabs").setProperty("currentIndex", 1)
    qapp.processEvents()
    assert window.findChild(QObject, "refinePage").property("visible")

    refine.tone = "formal"
    assert settings.settings.refine_tone == "formal"

    refine.sourceText = "anh oi bug login fix xong roi, mai deploy"
    refine.refine()
    deadline = time.monotonic() + 2
    while refine.busy and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert [option["label"] for option in refine.options] == ["Concise", "Detailed"]
    assert window.findChild(QObject, "refineOptions").property("count") == 2

    refine.copyOption(1)
    from PySide6.QtGui import QGuiApplication

    assert QGuiApplication.clipboard().text() == "We have fixed the login bug and will deploy tomorrow."

    # The result was recorded, and restoring it brings back draft, tone and versions
    # without another request.
    assert len(refine.history) == 1
    assert refine.history[0]["tone"] == "formal"
    created = refine.history[0]["id"]
    refine.clearAll()
    refine.tone = "concise"
    assert refine.options == []
    window.findChild(QObject, "refinePage").openHistory()
    qapp.processEvents()
    assert window.findChild(QObject, "refineHistoryList").property("count") == 1
    refine.restoreHistory(created)
    assert refine.sourceText == "anh oi bug login fix xong roi, mai deploy"
    assert refine.tone == "formal"
    assert len(refine.options) == 2
    assert refine.status == "Restored from history"
    refine.clearHistory()
    assert refine.history == []
    assert not warnings



def test_theme_toggle_pins_the_scheme_not_on_screen(ui, qapp):
    # The offscreen platform ignores colour-scheme overrides, so Theme.dark stays put
    # here; apply_theme's effect on the hints is covered in test_viewmodels.
    window, model, settings, *_ = ui
    toggle = window.findChild(QObject, "themeToggle")
    on_screen_dark = toggle.property("symbol") == "sun"
    toggle.clicked.emit()
    qapp.processEvents()
    assert settings.theme == ("light" if on_screen_dark else "dark")
    settings.theme = "neon"
    assert settings.settings.theme == "system"


def test_popup_names_the_stage_it_is_waiting_on(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    engine.load(QUrl.fromLocalFile(str(qml_dir / "QuickTranslatePopup.qml")))
    popup = engine.rootObjects()[-1]
    progress = popup.findChild(QObject, "popupProgress")
    assert not progress.property("visible")

    model.beginImageRead()
    qapp.processEvents()
    assert popup.property("stageText").startswith("Step 1 of 2")

    model.endImageRead()
    qapp.processEvents()
    assert popup.property("stageText") == ""
    assert not warnings


def _item_named(window, name):
    """Repeater delegates are not QObject children of the window, so walk the item tree."""
    stack = [window.property("contentItem")]
    while stack:
        item = stack.pop()
        if item.objectName() == name:
            return item
        stack.extend(item.childItems())
    return None


def test_engine_chips_and_download_card_follow_the_chosen_engine(ui, qapp):
    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    window.findChild(QObject, "modeTabs").setProperty("currentIndex", 2)
    qapp.processEvents()
    card = _item_named(window, "localCard")
    assert card is not None and card.property("visible") is False  # Google is the default
    assert _item_named(window, "engine_google").property("selected") is True
    captions.engine = "whisper"
    qapp.processEvents()
    assert _item_named(window, "engine_whisper").property("selected") is True
    assert card.property("visible") is True
    message = _item_named(window, "localMessage").property("text")
    assert message  # whichever state this PC is in, the card says something
    # Without the download (or an NVIDIA card) the Start button stays off, whatever the Google key says.
    assert window.findChild(QObject, "captionsButton").property("enabled") == captions.canStart
    assert not warnings
    captions.engine = "google"


def _bottom_gap(scroll):
    flick = scroll.property("contentItem")
    return flick.property("contentHeight") - flick.property("height") - flick.property("contentY")


def test_captions_keep_following_while_the_live_line_is_rewritten(ui, qapp):
    """A rewrite that makes the newest line wrap onto another row must not stop the auto-scroll."""
    from py_crow_tool.core.captions import CaptionEvent

    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    captions._settings.captions_show_translation = False
    window.setProperty("width", 720)
    window.setProperty("height", 540)
    window.findChild(QObject, "modeTabs").setProperty("currentIndex", 2)
    qapp.processEvents()
    captions._session += 1
    captions._set_running(True)
    for n in range(40):
        captions._event.emit(CaptionEvent("final", f"This is finished sentence number {n} of the call."), captions._session)
    qapp.processEvents()
    qapp.processEvents()
    scroll = _item_named(window, "captionsScroll")
    assert _bottom_gap(scroll) < 4, "content should start scrolled to the newest line"
    words = "so what I am trying to say is that the rewrite of this sentence keeps growing and growing".split()
    for count in range(2, len(words) + 1):  # the live line grows, wrapping onto more rows
        captions._event.emit(CaptionEvent("partial", " ".join(words[: count - 1]), words[count - 1]), captions._session)
        qapp.processEvents()
        qapp.processEvents()
        assert _bottom_gap(scroll) < 4, f"stopped following at {count} words"
    # A rewrite that shortens it again, as Whisper does when it changes its mind.
    captions._event.emit(CaptionEvent("partial", "so what", "I mean"), captions._session)
    qapp.processEvents()
    qapp.processEvents()
    assert _bottom_gap(scroll) < 4
    assert scroll.property("following") is True
    captions._set_running(False)


def test_scrolling_up_pauses_the_follow_and_returning_to_the_bottom_resumes_it(ui, qapp):
    from py_crow_tool.core.captions import CaptionEvent

    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    captions._settings.captions_show_translation = False
    window.setProperty("width", 720)
    window.setProperty("height", 540)
    window.findChild(QObject, "modeTabs").setProperty("currentIndex", 2)
    qapp.processEvents()
    captions._session += 1
    captions._set_running(True)
    for n in range(40):
        captions._event.emit(CaptionEvent("final", f"This is finished sentence number {n} of the call."), captions._session)
    qapp.processEvents()
    qapp.processEvents()
    scroll = _item_named(window, "captionsScroll")
    flick = scroll.property("contentItem")
    flick.setProperty("contentY", 200.0)  # the user scrolls up to re-read
    qapp.processEvents()
    assert scroll.property("following") is False
    for n in range(5):
        captions._event.emit(CaptionEvent("final", f"Another sentence {n} arrives while reading."), captions._session)
        qapp.processEvents()
        qapp.processEvents()
    assert flick.property("contentY") == 200.0  # not yanked away from what they are reading
    flick.setProperty("contentY", flick.property("contentHeight") - flick.property("height"))  # back to the bottom
    qapp.processEvents()
    assert scroll.property("following") is True
    captions._event.emit(CaptionEvent("final", "And this one is followed again."), captions._session)
    qapp.processEvents()
    qapp.processEvents()
    assert _bottom_gap(scroll) < 4
    captions._set_running(False)


def test_text_size_picker_changes_the_caption_text_size(ui, qapp):
    from py_crow_tool.core.captions import CaptionEvent

    window, model, settings, service, engine, warnings, qml_dir = ui
    captions = _captions(engine)
    captions._settings.captions_show_translation = False
    window.findChild(QObject, "modeTabs").setProperty("currentIndex", 2)
    qapp.processEvents()
    captions._session += 1
    captions._set_running(True)
    captions._event.emit(CaptionEvent("final", "Hello there."), captions._session)
    qapp.processEvents()
    picker = window.findChild(QObject, "captionsTextSize")
    assert picker is not None and picker.property("currentText") == "Medium"
    line = _item_named(window, "doneLines").parent().childItems()[0]
    def label_size():
        label = [c for c in line.childItems() if c.metaObject().className().startswith("QQuickLabel") or c.property("text")][0]
        return label.property("font").pixelSize()
    medium = label_size()
    captions.textSize = "huge"
    qapp.processEvents()
    assert picker.property("currentText") == "Huge"
    assert label_size() > medium
    captions.textSize = "tiny"
    qapp.processEvents()
    assert label_size() < medium
    assert not warnings
    captions._set_running(False)
    captions.textSize = "medium"
