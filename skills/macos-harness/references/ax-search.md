# Accessibility search

`mac.ax` also reaches AutoFill sheets and system popovers outside the target:

```python
mac.ax.press("Not Now", role="button", all_apps=True)
```

## Roles

- `role=` takes an AX name (`AXButton`) or words (`pop up button`); a typo raises naming the nearest. Never pass both `role` and `search_key`.
- `role="window"` lists windows; `mac.windows(app)` gives ids.
- Closed-menu items: `role="menu item"` (press only, no click). Same-named items in two menus: `mac.do.menu("Window > Close", app=)`. Menu bar icons: `mac.do.status_item("Quit", app=, name=)`.

## Scope

Exactly one of `app=`, `all_apps=True`, `apps=` (one selector or an iterable; `apps="Safari"` is one). `mac.do` mutations need one. Cross-process calls need non-empty text or an exact selector.

## Matching

- `text` is a substring (`"Allow"` matches `"Don't Allow"`); a single exact title/description among several wins, then the one enabled match, and a control over a menu bar title. Otherwise it fails closed listing every match.
- `title=`, `identifier=`, `description=` match whole attributes, case included. `all_apps` sweeps are often incomplete; give exact selectors one app: `mac.ax.press(title="Allow", role="button", app="UserNotificationCenter")`.
- Default attributes exclude `AXValue`: read with `ax.get`. Secure fields never expose values.

## Completeness

Results carry `complete` and `visited`. Unset, `limit` and `max_nodes` cut nothing; one you pass, a failed read or a skipped process makes a search incomplete: raise or drop the limit, or narrow the scope until `complete` is true.

## Waits and presses

- `mac_wait`, `expect` and a `present` condition hold once anything matches, one or several, and find a field by the text it holds. `gone` waits for all of them.
- `mac.ax.wait` polls until exactly one match; several fail closed, naming each match's `window_id`. `window_id=` or `within=` (a match, as a sheet's) searches only there, on `wait`, `wait_gone`, `press` and `do.press`/`set`/`toggle`/`fill`. Timeouts list `elsewhere` and `nearest` labels.
- `wait_gone` needs two complete empty searches an `interval` apart; an exiting app counts as gone.
- `press` never activates; a control without `AXPress` gets an element click instead (`via: "click"`).

## Handles

- Element indexes and screenshots last one run; an index only until the next search. Pass matches across runs; twins raise naming each `window_id`: `{**match, "window_id": id}`.
- AXError -25204 (app did not answer) may still have acted: look before retrying. An element gone right after its action counts as done.
