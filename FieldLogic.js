// The pure half of BoundedField.qml: the clipboard reader's bounds and argv, what a read becomes, what a typed or
// committed character may do, and the password field's hidden value. No Qt, so node's test runner runs it as it is.

// The most bytes one paste may carry. The longest real value a field of this plugin takes is an AniList token, a
// signed JWT of about 1.1 kB; a Torznab feed URL, an API key, a search and a list entry are far shorter. 4096 leaves
// that token more than three times its size and is still a size the shell holds without noticing.
var CAP_BYTES = 4096
// The reader's whole life, in seconds: `timeout` signals its process group at DEADLINE_S and kills it KILL_S later.
var DEADLINE_S = 2
var KILL_S = 1
// How long the field waits for a reader that never started or never reported its exit, in milliseconds: past the
// deadline and the kill, so a reader `timeout` is still stopping is not taken for a lost one.
var WATCHDOG_MS = (DEADLINE_S + KILL_S + 1) * 1000
// What a password field shows for each character, and the one character it therefore cannot take.
var MASK = String.fromCharCode(0x25cf)

// The reader's argv, every word of it fixed: nothing from the field or the clipboard, and the numbers written out
// (a test holds them to CAP_BYTES, DEADLINE_S and KILL_S). One more byte than the cap is read,
// so a copy of exactly the cap and a longer one can be told apart. `timeout` (no `--foreground`) runs the pipeline in
// its own process group and signals the whole group, so `wl-paste` and `head` die with it.
// `trap : TERM`: the shell outlives the deadline's SIGTERM (its children keep the default and die of it), so
// `timeout` still has a child to wait for and, a second later, kills whatever ignored the first signal.
function readerArgv() {
  return ["timeout", "-k", "1", "2", "bash", "-c",
          "trap : TERM; set -o pipefail; wl-paste --no-newline --type text | head -c 4097"]
}

// The same for the primary selection (a middle click).
function primaryReaderArgv() {
  return ["timeout", "-k", "1", "2", "bash", "-c",
          "trap : TERM; set -o pipefail; wl-paste --no-newline --type text --primary | head -c 4097"]
}

// How many bytes `text` is in UTF-8 (the cap is in bytes, the reader's output arrives decoded).
function utf8Bytes(text) {
  var s = String(text)
  var n = 0
  for (var i = 0; i < s.length; i++) {
    var c = s.charCodeAt(i)
    if (c < 0x80) n += 1
    else if (c < 0x800) n += 2
    else if (c >= 0xd800 && c < 0xdc00 && i + 1 < s.length) { n += 4; i++ }
    else n += 3
  }
  return n
}

// Built from a string, with every character escaped: a raw line separator ends a regular expression literal.
var _CONTROL_CLASS = "[\\u0000-\\u001f\\u007f-\\u009f\\u2028\\u2029]"
var _CONTROL = new RegExp(_CONTROL_CLASS)
var _CONTROLS = new RegExp(_CONTROL_CLASS, "g")

// A copy as one line: every control character (a newline, a tab) becomes a space, the ends are trimmed.
function cleanPaste(text) {
  return String(text).replace(_CONTROLS, " ").replace(/^ +| +$/g, "")
}

function hasControl(text) { return _CONTROL.test(String(text)) }

// Whether a result may still be used: only while nothing happened to its field since the read began. `rev` counts
// every edit, cursor or selection move, focus change, closed panel and newer paste, and never goes back, so text
// edited and restored is still a newer revision.
function pasteCurrent(pending, state) {
  return !!pending && !!state && pending.rev === state.rev && state.live === true && state.focused === true
}

// What a finished read becomes. `o`: code (the reader's exit status, null when it never reported one), text (its
// output), current (pasteCurrent), room (characters the field can still take, the selection counted as free),
// numeric/password (the field's kind), accepts (numeric only: whether the field's text with this in it is a number).
// -> { result: "PASS"|"FAIL"|"DROP", reason, bytes, text, line }; `line` is what the viewer reads inside the field
// (what went wrong first: a narrow field cuts the end off), "" for none.
function pasteOutcome(o) {
  var raw = String(o.text === undefined || o.text === null ? "" : o.text)
  var bytes = utf8Bytes(raw)
  function out(result, reason, line, text) {
    return { result: result, reason: reason, bytes: bytes, text: text === undefined ? "" : text, line: line || "" }
  }
  if (!o.current) return out("DROP", "stale")
  var unread = "Clipboard unreadable: not pasted"
  if (bytes > CAP_BYTES)
    return out("FAIL", "too-long", "Over " + CAP_BYTES + " bytes: not pasted")
  if (o.code === null || o.code === undefined) return out("FAIL", "no-exit", unread)
  // 124: `timeout` ended it at the deadline. 137 or 9: its kill a second later took the whole group, itself too.
  if (o.code === 124 || o.code === 137 || o.code === 9)
    return out("FAIL", "timeout", "Clipboard timed out: not pasted")
  // `wl-paste` exits 1 with nothing to say when the clipboard holds no text: not worth a line.
  if (o.code !== 0) return out("FAIL", "exit-" + o.code, o.code === 1 && bytes === 0 ? "" : unread)
  if (raw.indexOf(String.fromCharCode(0xfffd)) >= 0)
    return out("FAIL", "not-text", "Not text: not pasted")
  var text
  if (o.password) {
    // A secret is never altered: it goes in as it was copied, less one line end at its very end, or not at all.
    text = raw.replace(/\r?\n$/, "")
    if (hasControl(text)) return out("FAIL", "secret-control", "Has a line break or control character: not pasted")
    if (text.indexOf(MASK) >= 0) return out("FAIL", "secret-mask", "Has the mask character: not pasted")
  } else {
    text = cleanPaste(raw)
  }
  if (text === "") return out("FAIL", "empty")
  if (o.numeric && o.accepts !== true) return out("FAIL", "not-a-number", "Not a number")
  if (text.length > o.room) return out("FAIL", "no-room", "Too long for this field: not pasted")
  return out("PASS", "inserted", "", text)
}

// Whether typing `typed` over a selection of `selected` characters keeps a field of `length` within `max`.
function typedFits(length, selected, typed, max) {
  return length - selected + String(typed).length <= max
}

// The [start, end) ranges to take out of a field's text after something other than a key put it there (an input
// method's commit, a caller): every control character, last one first so removing them in order never moves one
// still to come; and when there is none, whatever is past `max`, cut back from the cursor (what was just put in).
function strayRanges(text, cursor, max) {
  var s = String(text)
  var ranges = []
  for (var i = s.length - 1; i >= 0; i--) if (_CONTROL.test(s[i])) ranges.push([i, i + 1])
  if (ranges.length === 0 && s.length > max) {
    var over = s.length - max
    var end = Math.max(over, Math.min(cursor, s.length))
    ranges.push([end - over, end])
  }
  return ranges
}

// A password field's text is only ever MASK characters; the value itself stays here. After an edit the text is
// MASK*a + typed + MASK*b, so the typed run is everything from the first to the last other character, and what the
// edit took out lies between the two kept runs. A plain deletion leaves only MASKs, and then the cursor says where:
// it sits where the deleted run began. -> { secret, cursor }, or null when the text cannot be an edit of `secret`
// (the caller then empties the field, the one safe answer).
function maskEdit(secret, shown, cursor) {
  var old = String(secret)
  var t = String(shown)
  var first = -1
  var last = -1
  for (var i = 0; i < t.length; i++) if (t[i] !== MASK) { if (first < 0) first = i; last = i }
  if (first < 0) {
    if (t.length > old.length) return null
    var gone = old.length - t.length
    if (gone === 0) return { secret: old, cursor: Math.min(cursor, old.length) }
    if (cursor < 0 || cursor > t.length) return null
    return { secret: old.slice(0, cursor) + old.slice(cursor + gone), cursor: cursor }
  }
  var typed = t.slice(first, last + 1)
  if (typed.indexOf(MASK) >= 0 || hasControl(typed)) return null
  var after = t.length - last - 1
  if (first + after > old.length) return null
  return { secret: old.slice(0, first) + typed + old.slice(old.length - after), cursor: last + 1 }
}

function masked(secret) {
  var out = ""
  for (var i = String(secret).length; i > 0; i--) out += MASK
  return out
}

// A number field's text while it is being typed: digits, with a leading minus only when the range goes below zero.
function numberTyping(text, from) {
  return (from < 0 ? /^-?[0-9]*$/ : /^[0-9]*$/).test(String(text)) && String(text).length <= 12
}

// What a number field's text commits to: the number clamped into [from, to], or `fallback` when it is none.
function numberCommit(text, from, to, fallback) {
  var s = String(text)
  if (!/^-?[0-9]+$/.test(s)) return fallback
  return Math.min(to, Math.max(from, parseInt(s, 10)))
}

// One step up (direction 1) or down (-1) from what the field shows, inside the range.
function numberStep(text, direction, step, from, to, fallback) {
  var base = numberCommit(text, from, to, fallback)
  return Math.min(to, Math.max(from, base + (direction < 0 ? -1 : 1) * Math.max(1, step)))
}
