#!/usr/bin/env bash
# Install this checkout's harness, its shared service and the agent-screen
# companion on this Mac, and restart both.
#
# uv keeps a built wheel by its version, so a rebuilt one of the same version
# is not what a plain `uv tool install --force` installs: it reinstalls here
# without the cache, then checks that the installed sources are these.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f src/macos_harness/bin/macos-harness-agent ] || scripts/build-universal-agent.sh
rm -rf dist
uv build --wheel
uv tool install --force --reinstall --no-cache --python 3.14 dist/*.whl
INSTALLED="$(echo "$(uv tool dir)"/macos-harness/lib/python*/site-packages/macos_harness)"
for source in src/macos_harness/*.py; do
  cmp "$source" "$INSTALLED/$(basename "$source")"
done

# Agents read the skill text through this link: the installed copy always
# describes the installed code, whatever a shared checkout is at.
mkdir -p "$HOME/.agents/skills"
ln -sfn "$INSTALLED/skill" "$HOME/.agents/skills/macos-harness"

native/agent-screen/install.sh
for job in dev.aktan.mac-service dev.aktan.agent-screen dev.aktan.front-guard; do
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$job.plist" 2>/dev/null || true
  launchctl kickstart -k "gui/$(id -u)/$job"
done
echo "Installed $(git rev-parse --short HEAD)"
