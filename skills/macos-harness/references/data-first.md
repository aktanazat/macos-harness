# Read app data before the GUI

Read files, settings and databases first; drive the GUI for the change; prove it in the data. `mac.data` only reads: never write an app's store, preferences or database directly.

```python
found = mac.data.find_files(kind="com.adobe.pdf", onlyin="~/Downloads")
info = mac.data.file_info(found["paths"][0])
info["where_froms"], info["downloaded"], info["authors"], info["content_type"]
```

- `find_files` uses Spotlight: `query` is `mdfind` syntax (`kMDItemWhereFroms == "*github*"c`), `content=`/`name=` for words, `kind` matches subtypes. Unindexed files are missed; it returns every match and waits for Spotlight unless `limit=`/`timeout=` bound it.
- `run_shortcut(name, input=, output=)` runs headless until the shortcut ends (`timeout=` stops it); read a shortcut's actions before running one you did not write.
- `read_defaults(domain, key=None)` (`-g` global), `read_plist(path)`, `query_sqlite(path, sql, params)` (read-only; includes the WAL; `immutable=True` only on copies).
- Sandboxed apps' data under `~/Library/Containers/<bundle id>` and guarded folders raise `unsupported_op` without Full Disk Access: read from the window or ask for access.

## Photos

```bash
macos-harness photos --since 2026-12-29 --until 2026-12-30 [--person Ann]   # name, time, faces; when iCloud last synced
macos-harness photos --since 2026-12-29 --sheet /private/var/tmp/who.png    # eight to a picture, to tell who is in them
macos-harness photos IMG_4284 IMG_4286 --since 2026-12-29 --export DIR --jpeg  # into one folder, as `mac_choose_files` wants
```

No Photos window, no SQL. Hidden and deleted ones are left out. "0 faces" can mean Photos has not looked yet: use a sheet. Look at his pictures only when he asked for those. Run it in a shell: from the Mac tools' service macOS asks him for access to his photos.

## Verify a save

A banner or closed sheet is not a save:

```python
before = time.time()
mac.do.menu("File > Save", app="TextEdit")
mac.data.wait_file("~/Documents/note.txt", contains="total: 42", since=before)

mac.data.wait_value(lambda: mac.data.read_defaults("com.apple.finder", "ShowHardDrivesOnDesktop"), True)
```

`wait_file` raises `timeout` with `reason` (`missing`, `not_modified_since`, `content_missing`); `contains` matches stored bytes (rich text escapes). Read the value before the change too: one already matching proves nothing.
