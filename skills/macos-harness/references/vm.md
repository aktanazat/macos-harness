# Disposable VMs

A throwaway macOS guest with its own screen, focus and clipboard; no window on this Mac.

```bash
macos-harness vm create t1                 # clone the base, about a second
macos-harness vm start t1                  # boot; returns when the guest answers
macos-harness vm snapshot t1 clean         # right after the first start: memory included
macos-harness --vm t1 call launch Calculator           # every typed tool, its arguments as JSON
macos-harness --vm t1 call press Calculator '{"title":"7"}'
macos-harness --vm t1 -c 'print(mac.launch("Calculator"))'
macos-harness --vm t1 see Calculator --path ~/shots/calc.png   # saved on this Mac
macos-harness vm reset t1 --to clean       # back to the snapshot in seconds
macos-harness vm suspend t1               # save its memory and stop
macos-harness vm start t1                  # resume where it was, about 3 s
macos-harness vm delete t1                 # the VM, its snapshots, its files
macos-harness vm put t1 ~/Applications/MyApp.app      # lands in the guest's /Applications
macos-harness vm put t1 ~/notes/sample.txt --to ~/Documents
macos-harness vm start t1 --source ~/Developer/macos-harness   # run this checkout in the guest
```

- `--vm NAME` works with `-c`, stdin, `call` and every command but `repl`, `spare`, `telemetry`, `vm`, `mcp`, `serve`, `tools` and `allow-secret-input`. A route is recorded in a guest by one program with `mac.route.record`; `call route` there runs and lists the guest's own routes. Files a program writes to its temp dir come back under `~/Library/Application Support/macos-harness/vms/NAME/files/` and stay until `vm delete`; only paths there reach the guest. `see --path FILE` saves the picture and its capture record at FILE on this Mac.
- Reset with `--to`: take a `clean` snapshot after the first start and `reset --to clean` between tasks, which restores its memory in seconds. A bare `reset` clones the base again and, if the VM ran, boots it from scratch, and takes a new network address.
- `mac.activate(app)` is safe in the guest.
- `vm put` of a dev build re-signs it ad hoc and lists `dropped_entitlements`. Quit the app in the guest before putting a new build.
- To bring a file out: `shutil.copy(path, os.environ["TMPDIR"])`; files of any size stream back. No sound devices.
- `stop` cuts power (unsaved app state lost; discards suspended memory), but only once the guest says it flushed its disk; it waits for that as long as it takes, and fails with the VM still running if the guest's connection fails or tart stops running the VM. `stop --no-flush` cuts the power without the flush, for a guest that cannot answer. `delete` skips the flush. `create --from` and base resets refuse a running base.
- `start` waits as long as the guest takes to answer, a `--vm` run or `vm put` as long as the guest takes to accept, and `stop`/`suspend` as long as tart takes to let go of the VM, each saying on stderr every 10 s what it waits for. They fail at once when no tart process runs the VM, and `start` when its tart process exits, with what tart said. `--timeout` on `start`, `stop`, `put` and with `--vm` bounds the wait.
- A guest whose `vm serve` is gone (its Terminal window closed, its user logged out) refuses or drops connections, as a starting guest does. If it accepted one since tart started the VM, `--vm`, `put`, `stop` and `start` fail with `vm.guest_failed` after two such tries in a row, about half a second; restart it with `vm stop NAME --no-flush` and `vm start NAME`. A guest that has accepted none since tart started it, as after a raw `tart run`, counts as still starting and is waited for; give `--timeout`.
- Each `vm create` gives the VM its own machine identifier. VMs made before share the base's: `start` refuses to resume one of them while another runs, because macOS would refuse that restore and tart's failed try leaves the VM unable to resume; suspend or stop the running one first. Booting them side by side works.
- At most two macOS guests run at once on a Mac, counting those of UTM, Parallels and any other app on Apple's Virtualization framework; Linux and Windows guests do not count. A third `vm start` fails at once with what tart said (`VZErrorDomain` code 6, `VZErrorVirtualMachineLimitExceeded`). Suspend or stop one first.
- The guest runs this Mac's harness, or with `--source` that checkout: each call sends its digest, and the code only when the guest does not hold that version; the guest server stays the installed version. A later `vm start` without `--source` keeps the checkout; `--no-source` has the guest run its own.
- A run with no answer after 10 s says on stderr what permission the guest's screen asks for: answer with `--vm NAME call press UserNotificationCenter '{"title":"Allow"}'`.
- `start`, `stop`, `suspend`, `snapshot`, `reset` and `delete` take no lock: run them on one VM from one agent at a time.

## The base

`macos-harness-base` (or `--from`) must auto-login, have this harness with the native agent bundled, have run `macos-harness vm install-guest`, and have Terminal granted Accessibility and Screen Recording. Shut it down cleanly.

Rebuild: `scripts/build-universal-agent.sh` (after any test run), `uv build --wheel` (not bare `uv build`), check `zipinfo` lists `macos_harness/bin/macos-harness-agent` as `-rwxr-xr-x`, install it in a clone with `uv tool install --offline --reinstall-package macos-harness --python <version from uv-receipt.toml>`, check `MacOS(backend="native").list_apps()` there, `vm stop`, then `tart clone` over the base with `--overwrite`.

A guest whose harness predates streamed runs answers `--vm` with "too old to stream a run" and takes runs only from a host of its time: deliver the wheel with `uvx --from 'git+https://github.com/aktanazat/macos-harness@e5c0f90' macos-harness vm put NAME WHEEL --to /private/var/tmp`, run the same `uv tool install` through that host's `--vm NAME -c`, then `vm stop` and `vm start` it so `vm serve` restarts on the new code.

## Limits

- tart on `PATH` or `MACOS_HARNESS_TART`; calls run with `TART_NO_AUTO_PRUNE=1`. The guest's address is read from `/etc/bootptab` and `/var/db/dhcpd_leases`, as `tart ip` reads it, so VMs on tart's default shared network only.
- The guest listens on port 47821 to this Mac only, without a password; treat it as untrusted.
- `repl`, `spare`, `telemetry`, `vm`, `mcp`, `serve`, `tools`, `allow-secret-input` refuse `--vm`.
- Each create and base reset takes a new network address held a day; a few hundred a day exhaust the pool, and `start` then waits, saying no address is leased, until its `--timeout`. `reset --to` keeps the VM's address.
