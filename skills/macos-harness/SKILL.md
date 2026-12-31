---
name: macos-harness
description: "Drive native/Electron macOS apps, dialogs, menus, file prompts, cross-app steps. Web: browser skill."
---

# macOS Harness

Use the typed tools: the syntax below is all of it, so skip `--help`. Each action waits for the window to settle and prints what changed (a picture when only pixels did): follow it with no `mac_state`, `mac_see`, wait or sleep.

```bash
mac_launch App  # start it in the background, first
mac_state App  # its window as text, each line with an id; --no-diff for all of it again
mac_state App --query words  # finds controls out of view too
mac_goto App "Home" --then "Settings > Privacy"  # screens it knows, each printed whole, also under other windows
mac_tour App  # picture every screen; what changed since the last build
mac_press App --state-id 12  # or --title "Whole label", or --text words
mac_set App "new text" --state-id 7  # a field; true/false a checkbox; a number a slider
mac_type App "text"; mac_key App cmd+s --repeat 1; mac_menu App "File > Export"
mac_steps App -j '{"steps":[{"op":"press","text":"Attach"},{"op":"choose_files","files":["/abs/a.jpg"]}]}'  # file picker
mac_wait App -j '{"for":{"state":"present","text":"Done"},"timeout":60}'
mac_see App; mac_windows App; mac_open_files App -j '{"files":["/abs/path"]}'
mac_scroll App -j '{"delta_y":-600}'
mac_route App run --name saved-flow  # one launch or state names that does your task: start with it
```

Launch names screens `mac_goto` knows. Changing an app's UI? `mac_tour` it before and after (`routes`). `--window-id` picks a window.

Send known steps as one `mac_steps`, with ids from one `mac_state`. Actions take `--after see` for a picture, and `expect`. Other shells: `macos-harness call press App '{"text":"Save"}'`; in a virtual Mac `macos-harness --vm NAME call goto App '{"screen":"Home","then":["Tasks"],"after":"see"}'`: same tools, arguments as JSON. No secrets in arguments unless he allows it: `credentials`.

Python for what these lack (`skill signatures`): `macos-harness -c 'print(mac.do.status_item("Open App", app="App"))'` (menu bar icon), `run flow.py`, or a heredoc; `mac` is preloaded.

## Receipts

In Python, change things through `mac.do.*`. `postcondition=` proves the effect; `once=` guards what you cannot repeat.

## Focus

- Only `mac.activate(app)` brings an app forward, and with an Agents display only an app agents own: one `mac.launch` started. A target that comes forward itself raises `FocusChangedError`; never move focus back.
- Never launch a closed app or open a URL scheme when focus is forbidden.
- After one verified failure, switch mode or stop; never repeat keys or clicks.
- Never close or quit what you did not open.

Touch ID, a code off his card or device, or an approval only he can give: print `mac.handoff(reason="authentication_required", app=...)` and end the turn. A CAPTCHA, a texted or mailed code or a passkey prompt (take the password way in) is yours. `macos-harness doctor` only after a permission error.

## References

`macos-harness skill <name>`:

- `signatures`: every call
- `receipts`: outcomes, errors, once tokens, logs
- `ax-search`: roles, scopes, matching, waits
- `invariants`: cleanup, focus, input, windows
- `routes`: screens an app knows, tours, saved navigation
- `data-first`: app data, photos; prove saves
- `diagnostics`: failures
- `handoff`: the call
- `credentials`: logins
- `native-backend`: optional backend
- `vm`: apps off his screen
- `spare`: warm Python steps
