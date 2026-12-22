---
name: macos-harness
description: "Drive native/Electron macOS apps, dialogs, menus, file prompts, cross-app steps. Web: browser skill."
---

# macOS Harness

Use the typed tools: the syntax below is all of it, so skip `--help`. Each action waits for the window to settle and its reply prints what changed (a picture when only pixels did): do not follow it with `mac_state`, `mac_see` or a wait. Never sleep.

```bash
mac_launch App                        # start it in the background, before anything else
mac_state App                         # its window as text; lines start with an id; --no-diff for all of it again
mac_state App --query words           # finds controls scrolled out of view too
mac_press App --state-id 12           # or --title "Whole label", or --text words
mac_set App "new text" --state-id 7   # a field; true/false a checkbox; a number a slider
mac_type App "text"; mac_key App cmd+s --repeat 1; mac_menu App "File > Export"
mac_steps App -j '{"steps":[{"op":"press","state_id":12},{"op":"key","key":"return"},{"op":"type","text":"hi"}]}'
mac_wait App -j '{"for":{"state":"present","text":"Done"},"timeout":60}'
mac_see App; mac_windows App; mac_open_files App -j '{"files":["/abs/path"]}'
mac_scroll App -j '{"delta_y":-600}'
mac_route App run --name saved-flow   # when launch or state names a saved flow that does your task, start with it
```

Send every step you already know as one `mac_steps`, with ids from one `mac_state`. Every action takes `--after see` for a picture, and `expect`. Other shells: `macos-harness call press App '{"text":"Save"}'`; in a virtual Mac `macos-harness --vm NAME call press App '{"text":"Save"}'`, the same tools and arguments as JSON. Never put secrets in tool arguments unless the owner explicitly allows it for that task: `credentials`.

Python only for what these lack (`macos-harness skill signatures`): `macos-harness -c 'print(mac.do.status_item("Open App", app="App"))'` chooses from an app's menu bar icon, `run flow.py`, or a heredoc; `mac` is preloaded.

## Receipts

In Python, changes go through `mac.do.*`. `postcondition=` proves the effect; `once=` guards an action you cannot repeat.

## Focus

- Only `mac.activate(app)` brings an app forward, and with an Agents display only an app agents own: one `mac.launch` started. A target that comes forward itself raises `FocusChangedError`; never move focus back.
- Never launch a closed app or open a URL scheme when focus is forbidden.
- After one verified failure, switch mode or stop; never repeat keys or clicks.
- Never close or quit what you did not open.

Touch ID, a code read off his card or device, or a sign-in approval only he can give: print `mac.handoff(reason="authentication_required", app=...)` and end the turn. A CAPTCHA, a texted or mailed code (Messages broker, Gmail) or a passkey prompt (take the password way in) is yours to finish first. `macos-harness doctor` only after a permission or connection error.

## References

`macos-harness skill <name>`:

- `signatures`: every call and its arguments
- `receipts`: outcomes, errors, once tokens, logs
- `ax-search`: roles, scopes, matching, waits
- `invariants`: cleanup, focus, input, windows
- `routes`: saved navigation
- `data-first`: read app data; prove saves
- `diagnostics`: failures
- `handoff`: the call
- `credentials`: logins
- `native-backend`: optional backend
- `vm`: apps off his screen
- `spare`: warm Python steps
