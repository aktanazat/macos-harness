<img src="https://raw.githubusercontent.com/browser-use/macos-harness/main/static/banner-ink.svg" alt="macOS Harness" width="100%" />

# macOS Harness ⌘

The simplest, thinnest harness that gives an LLM complete freedom to complete
virtually any task on a Mac.

The agent writes what is missing, mid-task. No framework, no recipes, no rails.
One Python process connected directly to macOS, your real browser, and your files.

```text
● agent: wants to do something no helper exists for
│
● sees the app and uses raw macOS primitives
│
● writes the missing logic in ordinary Python
│
✓ task complete                                  no app-specific tool added
```

**Your agent now has a Mac.**

## Give it to your agent

Paste this into Codex or Claude Code:

```text
Install or upgrade macOS Harness from https://github.com/browser-use/macos-harness with uv using Python 3.12. Register the skill printed by `macos-harness skill`, then run `macos-harness doctor`. Explain any missing macOS permissions and ask before requesting them. Finally, verify the harness by capturing one already-running app without bringing it to the foreground.
```

That is it. The agent installs the package, teaches itself the workflow, checks
permissions, and verifies the connection. [Manual setup](install.md) is available too.

## Machine-first: `mac.do` for mutations, raw primitives underneath

Prefer `mac.do` for anything that changes state. It runs the same primitives
underneath, but returns a `Receipt` instead of a bare value, so you can tell
what actually happened instead of trusting it blindly:

```bash
macos-harness <<'PY'
from macos_harness.receipts import OperationError, gone

not_now = dict(text="Not Now", role="button", all_apps=True)
postcondition = gone(**not_now)

receipt = mac.do.press(**not_now, postcondition=postcondition, once="dismiss-not-now")
print(receipt.outcome, receipt.acted, receipt.verified)  # done yes True

# A repeat call with the same `once` token *and* the same request (reusing
# `not_now`/`postcondition` guarantees that here) replays the recorded
# receipt instead of risking a second press.
replay = mac.do.press(**not_now, postcondition=postcondition, once="dismiss-not-now")
assert replay.replayed

# A dry run validates and resolves without ever dispatching anything or
# touching the once-token ledger.
plan = mac.do.press(**not_now, dry_run=True)
assert plan.outcome == "planned" and plan.acted == "no"

# A failed operation raises OperationError, never a bare exception --
# exc.receipt is the exact same Receipt a success would have returned.
try:
    mac.do.press(text="Does Not Exist", role="button", all_apps=True, timeout=1)
except OperationError as exc:
    print(exc.receipt.outcome, exc.receipt.error["code"])  # failed timeout
PY
```

- `press`, `set`, `fill`, `toggle`, `run`, `key`, `click`, `type`, `paste`,
  and `open_files` mutate;
  `expect(condition)` and `expect_any(outcomes)` observe conditions, and
  `recall(once)` looks up a past receipt by its token, without dispatching
  anything. `set`/`toggle` are convergent: they read the current state
  first and report `outcome="already"` instead of touching anything
  already correct.
- Use `fill(value, app=..., identifier=...)` to replace a plain text field.
  It focuses one unique enabled field, selects its full UTF-16 range, types
  through the app's input handler, and verifies the text. Unlike an AX value
  write, this sends the keyboard events a SwiftUI binding needs. Pass
  `value=""` to clear. Secure fields are refused, and no Return key is sent.
- `type`, `key`, `fill`, `paste` and a text `set` send nothing while any
  app, the target included, holds secure
  keyboard entry (a password field or prompt has the person's keys), and
  nothing to macOS's sign-in and authorization prompts or a password manager
  (Passwords, Keychain Access, 1Password, Bitwarden, LastPass, KeePassXC).
  Each fails with `unsupported_op`, `acted="no"`, reason
  `secure_input_in_app`, `secure_input_elsewhere` or `secret_keeper_app`,
  before the clipboard or the field is touched. `mac.script` and `mac.do.run`
  run arbitrary AppleScript or JXA and are not covered by this guard: a
  script can still send keystrokes anywhere.
  `macos-harness allow-secret-input --minutes N` (end it with `--off`) lifts
  the app-level refusals for N minutes; run it only on the owner's explicit
  word. Text that would land in another app's password field is still refused.
  Give `fill` an app-level postcondition when the result matters beyond the
  field itself: `equals(title="Check", role="button", attribute="AXEnabled",
  value=True)` checks that the app accepted the input.
- Use `paste(text, app=...)` for long text, a table (`html=`, `rtf=`, or
  `tsv=`), or `files=`: it saves every item and type on the clipboard,
  writes the payload, sends cmd+v to the app in front, waits until the
  focused element shows it, and puts the saved clipboard back, reported
  under `observed.input.pasteboard`. 5,000 characters land in about 0.4 s
  where typing them takes about 2 s. A copy made by anything else during
  the paste is kept (`restored: false`, reason `copied_since_paste`), and
  one paste borrows the clipboard at a time. An app in the background is
  refused before the clipboard is touched; an app that stops answering
  keeps the payload on the clipboard, since it may still paste it.
- Use `open_files(files, app=...)` to hand files to a running app as a
  drop on its Dock icon does, with no drag and the app left behind
  whatever is in front; it waits until a window names each file as its
  document. Preview names one of several files a window shows: pass a
  postcondition for it. On a Mac with an Agents display it refuses an app
  agent-display did not claim for agents, whose windows are on your screen.
- Use `choose_files(files, app=...)` when an app shows a file picker, as an
  attach or upload button opens: it goes to the files' folder, selects
  exactly those files and presses Open, with the app left behind whatever is
  in front. It fails with nothing chosen when the picker does not take them.
- `expect_any({"saved": present(app=app, identifier="saved"),
  "error": present(app=app, identifier="error")}, timeout=5)` waits for the
  first observation pass with a satisfied condition. Read
  `receipt.observed["matched"]` for every matching name in that pass. Each
  condition needs an explicit app scope. One cooperative deadline covers all
  checks; an AX read already in progress can overrun it. Timeout receipts keep
  each outcome's latest state and reason. No input or activation is sent.
- Run programs with `macos-harness --json-errors` (before or after any
  command, `-c CODE` included) for uncaught harness errors as JSON on
  stderr. Operation failures include their receipt. The nonzero exit status
  and the default text error format are unchanged.
- Every call returns an immutable, JSON-safe `Receipt` on success, or
  raises `OperationError` on failure — `exc.receipt` is the exact same
  `Receipt` a success would have had, so you never have to choose between
  catching the exception and reading the structured detail: `outcome`
  (`planned`, `done`, `already`, `failed`), `acted` (`no`, `yes`,
  `unknown`), the backend and executor that actually ran it, the
  normalized request and target, whether anything changed, whether a
  postcondition verified the effect, duration_s, and — on failure — a
  structured error. `receipt.to_json()` is ready for `json.dumps`.
- `changed` is only ever an observed fact, never a guess. `set`/`toggle`
  read the target back before and after and know for certain; a readback
  that lags behind the mutation is re-read every `interval` until it
  shows the requested state or the deadline runs out, and the mutation
  itself is never repeated. `key`/`click`/`type` sample focus before and
  after — frontmost pid, focused window, and the focused element's role,
  value summary, selected range, character count, position, and size; a
  secure field gives its role and subrole only — and report the fields
  that moved under `observed.focus`. A reading the app refuses — it did
  not answer, the element is gone — is no reading, not a sample with a
  field missing: it shows as `None` under `observed.focus` and never
  counts as focus having moved, while an attribute the app reports as
  absent is an ordinary absence. Only a subrole the app actually
  reported clears a field for its details to be read.
  Without a `postcondition` the after-reading repeats every 10ms for up
  to 100ms until it differs, never past the deadline, so an app's run
  loop gets time to process the event. With one, the single after-reading
  is taken and the postcondition is verified straight away: it is the
  effect you asked about, so it never waits behind the focus witness.
  `changed` is `True` when focus moved or a postcondition verified the
  effect, `None` when nothing observable moved, which is how a key AppKit
  silently dropped shows up. `press`/`run` have no readback of their own,
  so `changed` is `None` unless you pass a `postcondition` that confirms
  the effect actually took hold.
- `key` and `type` note the element with keyboard focus when they are
  prepared and send nothing, failing with `focus.changed` (reason
  `focus_moved_before_dispatch`) and `acted="no"`, when focus is on another
  element by dispatch. Without a `postcondition`, `type` into a plain text
  field then reads the field back, as `fill` does, until it shows the
  typed text where the selection was: only then is the receipt verified,
  with `observed.input.landed`. Text the app rewrote, as a smart quote,
  leaves it unverified once that text holds still. It never types twice.
- A bad argument — an unknown role, a malformed postcondition, reusing a
  `once` token for a genuinely different request — raises `MacOSError`
  directly, before anything is dispatched: there is no receipt, because
  nothing was ever attempted. Once a mutating call actually begins, every
  failure comes back as a `Receipt`, raised inside `OperationError`.
- `present(...)`/`gone(...)` (the same call shape as `mac.ax.wait`/
  `mac.ax.wait_gone`) verify an operation's real effect; left unscoped, a
  postcondition inherits the operation's own `app`/`apps`/`all_apps` scope
  — except for `run`, which has no scope of its own, so its postcondition
  must set `app=`, `all_apps=True`, or `apps=` explicitly. `press`/`set`/
  `toggle` accept an `interval` for their own AX polling — resolution,
  and for `set`/`toggle` the readback after the mutation. `key`/`click`/
  `type` watch focus on a fixed 10ms cadence and `run` polls for nothing,
  so none of those takes one; a postcondition carries its own `interval`.
- `equals(..., value=, attribute="AXValue")` verifies a value, not just a
  presence: it resolves one match the way `present` does, reads
  `attribute` back every `interval`, and is satisfied once the reading
  equals `value` (compared canonically, the way `set` judges
  convergence). Pair it with `key`, `click`, or `type` to confirm a field
  holds the requested text or a selection landed where it should. A
  receipt carries the expected and observed values as length/SHA-256
  summaries, never the values themselves.
- `timeout` is one cooperative budget across resolution, dispatch, and
  verification. Presses keep that budget through agent startup, searches,
  retry delays, and the frontmost-app reading. An expired budget stops the
  next mutating call. A synchronous macOS Accessibility or input call
  already in progress cannot be preempted safely and can return later.
  Timed-out script process groups are terminated.
  A press stopped with `deadline_exhausted_before_dispatch`, or a `mac.do`
  verb stopped with `person_active` because the person at this Mac never
  paused their keyboard or mouse, reports `acted="no"` and leaves its
  `once` token available for another attempt; a `fill` that had already
  selected its field's text reports `acted="yes"` and keeps its token.
  Other timeouts can mean the action happened and retain their token.
  Raw `mac.ax.press(timeout=0)` makes one attempt without retry;
  `mac.do.press(timeout=0)` does not dispatch.
- `press`, `run`, `key`, `click`, and `type` accept a nonempty `once` keyword for
  at-most-once dispatch. The ledger lives only in the memory of the one
  live `MacOS` instance that dispatched the call — a crash, a fresh
  `MacOS()`, or a new process all start with an empty ledger — and it
  keeps every finished receipt only for as long as that instance does,
  never on disk and never shared with another process. A repeat call with
  the same token *and* the same request replays the recorded receipt
  instead of dispatching again; an interrupted or still in-flight attempt
  fails closed with a failed, `acted="unknown"` receipt rather than
  risking a second dispatch. `set`/`toggle` never need one -- reading
  before mutating already makes them safe to repeat.
- A `Receipt` stays safe to keep or log by default. Script source and
  arguments, `set`/`toggle` values, and script output use length and SHA-256
  metadata instead of raw values. Pass `capture_output=True` only when you
  need the stdout/stderr text and accept that it can contain sensitive
  data.

Use `mac.do.expect(condition)` to wait without a mutation. Pass an explicit
`app`, `apps`, or `all_apps=True` on `present`, `gone`, or `equals`. The
condition's `timeout` defaults to five seconds; its `interval` controls polling.
This uses the same verifier as postconditions, without enabling accessibility
features, sampling focus, or reserving a `once` token. Success reports
`outcome="done"`, `acted="no"`, `verified=True`, and `changed=None`.
A failed check raises `OperationError` with the original verification error.
Its receipt says which kind of failure it was under `observed`: `state` is
`Observation.UNMET` when a completed search or comparison showed the condition
false, and `Observation.UNOBSERVABLE` when the check established nothing — a
truncated tree walk, several matches for an `Equals`, a refused reading, an exhausted
deadline, or a disappearance no second poll confirmed. `reason` names the
specific case. Only `UNMET` is evidence about the app; treat `UNOBSERVABLE`
as "look again", never as "the condition is false".

```python
from macos_harness import equals

mac.do.expect(equals(app="Demo", identifier="sync-status", value="Saved"))
```

Use `mac.do.steps(steps, app=)` to send several verbs as one call. Each step
is a dict naming its verb under `"op"` with that verb's own arguments and no
`app`: every step acts on the app `steps` names, and an `expect` step's
condition looks there unless it names its own scope. Every step's arguments
are matched to its verb before the first is sent, and a value the verb
refuses stops the run at that step. Each keeps its own person pause, input
lock, `once` token, and receipt. The first step that fails ends the
run: the steps after it are not sent, and nothing is retried. A failed step
returns a result rather than raising. `receipts` holds one receipt per step
that ran, and `changes` says what changed in the app's focused window from
before the first step to after the last one that ran. That read comes right
after the last step, so end with an `expect` step to wait for an effect the
app shows later. When a step fails, `stopped_at` is its index, `error` says
why, and `strip` names the files it left: the window's picture before and
after that step, and the window's text after it.

```python
from macos_harness import equals

result = mac.do.steps(
    [
        {"op": "press", "role": "button", "title": "New Note"},
        {"op": "type", "text": "groceries"},
        {"op": "expect", "condition": equals(identifier="note-title", value="groceries")},
    ],
    app="Demo",
)
print(result)
```

`mac.timeline()` returns every non-replayed receipt in completion
order, including tokenless calls and failures. It does not observe the desktop
or write files. `mac.do.history()` returns the same history as immutable
`Receipt` objects. Raw primitives are not recorded.

Receipts carry `started_at` and `finished_at` as ISO-8601 UTC timestamps with
millisecond precision. `duration_s` uses a monotonic clock. Replays keep the
original times and add no history entry. Export the JSON view explicitly when
needed:

```python
import json
from pathlib import Path

Path("action-history.json").write_text(
    json.dumps(mac.timeline(), indent=2), encoding="utf-8"
)
```

To keep a record that outlives the process, set `MACOS_HARNESS_RECEIPT_LOG=1`.
Each finished `mac.do` receipt is then appended as one JSON line to
`~/Library/Logs/macos-harness/receipts.jsonl`: the UTC time, process id, verb,
outcome, `acted`, app name, bundle ID, and pid, the target's role and labels,
duration, `verified`, `changed`, `replayed`, and the error code and message. Values,
typed text, script source, and output are never written, and a `type` or
`fill` error keeps only its code. The file is created with mode `0600` and
keeps growing; nothing rotates or trims it. A failed write warns and never fails
the action. The log is off by default.

### Saved navigation

Use `mac.route` to record a navigation sequence and replay it later through
`mac.do`. Record only calls made through the yielded handle. Unrelated Python,
raw input, and other `mac.do` calls are outside the recording.

The following example assumes your app exposes these identifiers:

```python
from macos_harness import present

app = "com.example.demo"
entry = present(role="button", identifier="open-settings")
goal = present(role="checkbox", identifier="enable-sync")
with mac.route.record("open-settings", app=app, entry=entry, goal=goal) as rec:
    rec.press(role="button", identifier="open-settings", postcondition=goal)

# On a later visit to the starting screen:
plan = mac.route.run("open-settings", app=app, dry_run=True)
result = mac.route.run("open-settings", app=app, timeout=10)
print(result.status, result.at, result.to_json())
print(mac.route.list(app=app))
```

A route requires an exact bundle identifier, an entry condition, and a terminal
goal. Every target and condition needs a role plus exactly one exact title,
identifier, or description. There is no substring or alternate-field fallback.
The supported steps are `press`, `set`, `fill`, `toggle`, and `key`, and a
watched route adds `type`, `menu`, and `secret`. Presses, keys and menu picks
require a postcondition; set and toggle retain their
value-convergence checks. Only boolean and numeric set/equals values are
recordable. Selectors, key combinations and typed text are stored verbatim, so
keep secrets out of them.

For forms, record a parameter name with `fill` and supply its text separately:

```python
entry = present(role="text field", identifier="domain")
goal = present(role="static text", identifier="result")
with mac.route.record(
    "check-domain", app=app, entry=entry, goal=goal,
    inputs={"domain": "example.invalid"},
) as rec:
    rec.fill("domain", identifier="domain")
    rec.press(role="button", identifier="check", postcondition=goal)

result = mac.route.run(
    "check-domain", app=app, inputs={"domain": "another.example.invalid"},
)
```

The saved definition contains `domain`, not the supplied text.
`mac.route.list(app=app)` lists the required input names. Missing or unknown
names and invalid text stop replay before any step acts. Input-bearing routes
check the entry and run even if the previous goal still holds: that goal may
describe the previous input. Never put private text in selectors or labels.

Recording checks the entry before yielding and the goal before saving. A failed
step prevents saving even if its exception is caught. The previous file stays
intact. Keep the handle on the thread that entered the block; it closes when the
block exits.

To learn a route from the person at the Mac instead, start
`watch = mac.route.watch(name, app=app, entry=entry, goal=goal)` and let them
do the task once. They end it with Control-Option-Command-Period, or call
`watch.stop()`; `watch.wait()` returns the result either way. A listen-only
event tap sees their clicks and keys without changing or holding them. Clicks
become press steps, `set` steps on `AXFocused` or `AXSelected`, and menu bar
picks `menu` steps. Text typed into a text field becomes a `type` step that,
like the step before it, checks the field has keyboard focus; every other
key, and any held with Command or Control, becomes a `key` step. While a
secure text field has focus nothing typed is kept, even a password typed
right after Tab: the route saves a `secret` step naming the field, and
replay stops there with status `handoff`. macOS hides every key from the
watch while that field has focus, the stop hotkey included. The watch saves
nothing when a control has no unique label, a step has nothing to check, an
input selects text, moves a slider, or types an accent, the watch falls
behind the person, keys may have gone into another field, such as a
secure text field, before the app showed that field in focus (Chrome can
lag that way), secure keyboard entry hides keys outside a secure field, or
the goal does not hold at the end. Watching needs no permission beyond
Accessibility; if macOS still refuses the listener, the error names Input
Monitoring.

Replay validates the whole definition before input. For routes without form
inputs, it returns `already` if the goal holds, otherwise checks the entry and
runs each step once. Only a goal read that came back `Observation.UNMET`
authorizes those steps; any
`UNOBSERVABLE` goal read stops the run rather than replay input against an app
whose state is unknown. One app process and one cooperative timeout
cover the sequence. A process exit or replacement stops further steps. The
existing operations own target resolution, dispatch, and verification.

Results have status `done`, `already`, `planned`, `diverged`, `invalid`, or
`handoff`.
`steps_run` retains the failing step's receipt, including whether it acted.
`check` retains the latest condition check, and `at` names a failed stage.
Dry runs validate the whole file but observe only the goal, or the entry and
first target. Later targets may not exist until earlier steps run. A dry run
does not enable accessibility features or dispatch input.

Each `run` gets fresh once tokens for presses and keys. Calling it again starts
a new run; it does not recover a lost response or resume an interrupted run.
Inspect the result and current state before deciding to run again. Routes do
not retry, roll back, or activate an app.

Definitions are private JSON files under
`~/Library/Application Support/macos-harness/routes/<bundle>/<name>.json`, or
under `MACOS_HARNESS_HOME` when set. Writes replace the file atomically. Listing
reads definitions without observing the app. Results report recorded and current
on-disk bundle versions; a version difference alone does not reject a run.
Run receipts remain in session history and are not saved beside the definition.

### App data

`mac.data` reads what an app stored without its window, and never writes it:

```python
found = mac.data.find_files(kind="com.adobe.pdf", onlyin="~/Downloads")
info = mac.data.file_info(found["paths"][0])   # where_froms, authors, dates
mac.data.run_shortcut("Resize Image", input="in.png", output="out.png")
mac.data.read_defaults("com.apple.finder", "ShowHardDrivesOnDesktop")
mac.data.query_sqlite(store, "select title from notes where id = ?", [7])

before = time.time()
mac.do.menu("File > Save", app="TextEdit")
mac.data.wait_file("~/Documents/note.txt", contains="total: 42", since=before)
```

`find_files` and `file_info` ask the Spotlight index in-process, in about
8 ms and 2 ms against 45 ms for `mdfind` and `mdls`. `run_shortcut` runs a
shortcut as `shortcuts run` does, with no window, a timeout, and the exit
status and stderr in the result or the error. `read_defaults` goes through
`defaults export` and raises `unsupported_op` for a sandboxed app's
settings, which macOS hides in its container; `query_sqlite` opens a store
`mode=ro`, runs reads only, and reads a live store's write-ahead log. `wait_file` and
`wait_value` poll the file or a reader after a save and raise `timeout` when
the data never changed, whatever the window says. The CLI has `files`,
`file-info`, and `shortcuts`.

`macos-harness photos --since 2026-12-29 --until 2026-12-30` lists what the
Photos library holds from those days, with the people Photos knows in each,
in a tenth of a second and without opening Photos. `--person NAME` and names
such as `IMG_4284` narrow it, `--sheet who.png` pictures them eight to a PNG,
and `--export DIR --jpeg` copies them into a folder, downloading what iCloud
alone holds. The first line says when this Mac last synced.

### Diagnostics

Use `mac.status(app)` to read process identity and on-disk build metadata without
reading the UI. An app selector or an app-bound receipt is accepted. A numeric
PID can also identify a command-line process. `process.state` is `running`,
`exited`, or `unknown`, relative to the bound PID and launch time.
`build.potentially_stale` compares the executable's modification time with the
process start. It does not identify the build loaded into the running process.

App-bound receipts retain process evidence from completion. Replays keep the
original evidence.

If input returned successfully but its effect was not verified, an observed exit
fails with `app.exited`, unless the input was the app's own Quit menu item or
`cmd+q`, which makes the exit the verified effect. An exit that satisfies a
verified postcondition can succeed. An existing action error and its `acted`
classification stay intact.
Missing process metadata does not turn a successful action into a failure.

For a failed app-scoped operation, retain `OperationError.receipt` and inspect it:

```python
state = mac.inspect(receipt)
print(state["process"], state["blocked"], state.get("nearby"))

logs = mac.logs(receipt, timeout=3)
crashes = mac.crashes(receipt)
print(mac.explain(receipt, state, logs, crashes))
```

`inspect` composes the existing snapshot exporter with focus and process evidence.
It reads the whole tree by default (`max_nodes` and `max_depth` bound it), without
enabling accessibility features. `coverage` reports node, depth, and read limits.
`blocked` describes observed sheets or modal windows; it is `None` when an
incomplete tree cannot establish their absence. A failed receipt adds every
current control matching the requested role, including disabled controls.

Values and screenshots require separate `include_values=True` and
`screenshot=True` opt-ins. Secure fields and failed identity reads exclude value,
selection, and character-count reads even when values are requested. Titles and
labels can still contain private text. Snapshots are not atomic; the app can
change between reads. `mac.diff_windows(before, after)` compares supplied
snapshots for opened, closed, and changed windows without another observation.

For control-level changes, compare two consecutive inspections of the same app:

```python
before = mac.inspect(app, include_values=True)
# Perform the intended operation.
after = mac.inspect(app, include_values=True)
changes = mac.diff(before, after)
print(changes["changed"], changes["added"], changes["removed"])
```

Stable `ref` values identify controls; `element_index` remains a short-lived
action handle. A partial walk cannot prove a control was added or removed,
so uncertain appearances and disappearances go under `unproven`. Diffing
does not read the desktop. Both observations must come from one `MacOS`
instance and the same app lifetime, with no intervening successful inspection.
Values remain opt-in and may contain private text.

Logs and crash lookups accept a receipt or a `(start, end)` pair of timezone-aware
ISO-8601 strings with `app=pid`. Receipt intervals include 250 ms on each side.
Logs return every matching row unless `limit`, `max_bytes` or `timeout` bounds
them. `subsystem`, `category`, and `level` narrow the query. Collection rounds
outward to whole seconds, then filters events to the requested interval. Read
`status`, `coverage`, and `truncated`; successful collection does not prove that
delayed log events have arrived.

Crash lookup reads modern `.ips` reports from the user and system
DiagnosticReports directories. It matches PID and capture time, plus launch time
when available. Optional termination fields and empty stacks are retained;
returned stacks hold every frame of the faulting thread. `not_found_at_lookup` is
not proof that the app did not crash. A `limit` or `max_files` given can leave the
lookup partial.

`mac.sample(app_or_receipt, duration=1)` explicitly collects a call graph with a
10 ms sampling interval. Duration is a whole number of seconds, one or more. A
sample alone does not establish that an app is hung. Log and sample subprocesses
run to the end unless `timeout` or `max_bytes` bounds them, and are reaped before
returning. Their text can contain private data; these diagnostics do not save it
automatically.

`mac.explain(receipt, *evidence)` uses only supplied evidence. It checks available
process and time correlation, keeps the original receipt, and reports observed
conditions separately from collection failures. It does not retry an action or
collect more evidence. When input may have happened, inspect the target before
sending it again.

When no `mac.do` verb fits, drop to the six raw primitives below — an escape
hatch, not a deprecated path: unchanged, fully supported, just without a
receipt or an idempotency token.

## Six primitives. The whole Mac.

```bash
macos-harness <<'PY'
frame = mac.see("Spotify")
mac.key("cmd+k", app="Spotify")
mac.type("Alessia Cara", app="Spotify")
mac.click(640, 420, app="Spotify")

item = mac.ax.at(640, 420, app="Spotify")
mac.script('tell application "Spotify" to play')

print(browser.page_info())
print(list(Path.home().iterdir()))
PY
```

Think in `see`, `key`, `type`, `click`, `ax`, and `script`. `browser`, `Path`, and
`subprocess` are ready in the same Python process.

There are no Spotify tools, Slack tools, or Final Cut tools. The model gets raw
primitives and writes the rest.

## Background AutoFill and system popovers

`mac.ax` can search and act on running processes without requesting activation.
Use one call when the owning process is unknown:

```python
mac.ax.press("Not Now", role="button", all_apps=True)
```

`query`, `query_all`, `wait`, `wait_gone`, and `press` accept `text` as the
first positional argument. Use `role=` instead of a raw `search_key` for common
targets: `any`, `button`, `checkbox`, `combo box`, `image`, `link`, `list`,
`menu`, `menu item`, `radio button`, `static text`, `table`, `text area`, and
`text field`. An unknown role raises `MacOSError`. Do not pass both `role` and
`search_key`.

Each of them, and `mac.do.press`, `set`, and `toggle`, takes one scope: `app=`
for one app, `all_apps=True` for every running app, or `apps=` for a set. One
check covers all of them: two scopes, a blank selector, a pid below 1, or an
empty `apps` raise `MacOSError` (`bad_request`) before any search. With no
scope, raw calls use the last app and `query_all` searches every app; `mac.do`
mutations need one.

`text` is a substring filter, so `"Allow"` also finds `"Don't Allow"`. When it
finds several matches and exactly one has a title or description equal to
`text`, case included, `wait`, `press`, and `mac.do` take that one. Two exact
labels, none, or a search a limit cut short still fail closed. The native
agent applies the same rule.

`title=`, `identifier=`, and `description=` compare the whole attribute,
including case. Every supplied exact selector must match. Exact filtering
happens before the result limit. The ordinary tree fallback rejects unsupported
search keys instead of treating them as `any`.

Query results remain lists and expose `complete` and `visited`. A `limit` or
`max_nodes` you pass, a failed attribute read, or a skipped process can leave the search
incomplete. `visited` counts returned candidates for optimized searches and
visited nodes for tree walks. A complete result does not freeze the app's state.

Pass `apps=` one app selector or an iterable of selectors. Each selector can be
an app name, bundle ID, path, or PID. Duplicate PIDs are removed.

```python
mac.ax.wait("Not Now", role="button", apps="Spotify")
mac.ax.wait_gone("Not Now", role="button", apps=["Spotify"])
```

A cross-app search (`all_apps=True` or `apps=`) uses one positive global
`limit` when one is given, applies a timeout to each process, and adds owner metadata (`name`,
`bundle_id`, `pid`, `path`) to every match. A broad search skips inaccessible
processes. A scoped `apps` search reports a target failure. Element handles
remain valid until the next AX snapshot or search.

Cross-process calls require non-empty search text or an exact selector. Default
result attributes exclude `AXValue`. Reading a value remains a separate, explicit
`ax.get` call or custom `attributes` choice. Even then, a search never asks a
password field (role or subrole `AXSecureTextField`) for its value, length, or
selection: it reads the role and subrole first.

`wait` polls its scope until one match appears. Zero matches keep polling until
`timeout`. In one app, the wait searches again as soon as the app posts an
Accessibility notification, such as a value or title change, though never
sooner than its last search took, and at most twice per `interval` while the
app keeps posting them; `interval` is the longest it rests, for changes no
notification reports, such as a view an AppKit window adds or hides. A wait
across apps searches every `interval`. Multiple matches fail closed with owner,
role, and title details.
With an exact selector, a single match is accepted only from a complete search.
A sweep of every app is often incomplete because some processes do not answer,
so give an exact selector one app.

`wait_gone` requires two consecutive complete, empty searches, the second a full
`interval` after the first. A named app that
exits counts as gone. `press` waits for one match, requires `AXPress`, performs it, and
returns the match. The harness never activates an app on its own;
`mac.activate(app)` is the one explicit request and reports whether macOS
honored it. If the target makes itself frontmost, `press` detects that change
and raises `FocusChangedError`. It cannot undo a focus change initiated by the
target.

`mac.notifications()` lists the banners and alerts on screen, each with the
`app` that sent it, its `title`, `subtitle`, `body`, `actions`, and `element`.
`mac.ax.perform(note["element"], "Close")` dismisses one without bringing
anything forward; `"Show"` opens the app that sent it, and the name of an
alert's own button, such as `"Snooze"`, presses that button.

These calls act only on accessible UI that macOS already rendered. They cannot
make secure UI appear in an inactive app. They cannot bypass Touch ID, passkeys,
CAPTCHA, account recovery, or another check that requires the user. Declare a
handoff at that boundary instead of waiting on a timeout -- see
[Human handoff for authentication boundaries](#human-handoff-for-authentication-boundaries).

## Human handoff for authentication boundaries

`mac.handoff(reason=..., app=...)` declares that a task has reached a boundary
only a human can cross: Touch ID, a passkey, a CAPTCHA, a verification code, a
Google or other sign-in approval, a temporary PIN, or account recovery. Call
it the moment you recognize the boundary. Do not wait out a `mac.do`/`ax.wait`
timeout first, and do not infer a handoff from a timeout that happened for an
unrelated reason -- a generic timeout stays a timeout and is never promoted.

```python
from macos_harness import HandoffReason

handoff = mac.handoff(reason=HandoffReason.AUTHENTICATION_REQUIRED, app="Google Chrome")
print(handoff)
```

```python
from macos_harness import HandoffReason

handoff = mac.handoff(reason=HandoffReason.ACCOUNT_RECOVERY_REQUIRED, app=1842)
print(handoff)
```

`reason` accepts exactly two values, or their equal string form
(`"authentication_required"`, `"account_recovery_required"`):

- `HandoffReason.AUTHENTICATION_REQUIRED` -- foreground AutoFill, a Google or
  other sign-in approval, Touch ID, a passkey, a CAPTCHA, or a verification
  code.
- `HandoffReason.ACCOUNT_RECOVERY_REQUIRED` -- a temporary PIN or an account
  recovery flow.

`app` is required and cannot be empty. Pass a PID when you already have one --
it is the fastest, least ambiguous way to identify the target. Pass a name
when that is the easy path; a bundle ID or path also works. `mac.handoff`
resolves that already-running app the same way every other primitive does; it
never launches an app and never reuses a previous call's cached app.

The call is representation-only and returns immediately. It resolves the
named app, samples the current frontmost app, and compares their PIDs --
that comparison is the entire call. It never takes a screenshot, reads AX
text, touches the clipboard, sends keyboard or pointer input, activates or
raises anything, opens a URL, sends a notification, requests a permission,
talks to the native agent, or creates a `mac.do` receipt or once-token
ledger entry. There is no polling and no blocking wait for the human.

`mac.handoff` returns a frozen, JSON-safe `HumanHandoff` with exactly five
machine fields:

```python
handoff.state                # "human_action_required"
handoff.reason                # "authentication_required" | "account_recovery_required"
handoff.retry                 # "wait_for_user_then_rediscover"
handoff.target_is_frontmost   # True | False, from the PID comparison above
handoff.automation_acted      # False, always
handoff.to_json()             # the same five fields, ready for json.dumps
```

No app name, window title, AX text, prompt, timestamp, ID, or secret-derived
data enters `to_json()`. `str(handoff)` renders one of four fixed,
library-owned prompts, selected only by `reason` and `target_is_frontmost` --
never by anything the target app controls:

```text
A secure authentication step is waiting in the app currently in front.
Complete it yourself. Do not share passwords, passkeys, verification codes,
temporary PINs, or recovery details with the agent. Return here and reply
only "done" or "cancelled".
```

Print the prompt and end the turn there. Accept only `done` or `cancelled`
back from the human. After `done`, rediscover state from scratch through the
surface that owns it (`mac.see`, `mac.ax`, ...) -- the handoff is an
acknowledgement, not proof the human succeeded, and it carries no once-token,
receipt, or resume method to skip that rediscovery. After `cancelled`, stop;
do not rediscover or retry.

## Agent pointers

`MacOS(agent_id="research")` gives a caller a colored arrow and a name.
The same name keeps its color across processes. The CLI accepts
`macos-harness --agent-id research -c 'print(mac.move(400, 300, coordinate_space="screen"))'`;
`MACOS_HARNESS_AGENT_ID=research` also names the preloaded instance.
An explicit argument wins over the environment. Use a distinct name for
each agent, with 1–64 printable characters.

Named pointers also mark Accessibility actions when the target reports a
screen frame. `see(show_pointer=True)` includes the same arrow and name;
`virtual_pointer["agent_id"]` identifies the caller. Without an agent name,
the system-arrow behavior is unchanged. Each caller still owns its helper:
closing one leaves the other agents' pointers alone. Nothing moves the
physical cursor or brings an app forward.

## Agent screen companion

`native/agent-screen` is a menu bar app for agents that work on a hidden
virtual display made by [agent-display](https://github.com/mikedelgaudio/agent-display).
It keeps the display diagonally past the bottom-right corner of your screens,
so your pointer cannot cross, and moves a window to your screen only when you
ask, or after a display change for the windows that were on your screens just
before it and that macOS left on the agents' display. Its
peek streams the display live (up to 30 frames a second, only while open):
each window labelled with the agent using it, each agent's named arrow, the
browser harness's active agents and their pages beside it, and a trail of
what each Mac and browser agent clicked, typed into, pressed, chose from a
menu, ran a script in, or opened, newest first. Click a window in the peek to bring
it to your screen; it goes back to exactly where it was when you press Send
Back, or after two minutes unused (45 s for a Safari helper window).
Control-Option-Command-B, the menu, or `agent-screen bring-back` move all
your windows back. macOS's own prompts (Gatekeeper, permissions, passwords)
on an agent display, or raised by an app an agent launched, show in the menu
and the peek with a way to bring each to your screen; the companion never
answers one, and lists them in `~/.agent-display/popups.json` for agents. On
battery or when the Mac runs hot, the peek takes fewer frames and apps an
agent launched that sit idle in the background for 10 minutes are paused
until power returns, you bring one forward, or an agent acts on it.

While it runs, the harness sends it one small local datagram per action
(`activity.py`): the verb, the app, the window, and a `mac.do` control's
role and labels. Typed text, values and script source are never sent. With
no companion listening, the send fails at once and nothing is kept. Browser
agents are read from the browser harness daemons' local `/agents.json`.

**Not installed since 2026-12-25.** The guard below ran during two kernel panics
in one day (`watchdog timeout: no checkins from watchdogd`), and there were none
in the weeks before it. It is not known to be the cause; do not load it on a Mac
that matters until it is known not to be.

A second process of it, `agent-screen guard`, gives the front back to you when
an agent takes it: when an app an agent started comes forward, or an agent
brings one of yours forward with `open`, AppleScript, a tool inside the app or
AppKit. You are back in the same window, a full-screen one included, about
20 ms later on an idle Mac. An app that keeps asking is hidden.

- What you choose yourself always stays: a click on an agent's window, the
  Dock, Command-Tab, Mission Control, Spotlight, a link or a notification makes
  that app yours from then on.
- An agent that has something for you, such as a sign-in, runs
  `agent-screen show --pid N --why "sign in to LinkedIn" --session PID`: the app
  comes forward if you just answered that agent in its terminal, and otherwise
  waits under Waiting on You in the menu.
- Not covered: a menu an agent opens in an app takes your keyboard until it
  closes; an app that comes forward closes your open Spotlight or menu before
  you are back; and macOS does not say who set an app's `AXFrontmost` through
  Accessibility, which the harness itself refuses to do.
- Undone though it was you: a command you typed that takes over 1.5 s to bring
  up an app an agent started, and an app you ask for within 0.15 s of an
  agent's `open` of the same one. Ask again, or click it.

The menu lists the last apps sent back, with the agent session behind each;
`~/.agent-display/focus.jsonl` has them all, with the command, and any app that
came forward with nobody seen behind it. "Keep Agents' Apps Behind" in the menu
turns this off. It uses private macOS calls and the system log (checked on macOS
27.0 and 27.2), does nothing where one is missing, and leaves nothing behind
when it ends.

```bash
native/agent-screen/install.sh   # build, sign, install ~/.local/bin/agent-screen
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.aktan.agent-screen.plist
```

It needs Accessibility and Screen Recording for `~/.local/bin/agent-screen`.
Set `AGENT_SCREEN_SIGN_IDENTITY` to your signing certificate so the grants
survive rebuilds.

## Disposable VMs

Work that must not touch your desktop can run in a throwaway macOS virtual
machine, cloned in about a second from a prepared base with
[tart](https://github.com/cirruslabs/tart) and started without a window:

```bash
macos-harness vm create t1 && macos-harness vm start t1
macos-harness --vm t1 -c 'mac.launch("Calculator"); print(mac.see("Calculator"))'
macos-harness vm snapshot t1 clean
macos-harness vm reset t1 --to clean
macos-harness vm suspend t1      # `vm start t1` resumes it in about 3 s
macos-harness vm delete t1
```

`--vm` runs the same verbs inside the guest, and pictures they save come
back to this Mac. `vm put t1 MyApp.app` copies an app or file in. Snapshots
keep the guest's memory, so a reset returns to open apps in seconds, and
the guest runs this Mac's harness; `vm start t1 --source CHECKOUT` runs a
checkout there instead. Preparing the base and the limits are in `macos-harness skill vm`.

## Native backend

`mac.*` runs entirely in Python by default. A separate, optional Swift agent
process can take over a fixed set of Accessibility calls when you want it;
nothing about the primitives above changes when it does.

Native is a process-isolation option, not a speed mode — default `python`
remains the recommended choice for latency. On an M4 Pro, a 50-query Finder
benchmark measured a Python median of 1.75 ms against a native steady-state
median of 2.07 ms, plus about 240 ms of native cold-launch cost on first use.
Results are workload-specific; measure your own with `bench/ax_smoke.py`.

```bash
export MACOS_HARNESS_BACKEND=native   # python (default) | native | auto
```

`MACOS_HARNESS_BACKEND` selects the backend for every `MacOS()` instance the
CLI creates; construct `MacOS(backend="python" | "native" | "auto")` directly
for the same choice in your own code. The default stays `python`: nothing
launches an agent process unless you opt in.

- **`python`** (default) — every call runs in-process, as it always has. The
  harness never launches or talks to an agent.
- **`native`** — every routed call goes to the agent. If the agent is
  unreachable, the call raises immediately; there is no silent fallback.
- **`auto`** — routed calls prefer the agent and fall back to the Python path
  only when the agent is unreachable *before* a real response arrives: a
  failed spawn or build, or an EOF or timeout ahead of the handshake. Once a
  genuine `ping` response has come back, `auto` never falls back: a protocol
  error, a semantic error (bad request, unknown element, timeout), a
  permission failure, or a mutating call that may have already taken effect
  all surface as errors instead of silently retrying in Python.

Each `MacOS(backend="native" | "auto")` instance that actually dispatches a
routed call launches its own private `macos-harness-agent` child process,
connected over an inherited, validated UNIX-domain socket pair that only
that Python process holds either end of. There is no shared daemon, no
well-known socket path, and no pidfile — nothing for another process on
your machine to discover or connect to. The harness confirms the child's
actual PID in its first `ping` response before routing any call to it.

```python
mac = MacOS(backend="native")
try:
    ...
finally:
    mac.close()

# or, equivalently:
with MacOS(backend="native") as mac:
    ...
```

`close()` stops and reaps the private accessibility agent and the disposable
pointer helper, then closes their socket or pipe. It is idempotent and also
cleans up the pointer on the default `python` backend. Dropping an instance
or exiting the interpreter runs the same cleanup through finalizers, but use
`close()` or a context manager when cleanup must finish before returning.
The CLI does this for its preloaded instance on normal return, errors, and
interruptions, even if a program retains or replaces the `mac` variable.

Only the pointer position and other in-memory context need remain between
actions. An explicit `mac.move()` or `mac.show_pointer()` can recreate the
pointer after cleanup. Further native-routed calls on a closed instance still
raise `MacOSError`; construct a new `MacOS()` to use `native`/`auto` again.

Cleanup never closes app windows, documents, or human handoffs. A receipt
records an action and its target process, not ownership of the target's UI
or proof that a document is saved. Do not discard an existing window based on
its title, age, or appearance. Reopening a saved document does not recover
unsaved edits. Resume app work by observing its current state again; save
only safe task context, never credentials or unsent form values.

The harness resolves which executable to launch, in order: an explicit
`MACOS_HARNESS_AGENT_BIN` path (must already exist and be executable, or the
launch fails immediately with no fallback to the tiers below), then the
binary bundled inside the installed package, then a fresh local SwiftPM
release build from `native/macos-harness-agent/` — rebuilt only when
missing or stale against that package's own sources, and only at this third
tier; the first two never trigger a rebuild. PyPI wheels ship a universal2
(arm64 + x86_64) build of the agent already, so most installs never reach
the third tier; building it yourself requires the Xcode Command Line Tools.

Only a fixed, narrow set of calls ever cross the socket: `list_apps`, the
`ax.query`/`ax.query_all` search, `ax.press`, and the element
primitives `ax.get`/`ax.get_attributes`, `ax.set`, and `ax.perform` once you
already hold an `element_index`. Screenshots, keyboard and pointer input, the
focus sample behind `key`/`click`/`type` receipts, the animated pointer
overlay, AppleScript, full app-state snapshots, and any unrouted or
parameterized AX call stay local to the Python process on every
backend. An `element_index` returned by a native query is not a raw
agent-side number — the client interns it into the same monotonic element
registry local queries use, so `ax.get`/`ax.set`/`ax.perform` accept it
exactly like a Python-minted index, and a stale index still raises instead of
silently aliasing a different element. The two reads keep the contracts the
Python backend gives them: `ax.get` is one checked read, so a read the app
refuses raises (`timeout` when it did not answer, `ax.error` otherwise) and
`set`/`toggle`/`equals` never judge a state from a value that was never
read; `ax.get_attributes` is a bulk sample where an unreadable attribute is
`None`. Query results include completeness metadata. The client and agent use
protocol version 2; an older configured agent is rejected at the handshake
and must be rebuilt or replaced. Each `ax_press` request includes
`action_deadline`, a macOS monotonic timestamp in seconds, or JSON `null`
for the raw zero-timeout single attempt. The agent checks the deadline before
searching and again after reading the frontmost app.

## How it works

```text
                              one persistent Python process
                                           │
                    ┌──────────────────────┼──────────────────────┐
                    │                      │                      │
                 mac.*                  browser.*          Path / subprocess
                    │                      │                      │
        ┌───────────┼───────────┐     Browser Harness        files + shell
        │           │           │            │
    CGWindow     CGEvent      AX + Apple      CDP
   screenshots    to PID       Events          │
        │           │           │          real Chrome
        └───────────┴───────────┘
                    │
              native + Electron apps
```

- Captures one app window through ScreenCaptureKit, behind other windows or
  on another Space, without bringing it forward
- Sends keyboard and coordinate input directly to an app PID, one harness
  run at a time per app, so parallel agents that each name their window
  never mix their keys
- Draws an animated, click-through pointer at the system cursor size without
  moving your real cursor
- Exposes raw Apple Accessibility and Apple Events when vision is not enough
- Uses Browser Harness for the real, logged-in browser
- Keeps ordinary Python and the local filesystem within reach
- Wraps mutations in `mac.do` for a receipt, optional verification, and
  idempotency — see [Machine-first](#machine-first-macdo-for-mutations-raw-primitives-underneath)
- Can hand a fixed set of Accessibility calls to a supervised native agent
  over a local socket; off by default, see [Native backend](#native-backend)
- Declares an explicit human handoff at a known authentication boundary
  instead of guessing from a timeout — see [Human handoff](#human-handoff-for-authentication-boundaries)
- Can keep one loaded process ready for a shell's next step, which then skips
  loading the harness; see `macos-harness skill spare`

## Permissions and privacy

`macos-harness doctor` reports the macOS permissions actually needed. The harness
never activates a target app on its own (`mac.activate()` is explicit and reports
the observed result) and never moves the physical pointer.

Telemetry is off by default. Nothing is sent until you run `macos-harness
telemetry enable`, and a kill switch always wins even after that:
`DO_NOT_TRACK=1`, `MACOS_HARNESS_TELEMETRY=0`, or `ANONYMIZED_TELEMETRY=0`
disables it regardless of the stored setting, and no environment variable can
force it back on. Once enabled, each CLI invocation sends one event carrying
a persistent random install ID (generated locally, not derived from any
hardware or user identifier) plus the command category, success, duration,
package version, Python `major.minor`, OS, CPU architecture, and detected
coding-agent client (Codex, Claude Code, Cursor, Gemini CLI, or opencode). It
never carries prompts, app names, screenshots, UI text, scripts, paths, or
window titles. Config lives at `$MACOS_HARNESS_HOME/telemetry.json` (default
`~/Library/Application Support/macos-harness/telemetry.json`, mode `0600`);
events go to PostHog EU (`https://eu.i.posthog.com`), and an endpoint
override is honored only when it is HTTPS.

```bash
macos-harness telemetry enable    # opt in
macos-harness telemetry status    # see exactly what would be sent, and where
macos-harness telemetry disable   # opt back out
```

Experimental. Requires macOS 13+ and Python 3.11 or newer (tested
3.11-3.14). [MIT licensed](LICENSE).
