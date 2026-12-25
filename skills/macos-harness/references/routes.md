# Saved navigation

## Screens

`mac_goto App "Name" --then "Other"` shows each screen by the fewest known steps and prints it whole; lines every screen shows alike are printed once, first, so one call reads many pages. A name it does not know lists the ones it does. Each step is checked; one that leads elsewhere stops there, prints what shows instead and exits 1. Go on from there by hand; with `--then` it goes on to the next screen itself.

- The screens come from the app's own list, and from what agents press: a press, menu item, tab or sidebar row is kept only when the next screen shows that going there is all it did. What may change something is not kept, so `mac_goto` never sends it.
- With a menu, sheet or dialog open it sends nothing: answer that first.
- A way that leads elsewhere is kept as leading there; one whose control is gone twice is dropped. Taking the new way once keeps that one.
- One map serves all of an app's builds and test copies. Password managers and browsers get none.
- `after: see` adds pictures, four screens to a sheet.

An app you build lists its screens in `Contents/Resources/screens.json`; every one is then known from the first run, with its window closed too:

```json
{"screens": [{"name": "Vocabulary", "in": "Settings", "link": "app://settings/vocabulary"}],
 "looks": {"dark": ["-AppAppearance", "dark"]}}
```

A link must open its page without bringing the app forward and change no data. `looks` are the launch arguments that start one process in that look. Links are used only in an app agents own, with one copy running.

## Tours

`mac_tour App -j '{"screens":["Home","Settings > Vocabulary"],"looks":["light","dark"]}'` goes to each screen, pictures it to the end of its scrolling, and compares it with the newest tour of another build: pixel by pixel, and word by word. It prints what changed on each screen, with what moved or was resized in points and the colors before and after, and attaches those places, old beside new. That is the measuring done: read the sheets, no pixel work of your own.

- Tour the running build before you build over it: that is what the next one is compared with. Use the same data for both, or the data shows as changes.
- Unset `screens` is every known one. `looks` takes the names the app's `screens.json` lists, and starts the app again for each, so only an app agents own.
- What moves by itself, such as a spinner, is left out and its screen named. A place where only a count or a time differs is listed apart. A tall thin change on the right edge of a scrolled page is taken for its scroll bar.
- A long list is pictured at its start and its end, and named.
- The tours of an app's newest two builds are kept.
- `against` takes an earlier tour's folder; `none` only takes pictures, whose paths it prints.

## Replay

`mac.route.run(name, app=exact_bundle_id, timeout=30)`: read `status`, `at`, `error`, `check`, `steps_run`. No retry, resume or rollback, and each run may repeat input: inspect state before running again. `dry_run=True` validates without input.

## Record

```python
with mac.route.record(name, app=exact_bundle_id, entry=entry, goal=goal) as rec:
    rec.press(...); rec.click(...); rec.reveal(...); rec.set(...); rec.toggle(...); rec.fill(...)
    rec.key(...); rec.type(...); rec.menu("File > New"); rec.menu_search("new note")
    rec.status_item("Open App", name=None); rec.window("close", title="Untitled")
```

- Only `rec.*` calls are recorded; keep the handle on its thread. A failed step prevents saving.
- Press, click, key, menu, menu_search and status_item need a postcondition; reveal checks itself.
- `click` aims at the control's center (never a raw point), for controls that ignore a press. `reveal` scrolls it into view first.
- `set` takes a boolean, number or text. Text on a pop up button opens it and picks the item of that title; it does nothing when the button already reads it. Text into a secure field is refused.
- Selectors are saved verbatim: no secrets.

## Finding a control

A target is a role plus one exact `title`, `identifier` or `description`. When that is not one control:

- `loose=True`: numbers, times, month and weekday names in the label may change (`"Inbox (3)"` finds `"Inbox (12)"`).
- `contains=True`: the text is a part of a longer label (`"Call the harbor master"` finds `"Select, Urgent, Todo, Call the harbor master, Today"`); with `loose`, after its numbers and dates are freed.
- `placeholder="Find a page"`: a field that has nothing else to go by, by its placeholder text.
- `title=mac.route.input("project")`: a label each run supplies as an input; the route saves only the name. Works for targets and conditions, so a goal can check the very item a run named.
- `mac.route.equals(mac.route.input("theme"), role="pop up button", title="Theme")`: an `equals` condition compares text too, here the text the run chose.
- `within={"role": "group", "title": "Account"}`: the label inside that control (same keys, nestable).
- `within=..., index=1` with no label: the second control of the role inside it. The count is saved; a run refuses once the count differs.

Every form must find exactly one control; two or more stop the run (`bad_request`) and nothing is pressed. Press, click, reveal, set, toggle and fill take every form.

Conditions: `present`/`gone`/`equals` from `macos_harness`, or `mac.route.present(...)`, `.gone(...)`, `.equals(value, ...)` with `loose` and `within`, for entry, goal or a step's postcondition.

## Watch

`watch = mac.route.watch(name, app=, entry=, goal=)` records the person doing the task once; they end it with Control-Option-Command-Period (or `watch.stop()`, or a `timeout=` you pass); `watch.wait()` returns `saved` with `path`, `steps`, or `unsaved` with `error`. Saved only if `goal` holds.

- A press-able control becomes press, anything else the route can find becomes click; one clicked after scrolling gets a reveal first. A title bar button becomes window, a status item and its menu status_item, a pop up's item a set, a shortcut of exactly one menu item menu_search.
- Controls without a unique label are kept loosely or inside their nearest labeled ancestor, by label or position.
- A secure field becomes a `secret` step; replay stops there with status `handoff`. macOS hides the stop hotkey while that field has focus.
- Right clicks, modifier clicks, double clicks on rows, drags, mouse-moved sliders, accent keys and unlocatable controls make it save nothing; it also stops if it falls behind: ask the person to go a little slower.
- Needs only Accessibility; a refused listener names Input Monitoring.

## Forms

`inputs={"domain": text}` on record and run; `rec.fill("domain", identifier="domain-field")`, `rec.type(parameter="query")` or `rec.set(parameter="theme", role="pop up button", title="Theme")`. Only the parameter name is saved; replay rejects missing or extra names. `mac.route.list(app=)` shows required `inputs`, and names any file that does not load with its `error`.
