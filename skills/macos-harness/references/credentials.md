# Credentials, browsers, and permissions

- Web pages go to the `browser` skill; never drive a web page through Accessibility or the preloaded `browser` object.
- Never print or store a secret, one-time code, cookie or autofill result. Verify URL and account state after each submit.
- Native logins use system AutoFill or a handoff. Typing into an unconfirmed control can send a password to the wrong process.
- An owner-authorized password login to a named local test VM (its lock screen included): confirm VM, account, window, field and focus, then type the test password; stop if target or focus changed; never echo or save it.
- Host lock screen, Passwords or Keychain unlock: only when the owner explicitly allows it for the task, with his words quoted in the log. Same checks as above (confirm app, window, field, focus; stop if focus changed; never echo or save the secret). First run `macos-harness allow-secret-input --minutes N` (N covers the task); afterwards `--off`. Text bound for another app's password field stays refused. Without that allowance: `mac.handoff(...)`.
- Not covered: production accounts, Touch ID, a code read off his card or device, recovery: `mac.handoff(...)`. A passkey prompt (take the password way in), a texted or mailed code (Messages broker, Gmail) or a CAPTCHA is yours to finish first; hand off only after those paths fail. Tell the user before any call that can raise a system prompt.
- Permissions are granted and telemetry is off; keep it so. `macos-harness doctor` only after a permission or connection error; `doctor --request` only with the user's approval.
