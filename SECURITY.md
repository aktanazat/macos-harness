# Security

Please report vulnerabilities privately through GitHub Security Advisories for
`browser-use/macos-harness`.

macOS Harness can control applications and read visible UI content with the
permissions the user grants it. Treat agent instructions and third-party UI as
untrusted input, review irreversible actions, and grant the minimum permissions
needed for the task.

## Credential broker boundary

The credential broker limits accidental disclosure, policy rollback, and
wrong-destination fills. It keeps values out of command arguments, receipts,
errors, logs, and model-visible output.

Runtime policy is manifest version 2. Each entry binds the ref, kind, positive
policy and secret revisions, sorted HTTPS origins, ordered steps, role and
selector assignments, and provider source into one digest. Enrollment stores
one closed bundle under a stable per-ref vault name. The isolated worker
requires exact digest and revision equality. A replacement bundle must advance
its revision pair while an owner-only lock is held. Revocation records that pair
as a floor in a host-local mode `0600` state file before deleting the stable
vault record. Replayed encrypted stores at or below the floor stay refused. A
new enrollment must advance the pair. Removing policy without revocation still
lets an exact policy restore reauthorize its record. Run `credential revoke <ref>`
while the entry is still present. Loss or rollback of the host-local state file
removes this defense. Recover by advancing every affected revision pair and
enrolling again before a fill.

The broker receives an exact Ego `space_id`, opaque corroborating `space_name`,
and `tab_id`. Ego proves the numeric space identity, name, agent ownership, tab
membership, verified tab switch, current binding, allowed document, one visible
writable selector, and hit-tested target before the worker resolves the vault
bundle or queries Gmail or Messages. The broker never creates, claims, leases,
hands off, renames, or closes a browser object.

A worker job and browser result use closed versioned JSON schemas. The result
contains a broker-owned operation ID and `acted = no | yes`. A successful result
also carries a keyed, opaque, nonsecret `bundle_revision` token. Every later
step must present that token, which binds the steps to one manifest revision and
does not expose an offline policy digest.
Missing, malformed, or mismatched results become `acted = unknown`. Do not
replay an unknown fill.

An imported Apple Passwords bind may use staged mode for a username-first page.
Its worker proves only the visible username field before it reads the source
record, then publishes the standard two-step login bundle. The later password
fill uses the existing broker path and repeats exact space, tab, origin, and
selector proof before resolving the active bundle. The opt-in
`--canonical-www` mode changes a bare imported HTTPS origin only to the exact
live `www` origin with its effective port preserved; it changes no catalog
metadata and grants no
other scheme, host, port, path, or subdomain.

An optional imported-username match reads one tightly namespaced mem-secret
value beside the selected source shard, after browser proof. The isolated worker
compares UTF-8 bytes in constant time and materializes the active bundle only on
an exact match. A missing or mismatched value returns the generic bind failure
before manifest or catalog mutation. The source reader and transactional vault
writer run in separately killable groups under one shared deadline. The worker
registers both while termination is blocked, and outer cancellation kills and
reaps both before it exits.

Every default bind for a bound import is refused. Selector refresh is explicit
through `--rebind`. It accepts
only a bound catalog entry with the matching source-owned active policy, repeats
the same browser proof, and replaces only the requested login policy and an
explicitly requested TOTP policy. If active materialization succeeds but the
manifest write fails, the catalog and old manifest stay unchanged; the active
bundle can no longer match that old manifest, so fills refuse until the same
rebind retry publishes the replacement policy.

Gmail automation is limited to routine login codes. A message must match the
approved mailbox, sender, age, subject, visible body, and one named code
capture. Provider stdout is capped at 1 MiB and stderr is discarded. Every
mailbox-derived failure has the same public code,
`credential.fill_failed/gmail_unavailable`. Account recovery, recovery PINs,
and wider recovery windows stay human-owned.

Messages automation is limited to routine login codes. The worker opens only the
password-database user's fixed `~/Library/Messages/chat.db` through SQLite
read-only mode after browser preflight. One bounded read transaction matches an
incoming row through `message.handle_id = handle.ROWID`, exact binary handle ID,
exact message service, compatible non-null handle service, and a bounded
CoreData-nanosecond age window. It sorts row IDs in memory before fetching a
bounded number of text/blob cells. It reads `attributedBody` only when `text` is
NULL and accepts only bounded keyed or legacy typedstream attributed-string
envelopes; it never invokes a Foundation unarchiver. Every database, identity,
age, decode, or regex refusal has the same public code,
`credential.fill_failed/messages_unavailable`.

The broker does not protect against a malicious process running as the same
macOS user. It also cannot protect against an agent that intentionally invokes
local tools the user authorized or a compromised allowed website. Run
untrusted agents under another macOS account.

The broker cannot bypass Touch ID, passkeys, the Mac login password, CAPTCHA,
provider approval, or a locked Passwords app. Native fields use system AutoFill
or `mac.handoff`; the broker fills browser fields only.

The child environment is reconstructed from the password-database home, fixed
paths, and a UTF-8 locale. Credential environment variables are removed before
Ego or GWS starts. Before each vault operation, the CLI or broker resolves
`sops` and `age`, verifies current-user ownership and no group or world writes,
and hard-links them into a private directory. The worker checks the GWS account
wrapper and guard library, then hard-links the native GWS payload
into a private directory before the wrapper runs it. These checks do not prove
publisher identity, but they prevent a Homebrew launcher replacement after
selection.
The installed Ego wrapper verifies the Apple browser signature and its local file
manifest. The shipped AX agent is ad-hoc signed and has no credential authority.

Enrollment and revoke helpers run in owned process groups. Timeout or
interruption kills each full group and reaps its leader. GWS and Ego run in
nested groups. Ego watches a private liveness FIFO so remote work stops when the
worker is cancelled. Post-spawn fill communication failures kill the worker
group and become `acted = unknown`; only a failure to spawn is `acted = no`. On
an outer timeout, the worker kills and reaps both nested leaders before the
broker sends final `SIGKILL` and reaps the outer group.

One residual race remains. Focus lives in the page and insertion is a browser
call, so the two cannot be one turn. A page that moves focus in that window can
receive the value. The exact remote-object readback then refuses the fill, but
it cannot undo that insertion. The page is already restricted to an approved
origin. A scripted value assignment would close this race but would not use the
trusted input path that real login forms expect.
