// The pure half of Helper.qml, the one way this plugin's shell starts a process whose end or output it waits for:
// the table of helpers with their bounds, the command each is wrapped in, what a run's end means, the watchdog's
// plan and the line the viewer reads. No Qt, so node's test runner runs it as it is.
//
// Every bound is here and nowhere else. A deadline is a backstop for a helper that will never end, not a target, and
// two rules set it. It is several times the longest run recorded for its kind: sixteen days of one install's own log
// (2026-10-31 to 11-15, the `cli start`/`cli end` pairs of every command) have 4.9 s for the longest run that never
// leaves this computer (`status`, 126 763 runs) and 74.9 s for the longest that asks a server (`watching`, 4 278
// runs, AniList answering slowly and being asked again). And it is never under what the command itself may take
// when every server is as slow as the command's own timeouts allow, at the largest values the settings accept
// (`WORST` below): a helper that is only slow is the command's to end, with its own words.
var LOCAL_S = 60                 // never leaves this computer: 12 times the longest recorded (4.9 s)
var NET_S = 600                  // asks AniList, TorBox or an indexer: at least this, 8 times the longest recorded
var LOCAL_WARN_S = 15            // when a wait the viewer can see is said to be slow
var NET_WARN_S = 90
// After the deadline's SIGTERM, `timeout` kills the whole process group this much later.
var KILL_S = 2
// A helper that has not started by now never will (Quickshell reports a failed start with no signal of its own).
var START_MS = 5000
// How long after its exit a run's output may still be missing before it is ended without it.
var STREAM_MS = 3000
// How long a cut helper's line stays when that helper does not run again (a sign-in, a show's page): a helper that
// is polled says it again at its next cut, one that is not would otherwise be said for ever.
var LINE_MS = 30000
// Two cuts of one helper for one reason this close together are a poll failing over and over (the status poll runs
// every ten seconds): the first is logged and then every twentieth. Further apart, each cut is logged.
var REPEAT_MS = 15000
// The most the shell reads of one answer. The logs record no output size, so these are not from data: the largest
// answers are lists (a status of an AniList list, a show's episodes, an episode's releases), a few hundred bytes a
// row; 8 MiB is some 15 000 rows, 1 MiB is far over any single answer. A cut answer is broken JSON, so the caps err
// high; what they keep out is an answer with no end.
var LIST_BYTES = 8 * 1024 * 1024
var ANSWER_BYTES = 1024 * 1024
// A sign-in's progress lines on stderr: one short line every few seconds for ten minutes.
var LINES_BYTES = 256 * 1024

// One row per helper. `kind`:
//   "finite"  ends by itself: a deadline (`deadlineS`), then the group is killed.
//   "viewer"  waits for the viewer (a device sign-in is approved in a browser, up to the ten minutes TorBox gives
//             the code): no deadline, it would cut a sign-in the viewer is in the middle of.
//   "play"    starts an episode and may wait for TorBox to download it, hours by design: no deadline, and nothing
//             here may ever end a play.
// The last two are still bounded in what the shell reads from them and watched for a start that never happens; past
// the cap their output is read and dropped, never refused (a closed pipe would end them).
// `read`: "out" (stdout), "both" (stdout, and stderr line by line), "none" (nothing is read).
// `write`: the helper changes something, so one that was cut may or may not have done it.
// `visible`: the viewer is looking at a wait for it, so a slow run is said before it is cut.
function _row(kind, seconds, warn, cap, read, what, write, visible) {
  return { kind: kind, deadlineS: seconds, warnS: warn, capBytes: cap, read: read, what: what, write: write === true,
           visible: visible === true }
}
function _local(cap, what, write, visible) {
  return _row("finite", LOCAL_S, LOCAL_WARN_S, cap, "out", what, write, visible)
}
function _net(cap, what, write, visible) {
  return _row("finite", NET_S, NET_WARN_S, cap, "out", what, write, visible)
}

// ------------------------------------------------------------------------------------------------ the worst case
// The settings' upper bounds (lib/omarchy_anime/core.py:254, 262, 263; a test reads them there and fails when one
// moves): the socket timeout of every request, the time one indexer add-on gets for one call, the subtitle check.
var HTTP_MAX_S = 60
var INDEXER_MAX_S = 300
var SUBCHECK_MAX_S = 120
// One request at its worst: three tries (core.py:1770), each to the socket timeout, with a wait between them of a
// `Retry-After` of at most ten seconds and half a second of jitter (core.py:1349, 1686). Two tries: titles.
var CALL3_S = 3 * HTTP_MAX_S + 21
var CALL2_S = 2 * HTTP_MAX_S + 11
// One AniList request: paced first, by up to a minute when AniList says one request a minute is left
// (anilist.py:818), then the request.
var PACE_S = 61
var ANILIST_S = PACE_S + CALL3_S
// `covers warm --view watching`'s pictures of the shows found by typed words (cli_loose.py `loose_art_warm`): its
// budget (`LOOSE_ART_BUDGET_S`, 8 s, checked before each show and each backdrop) and what one show can run past it:
// the two TVmaze calls' shortest attempt (`TVMAZE_MIN_ATTEMPT_S`, 0.5 s each), the cover's 0.1 s and one backdrop
// step's 0.1 s download and 0.2 s conversion floors: 1.4 s, rounded up.
var LOOSE_ART_S = 8 + 2
// The searches a release list makes for one add-on: an episode pass and a pack pass (cli.py:1498, 1536), each
// add-on call joined for the indexer time (indexers.py:799-801).
var PACK_LISTS = 4               // file lists read one after another, one indexer call each (cli.py:1688-1697)
var LOOSE_ADDONS = 3             // the add-ons a loose list asks, one after another (`WORST["releases-loose"]`)

// What each command that asks a server may take, in seconds, by its own timeouts, tries and passes. Where the code
// puts no bound on a count (queued progress entries, the packs of a release list, AniList's sequel chains, the
// add-ons installed) the count taken is named; past it a cut loses nothing (the next run starts where this ended).
var WORST = {
  // TorBox and Real-Debrid three tries each, Subdl and OpenSubtitles one (cli.py:5936-5940; extsubs.py:2107, 2123).
  "accounts": 2 * CALL3_S + 2 * HTTP_MAX_S,
  "auth": ANILIST_S,                                   // the slowest provider: one AniList request (cli.py:5713)
  "signout": 4,                                        // no request; two lock waits of 2 s (cli.py:5882-5884)
  // Its own budget less its margin, at the budget's upper bound of 120 s (torznab_accounts.py:34-35, 196-202).
  "torznab-add": 115,
  "torznab-check": 115,
  "torznab-remove": 0,                                 // no request (torznab_accounts.py:296-309)
  // No fresh store (cli.py:4133-4146 -> 2390-2808): the id mapping; a prequel walk of three hops (cli.py:1883-1964);
  // titles; the franchise; two search passes of one add-on; the subtitle check (score.py:3892); TorBox's cached
  // check; PACK_LISTS file lists; and, when subtitles are required, the chosen release's tracks and the subtitle
  // database's nine requests (cli.py:2663-2699). One add-on is counted: each more adds two passes.
  "releases": CALL3_S + (4 * ANILIST_S + 3 * CALL3_S) + (PACE_S + CALL2_S) + (PACE_S + HTTP_MAX_S)
    + 2 * INDEXER_MAX_S + (SUBCHECK_MAX_S + 5) + CALL3_S + PACK_LISTS * INDEXER_MAX_S
    + (INDEXER_MAX_S + 2 + 9 * HTTP_MAX_S + 8),
  // At the watched moment (cli.py:6652-6775): the show read, then the list read, the write and its read-back
  // (anilist.py:1274, 1298, 1306), and 111 s of player and thumbnail waits (mpv.py:173, 199; thumbs.py:75, 350, 462).
  "tick": 4 * ANILIST_S + 111,
  // Three AniList requests an entry (anilist.py:1341-1352), entries unbounded: two are counted.
  "flush": 2 * 3 * ANILIST_S,
  "watching": ANILIST_S,                               // one request, not paged (anilist.py:967-984)
  "refresh": ANILIST_S,
  "lists": ANILIST_S,
  "media": ANILIST_S,                                  // anilist.py:1215-1217
  "top": 2 * ANILIST_S,                                // once more without a rejected token (anilist.py:842-858)
  "search": 2 * ANILIST_S,                             // anilist.py:1177-1180
  // Top 100, then its sequels 25 at a time down to eight deep (anilist.py:1113-1162): 32 requests when each show
  // has one unread sequel; the code itself sets no number.
  "airing": 33 * ANILIST_S,
  "start": 2 * ANILIST_S,                              // the write and its read-back (cli.py:5194-5197)
  "set-watching": 2 * ANILIST_S,
  // The show, the id mapping, then thumbnails and show art by their own budgets (cli.py:6043-6065; thumbs.py:350-489).
  "episodes": ANILIST_S + CALL3_S + 23 + 42,
  // Its own budget is a wall-clock bound on the downloads (covers.py:196-222), after the view's list is read:
  // Airing's at the worst (cli.py:5254-5287).
  "covers": 33 * ANILIST_S + 8,
  // Continue Watching's list, then twenty seconds of covers, then the pictures of the shows found by typed words.
  "covers-warm": ANILIST_S + 20 + LOOSE_ART_S,
  // `releases` for a loose id (cli_loose.py, `releases_loose`) runs in the `releases` helper, whose deadline is the
  // episode search's above: the add-ons' text search, one call each at the indexer time (cli.py:4369-4385; three
  // counted, two add-ons and the built-in Torznab one; each more adds 300 s), and TorBox's cache check, one request
  // per 90 hashes (providers.py:949), two counted. No ani.zip, AniList or subtitle request on this path.
  "releases-loose": LOOSE_ADDONS * INDEXER_MAX_S + 2 * CALL3_S
}

// A deadline over a worst case: a quarter more, to the next whole minute, and never under NET_S.
function above(worst) {
  return Math.max(NET_S, Math.ceil(worst * 1.25 / 60) * 60)
}

var HELPERS = {
  // Service.qml
  "accounts": _net(ANSWER_BYTES, "Reading the accounts", false, true),
  "auth": _net(ANSWER_BYTES, "Checking the sign-in", true, true),
  "device-copy": _row("finite", LOCAL_S, LOCAL_WARN_S, 0, "none", "Copying the sign-in code", false, false),
  "device": _row("viewer", 0, 0, ANSWER_BYTES, "both", "The TorBox sign-in", true, false),
  "signout": _net(ANSWER_BYTES, "Signing out", true, false),
  "torznab-find": _local(ANSWER_BYTES, "Looking for an indexer on this computer", false, false),
  "torznab-add": _net(ANSWER_BYTES, "Adding the server", true, true),
  "torznab-check": _net(ANSWER_BYTES, "Checking the server", false, true),
  "torznab-remove": _net(ANSWER_BYTES, "Removing the server", true, true),
  "agent-prompts": _local(ANSWER_BYTES, "Reading the setup prompt", false, true),
  "refused-picker": _local(ANSWER_BYTES, "Reading the player's state", false, false),
  "status": _local(ANSWER_BYTES, "Reading the player's state", false, false),
  "releases": _net(LIST_BYTES, "Searching for releases", false, true),
  // Browse.qml's Search row: the id of the viewer's words, made or read in one local file (`loose`), no request.
  "loose": _local(ANSWER_BYTES, "Keeping the search", true, true),
  // Continue Watching's "Take off this list" on a show found by name (`loose --off`): one local file, no request.
  "loose-off": _local(ANSWER_BYTES, "Taking it off the list", true, true),
  "later-play": _row("play", 0, 0, ANSWER_BYTES, "out", "The play", false, false),
  "later": _local(ANSWER_BYTES, "Saving the reminder", true, true),
  "play": _row("play", 0, 0, ANSWER_BYTES, "out", "The play", false, false),
  "tick": _net(ANSWER_BYTES, "Saving your progress", true, false),
  "flush": _net(ANSWER_BYTES, "Sending your saved progress", true, false),
  "watching": _net(LIST_BYTES, "Reading Continue Watching", false, false),
  // Browse.qml
  "covers": _net(ANSWER_BYTES, "Fetching covers", false, false),
  "start": _net(ANSWER_BYTES, "Adding the show to Watching", true, true),
  "media": _net(LIST_BYTES, "Reading the show", false, true),
  "episodes": _net(LIST_BYTES, "Reading the episodes", false, false),
  "pin": _local(ANSWER_BYTES, "Reading the pinned release", false, false),
  "pin-forget": _local(ANSWER_BYTES, "Forgetting the pinned release", true, false),
  "set-watching": _net(ANSWER_BYTES, "Setting the show as watching", true, true),
  "refresh": _net(LIST_BYTES, "Refreshing Continue Watching", false, false),
  "lists": _net(LIST_BYTES, "Reading your list", false, true),
  "top": _net(LIST_BYTES, "Reading Top", false, true),
  "airing": _net(LIST_BYTES, "Reading Airing", false, true),
  "search": _net(LIST_BYTES, "Searching AniList", false, true)
}

// Every row that asks a server gets its deadline from its worst case.
for (var _name in HELPERS) {
  if (HELPERS[_name].kind === "finite" && HELPERS[_name].deadlineS === NET_S && WORST[_name] !== undefined)
    HELPERS[_name].deadlineS = above(WORST[_name])
}

// The detached launches that are helpers (nothing is read from them and no end is waited for): a deadline in the
// launched command is their whole bound. The others are not here: a play, a choice and a player command are left
// exactly as they were (a play's lifetime is never this file's), and `xdg-open` and the agent's terminal are the
// viewer's own programs.
var DETACHED = {
  "log-event": LOCAL_S,          // one log line: 288 ms at its longest in 588 runs
  "later-dismiss": LOCAL_S,      // marks one entry in a file
  "covers-warm": above(WORST["covers-warm"]),   // downloads covers: 8.0 s at its longest in 84 runs
  "clipboard": LOCAL_S,          // wl-copy: it answers at once; the server it leaves behind is not waited for
  "group-kill": LOCAL_S          // Helper.qml's own `kill` of a helper's group: one system call
}

function spec(name) {
  return Object.prototype.hasOwnProperty.call(HELPERS, String(name)) ? HELPERS[String(name)] : null
}

// ServiceLogic.js `isList`, word for word (a node test holds the three copies equal): an array, or the sequence an
// array becomes when it crosses a QML boundary on Qt 6.12. A string, or an object that merely has a `length`, is not.
function isList(value) {
  return Array.isArray(value) || value instanceof Array
}

function _list(value) {
  var out = []
  if (!isList(value)) return out
  for (var i = 0; i < value.length; i++) out.push(String(value[i]))
  return out
}

// The reader one stream goes through, as a process substitution: `head -c` one more than the cap (so an answer of
// exactly the cap and a longer one can be told apart), the cut made before the shell reads a byte. `stdbuf` makes it
// pass on what it reads at once (`-o0`) or line by line (`-oL`): plain `head` holds its output until 4 KiB or the
// end (measured: the first line arrived with the last), and what it held would be lost when it is stopped. For a
// helper that is not "finite", what comes after the cap is read and dropped (`cat >/dev/null`), so a play or a
// sign-in is never ended by a closed pipe.
function _reader(row, flag, bytes, to) {
  var head = "stdbuf " + flag + " head -c " + (bytes + 1)
  return row.kind === "finite" ? ">(exec " + head + to + ")" : ">({ " + head + "; exec cat >/dev/null; }" + to + ")"
}

// The shell line a helper's command runs in; the command itself follows as "$@", never as text. Every number in it
// is a whole number from the table.
//   `trap : TERM`      the shell outlives the deadline's SIGTERM, so `timeout` still has a child to wait for and
//                      kills, KILL_S later, whatever ignored the first signal.
//   `exec 3> >(…)`     the reader, started first; the command then writes to it (`>&3`) and is what the shell line
//                      waits for, so the helper ends when the command does and with the command's own exit code. A
//                      pipeline would end only when everything holding the pipe had gone: a program the command
//                      left behind with its output still open would keep the helper "running" (measured: 10 s, to
//                      the deadline, for an answer given at once).
//   `(sleep N; kill)`  the reader is waited for, so nothing the command wrote is lost, but only N seconds: it is
//                      stopped then, with whatever it started.
function script(row) {
  if (row.read === "none") return 'trap : TERM; "$@" >/dev/null 2>&1'
  var both = row.read === "both"
  var kids = row.kind === "finite" ? "" : both ? 'pkill -P "$o"; pkill -P "$e"; ' : 'pkill -P "$o"; '
  var pids = both ? '"$o" "$e"' : '"$o"'
  return "trap : TERM; exec 3> " + _reader(row, "-o0", row.capBytes, "") + "; o=$!; "
    + (both ? "exec 4> " + _reader(row, "-oL", LINES_BYTES, " >&2 3>&-") + "; e=$!; " : "")
    + '"$@" >&3 ' + (both ? "2>&4 3>&- 4>&-" : "2>/dev/null 3>&-") + "; c=$?; exec 3>&-" + (both ? " 4>&-" : "") + "; "
    + "(sleep " + KILL_S + "; " + kids + "kill " + pids + ") >/dev/null 2>&1 & k=$!; "
    + "wait " + pids + ' 2>/dev/null; kill "$k" 2>/dev/null; exit "$c"'
}

// The argv a helper runs as: `timeout` (no `--foreground`) puts the shell line and everything it starts in a
// process group of their own, ends the whole group at the deadline and kills it KILL_S later; a duration of 0 is no
// deadline (coreutils: "a duration of 0 disables the associated timeout"), and `timeout` is then there only to hand
// a stop on to the group. [] for a name that is not in the table or a command with nothing in it: nothing unbounded
// is ever started.
function argv(name, command) {
  var row = spec(name)
  var words = _list(command)
  if (!row || words.length === 0) return []
  return ["timeout", "-k", String(KILL_S), String(row.deadlineS), "bash", "-c", script(row), "omaanime-" + String(name)]
    .concat(words)
}

// A detached helper's launch with its deadline in front: `launch` is an argv or `{command, environment}`
// (ServiceLogic.js `cliLaunch`). null for a name that is not in DETACHED.
function detached(name, launch) {
  if (!Object.prototype.hasOwnProperty.call(DETACHED, String(name))) return null
  var plain = isList(launch)
  var words = _list(plain ? launch : launch ? launch.command : null)
  if (words.length === 0) return null
  var out = { command: ["timeout", "-k", String(KILL_S), String(DETACHED[String(name)])].concat(words) }
  if (!plain && launch.environment) out.environment = launch.environment
  return out
}

// The trace a command carries (`--trace <id>`), for the log line; "" when it has none.
function traceOf(command) {
  var words = _list(command)
  var at = words.indexOf("--trace")
  return at >= 0 && at + 1 < words.length ? words[at + 1] : ""
}

// ------------------------------------------------------------------------------------------------ one run
// A run's state. `gen` is the helper's count of runs and never goes back: whatever a process reports is taken only
// while its own number is the one in flight (`current`), so a late exit or late output is never a newer run's.
function begin(gen, now, row) {
  return { gen: gen, t0: now, started: false, exited: false, streamed: !row || row.read === "none", code: null,
           status: null, exitedAt: 0, stopAt: 0, stopBy: "", warned: false }
}

function current(run, gen) {
  return !!run && typeof gen === "number" && run.gen === gen
}

// How the wrapped command ended, as Quickshell reported a bare one: a death by signal comes back from the shell
// line as 128 + the signal with a normal status, and is given here as the signal with status 1 (a stop was 15/1).
function exitOf(code, status) {
  var c = Number(code), s = Number(status)
  if (s === 0 && c > 128 && c <= 128 + 64) return { code: c - 128, status: 1, signal: c - 128 }
  return { code: c, status: s, signal: s !== 0 ? c : 0 }
}

// How many bytes `text` is in UTF-8, counted exactly up to `limit` (the log's `bytes` is this number) and no
// further: a text longer than the limit in characters is over it uncounted, and the count stops once past it.
function utf8Bytes(text, limit) {
  var s = String(text)
  var max = limit === undefined ? Infinity : limit
  if (s.length > max) return s.length
  var n = 0
  for (var i = 0; i < s.length && n <= max; i++) {
    var c = s.charCodeAt(i)
    if (c < 0x80) n += 1
    else if (c < 0x800) n += 2
    else if (c >= 0xd800 && c < 0xdc00 && i + 1 < s.length) { n += 4; i++ }
    else n += 3
  }
  return n
}

// What the watchdog does now. -> { act, inMs }: "wait" (look again in inMs; 0 for never), "no-start" (it never
// started: end the run), "stop" (past the deadline and the kill with no exit reported: stop it), "abandon" (stopped
// and still no exit: kill its group, let go of it, end the run), "no-stream" (it exited and its output never
// ended: end the run without it).
function look(row, run, now) {
  if (!run) return { act: "wait", inMs: 0 }
  if (run.exited) {
    if (run.streamed) return { act: "wait", inMs: 0 }
    var since = now - run.exitedAt
    return since >= STREAM_MS ? { act: "no-stream", inMs: 0 } : { act: "wait", inMs: STREAM_MS - since }
  }
  var elapsed = now - run.t0
  if (!run.started)
    return elapsed >= START_MS ? { act: "no-start", inMs: 0 } : { act: "wait", inMs: START_MS - elapsed }
  var grace = (KILL_S + 1) * 1000
  if (run.stopAt > 0) {
    var stopped = now - run.stopAt
    return stopped >= grace ? { act: "abandon", inMs: 0 } : { act: "wait", inMs: grace - stopped }
  }
  if (!row || row.deadlineS <= 0) return { act: "wait", inMs: 0 }
  var hard = row.deadlineS * 1000 + grace
  return elapsed >= hard ? { act: "stop", inMs: 0 } : { act: "wait", inMs: hard - elapsed }
}

// When a visible wait is said to be slow, in ms from its start; 0 for never.
function warnAfterMs(row) {
  var said = row && row.visible && row.kind === "finite" && row.warnS > 0 && row.warnS < row.deadlineS
  return said ? row.warnS * 1000 : 0
}

// A length of time in the viewer's words: seconds up to two minutes, whole minutes after.
function span(seconds) {
  var s = Math.round(Number(seconds) || 0)
  if (s < 120) return s + (s === 1 ? " second" : " seconds")
  return Math.round(s / 60) + " minutes"
}

// What went wrong, in a few words, for a caller that has a sentence of its own to put it in.
function cause(reason) {
  switch (reason) {
  case "deadline": return "it took too long and was stopped"
  case "cap": return "its answer was far longer than it should be"
  case "missing": return "the plugin's command was not found"
  case "no-start": return "a tool the plugin needs is missing from this system"
  case "no-exit": return "it did not end"
  case "no-stream": return "it ended without an answer"
  }
  return "it failed"
}

// The line the viewer reads: what was being done, what happened, what to do. No unit a viewer has to look up, no
// command name, no trace id (those are the log's). A cut helper that writes has an unknown outcome, and the line
// says so.
function line(row, reason, seconds) {
  var what = row ? row.what : "A helper"
  var unsure = row && row.write ? " It may or may not have gone through." : ""
  switch (reason) {
  case "slow":
    return what + " is taking long (" + span(seconds) + " so far). It will be stopped after " + span(row.deadlineS)
      + "."
  case "deadline": return what + " took over " + span(row.deadlineS) + " and was stopped." + unsure + " Try again."
  case "cap": return what + " gave a far longer answer than it should, so the answer was not used." + unsure
  case "missing":
    return what + " could not start: the plugin's command was not found. Update or reinstall the plugin."
  case "no-start":
    return what + " could not start: a tool the plugin needs is missing from this system. The plugin's setup page"
      + " lists them."
  case "no-exit": return what + " did not end and was given up on." + unsure + " Try again."
  case "no-stream": return what + " ended without an answer. Try again."
  }
  return ""
}

// What a finished run is. `run` as above with `gaveUp` ("" or the watchdog's act that ended it); `text` its output.
// -> { ok, reason, code, status, bytes, tookMs, line }
//   ok: the command ran and ended by itself or by its caller's stop, and its output is whole: `text` is the
//       answer and `code`/`status` are the command's own (a non-zero exit is still the command's answer).
//   not ok: reason "no-start" | "missing" | "deadline" | "cap" | "no-exit" | "no-stream"; `code` is never 0.
// The size is looked at before the exit code (a cut pipe changes the code), as BoundedField's `pasteOutcome` does.
function outcome(row, run, text, now) {
  var took = Math.max(0, now - run.t0)
  var cap = row ? row.capBytes : 0
  var bytes = row && row.read === "none" ? 0 : utf8Bytes(text, cap)
  var exit = run.exited ? exitOf(run.code, run.status) : { code: -1, status: 1, signal: 0 }
  function out(ok, reason, code, status) {
    return { ok: ok, reason: reason, code: code, status: status, bytes: bytes, tookMs: took,
             line: ok ? "" : line(row, reason, took / 1000) }
  }
  if (!run.started && !run.exited) return out(false, "no-start", -1, 1)
  if (run.gaveUp === "abandon" || !run.exited) return out(false, "no-exit", -1, 1)
  if (row && row.read !== "none" && bytes > cap) return out(false, "cap", exit.code === 0 ? -1 : exit.code, exit.status)
  if (run.gaveUp === "no-stream") return out(false, "no-stream", exit.code === 0 ? -1 : exit.code, exit.status)
  // 126, 127: the shell line could not run the command. `timeout` gives the same two when it cannot run `bash`.
  if (run.code === 126 || run.code === 127) return out(false, "missing", run.code, 0)
  // The caller's own stop is not a failure, whatever it took to end the group.
  if (run.stopBy === "caller") return out(true, "stopped", exit.code, exit.status)
  // 124: `timeout` ended it at the deadline. Signal 9 past the deadline: its kill KILL_S later took the group,
  // itself too (Quickshell then reports 9 with status 1; measured on a helper that ignores SIGTERM).
  var past = row && row.deadlineS > 0 && took >= row.deadlineS * 1000
  if (row && row.deadlineS > 0 && (run.code === 124 || (exit.signal === 9 && past) || run.stopBy === "watchdog"))
    return out(false, "deadline", run.code === 0 ? -1 : run.code, 0)
  return out(true, "exit", exit.code, exit.status)
}

// ------------------------------------------------------------------------------------------------ the book
// What the Service keeps of its helpers: the line each one that is slow or failed shows until it next ends well or
// the line's time is up (`until`: LINE_MS after a cut, the deadline after a slow line), what was last logged for it
// (a helper failing every ten seconds logs its first failure and every twentieth after), and the longest and
// largest good run of each (logged when a run passes the last logged mark by half: the log had no sizes before).
function book() { return { lines: {}, until: {}, last: {}, max: {} } }

function _copy(prev) {
  var b = book()
  var k
  for (k in prev.lines) b.lines[k] = prev.lines[k]
  for (k in prev.until) b.until[k] = prev.until[k]
  for (k in prev.last) b.last[k] = prev.last[k]
  for (k in prev.max) b.max[k] = prev.max[k]
  return b
}

// The book without the lines whose time is up; the same book when none is.
function prune(prev, now) {
  var gone = []
  for (var name in prev.lines) if (!(prev.until[name] > now)) gone.push(name)
  if (gone.length === 0) return prev
  var b = _copy(prev)
  for (var i = 0; i < gone.length; i++) {
    delete b.lines[gone[i]]
    delete b.until[gone[i]]
  }
  return b
}

function hasLines(b) {
  for (var name in (b ? b.lines : {})) return true
  return false
}

// One report from a helper, at `now` (ms). -> { book, log } with log null or { stage, level, data }.
// `r`: { name, event: "end" | "slow" | "late" | "busy", ok, reason, code, bytes, tookMs, line, trace, gen }
function note(prev, r, now) {
  var b = _copy(prev)
  var at = Number(now) || 0
  var name = String(r.name)
  var data = { helper: name, outcome: r.ok ? "PASS" : "FAIL", reason: String(r.reason || r.event),
               tookMs: r.tookMs || 0, bytes: r.bytes || 0, code: r.code === undefined ? null : r.code }
  if (r.event === "slow") {
    var row = spec(name)
    b.lines[name] = r.line
    // Until the deadline has had its say (the cut's own line replaces this one then).
    b.until[name] = at + Math.max(LINE_MS, row ? (row.deadlineS + KILL_S) * 1000 - data.tookMs : 0)
    return { book: b, log: { stage: "ui.helper.slow", level: "warn", data: data } }
  }
  if (r.event === "late") {
    // Which run it was and which is in flight now; `tookMs` is how long after its own start the late run reported.
    data.lateRun = r.late === undefined ? null : r.late
    data.run = r.gen === undefined ? null : r.gen
  }
  if (r.event === "late" || r.event === "busy")
    return { book: b, log: { stage: "ui.helper." + r.event, level: "warn", data: data } }
  if (!r.ok) {
    b.lines[name] = r.line
    b.until[name] = at + LINE_MS
    var was = b.last[name]
    var count = was && was.reason === r.reason && at - was.at < REPEAT_MS ? was.count + 1 : 1
    b.last[name] = { reason: r.reason, count: count, at: at }
    if (count !== 1 && count % 20 !== 0) return { book: b, log: null }
    data.count = count
    return { book: b, log: { stage: "ui.helper.cut", level: "warn", data: data } }
  }
  delete b.lines[name]
  delete b.until[name]
  var recovered = b.last[name]
  delete b.last[name]
  var top = b.max[name] || { ms: 0, bytes: 0 }
  var grew = data.tookMs > top.ms * 1.5 || data.bytes > top.bytes * 1.5
  if (grew) b.max[name] = { ms: Math.max(top.ms, data.tookMs), bytes: Math.max(top.bytes, data.bytes) }
  if (recovered) {
    data.after = recovered.reason
    data.failures = recovered.count
    return { book: b, log: { stage: "ui.helper.recovered", level: "info", data: data } }
  }
  return { book: b, log: grew ? { stage: "ui.helper.max", level: "info", data: data } : null }
}

// The one line the popout and the overlay draw for the helpers: the first in the table's order.
function notice(b) {
  for (var name in HELPERS) if (b && b.lines && b.lines[name]) return b.lines[name]
  return ""
}
