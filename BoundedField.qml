// The plugin's one text entry: every search box, token field, list row and number field is this file, and a test
// fails when another QML file of the plugin uses an editor of its own.
//
// Why not the host's `qs.Ui.TextField`/`NumberField`: they are Qt's `TextInput`, which reads the clipboard's text
// inside the shell with no paste at all. Qt 6.12.0, qtdeclarative `src/quick/items/qquicktextinput.cpp:2894` connects
// the clipboard's `dataChanged` to `q_canPasteChanged`, and `:3008-3009` there calls `mimeData->text()` whenever the
// field is writable; qtbase `src/plugins/platforms/wayland/qwaylanddataoffer.cpp:249-289` reads that offer with no
// byte cap and a one-second wait that starts again with every chunk. A program that owns the clipboard can so stall
// the shell or fill its memory.
//
// `TextEdit` answers the same question from the offer's type list alone: `qquicktextedit.cpp:3338-3342` asks
// `QQuickTextControl::canPaste` (`qquicktextcontrol.cpp:1643-1649`), which ends in `QMimeData::hasText`
// (`qmimedata.cpp:410-412`) and `QWaylandMimeData::hasFormat_sys` (`qwaylanddataoffer.cpp:172-175`). It reads
// clipboard data in two places only, and both are taken here before it sees them: the Paste key sequence
// (`qquicktextcontrol.cpp:901-904`) and a middle-button release (`:1197-1204`). It has no context menu and no drop
// handling of its own. Measured in a separate Quickshell with a 20 MB offer: 0 `receive` requests in every state.
//
// So no clipboard data enters the shell except through `reader` below: a fixed argv in its own process, capped in
// bytes and in time (FieldLogic.js `readerArgv`, `primaryReaderArgv`), its text used only after a clean exit and
// only while nothing happened to the field meanwhile.
import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "FieldLogic.js" as Field

FocusScope {
  id: root

  // ------------------------------------------------------------------ what a caller sets and reads
  // The field's text. A password field's is only ever mask characters: its value is `secret`.
  property alias text: edit.text
  readonly property string secret: root._secret
  property string placeholderText: ""
  property bool password: false
  // In characters; typing, an input method's commit and a paste all stop here.
  property int maximumLength: Field.CAP_BYTES
  // A number field: `value` is the caller's (bind it), `modified` asks for a new one on Enter, on leaving the field
  // and on Up/Down. The field never writes `value` itself, so the caller's binding stays.
  property bool numeric: false
  property int value: 0
  property int from: 0
  property int to: 100
  property int stepSize: 1
  // False while the field's panel is closed: no paste starts and a running one is dropped.
  property bool live: true
  // function(data): one line per paste through the plugin's log (never the text). Named in the line by `name`.
  property var logSink: null
  property string name: ""
  // function(event): sees every key before the field does; whatever it accepts the field never gets.
  property var keyFilter: null

  property color foreground: Commons.Color.foreground
  property color accent: Commons.Color.accent
  property color selectionTint: Style.selectionFillFor(foreground, accent)
  property string fontFamily: Style.font.family
  property real fontSize: Style.font.body
  property real horizontalPadding: Style.spacing.controlPaddingX
  property real verticalPadding: Style.spacing.inputPaddingY
  property bool hasCursor: false
  readonly property bool hovered: hover.hovered
  // The last refused paste, in words, for four seconds or until the next key; drawn over the field's text.
  readonly property string notice: root._notice
  readonly property alias cursorPosition: edit.cursorPosition
  readonly property alias length: edit.length

  signal accepted()
  signal modified(int value)

  function selectAll() { edit.selectAll() }
  // Empties the field, and drops a paste still being read even when the field was empty already (a token saved
  // while a second paste is on its way must not land in the emptied field).
  function clear() {
    root._touch()
    edit.text = ""
  }

  // ------------------------------------------------------------------ state
  property string _secret: ""
  // True while the field itself rewrites its text (masks, a number put back): the text handler then skips its own
  // follow-up work. It never skips `_touch()`: whoever changes the text, a paste being read is dropped.
  property bool _syncing: false
  property string _notice: ""
  // Counts everything that happens to the field and never goes back (FieldLogic.js `pasteCurrent`).
  property int _rev: 0
  // The read in flight: { rev, t0, primary }, null when none is wanted any more.
  property var _pending: null
  // True from a reader's launch until its exit is handled (or the watchdog finds it gone): never a second one.
  property bool _busy: false
  property bool _exited: false
  property bool _started: false
  // A reader the watchdog gave up on: the next exit to arrive is its own, and is not a paste's.
  property bool _orphan: false
  property bool _streamed: false
  property var _exitCode: null
  property string _output: ""
  property var _ancestors: []

  readonly property bool _focused: activeFocus
  readonly property bool _hot: hovered || hasCursor
  readonly property var _borderSpec: Border.controlSpec(_focused ? "focus" : (_hot ? "hover-cursor" : "normal"),
                                                        root.foreground, root.accent)

  implicitWidth: numeric ? Style.spacing.numberFieldWidth : Style.space(200)
  // A text field is as tall as the host's `TextField`, a number field as tall as its `NumberField`.
  implicitHeight: (numeric ? Math.max(Style.spacing.controlHeight, fontSize + Style.spacing.controlPaddingY * 2)
                           : Math.ceil(metrics.height) + 2 * verticalPadding)
                  + Border.top(_borderSpec) + Border.bottom(_borderSpec)

  onActiveFocusChanged: {
    root._touch()
    if (!activeFocus && root.numeric) root._commitNumber()
  }
  onLiveChanged: root._touch()
  onVisibleChanged: root._touch()
  onValueChanged: {
    root._touch()
    if (root.numeric) root._showNumber(root.value)
  }
  onNumericChanged: {
    root._touch()
    if (root.numeric) root._showNumber(root.value)
  }
  onPasswordChanged: root._touch()
  Component.onCompleted: if (root.numeric) root._showNumber(root.value)
  Component.onDestruction: {
    root._pending = null
    if (reader.running) reader.running = false
  }

  // Something happened to the field: a read begun before it is no longer wanted, and its reader is stopped.
  function _touch() {
    root._rev++
    if (root._pending === null) return
    var p = root._pending
    root._pending = null
    root._report({ result: "DROP", reason: "stale", bytes: 0 }, p)
    if (reader.running) reader.running = false
  }

  function _report(outcome, pending) {
    if (typeof root.logSink !== "function") return
    // `outcome` and `tookMs`, not `result` and `ms`: those two are the log line's own, and a `data` key of the
    // same name is moved aside by the logger.
    root.logSink({ field: root.name, outcome: outcome.result, reason: outcome.reason, bytes: outcome.bytes,
                   tookMs: pending ? Date.now() - pending.t0 : 0, primary: !!(pending && pending.primary),
                   capBytes: Field.CAP_BYTES })
  }

  function _say(line) {
    root._notice = line
    if (line !== "") noticeTimer.restart()
  }

  // ------------------------------------------------------------------ the one way clipboard data comes in
  function _paste(primary) {
    var now = { rev: 0, t0: Date.now(), primary: primary }
    if (!root.live || !root.activeFocus) {
      root._report({ result: "FAIL", reason: "not-live", bytes: 0 }, now)
      return
    }
    root._touch()                       // a newer paste: whatever was pending is dropped
    if (root._busy) {
      // The reader before this one has not been handled yet; its exit must never be read as this paste's.
      root._report({ result: "FAIL", reason: "busy", bytes: 0 }, now)
      root._say("Still reading the last paste")
      return
    }
    now.rev = root._rev
    root._pending = now
    root._busy = true
    root._exited = false
    root._started = false
    root._streamed = false
    root._exitCode = null
    root._output = ""
    watchdog.looks = 0
    watchdog.interval = Field.WATCHDOG_MS
    reader.command = primary ? Field.primaryReaderArgv() : Field.readerArgv()
    watchdog.restart()
    reader.running = true
  }

  // Both halves of a reader's end are in (Quickshell gives them in no fixed order), or the watchdog gave up on it.
  function _finish() {
    watchdog.stop()
    root._busy = false
    var p = root._pending
    root._pending = null
    if (p === null) return              // dropped already, and said so then
    var selected = edit.selectionEnd - edit.selectionStart
    var text = root._output
    root._output = ""
    var numberOk = false
    if (root.numeric) {
      var clean = Field.cleanPaste(text)
      numberOk = Field.numberTyping(edit.text.slice(0, edit.selectionStart) + clean
                                    + edit.text.slice(edit.selectionEnd), root.from)
    }
    var outcome = Field.pasteOutcome({
      code: root._exitCode, text: text, numeric: root.numeric, password: root.password, accepts: numberOk,
      current: Field.pasteCurrent(p, { rev: root._rev, live: root.live, focused: root.activeFocus }),
      room: root.maximumLength - (edit.length - selected)
    })
    if (outcome.result === "PASS") {
      root._notice = ""
      root._insert(outcome.text)
    } else {
      root._say(outcome.line)
    }
    outcome.text = ""
    root._report(outcome, p)
  }

  function _insert(text) {
    var start = edit.selectionStart
    var end = edit.selectionEnd
    if (root.password) {
      // The selection goes first: the editor's text is about to change length under it.
      edit.cursorPosition = start
      root._secret = root._secret.slice(0, start) + text + root._secret.slice(end)
      root._showMask(start + text.length)
      return
    }
    if (end > start) edit.remove(start, end)
    edit.insert(start, text)
  }

  Process {
    id: reader
    stdout: StdioCollector {
      onStreamFinished: {
        if (root._orphan) return
        // Kept only for a read still wanted; a dropped one's bytes are let go at once.
        root._output = root._pending !== null ? this.text : ""
        root._streamed = true
        if (root._exited) root._finish()
      }
    }
    onStarted: root._started = true
    onExited: function (code) {
      if (root._orphan) { root._orphan = false; return }
      root._exitCode = code
      root._exited = true
      if (root._streamed) root._finish()
    }
  }

  // A reader that never started gives no `exited`; one that is stuck gives none either. Past the reader's own
  // deadline and kill, the watchdog looks: a reader that never started is finished here, with no exit status, so
  // its text is never used. One that started and has not reported is stopped (`timeout` takes its group with it),
  // then killed, and waited for; given up on after three more looks, its late exit is then thrown away
  // (`_orphan`), never read as a later paste's.
  Timer {
    id: watchdog
    property int looks: 0
    interval: Field.WATCHDOG_MS
    onTriggered: {
      if (root._started && !root._exited && watchdog.looks < 3) {
        watchdog.looks++
        if (watchdog.looks === 1) reader.running = false
        else reader.signal(9)
        watchdog.interval = (Field.KILL_S + 1) * 1000
        watchdog.restart()
        return
      }
      root._orphan = root._started && !root._exited
      root._exitCode = null
      root._output = ""
      root._finish()
    }
  }

  Timer { id: noticeTimer; interval: 4000; onTriggered: root._notice = "" }

  // ------------------------------------------------------------------ password: the value never enters a text item
  function _showMask(cursor) {
    var shown = Field.masked(root._secret)
    root._syncing = true
    if (edit.text !== shown) edit.text = shown        // also empties the editor's undo history
    edit.cursorPosition = Math.min(cursor, shown.length)
    root._syncing = false
  }

  function _maskSync() {
    var next = Field.maskEdit(root._secret, edit.text, edit.cursorPosition)
    if (next !== null && next.secret.length > root.maximumLength) next = null
    root._secret = next === null ? "" : next.secret
    root._showMask(next === null ? 0 : next.cursor)
  }

  // ------------------------------------------------------------------ number
  function _showNumber(value) {
    root._syncing = true
    if (edit.text !== String(value)) edit.text = String(value)
    if (!edit.activeFocus) edit.cursorPosition = edit.length
    root._syncing = false
  }

  function _askNumber(next) {
    root._touch()                       // a step or a commit, even one that leaves the same digits
    root._showNumber(next)
    if (next !== root.value) root.modified(next)
    // The caller's `value` is the truth: when it did not take the new one, the field shows the old one again.
    Qt.callLater(function () { if (!edit.activeFocus) root._showNumber(root.value) })
  }

  function _stepNumber(direction) {
    root._askNumber(Field.numberStep(edit.text, direction, root.stepSize, root.from, root.to, root.value))
  }

  function _commitNumber() { root._askNumber(Field.numberCommit(edit.text, root.from, root.to, root.value)) }

  // ------------------------------------------------------------------ keys
  function _isPaste(event) {
    if (event.matches(StandardKey.Paste) || event.key === Qt.Key_Paste) return true
    var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
    var shift = (event.modifiers & Qt.ShiftModifier) !== 0
    return (ctrl && event.key === Qt.Key_V) || (shift && event.key === Qt.Key_Insert)
  }

  function _isCopyOut(event) {
    if (event.matches(StandardKey.Copy) || event.matches(StandardKey.Cut)) return true
    if (event.key === Qt.Key_Copy || event.key === Qt.Key_Cut) return true
    var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
    var shift = (event.modifiers & Qt.ShiftModifier) !== 0
    return (ctrl && (event.key === Qt.Key_C || event.key === Qt.Key_X || event.key === Qt.Key_Insert))
        || (shift && event.key === Qt.Key_Delete)
  }

  function _isUndo(event) {
    if (event.matches(StandardKey.Undo) || event.matches(StandardKey.Redo)) return true
    return (event.modifiers & Qt.ControlModifier) !== 0 && (event.key === Qt.Key_Z || event.key === Qt.Key_Y)
  }

  // Hands the key to the field's ancestors and keeps it from the editor: what `TextInput` did by ignoring it.
  function _bubble() {
    var chain = []
    for (var item = root; item; item = item.parent) chain.push(item)
    root._ancestors = chain
    bubble.visible = true
  }

  // Every key, before the editor. Accepted: the editor never sees it. Left alone: the editor types or moves.
  function _key(event) {
    bubble.visible = false
    if (root._notice !== "") root._notice = ""
    if (typeof root.keyFilter === "function") {
      root.keyFilter(event)
      if (event.accepted) return
    }
    event.accepted = true
    if (root._isPaste(event)) { root._paste(false); return }
    if (event.key === Qt.Key_Menu) return
    if (root.password && (root._isCopyOut(event) || root._isUndo(event))) return
    var chord = (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)) !== 0
    switch (event.key) {
    case Qt.Key_Return:
    case Qt.Key_Enter:
      // As `TextInput`: the field accepts, and the key goes on to whoever is above it. `accepted` comes last:
      // a caller's handler may rebuild the row this field is in, and nothing of the field is used after that.
      event.accepted = false
      root._bubble()
      if (root.numeric) root._commitNumber()
      root.accepted()
      return
    case Qt.Key_Tab:
    case Qt.Key_Backtab:
      if (!chord) {
        var back = event.key === Qt.Key_Backtab || (event.modifiers & Qt.ShiftModifier) !== 0
        var next = edit.nextItemInFocusChain(!back)
        if (next && next !== edit) next.forceActiveFocus(back ? Qt.BacktabFocusReason : Qt.TabFocusReason)
      }
      return
    case Qt.Key_PageUp:
    case Qt.Key_PageDown:
      event.accepted = false
      root._bubble()
      return
    case Qt.Key_Up:
    case Qt.Key_Down:
      if (root.numeric && !chord) {
        root._stepNumber(event.key === Qt.Key_Up ? 1 : -1)
        return
      }
      break
    }
    var typed = String(event.text)
    if (typed !== "" && !chord && !Field.hasControl(typed)) {
      var selected = edit.selectionEnd - edit.selectionStart
      if (!Field.typedFits(edit.length, selected, typed, root.maximumLength)) return
      if (root.password && typed.indexOf(Field.MASK) >= 0) return
      if (root.numeric && !Field.numberTyping(edit.text.slice(0, edit.selectionStart) + typed
                                              + edit.text.slice(edit.selectionEnd), root.from)) return
    }
    event.accepted = false
  }

  // ------------------------------------------------------------------ what is drawn
  TextMetrics { id: metrics; font: edit.font; text: "Mg" }

  HoverHandler { id: hover }

  BorderSurface {
    anchors.fill: parent
    color: Style.controlFill(root._focused, root._hot, root.foreground, root.accent)
    borderSpec: root._borderSpec
    radius: Style.cornerRadius
  }

  Item {
    id: box
    anchors.fill: parent
    anchors.leftMargin: root.horizontalPadding + Border.left(root._borderSpec)
    anchors.rightMargin: root.horizontalPadding + Border.right(root._borderSpec) + (root.numeric ? steps.width : 0)
    anchors.topMargin: Border.top(root._borderSpec)
    anchors.bottomMargin: Border.bottom(root._borderSpec)
    clip: true

    // How far the line is scrolled to the left, so the cursor stays inside the box.
    property real scroll: 0
    function follow() {
      var x = edit.cursorRectangle.x
      var room = Math.max(1, box.width - 2)
      if (edit.contentWidth <= room) box.scroll = 0
      else if (x < box.scroll) box.scroll = x
      else if (x > box.scroll + room) box.scroll = x - room
      box.scroll = Math.max(0, Math.min(box.scroll, Math.max(0, edit.contentWidth - room)))
    }
    onWidthChanged: box.follow()

    Text {
      anchors.fill: parent
      visible: edit.length === 0 && edit.preeditText === ""
      text: root.placeholderText
      textFormat: Text.PlainText
      color: Qt.darker(root.foreground, 1.6)
      font: edit.font
      elide: Text.ElideRight
      verticalAlignment: Text.AlignVCenter
      horizontalAlignment: root.numeric ? Text.AlignHCenter : Text.AlignLeft
    }

    TextEdit {
      id: edit
      x: root.numeric ? 0 : -box.scroll
      width: root.numeric ? box.width : Math.max(box.width, contentWidth + 2)
      height: box.height
      focus: true
      // A password field's editor is never rendered (its text is masks, but an input method's preedit is not):
      // Qt's scene graph leaves out everything under an opacity below 0.001 (qtdeclarative
      // `src/quick/scenegraph/coreapi/qsgnode.cpp:1394-1397`), and the item still takes keys, clicks and input
      // methods.
      opacity: root.password ? 0 : 1
      textFormat: TextEdit.PlainText
      wrapMode: TextEdit.NoWrap
      verticalAlignment: TextEdit.AlignVCenter
      horizontalAlignment: root.numeric ? TextEdit.AlignHCenter : TextEdit.AlignLeft
      color: root.foreground
      selectionColor: root.selectionTint
      selectedTextColor: root.foreground
      font.family: root.fontFamily
      font.pixelSize: root.fontSize
      selectByMouse: true
      persistentSelection: false
      activeFocusOnTab: true
      inputMethodHints: root.password
                        ? Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText | Qt.ImhNoAutoUppercase
                        : (root.numeric ? Qt.ImhFormattedNumbersOnly : Qt.ImhNone)

      Keys.priority: Keys.BeforeItem
      // `gate` decides first; `bubble` is only reachable (visible) for a key the gate hands upward.
      Keys.forwardTo: [gate, bubble]

      onCursorRectangleChanged: box.follow()
      onContentWidthChanged: box.follow()
      // Each of the four drops a paste being read, whoever moved the text, the cursor or the selection: a key, a
      // caller, or the field's own rewrite (a number stepped or put back, masks redrawn).
      onCursorPositionChanged: root._touch()
      onSelectionStartChanged: root._touch()
      onSelectionEndChanged: root._touch()
      onTextChanged: {
        root._touch()
        if (root._syncing) return
        // Text a caller set (nobody is typing in an unfocused field): the cursor goes to its end, where
        // `TextInput` left it; `TextEdit` leaves it at the start.
        if (!edit.activeFocus && edit.cursorPosition !== edit.length) edit.cursorPosition = edit.length
        if (root.password) { root._maskSync(); return }
        if (root.numeric) {
          // Anything that is not a number in the making (an input method's commit) is put back.
          if (!Field.numberTyping(edit.text, root.from)) root._showNumber(root.value)
          return
        }
        var stray = Field.strayRanges(edit.text, edit.cursorPosition, root.maximumLength)
        for (var i = 0; i < stray.length; i++) edit.remove(stray[i][0], stray[i][1])
      }
    }

    // The password field's own drawing: one mask per character, the selection and the caret where the editor
    // has them (its text is the same masks in the same font, so its geometry is this text's).
    Rectangle {
      visible: root.password && edit.selectionEnd > edit.selectionStart
      // Asked only for a position the text has: mid-rewrite the selection can still name the old, longer text.
      function at(position) {
        return position >= 0 && position <= edit.length ? edit.positionToRectangle(position).x : 0
      }
      x: edit.x + at(edit.selectionStart)
      width: at(edit.selectionEnd) - at(edit.selectionStart)
      y: edit.cursorRectangle.y
      height: edit.cursorRectangle.height
      color: root.selectionTint
    }
    Text {
      visible: root.password
      x: edit.x
      height: box.height
      text: Field.masked(root._secret)
      textFormat: Text.PlainText
      color: root.foreground
      font: edit.font
      verticalAlignment: Text.AlignVCenter
    }
    Rectangle {
      id: caret
      property bool on: true
      visible: root.password && edit.activeFocus && caret.on
      x: edit.x + edit.cursorRectangle.x
      y: edit.cursorRectangle.y
      width: 1
      height: edit.cursorRectangle.height
      color: root.foreground
      Timer {
        interval: 500
        repeat: true
        running: root.password && edit.activeFocus
        onTriggered: caret.on = !caret.on
        onRunningChanged: caret.on = true
      }
    }

    // The middle button never reaches the editor (its release is Qt's own, unbounded, primary paste): it puts the
    // cursor where it was pressed and asks the reader for the primary selection.
    MouseArea {
      anchors.fill: parent
      acceptedButtons: Qt.MiddleButton
      cursorShape: Qt.IBeamCursor
      onClicked: function (mouse) {
        edit.forceActiveFocus()
        edit.cursorPosition = edit.positionAt(mouse.x - edit.x, mouse.y)
        root._paste(true)
      }
    }
  }

  // A number field's two arrows, for a pointer: one step up, one step down (what Up and Down do).
  Column {
    id: steps
    visible: root.numeric
    width: Style.space(18)
    anchors.right: parent.right
    anchors.rightMargin: Border.right(root._borderSpec) + Style.space(2)
    anchors.top: parent.top
    anchors.bottom: parent.bottom
    Repeater {
      model: [1, -1]
      Item {
        id: arrow
        required property int modelData
        width: steps.width
        height: steps.height / 2
        Text {
          anchors.centerIn: parent
          text: arrow.modelData > 0 ? "\u25b4" : "\u25be"
          textFormat: Text.PlainText
          color: arrowArea.containsMouse ? root.foreground : Qt.darker(root.foreground, 1.4)
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
        }
        MouseArea {
          id: arrowArea
          anchors.fill: parent
          hoverEnabled: true
          onClicked: {
            edit.forceActiveFocus()
            root._stepNumber(arrow.modelData)
          }
        }
      }
    }
  }

  // Nothing dropped on the field is taken, and nothing of it is read.
  DropArea {
    anchors.fill: parent
    onEntered: function (drag) { drag.accepted = false }
    onDropped: function (drop) { drop.accepted = false }
  }

  Item {
    id: gate
    Keys.onPressed: function (event) { root._key(event) }
  }

  Item {
    id: bubble
    visible: false
    Keys.forwardTo: root._ancestors
    // Nobody above took it: it still does not go back to the editor.
    Keys.onPressed: function (event) {
      bubble.visible = false
      event.accepted = true
    }
  }

  // The refused paste's line, over the field's own text for four seconds or until the next key: inside the field,
  // so no row below can cover it and no scrolled sheet can cut it off. The text under it is untouched.
  Rectangle {
    visible: root._notice !== ""
    anchors.fill: parent
    radius: Style.cornerRadius
    color: Commons.Color.background
    border.width: 1
    border.color: Commons.Color.urgent
    Text {
      anchors.fill: parent
      anchors.leftMargin: Style.space(6)
      anchors.rightMargin: Style.space(6)
      text: root._notice
      textFormat: Text.PlainText
      color: Commons.Color.foreground
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      elide: Text.ElideRight
      verticalAlignment: Text.AlignVCenter
    }
  }
}
