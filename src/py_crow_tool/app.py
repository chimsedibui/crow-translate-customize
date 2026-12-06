from __future__ import annotations

import sys
import os
from importlib.resources import files

from PySide6.QtCore import QMimeData, QObject, QTimer, QUrl, Qt, Slot
from PySide6.QtGui import QAction, QCursor, QFont, QGuiApplication, QIcon
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from py_crow_tool.bootstrap import build_services
from py_crow_tool.services import AsyncLoopRunner, DesktopServices, HistoryStore, OcrService, RefineService, SingleInstance, TtsService
from py_crow_tool.services.backdrop import BackdropController, BackdropImageProvider
from py_crow_tool.services.captions import CaptionService
from py_crow_tool.services.desktop import START_MINIMIZED_FLAG
from py_crow_tool.services.capture import CaptureController, ScreenshotImageProvider
from py_crow_tool.services.updater import UpdateService, remove_old_downloads
from py_crow_tool.viewmodels import CaptionsViewModel, RefineViewModel, SettingsViewModel, TranslationViewModel, apply_theme


# The app renders 21 languages across six writing systems, so the fallback order is
# part of the design: without it Qt picks a different face per script and the
# translation pane stops matching the source pane. QML's font value type has no
# "families" property, so this can only be expressed here.
_UI_FONT_FAMILIES = (
    "Segoe UI Variable Text",  # Windows 11 face cut for UI text sizes
    "Segoe UI",  # Windows 10 fallback; also covers Cyrillic, Greek and Arabic
    "Yu Gothic UI",  # Japanese
    "Microsoft YaHei UI",  # Simplified Chinese
    "Microsoft JhengHei UI",  # Traditional Chinese
    "Malgun Gothic",  # Korean
    "Nirmala UI",  # Devanagari
    "Leelawadee UI",  # Thai
)


def _apply_app_font(app: QApplication) -> None:
    font = QFont()
    font.setFamilies(list(_UI_FONT_FAMILIES))
    font.setPixelSize(13)
    app.setFont(font)


def _system_reduce_motion() -> bool:
    """True when the OS asks applications to keep animation to a minimum.

    Qt exposes no cross-platform accessor for this, so it is read once at startup and
    handed to QML as a context property; Theme.qml turns every move, turn and scale to
    zero duration when it is set, and keeps the fades.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        SPI_GETCLIENTAREAANIMATION = 0x1042
        animations_enabled = ctypes.c_int(1)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(animations_enabled), 0
        )
        return bool(ok) and not animations_enabled.value
    except Exception:  # pragma: no cover - a missing setting is not a reason to fail to start
        return False


class _ShortcutDispatcher(QObject):
    """Give keyboard callbacks an explicit receiver on the Qt GUI thread."""

    def __init__(self, callback, parent):
        super().__init__(parent)
        self._callback = callback

    @Slot(str)
    def dispatch(self, action: str) -> None:
        self._callback(action)


CAPTIONS_SELFTEST_FLAG = "--captions-selftest"


def _run_captions_selftest(path: str) -> int:
    """Check that a frozen build can load the local-captions packages; JSON goes to ``path``.

    The window-less exe has no console, so a file is the only way to read the answer. Used by
    the build checklist, never by users.
    """
    import json
    import traceback

    try:
        from py_crow_tool.services.captions_whisper import selftest

        result = {"ok": True, **selftest()}
        code = 0
    except Exception:  # noqa: BLE001 - the whole point is to report what failed
        result = {"ok": False, "error": traceback.format_exc()}
        code = 1
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    return code


def main() -> int:
    if CAPTIONS_SELFTEST_FLAG in sys.argv[1:]:
        position = sys.argv.index(CAPTIONS_SELFTEST_FLAG)
        if position + 1 < len(sys.argv):
            return _run_captions_selftest(sys.argv[position + 1])
    # FluentWinUI3 is Qt's WinUI 3 style, so the controls we do not draw ourselves
    # -- combo box popups, check boxes, the switch, the spin box, scroll bars --
    # match Windows 11 instead of falling back to Qt's generic Basic look. Our own
    # Theme-driven backgrounds still apply on top; the one behaviour this style
    # changes is TextArea, which defaults to AlignVCenter, so the editors set
    # verticalAlignment explicitly.
    QQuickStyle.setStyle("FluentWinUI3")
    app = QApplication(sys.argv)
    app.setApplicationName("PyCrow Tool")
    app.setOrganizationName("CrowTranslate")
    app_icon = QIcon(str(files("py_crow_tool") / "qml" / "app-icon.png"))
    app.setWindowIcon(app_icon)
    app.setQuitOnLastWindowClosed(False)
    _apply_app_font(app)

    instance = SingleInstance(os.getenv("PY_CROW_INSTANCE_NAME", "io.crow_translate.PyCrowTool"))
    if not instance.is_primary:
        return 0

    store, settings, manager = build_services()
    # Before any QML loads, so the first frame is already in the chosen scheme.
    apply_theme(settings.theme)
    history = HistoryStore(limit=settings.history_limit)
    loop_runner = AsyncLoopRunner()
    translation_vm = TranslationViewModel(manager, settings, store, history, loop_runner)
    settings_vm = SettingsViewModel(settings, store, loop_runner)
    tts = TtsService(settings, loop_runner)
    updater = UpdateService(loop_runner)
    ocr = OcrService(settings, loop_runner)
    refine_service = RefineService(settings)
    refine_vm = RefineViewModel(refine_service, settings, store, loop_runner)
    captions_service = CaptionService(settings)
    captions_vm = CaptionsViewModel(captions_service, manager, settings, store, loop_runner)
    desktop = DesktopServices()

    reduce_motion = _system_reduce_motion()

    # One engine for all three windows. Each QQmlApplicationEngine compiles and keeps
    # its own copy of every QML type it touches -- Qt Quick Controls, the FluentWinUI3
    # style, Theme -- so the popup and the capture overlay used to cost ~25 MB each
    # just for duplicating what the main window had already loaded.
    engine = QQmlApplicationEngine()
    context = engine.rootContext()
    context.setContextProperty("translationModel", translation_vm)
    context.setContextProperty("settingsModel", settings_vm)
    context.setContextProperty("ttsService", tts)
    context.setContextProperty("ocrService", ocr)
    context.setContextProperty("refineModel", refine_vm)
    context.setContextProperty("captionsModel", captions_vm)
    context.setContextProperty("updateService", updater)
    context.setContextProperty("systemReduceMotion", reduce_motion)

    quick_vm = TranslationViewModel(manager, settings, store, history, loop_runner, quick=True)
    # The popup is glass, and glass needs to know what is behind it. Nothing can
    # read the pixels under a window that is already up, so the controller grabs
    # the desktop the instant before the popup shows. See services/backdrop.py.
    backdrop_image_provider = BackdropImageProvider()
    backdrop_controller = BackdropController(backdrop_image_provider)
    engine.addImageProvider("backdrop", backdrop_image_provider)
    context.setContextProperty("backdropController", backdrop_controller)
    context.setContextProperty("quickTranslateModel", quick_vm)

    screenshot_image_provider = ScreenshotImageProvider()
    capture_controller = CaptureController(screenshot_image_provider)
    engine.addImageProvider("capture", screenshot_image_provider)
    context.setContextProperty("captureController", capture_controller)

    qml_dir = files("py_crow_tool") / "qml"

    def _load(name: str):
        before = len(engine.rootObjects())
        engine.load(QUrl.fromLocalFile(str(qml_dir / name)))
        roots = engine.rootObjects()
        return roots[-1] if len(roots) > before else None

    qml_main = qml_dir / "Main.qml"
    # Launched at login: stay in the tray. Set as an initial property, so the window is
    # never shown at all -- showing and then hiding it would still build the GPU device.
    # The first popup or "Show" from the tray brings everything up as usual.
    start_hidden = START_MINIMIZED_FLAG in sys.argv[1:]
    if start_hidden:
        engine.setInitialProperties({"visible": False})
    window = _load("Main.qml")
    engine.setInitialProperties({})
    if window is None:
        sys.stderr.write(f"Failed to load QML from {qml_main}\n")
        return 1

    ocr.recognized.connect(lambda text: setattr(translation_vm, "sourceText", text))
    instance.activated.connect(lambda: (window.show(), window.raise_(), window.requestActivate()))

    quick_popup = _load("QuickTranslatePopup.qml")
    capture_root = _load("CaptureOverlay.qml")

    # Screenshot flow: hotkey -> grab every screen -> overlay -> drag-select ->
    # crop -> OCR (network) -> translate (network) -> result. The popup comes up as
    # soon as the region is chosen and shows which of the two waits it is on.
    def _on_region_captured(data: bytes) -> None:
        desktop.selection_capture_pending = False
        quick_vm.beginImageRead()
        quick_popup.popAt(*_popup_position(QCursor.pos(), quick_popup))
        ocr.recognizeImageBytes(data)

    def _on_region_cancelled() -> None:
        desktop.selection_capture_pending = False

    def _on_region_recognized(text: str) -> None:
        if not text.strip():
            quick_vm.endImageRead()
            quick_vm.reportError("No text found in the selected area")
            return
        quick_vm.sourceText = text
        # Start translating before leaving the reading stage, so the popup goes
        # straight from step 1 to step 2 instead of flashing idle in between.
        quick_vm.translate()
        quick_vm.endImageRead()

    def _on_region_failed(message: str) -> None:
        quick_vm.endImageRead()
        quick_vm.reportError(message)

    if quick_popup is not None and capture_root is not None:
        capture_controller.regionCaptured.connect(_on_region_captured)
        capture_controller.cancelled.connect(_on_region_cancelled)
        ocr.regionRecognized.connect(_on_region_recognized)
        ocr.regionFailed.connect(_on_region_failed)

    desktop.set_startup_enabled(settings.start_with_system)

    tray = QSystemTrayIcon(app_icon, app)
    tray.setToolTip("PyCrow Tool")
    menu = QMenu()
    show_action = QAction("Show", menu)
    show_action.triggered.connect(lambda: (window.show(), window.raise_(), window.requestActivate()))
    translate_clipboard = QAction("Translate clipboard", menu)
    translate_clipboard.triggered.connect(lambda: _translate_clipboard(app, translation_vm, window))
    update_action = QAction("Check for updates", menu)
    update_action.triggered.connect(lambda: (show_action.trigger(), updater.checkForUpdates()))
    quit_action = QAction("Quit", menu)
    quit_action.triggered.connect(app.quit)
    menu.addAction(show_action)
    menu.addAction(translate_clipboard)
    menu.addAction(update_action)
    menu.addSeparator()
    menu.addAction(quit_action)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: show_action.trigger() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
    tray.show()

    # The app lives in the tray for days, so it checks at startup and then daily.
    # Both are silent: only a newer release is worth interrupting anyone for.
    remove_old_downloads()
    updater.quitRequested.connect(app.quit)
    updater.updateFound.connect(
        lambda version: tray.showMessage(
            "PyCrow Tool", f"PyCrow {version} is available. Open PyCrow to update.", QSystemTrayIcon.MessageIcon.Information, 8000
        )
    )
    tray.messageClicked.connect(show_action.trigger)
    QTimer.singleShot(5000, lambda: updater.checkForUpdates(True))
    daily_update_check = QTimer(app)
    daily_update_check.setInterval(24 * 60 * 60 * 1000)
    daily_update_check.timeout.connect(lambda: updater.checkForUpdates(True))
    daily_update_check.start()

    clipboard_hotkey_ok = desktop.register_shortcut(settings.clipboard_hotkey, "translate-clipboard")
    quick_hotkey_ok = desktop.register_shortcut(settings.quick_translate_hotkey, "quick-translate")
    screenshot_hotkey_ok = desktop.register_shortcut(settings.screenshot_hotkey, "capture-screenshot")
    captions_hotkey_ok = desktop.register_shortcut(settings.captions_hotkey, "toggle-captions")
    if not (clipboard_hotkey_ok and quick_hotkey_ok and screenshot_hotkey_ok and captions_hotkey_ok):
        tray.showMessage(
            "PyCrow Tool",
            "A global hotkey could not be registered. It may already be used by another app. "
            "Check the console error and change the hotkey in Settings. "
            "On Linux, also check the keyboard package and input-device permissions.",
            QSystemTrayIcon.MessageIcon.Warning,
            6000,
        )

    active_shortcuts = ((settings.clipboard_hotkey, "translate-clipboard"),
                        (settings.quick_translate_hotkey, "quick-translate"),
                        (settings.screenshot_hotkey, "capture-screenshot"),
                        (settings.captions_hotkey, "toggle-captions"))

    def _recording_changed() -> None:
        if settings_vm.recordingHotkey:
            desktop.unregister_shortcuts()
        else:
            for sequence, action in active_shortcuts:
                desktop.register_shortcut(sequence, action)

    settings_vm.recordingHotkeyChanged.connect(_recording_changed)

    def _on_shortcut(action: str) -> None:
        if settings_vm.recordingHotkey:
            return
        if action == "translate-clipboard":
            _translate_clipboard(app, translation_vm, window)
        elif action == "quick-translate":
            _quick_translate_selection(app, desktop, quick_vm, quick_popup, tray)
        elif action == "capture-screenshot":
            _capture_screenshot(desktop, capture_controller, tray)
        elif action == "toggle-captions":
            captions_vm.toggle()
            if captions_vm.running or captions_vm.error:  # the page is the only place captions show
                window.show()
                window.raise_()

    shortcut_dispatcher = _ShortcutDispatcher(_on_shortcut, app)
    desktop.shortcutTriggered.connect(shortcut_dispatcher.dispatch, Qt.ConnectionType.QueuedConnection)
    settings_vm.saved.connect(lambda: desktop.set_startup_enabled(settings.start_with_system))
    settings_vm.saved.connect(ocr.apply_settings)
    settings_vm.saved.connect(refine_vm.applySettings)
    settings_vm.saved.connect(captions_vm.applySettings)
    settings_vm.saved.connect(lambda: setattr(quick_vm, "targetLanguage", settings.quick_translate_target))

    def _shutdown() -> None:
        captions_vm.shutdown()
        tts.stop()
        try:
            loop_runner.run_sync(manager.close(), timeout=3)
        except Exception:
            pass
        try:
            loop_runner.run_sync(ocr.close(), timeout=3)
        except Exception:
            pass
        try:
            loop_runner.run_sync(tts.close(), timeout=3)
        except Exception:
            pass
        try:
            loop_runner.run_sync(refine_service.close(), timeout=3)
        except Exception:
            pass
        try:
            loop_runner.run_sync(updater.close(), timeout=3)
        except Exception:
            pass
        loop_runner.stop()

    app.aboutToQuit.connect(_shutdown)
    return app.exec()


def _quick_translate_selection(
    app: QApplication, desktop: DesktopServices, model: TranslationViewModel, popup, tray: QSystemTrayIcon | None = None
) -> None:
    if popup is None or desktop.selection_capture_pending:
        return
    # Pressing the hotkey again while the popup has focus means "put it here
    # instead": the popup landed in a corner or over something the user needs.
    # Copying now would only copy out of the popup itself.
    if _popup_is_shown(popup) and popup.property("active") is True:
        popup.moveTo(*_popup_position(QCursor.pos(), popup))
        return
    desktop.selection_capture_pending = True
    clipboard = app.clipboard()
    previous_data = None

    def _finish(message: str | None = None) -> None:
        if previous_data is not None:
            clipboard.setMimeData(previous_data)
        desktop.selection_capture_pending = False
        if message and tray is not None:
            tray.showMessage("PyCrow Tool", message, QSystemTrayIcon.MessageIcon.Warning, 5000)

    def _poll(attempts: int = 25) -> None:
        selected = clipboard.text().strip()
        if selected:
            _finish()
            model.sourceText = selected
            popup.popAt(*_popup_position(QCursor.pos(), popup))
            model.translate()
        elif attempts <= 1:
            # A pinned popup stays up while the user works elsewhere; with nothing
            # selected, the hotkey moves it to the cursor rather than complaining.
            if _popup_is_shown(popup):
                _finish()
                popup.moveTo(*_popup_position(QCursor.pos(), popup))
            else:
                _finish("No text was copied. Select text in the foreground application and try again.")
        else:
            QTimer.singleShot(40, lambda: _poll(attempts - 1))

    def _copy_when_released(attempts: int = 100) -> None:
        nonlocal previous_data
        if not desktop.copy_modifiers_released():
            if attempts <= 1:
                _finish("Release the hotkey keys, then try again.")
            else:
                QTimer.singleShot(30, lambda: _copy_when_released(attempts - 1))
            return
        # Snapshot all clipboard formats before copying. Serialize captures so
        # another hotkey cannot read a previous capture's restored clipboard.
        previous_data = QMimeData()
        current = clipboard.mimeData()
        if current is not None:
            for format_name in current.formats():
                previous_data.setData(format_name, current.data(format_name))
        clipboard.clear()
        # Windows can temporarily refuse clipboard access. Never interpret the
        # old clipboard as a successfully copied selection if clearing failed.
        if clipboard.text():
            _finish("Clipboard is busy. Please try again.")
            return
        if not desktop.simulate_copy():
            _finish("Could not copy the selection. Check that the keyboard package is installed.")
            return
        QTimer.singleShot(40, _poll)

    _copy_when_released()


def _capture_screenshot(
    desktop: DesktopServices, capture: CaptureController, tray: QSystemTrayIcon | None = None
) -> None:
    if desktop.selection_capture_pending:
        return
    desktop.selection_capture_pending = True
    if not capture.capture_all_screens():
        desktop.selection_capture_pending = False
        if tray is not None:
            tray.showMessage("PyCrow Tool", "Could not capture the screen.", QSystemTrayIcon.MessageIcon.Warning, 5000)


def _popup_is_shown(popup) -> bool:
    return popup.property("visible") is True


def _popup_position(cursor, popup) -> tuple[int, int]:
    x, y = cursor.x() + 12, cursor.y() + 12
    # The popup window is larger than the card it shows: it reserves a transparent
    # gutter for the drop shadow. Fitting the window to the screen would push the
    # card a gutter's width away from every edge, so the visible card is what gets
    # measured and placed here, and popAt offsets the window behind it.
    gutter = 2 * (popup.property("shadowMargin") or 0)
    width, height = popup.property("width") - gutter, popup.property("height") - gutter
    screen = QGuiApplication.screenAt(cursor) or QGuiApplication.primaryScreen()
    if screen is not None:
        geometry = screen.availableGeometry()
        if x + width > geometry.right():
            x = cursor.x() - width - 12
        if y + height > geometry.bottom():
            y = cursor.y() - height - 12
        x = max(geometry.left(), min(x, geometry.right() - width))
        y = max(geometry.top(), min(y, geometry.bottom() - height))
    return x, y


def _translate_clipboard(app: QGuiApplication, model: TranslationViewModel, window) -> None:
    text = app.clipboard().text().strip()
    if text:
        model.sourceText = text
        window.show()
        window.raise_()
        model.translate()


if __name__ == "__main__":
    raise SystemExit(main())
