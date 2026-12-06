import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

// The Captions tab: live English captions for what this PC plays or hears, one short line at
// a time, with a translated line under each. Built for reading along while someone talks
// fast, so the text is large, the newest words are dimmer until they settle, and the view
// follows the speaker without being asked.
ColumnLayout {
    id: page
    spacing: 18

    // Set by Main.qml: keeps the whole window above other apps, so captions can sit next to a
    // call instead of behind it.
    property bool pinned: false
    signal pinToggled(bool pinned)
    property real textScale: 1.0

    component Caption: Label { color: Theme.muted; font.pixelSize: Theme.sizeCaption; font.weight: Theme.weightMedium }

    // A segmented choice, like the tone chips on Refine: two options are better seen than
    // hidden in a combo box.
    component SourceChip: Button {
        id: chip
        property bool selected: false
        implicitHeight: Theme.controlHeight
        padding: 12
        font.pixelSize: Theme.sizeBody
        font.weight: selected ? Theme.weightMedium : Font.Normal
        palette.buttonText: selected ? Theme.accentSoftInk : Theme.ink
        background: Rectangle {
            radius: Theme.radiusSmall
            color: chip.selected ? Theme.accentSoft : chip.down ? Theme.controlPress : chip.hovered ? Theme.controlHover : "transparent"
            border.color: chip.activeFocus ? Theme.focusRing : chip.selected ? Theme.accent : Theme.hairline
            border.width: chip.activeFocus ? 2 : 1
        }
        Accessible.role: Accessible.RadioButton
        Accessible.checked: selected
    }

    // A caption line: settled words in ink, the newest still-changing words dimmer, and the
    // translation underneath in the accent so the two languages are never confused.
    component CaptionLine: ColumnLayout {
        id: line
        property var info
        spacing: 2
        width: parent ? parent.width : implicitWidth
        Label {
            Layout.fillWidth: true
            textFormat: Text.StyledText
            wrapMode: Text.Wrap
            font.pixelSize: Math.round(Theme.sizeTitle * page.textScale)
            font.weight: Theme.weightMedium
            color: Theme.ink
            // Plain text is escaped by hand: StyledText would otherwise read "<" in speech.
            text: {
                const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
                const dim = Theme.dark ? "#93a3b0" : "#6b7885"
                return esc(line.info.stable)
                    + (line.info.tentative.length > 0
                        ? (line.info.stable.length > 0 ? " " : "") + "<font color=\"" + dim + "\">" + esc(line.info.tentative) + "</font>"
                        : "")
            }
        }
        Label {
            Layout.fillWidth: true
            visible: captionsModel.showTranslation && line.info.translation.length > 0
            wrapMode: Text.Wrap
            text: line.info.translation
            font.pixelSize: Math.round(Theme.sizeReading * page.textScale)
            color: Theme.accentSoftInk
        }
    }

    RowLayout {
        Layout.fillWidth: true; spacing: 8
        Label { text: "Listen to"; color: Theme.muted; font.pixelSize: Theme.sizeBody; Layout.rightMargin: 4 }
        Repeater {
            model: captionsModel.sources
            SourceChip {
                required property var modelData
                objectName: "source_" + modelData.code
                text: modelData.name
                selected: captionsModel.source === modelData.code
                onClicked: captionsModel.source = modelData.code
            }
        }
        ComboBox {
            id: languagePicker; objectName: "captionsLanguage"
            Layout.leftMargin: 8
            implicitHeight: Theme.controlHeight
            font.pixelSize: Theme.sizeBody
            background: Surface {
                radius: Theme.radiusSmall
                border.color: languagePicker.activeFocus ? Theme.focusRing : Theme.hairline
                level: languagePicker.activeFocus ? 1 : 0
            }
            model: captionsModel.languages
            textRole: "name"; valueRole: "code"
            currentIndex: Math.max(0, captionsModel.languages.findIndex(item => item.code === captionsModel.language))
            onActivated: captionsModel.language = currentValue
            Accessible.name: "Spoken language"
        }
        Item { Layout.fillWidth: true }
        Switch {
            id: translationSwitch; objectName: "translationSwitch"
            text: "Translated line"
            checked: captionsModel.showTranslation
            onToggled: captionsModel.showTranslation = checked
        }
    }

    RowLayout {
        Layout.fillWidth: true; spacing: 8
        Label { text: "Speech to text"; color: Theme.muted; font.pixelSize: Theme.sizeBody; Layout.rightMargin: 4 }
        Repeater {
            model: captionsModel.engines
            SourceChip {
                required property var modelData
                objectName: "engine_" + modelData.code
                text: modelData.name
                selected: captionsModel.engine === modelData.code
                onClicked: captionsModel.engine = modelData.code
            }
        }
        Item { Layout.fillWidth: true }
    }

    // The local engine needs ~3 GB of GPU libraries and model, fetched once and only when the
    // user asks. This card is the whole story: what it is, progress, errors, and how to undo it.
    Rectangle {
        id: localCard; objectName: "localCard"
        Layout.fillWidth: true
        implicitHeight: localColumn.implicitHeight + 24
        visible: captionsModel.engine === "whisper"
        color: Theme.raised; radius: Theme.radiusSmall
        border.color: Theme.hairline
        ColumnLayout {
            id: localColumn
            anchors.fill: parent; anchors.margins: 12; spacing: 8
            Label {
                objectName: "localMessage"
                Layout.fillWidth: true; wrapMode: Text.Wrap; color: Theme.ink
                text: {
                    switch (captionsModel.localState) {
                    case "unsupported": return "This PC has no NVIDIA graphics card, so local captions are not available. Use Google instead."
                    case "missing": return "Local captions run on your graphics card and keep the audio on this PC. They need a one-time download of about 3.4 GB (GPU libraries and the speech model)."
                    case "downloading": return captionsModel.downloadMessage.length > 0 ? captionsModel.downloadMessage : "Downloading…"
                    default: return "Ready. The speech model is on this PC, so no audio leaves it."
                    }
                }
            }
            ProgressBar {
                objectName: "downloadProgress"
                Layout.fillWidth: true
                visible: captionsModel.localState === "downloading"
                from: 0; to: 1; value: captionsModel.downloadProgress
            }
            Label {
                objectName: "downloadError"
                Layout.fillWidth: true; wrapMode: Text.Wrap; color: Theme.danger
                visible: captionsModel.downloadError.length > 0
                text: captionsModel.downloadError
            }
            RowLayout {
                spacing: 8
                ActionButton {
                    objectName: "downloadButton"
                    visible: captionsModel.localState === "missing"
                    text: captionsModel.downloadError.length > 0 ? "Try again" : "Download"
                    primary: true
                    onClicked: captionsModel.downloadLocal()
                }
                ActionButton {
                    objectName: "cancelDownloadButton"
                    visible: captionsModel.localState === "downloading"
                    text: "Cancel"
                    onClicked: captionsModel.cancelDownload()
                }
                ActionButton {
                    objectName: "removeLocalButton"
                    visible: captionsModel.localState === "ready"
                    text: "Remove downloaded data"
                    onClicked: captionsModel.removeLocal()
                }
            }
        }
    }

    Item {
        Layout.fillWidth: true; Layout.fillHeight: true
        Surface { anchors.fill: parent; color: Theme.raised }

        Label {
            visible: !captionsModel.hasLines
            anchors.centerIn: parent
            width: parent.width - 64
            horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.Wrap
            color: Theme.placeholder
            font.pixelSize: Theme.sizeReading
            text: captionsModel.running
                ? (captionsModel.connecting ? "Connecting…" : "Listening… captions appear as soon as someone speaks.")
                : "Press Start, then play a video or join a call. Captions of what you hear appear here."
        }

        ScrollView {
            id: scroll
            anchors.fill: parent; anchors.margins: 20
            clip: true
            visible: captionsModel.hasLines
            contentWidth: availableWidth
            // Stick to the bottom while the user is at the bottom; scrolling up to re-read
            // pauses the following until they come back down.
            property bool following: true
            ScrollBar.vertical.onPositionChanged: following = ScrollBar.vertical.position + ScrollBar.vertical.size >= 0.985
            function followIfNeeded() {
                if (following) Qt.callLater(() => { scroll.ScrollBar.vertical.position = 1.0 - scroll.ScrollBar.vertical.size })
            }
            Connections { target: captionsModel; function onLinesChanged() { scroll.followIfNeeded() } }

            ColumnLayout {
                id: lines
                width: scroll.availableWidth; spacing: 14
                Repeater {
                    objectName: "doneLines"
                    model: captionsModel.doneLines
                    CaptionLine { required property var modelData; info: modelData; Layout.fillWidth: true }
                }
                Repeater {
                    objectName: "liveLines"
                    model: captionsModel.liveLines
                    CaptionLine { required property var modelData; info: modelData; Layout.fillWidth: true }
                }
            }
        }

        // Back to the newest line after scrolling up to re-read something.
        ActionButton {
            visible: captionsModel.hasLines && !scroll.following
            anchors.right: parent.right; anchors.bottom: parent.bottom; anchors.margins: 16
            text: "Jump to latest"; primary: true
            onClicked: { scroll.following = true; scroll.followIfNeeded() }
        }
    }

    Rectangle {
        Layout.fillWidth: true; implicitHeight: errorRow.implicitHeight + 20
        visible: captionsModel.error.length > 0
        color: Theme.dangerSoft; radius: Theme.radiusSmall
        RowLayout {
            id: errorRow; anchors.fill: parent; anchors.margins: 10
            Label { Layout.fillWidth: true; text: captionsModel.error; wrapMode: Text.Wrap; color: Theme.danger; maximumLineCount: 4; elide: Text.ElideRight }
            ActionButton { text: "Try again"; enabled: !captionsModel.running; onClicked: captionsModel.start() }
            ActionButton { symbol: "close"; ToolTip.text: "Dismiss error"; onClicked: captionsModel.reportError("") }
        }
    }

    Label {
        Layout.fillWidth: true; visible: captionsModel.note.length > 0
        text: captionsModel.note; wrapMode: Text.Wrap; color: Theme.muted; font.pixelSize: Theme.sizeCaption
    }

    RowLayout {
        Layout.fillWidth: true; spacing: 2
        Label {
            Layout.fillWidth: true
            text: captionsModel.running
                ? captionsModel.status
                : captionsModel.status + (captionsModel.canStart ? " · " + captionsModel.privacyNote : "")
            color: Theme.muted
            elide: Text.ElideRight
        }
        ActionButton {
            symbol: "pin"; objectName: "pinButton"
            ToolTip.text: page.pinned ? "Stop keeping this window on top" : "Keep this window on top"
            palette.buttonText: page.pinned ? Theme.accent : Theme.ink
            icon.color: page.pinned ? Theme.accent : Theme.muted
            onClicked: page.pinToggled(!page.pinned)
        }
        ActionButton { text: "A−"; ToolTip.text: "Smaller text"; enabled: page.textScale > 0.8; onClicked: page.textScale = Math.max(0.8, page.textScale - 0.15) }
        ActionButton { text: "A+"; ToolTip.text: "Larger text"; enabled: page.textScale < 1.9; onClicked: page.textScale = Math.min(1.9, page.textScale + 0.15) }
        ActionButton { symbol: "copy"; ToolTip.text: "Copy transcript"; enabled: captionsModel.hasLines; onClicked: captionsModel.copyTranscript() }
        ActionButton { symbol: "close"; ToolTip.text: "Clear captions"; enabled: captionsModel.hasLines; onClicked: captionsModel.clear() }
        Caption { text: "Ctrl + Enter"; font.family: Theme.monoFamily; Layout.leftMargin: 8; Layout.rightMargin: 8 }
        ActionButton {
            objectName: "captionsButton"
            text: captionsModel.running ? "Stop" : "Start"
            primary: true
            enabled: captionsModel.canStart
            onClicked: captionsModel.toggle()
        }
    }
}
