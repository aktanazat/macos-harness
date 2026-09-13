#!/usr/bin/env bash
# Builds the universal2 (arm64 + x86_64) native agent released with the
# macos-harness wheel, and places it at the exact path the wheel bundles:
# src/macos_harness/bin/macos-harness-agent.
#
# Usage: scripts/build-universal-agent.sh
#
# Requires the Xcode Command Line Tools (swift, lipo, codesign) on macOS.
# Builds each architecture as its own release slice via `swift build
# --triple`, in a scratch directory dedicated to this script (never
# native/macos-harness-agent/.build, which a developer's own `swift
# build`/`swift test` may be using concurrently), then combines the two
# slices with a single `lipo -create`. The combined binary is freshly
# ad-hoc signed after combining -- lipo does not carry a valid signature
# across the merge -- and each input slice, the final exact architecture
# set, the build-provided bundle/package version, and every architecture's
# ad-hoc code signature are verified before the artifact is accepted.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGE_DIR="$ROOT/native/macos-harness-agent"
PRODUCT="macos-harness-agent"
DEST="$ROOT/src/macos_harness/bin/$PRODUCT"
VERSION_FILE="$ROOT/src/macos_harness/_version.py"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "build-universal-agent.sh: requires macOS (found $(uname -s))" >&2
  exit 1
fi

for tool in swift lipo codesign python3; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "build-universal-agent.sh: missing required tool '$tool' (install the Xcode Command Line Tools)" >&2
    exit 1
  fi
done

SCRATCH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/macos-harness-universal-build.XXXXXX")"
trap 'rm -rf "$SCRATCH_DIR"' EXIT

VERSION="$(
  cd "$ROOT"
  python3 -c 'from scripts.check_release_tag import package_version; print(package_version())'
)"

INFO_PLIST="$SCRATCH_DIR/Info.plist"
python3 - "$INFO_PLIST" "$PRODUCT" "$VERSION" <<'PY'
import plistlib
import sys

path, product, version = sys.argv[1:]
with open(path, "wb") as output:
    plistlib.dump(
        {
            "CFBundleExecutable": product,
            "CFBundleIdentifier": "com.browser-use.macos-harness-agent",
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": product,
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
        },
        output,
    )
PY

has_exact_universal2_archs() {
  local archs
  archs="$(lipo -archs "$1" 2>/dev/null)" || return 1
  [[ "$archs" == "arm64 x86_64" || "$archs" == "x86_64 arm64" ]]
}

slice_paths=()
for triple in arm64-apple-macosx x86_64-apple-macosx; do
  arch="${triple%%-*}"
  build_dir="$SCRATCH_DIR/$arch"
  echo "build-universal-agent.sh: building release slice for $triple" >&2
  swift build \
    --package-path "$PACKAGE_DIR" \
    --configuration release \
    --triple "$triple" \
    --scratch-path "$build_dir" \
    --product "$PRODUCT" \
    -Xlinker -sectcreate \
    -Xlinker __TEXT \
    -Xlinker __info_plist \
    -Xlinker "$INFO_PLIST" >&2
  bin_dir="$(
    swift build \
      --package-path "$PACKAGE_DIR" \
      --configuration release \
      --triple "$triple" \
      --scratch-path "$build_dir" \
      --show-bin-path
  )"
  slice_path="$bin_dir/$PRODUCT"
  [[ -f "$slice_path" ]] || {
    echo "build-universal-agent.sh: expected build output missing: $slice_path" >&2
    exit 1
  }
  slice_archs="$(lipo -archs "$slice_path" 2>/dev/null)" || {
    echo "build-universal-agent.sh: unreadable $arch slice: $slice_path" >&2
    exit 1
  }
  [[ "$slice_archs" == "$arch" ]] || {
    echo "build-universal-agent.sh: expected exact $arch slice, got: $slice_archs" >&2
    exit 1
  }
  codesign --force --sign - "$slice_path"
  codesign --verify --strict "$slice_path"
  slice_signature="$(codesign --display --verbose=4 "$slice_path" 2>&1)"
  if ! grep -qx 'Signature=adhoc' <<<"$slice_signature"; then
    echo "build-universal-agent.sh: $arch slice is not ad-hoc signed" >&2
    exit 1
  fi
  slice_version="$("$slice_path" --version)"
  if [[ "$slice_version" != "$VERSION" ]]; then
    echo "build-universal-agent.sh: $arch slice version '$slice_version' does not match package version '$VERSION'" >&2
    exit 1
  fi
  slice_paths+=("$slice_path")
done

mkdir -p "$(dirname "$DEST")"
rm -f "$DEST"
lipo -create -output "$DEST" "${slice_paths[@]}"
chmod 755 "$DEST"

has_exact_universal2_archs "$DEST" || {
  echo "build-universal-agent.sh: final binary must contain exactly arm64 and x86_64 (got: $(lipo -archs "$DEST" 2>/dev/null || echo unreadable))" >&2
  exit 1
}

codesign --force --sign - "$DEST"
codesign --verify --strict --all-architectures "$DEST"

signature_details="$(codesign --display --verbose=4 "$DEST" 2>&1)"
if ! grep -qx 'Signature=adhoc' <<<"$signature_details"; then
  echo "build-universal-agent.sh: final binary is not ad-hoc signed" >&2
  exit 1
fi

reported_version="$("$DEST" --version)"
if [[ "$reported_version" != "$VERSION" ]]; then
  echo "build-universal-agent.sh: agent version '$reported_version' does not match package version '$VERSION' from ${VERSION_FILE#"$ROOT"/}" >&2
  exit 1
fi

echo "build-universal-agent.sh: built ad-hoc-signed universal2 agent $VERSION ($(lipo -archs "$DEST")) at ${DEST#"$ROOT"/}"
