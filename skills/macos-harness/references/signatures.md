# Signatures

Parameters after `*` are keyword-only. A wrong keyword's `TypeError` ends with the real signature.

CLI: `macos-harness see APP_OR_PID --path out.png [--window-index 0 | --window-id N]`; `macos-harness run FILE.py [--arg NAME=VALUE ...]` (strings in `args`); `-c 'CODE'`; `--json-errors`; `apps [NAME]`; `state APP [--query WORDS]` (compact text); `tree APP` (the whole tree as JSON, often very long); `call TOOL APP 'JSON'`; `tools`; `menus APP "words"`; `sdef APP`; `files`, `file-info PATH`, `photos [NAMES] --since D --until D --person P --sheet PNG --export DIR --jpeg`, `shortcuts [NAME --input F --output F]`.

`MacOS(*, backend=None, agent_id=None)`; `--agent-id NAME` or `MACOS_HARNESS_AGENT_ID` names the caller's pointer (1–64 chars, one per parallel agent). In an omp shell the default is that agent's own name, so ids `mac_state` printed work here; `mac.state` then prints whole windows unless `diff=True`.

## Primitives

```text
mac.state(app, *, query=None, window_id=None, diff=True, max_nodes=None)
mac.text(app, *, query=None, window_id=None)
mac.see(app=None, *, window_index=0, window_id=None, display=None, region=None, path=None, max_width=1280, max_height=1280, crop=None, zoom=1.0, show_pointer=False, after_change=False, timeout=10.0, settle=0.15)
mac.wait_change(app=None, *, window_index=0, window_id=None, region=None, by="pixels", timeout=30.0, settle=0.15)
mac.key(key, *, app=None, window_id=None, repeat=1)
mac.type(text, *, app=None, window_id=None)
mac.click(x=None, y=None, *, element=None, app=None, window_id=None, screenshot=None, button="left", clicks=1, coordinate_space="screenshot", modifiers=None)
mac.hover(x=None, y=None, *, element=None, app=None, window_id=None, screenshot=None, coordinate_space="screenshot")
mac.scroll(delta_y, delta_x=0, *, app=None, window_id=None, screenshot=None, unit="pixel", x=None, y=None, coordinate_space="screenshot")
mac.drag(from_x, from_y, to_x, to_y, *, app=None, window_id=None, screenshot=None, button="left", coordinate_space="screenshot", duration=0.25, steps=12, modifiers=None)
mac.move(x, y, *, app=None, screenshot=None, coordinate_space="screenshot", duration=0.16)
mac.script(source, *, language="AppleScript", timeout=None)
mac.sdef(app)
mac.activate(app=None, *, timeout=0.5)
mac.launch(app, *, timeout=15.0, window=True)
mac.quit(app, *, timeout=10.0, force=False)
mac.relaunch(app, *, timeout=15.0, window=True)
mac.frontmost()
mac.windows(app=None, *, all_layers=False)
mac.wait_for_window(app=None, *, title=None, timeout=2.0, all_layers=False)
mac.place(app=None, *, window_index=0, window_id=None, x=None, y=None, width=None, height=None, display=None)
mac.menus(app, path=None)
mac.menu_index(app, *, refresh=False)
mac.menu_search(text, *, app, limit=None, refresh=False)
mac.notifications()
mac.list_apps()
mac.show_pointer()
mac.hide_pointer()
mac.handoff(*, reason, app)
```

- `app` takes a name or pid; a name matching several processes warns: pass the pid or `window_id`.
- Input that takes focus or keys from the person waits for a 450 ms pause in their input; after 2.5 s it raises `timeout`, reason `person_active`, having sent nothing.
- `see(crop=(x, y, w, h), zoom=2)` captures part of a window; `see(display=0)` or `region=` captures the screen composited, with `shows` listing visible windows.
- `place` moves/resizes via Accessibility without activating.
- `wait_change` / `see(after_change=True)` measure from the picture taken before your last input in this process; with none (a new CLI process) they measure from now and say so (`baseline_reason: "no_picture"`, `baseline_note`): call them in the same process as the input. A long-lived host keeps pictures across calls through `MacOS.before_input_store`.
- `key` names: `return`, `page-down`, `f5`, `slash`, `minus`, or one character after modifiers joined by `+` (`cmd+-`, `cmd+?`); every `menus` shortcut works.
- `mac.scroll`: negative `delta_y` scrolls down; pixels unless `unit="line"`. It returns `scrolled` (did the scroll bars move; None where none show) and `scroll_position`.
- `drag` returns `click`'s result plus `start`; `ax.set` returns the value read back (never a secure field's), `window_id` and `frontmost`; `ax.perform` returns `window_id` and `frontmost`.
- `modifiers="shift"` (or `"cmd+shift"`, or a list) on `click`, `drag`, `do.click` shift-clicks or command-clicks. `hover` posts a mouse-moved event to the window (tooltips, hover menus, web `:hover`); `move` only moves the overlay.
- `mac.menu_index(app)` caches every menu item per app version; `mac.do.menu_search` picks the single best match and refuses ties, submenus, disabled items.
- `mac.notifications()` lists banners with `actions`; `mac.ax.perform(note["element"], "Close")` dismisses one.
- One process at a time holds ScreenCaptureKit; others fall back to `screencapture`.

## AppleScript

Shell `osascript` lacks the harness's Accessibility (`-25211`); run the source through `mac.script`. Name processes by `unix id`, not name:

```python
mac.script('tell application "System Events" to click button "OK" of window 1 of (first process whose unix id is 4242)')
```

`mac.sdef(app)` reads the app's dictionary (`commands`, `classes`, `enumerations`) without launching it; none raises `unsupported_op`: use System Events.

## State and text ids

`print(mac.state(app))` lists one control a line (`[12] button "All Clear"`). Ids persist across runs for the same `agent_id` and app launch; `state[12]` refuses an id whose role or label changed since your last printed look (any change, for an unlabeled control); a value, selection or enabled change alone is fine. With an `agent_id`, later looks print only changes; `diff=False` prints all. `query=` lists the lines with that text, or with all its words, and what is around them; when there are none, those with some of its words, alone, and which words nothing has.

```python
s = mac.state("Calculator")
for key in (9, 12, 13, 24):
    mac.ax.perform(s[key], "AXPress")
```

`mac.text(app)` OCRs the window (Screen Recording, ~0.3 s) where accessibility names nothing, such as iPhone Mirroring: `text[3]` is a match for `click(element=)` / `do.click(element=)` only.

## Across runs

- `screenshot="<png>"` on `click`, `drag`, `scroll`, `move`, `ax.at`, `do.click` maps an earlier `see`'s pixels; a moved window raises `window.changed`.
- Pass a printed match (not an index) to reuse an element later: `mac.ax.perform({"pid": 4512, "role": "AXButton", "title": "Save"}, "AXPress")`; none or several found raises `element.unknown`.
- A control exposing no `AXPress` (SwiftUI rows) is clicked at its center by `ax.press`, `do.press` and `do.toggle`, with every click guard; the receipt says `via=click`. A press that failed with an AX error is never clicked: its error names the `click(element=)` call to send once a look shows it did nothing.

## Accessibility

```text
mac.ax.at(x, y, *, app=None, screenshot=None, coordinate_space="screenshot")
mac.ax.get(element_index, attributes="AXValue")
mac.ax.set(element_index, attribute, value)
mac.ax.perform(element_index, action="AXPress")
mac.ax.query(text=None, *, app=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, limit=None, max_nodes=None)
mac.ax.query_all(text=None, *, app=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, limit=None, max_nodes=None)
mac.ax.wait(text=None, *, app=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, max_nodes=None, timeout=5.0, interval=0.1, window_id=None, within=None)
mac.ax.wait_gone(text=None, *, app=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, max_nodes=None, timeout=5.0, interval=0.1, window_id=None, within=None)
mac.ax.press(text=None, *, app=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, max_nodes=None, timeout=5.0, interval=0.1, window_id=None, within=None)
```

Rarer keywords: `help(mac.ax.query)`. `perform` takes an app's own action by name (`"Close"`).

## Receipted operations

```text
mac.do.press(text=None, *, app=None, element=None, all_apps=False, apps=None, role=None, title=None, identifier=None, description=None, max_nodes=None, timeout=5.0, window_id=None, within=None, postcondition=None, once=None, dry_run=False)
mac.do.set(value, *, app=None, element=None, all_apps=False, apps=None, role=None, text=None, title=None, identifier=None, description=None, attribute="AXValue", timeout=5.0, window_id=None, within=None, postcondition=None, dry_run=False)
mac.do.toggle(desired, *, app=None, element=None, all_apps=False, apps=None, role=None, text=None, title=None, identifier=None, description=None, attribute="AXValue", timeout=5.0, window_id=None, within=None, postcondition=None, dry_run=False)
mac.do.fill(value, *, app, element=None, role=None, text=None, title=None, identifier=None, description=None, window_id=None, within=None, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.key(key, *, app, window_id=None, repeat=1, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.type(text, *, app, window_id=None, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.paste(text=None, *, app, html=None, rtf=None, tsv=None, files=(), window_id=None, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.open_files(files, *, app, timeout=10.0, postcondition=None, once=None, dry_run=False)
mac.do.choose_files(files, *, app, timeout=10.0, postcondition=None, once=None, dry_run=False)
mac.do.click(x=None, y=None, *, element=None, app, window_id=None, screenshot=None, button="left", clicks=1, coordinate_space="screenshot", modifiers=None, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.menu(path, *, app, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.menu_search(text, *, app, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.status_item(path=None, *, app, name=None, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.window(action, *, app, window_id=None, window_index=0, timeout=5.0, postcondition=None, once=None, dry_run=False)
mac.do.reveal(element, *, app, timeout=5.0, once=None, dry_run=False)
mac.do.run(source, *, language="AppleScript", args=(), timeout=None, postcondition=None, once=None, dry_run=False, capture_output=False)
mac.do.expect(condition)
mac.do.expect_any(outcomes, *, timeout=5.0, interval=0.1)
mac.do.steps(steps, *, app)
mac.do.recall(once)
mac.do.history()
mac.timeline()
```

- Conditions: `present(...)`, `gone(...)`, `equals(..., value=, attribute="AXValue")` from `macos_harness.receipts` (preloaded).
- `do.press(element=state[12], app=)` presses a match directly (~50 ms, works in background windows); `do.set`, `do.toggle` and `do.fill` take `element=` too.
- `window_id=` (from `mac.windows`) or `within=` (a match, as a sheet's) searches one window or element: `do.press("Save", app=, window_id=8652)`.
- `do.window("close"|"minimize"|"zoom")` waits for the effect; a save sheet fails with its buttons in `exc.details["buttons"]`.
- `do.reveal(match)` scrolls a match into view for `click(element=)`.
- `do.steps([{"op": "press", "text": "7"}, {"op": "key", "key": "return"}], app=)` runs verbs in order, stops at the first failure, returns a `StepsResult`.

## Routes and diagnostics

```text
mac.route.record(name, *, app, entry, goal, timeout=None, inputs=None)
mac.route.watch(name, *, app, entry, goal, timeout=None)  # -> RouteWatch: .wait(), .stop() -> WatchResult
mac.route.run(name, *, app, timeout=None, dry_run=False, inputs=None)
mac.route.list(*, app)
mac.status(app_or_receipt)
mac.inspect(app_or_receipt, *, max_depth=None, max_nodes=None, include_values=False, screenshot=False)
mac.diff(before, after)
mac.diff_windows(before, after)
mac.logs(receipt_or_time_pair, *, app=None, subsystem=None, category=None, level="info", limit=None, timeout=None, max_bytes=None)
mac.crashes(receipt_or_time_pair, *, app=None, limit=None, max_files=None)
mac.sample(app_or_receipt, *, duration=1, timeout=None, max_bytes=None)
mac.explain(receipt, *evidence)
```

## App data

```text
mac.data.find_files(query=None, *, name=None, kind=None, content=None, onlyin=None, limit=None, timeout=None)
mac.data.file_info(path)
mac.data.shortcuts()
mac.data.run_shortcut(name, *, input=None, output=None, output_type=None, timeout=None)
mac.data.read_defaults(domain, key=None, *, current_host=False)
mac.data.read_plist(path)
mac.data.query_sqlite(path, sql, params=(), *, immutable=False)
mac.data.wait_file(path, *, contains=None, since=None, timeout=10.0)
mac.data.wait_value(read, expected, *, timeout=10.0)
```
