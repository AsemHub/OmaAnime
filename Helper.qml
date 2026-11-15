// The plugin's one way to start a process whose end or output the shell waits for: every `Process` of the plugin is
// the one in this file, and a test fails when another QML file has one (BoundedField's clipboard reader, bounded in
// its own way, is the one exception).
//
// What Quickshell 0.3.2 (revision 2b4501a, `src/io/process.cpp`, `datastream.cpp`) does, each read in the source
// and seen in a separate Quickshell:
//   - a start that fails (`:290-299`) emits `runningChanged` and nothing else: no `started`, no `exited`, no end of
//     stream. A handler that waits for `exited` waits for ever.
//   - `running = false` (`:45-49`) and `signal()` (`:313-316`) reach the started process alone, and a `Process` that
//     is destroyed kills that one process (`:31-39`): never what it started in turn.
//   - a run that ends gives the end of its streams, then `exited`, then `runningChanged` (`:274-288`).
//   - `StdioCollector` keeps everything it is given until the stream ends and `SplitParser` keeps a line until its
//     end (`datastream.cpp:43-131`): neither has a limit, so the limit is made before the shell reads.
//
// So a helper runs as `timeout -k 2 <deadline> bash -c '<the command, read through head -c>' <name> <command…>`
// (HelperLogic.js `argv`): one process group, ended whole at the deadline and killed two seconds later, its output
// cut at the cap by the producer's side of the pipe. A watchdog ends a run that never starts or never reports its
// exit. Each run is a `Process` of its own carrying the run's number, so what an older one still reports is told
// apart and dropped. A run that is let go of while it lives (the watchdog gave up, the shell reloaded) has its group
// killed by number, since destroying the `Process` reaches `timeout` alone.
//
// A caller uses it as it used a Process: `running = true` starts a run, `running = false` stops it, and
// `onStreamFinished` reads `this.text`. What it gets, once per run, in this order:
//   streamFinished(), exited(code, status)   the command ran and ended (by itself or by its caller's stop); `text`
//                                            is its output, a non-zero code is the command's own answer, and a
//                                            death by signal comes as the signal with status 1, as a bare Process
//                                            gave it.
//   failed(why), exited(code, status)        it never started, was cut at its deadline or its cap, or never
//                                            reported its exit: no text, `code` never 0, `why.line` the words for
//                                            the viewer (HelperLogic.js `outcome`).
// `running` reads true from the start until those have been handed over: never two runs of one helper.
import QtQuick
import Quickshell
import Quickshell.Io
import "HelperLogic.js" as Bound

Item {
  id: helper
  visible: false
  width: 0
  height: 0

  // Which row of HelperLogic.js `HELPERS` this is: its deadline, its cap, what is read, its words.
  property string name: ""
  // The command and its private words (ServiceLogic.js `cliOn` sets both), as on a Process.
  property var command: []
  property var environment: ({})
  // Written to the command's stdin once it has started, then dropped: a token, an address, a code. Never argv.
  property string secret: ""
  // function(report): the Service's `helperReport` (the log line, the viewer's line, the recorded maxima).
  property var sink: null

  // As a Process's: set true to start and false to stop; it reads true until the run's end has been handed over
  // (a stop leaves it true until then, a start while it is true does nothing).
  property bool running: false
  // The run's output, while `streamFinished` and `exited` are handled; "" before and after.
  property string text: ""

  signal streamFinished()
  signal exited(int code, int status)
  signal failed(var why)
  // One line of the command's stderr, for a helper whose row reads "both".
  signal errLine(string line)

  property var _run: null
  property var _proc: null
  property int _gen: 0
  property string _text: ""
  property string _trace: ""
  // True while the helper itself sets `running`.
  property bool _own: false
  // When each of the last few runs began and under which trace, by its number: what a late report is logged with.
  property var _past: ({})

  onRunningChanged: {
    if (helper._own) return
    if (helper.running) {
      helper._start()
      return
    }
    if (helper._run === null) return
    helper._stop()
    helper._own = true
    helper.running = true         // still running, as a Process says until its exit
    helper._own = false
  }

  function _start() {
    var row = Bound.spec(helper.name)
    var words = Bound.argv(helper.name, helper.command)
    if (helper._run !== null) {
      // The run before this one has not been handed over yet; its end must never be read as this one's.
      helper._report({ event: "busy", ok: false, reason: "busy", tookMs: Date.now() - helper._run.t0 })
      return
    }
    helper._gen++
    helper._text = ""
    helper._trace = Bound.traceOf(helper.command)
    helper._run = Bound.begin(helper._gen, Date.now(), row)
    var past = ({})
    for (var g in helper._past) if (Number(g) > helper._gen - 4) past[g] = helper._past[g]
    past[helper._gen] = { t0: helper._run.t0, trace: helper._trace }
    helper._past = past
    if (!row || words.length === 0) {
      // Not in the table, or nothing to run: nothing unbounded is started, and the caller still gets its end.
      Qt.callLater(helper._end, helper._gen, "")
      return
    }
    helper._proc = runner.createObject(helper, { gen: helper._gen, command: words, environment: helper.environment,
                                                 feed: helper.secret, reads: row.read })
    helper.secret = ""
    helper._proc.running = true
    helper._watch()
    var warn = Bound.warnAfterMs(row)
    if (warn > 0) {
      slow.interval = warn
      slow.restart()
    }
  }

  // Ends the run in flight: SIGTERM to `timeout`, which hands it to the whole group and kills the group two seconds
  // later. Its end is handed over as a run that ended; the watchdog lets go of one that does not end even then.
  function _stop() {
    if (helper._run === null || helper._proc === null) return
    if (helper._run.stopAt === 0) {
      helper._run.stopAt = Date.now()
      helper._run.stopBy = "caller"
    }
    helper._proc.running = false
    helper._watch()
  }

  function _report(r) {
    if (typeof helper.sink !== "function") return
    r.name = helper.name
    if (r.trace === undefined) r.trace = helper._trace
    r.gen = helper._gen
    helper.sink(r)
  }

  function _watch() {
    var plan = Bound.look(Bound.spec(helper.name), helper._run, Date.now())
    if (plan.act === "wait") {
      if (plan.inMs > 0) {
        watchdog.interval = Math.max(1, plan.inMs)
        watchdog.restart()
      } else {
        watchdog.stop()
      }
      return
    }
    if (plan.act === "stop") {
      helper._run.stopAt = Date.now()
      helper._run.stopBy = "watchdog"
      if (helper._proc !== null) helper._proc.running = false
      helper._watch()
      return
    }
    // A start the shell was too busy to hear of (its own loop stood still past the five seconds): the process has
    // a number, so it did start. Ending the run here would let go of a live command and call it missing.
    if (plan.act === "no-start" && helper._proc !== null && Number(helper._proc.processId) > 0) {
      helper._run.started = true
      helper._watch()
      return
    }
    // "no-start", "abandon", "no-stream": the run is ended here, with or without its process.
    helper._end(helper._run.gen, plan.act)
  }

  // A process's own report. Taken only for the run in flight; an older run's is logged and dropped.
  function _from(gen, what) {
    if (Bound.current(helper._run, gen)) return true
    // Logged under the late run's own trace, with how long after its start it reported.
    var was = helper._past[gen]
    helper._report({ event: "late", ok: false, reason: "late-" + what, late: gen,
                     tookMs: was ? Date.now() - was.t0 : 0, trace: was ? was.trace : "" })
    return false
  }

  function _started(gen) { if (helper._from(gen, "start")) { helper._run.started = true; helper._watch() } }

  function _stream(gen, text) {
    if (!helper._from(gen, "output")) return
    helper._text = text
    helper._run.streamed = true
    if (helper._run.exited) helper._end(gen, "")
  }

  function _exited(gen, code, status) {
    if (!helper._from(gen, "exit")) return
    helper._run.started = true
    helper._run.exited = true
    helper._run.exitedAt = Date.now()
    helper._run.code = code
    helper._run.status = status
    if (helper._run.streamed) helper._end(gen, "")
    else helper._watch()
  }

  // `running` went false with no exit: the start failed. Looked at a turn later, so an exit on its way is in first.
  function _gone(gen) {
    Qt.callLater(function () {
      if (Bound.current(helper._run, gen) && !helper._run.exited) helper._end(gen, "no-start")
    })
  }

  // The run is over: the helper is free again before anything is handed over, so a handler may start the next run.
  function _end(gen, gaveUp) {
    if (!Bound.current(helper._run, gen)) return
    var run = helper._run
    var proc = helper._proc
    var text = helper._text
    run.gaveUp = gaveUp
    watchdog.stop()
    slow.stop()
    helper._run = null
    helper._proc = null
    helper._text = ""
    helper._own = true
    helper.running = false
    helper._own = false
    // Let go of: a process that still lives has its group killed as it is destroyed (below).
    if (proc !== null) proc.destroy()
    var o = Bound.outcome(Bound.spec(helper.name), run, text, Date.now())
    helper._report({ event: "end", ok: o.ok, reason: o.reason, code: o.code, bytes: o.bytes, tookMs: o.tookMs,
                     line: o.line })
    if (o.ok) {
      helper.text = text
      helper.streamFinished()
    } else {
      helper.failed({ name: helper.name, reason: o.reason, line: o.line, code: o.code, tookMs: o.tookMs,
                      bytes: o.bytes })
    }
    helper.exited(o.code, o.status)
    // Unless a handler has started the next run, whose own end sets it.
    if (helper._run === null) helper.text = ""
  }

  Timer { id: watchdog; onTriggered: helper._watch() }

  // A wait the viewer can see is said to be slow well before it is cut (HelperLogic.js `warnAfterMs`).
  Timer {
    id: slow
    onTriggered: {
      if (helper._run === null) return
      var row = Bound.spec(helper.name)
      var took = Date.now() - helper._run.t0
      helper._report({ event: "slow", ok: false, reason: "slow", tookMs: took,
                       line: Bound.line(row, "slow", took / 1000) })
    }
  }

  Component {
    id: runner
    Process {
      id: run
      property int gen: 0
      property string feed: ""
      property string reads: "out"
      property int pid: 0
      property bool over: false
      property StdioCollector outParser: StdioCollector {
        onStreamFinished: helper._stream(run.gen, this.text)
      }
      property SplitParser errParser: SplitParser {
        splitMarker: "\n"
        onRead: function (line) { if (Bound.current(helper._run, run.gen)) helper.errLine(line) }
      }
      stdout: run.reads === "none" ? null : run.outParser
      stderr: run.reads === "both" ? run.errParser : null
      stdinEnabled: run.feed !== ""
      onStarted: {
        run.pid = Number(run.processId) || 0
        if (run.feed !== "") {
          write(run.feed)
          run.feed = ""               // gone from this object the moment it is handed over
          stdinEnabled = false        // the command's EOF
        }
        helper._started(run.gen)
      }
      onExited: function (code, status) {
        run.over = true
        helper._exited(run.gen, code, status)
      }
      onRunningChanged: if (!run.running && !run.over) helper._gone(run.gen)
      // Destroyed while it lives (the watchdog let go of it, or the shell is reloading): Quickshell kills `timeout`
      // alone, which would leave the command running with no deadline, so the group is killed by its number
      // (`timeout` made itself the group's leader, so the group's number is its pid). Measured: 0 processes left
      // after a reload; without this line the command and its children stayed.
      Component.onDestruction: {
        run.feed = ""
        // Its number as `started` gave it, or as Quickshell has it now (a start not heard of yet).
        var group = run.pid > 0 ? run.pid : Number(run.processId) || 0
        if (group > 0 && !run.over)
          Quickshell.execDetached(Bound.detached("group-kill", ["kill", "-KILL", "--", "-" + group]))
      }
    }
  }
}
