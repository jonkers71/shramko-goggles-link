#!/bin/bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd -P)"
output="${SHRAMKO_APP_OUTPUT_DIR:-$HOME/Library/Application Support/Shramko Goggles Link/Development}"
identity="${SHRAMKO_CODESIGN_IDENTITY:--}"
mkdir -p "$output" "$root/work/macos/cache" "$root/work/macos/tmp"
output="$(cd "$output" && pwd -P)"
app="$output/Shramko Goggles Link.app"
stamp="$output/.build-fingerprint"
sources=("$root/macos-app/Backend.swift" "$root/macos-app/LensLink.swift" "$root/macos-app/DemoView.swift")
plist="$root/macos-app/Info.plist"
revision="$(git -C "$root" rev-parse --short HEAD 2>/dev/null || printf unknown)"
if [[ "$revision" != unknown ]] && ! git -C "$root" diff --quiet HEAD --; then
    revision="$revision-dirty"
fi

fingerprint="$(
    {
        printf '%s\n' "$identity" "$revision"
        swiftc --version
        xcrun --show-sdk-path
        xcrun --show-sdk-version
        shasum -a 256 "$root/macos-app/build.sh" "${sources[@]}" "$plist"
    } | shasum -a 256 | awk '{print $1}'
)"
if [[ -f "$stamp" && "$(cat "$stamp")" == "$fingerprint" ]] &&
   codesign --verify --strict "$app" 2>/dev/null; then
    printf '%s\n' "$app"
    exit 0
fi

stage="$(mktemp -d "$output/.build.XXXXXXXX")"
cleanup() {
    if [[ -e "$stage/previous.app" && ! -e "$app" ]]; then
        if ! mv "$stage/previous.app" "$app"; then
            printf 'Previous app retained at %s\n' "$stage/previous.app" >&2
            return
        fi
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
candidate="$stage/Shramko Goggles Link.app"
mkdir -p "$candidate/Contents/MacOS"
export TMPDIR="$root/work/macos/tmp/"
swiftc -O -target arm64-apple-macos14.0 -module-cache-path "$root/work/macos/cache" \
    "${sources[@]}" -o "$candidate/Contents/MacOS/ShramkoGogglesLink"
cp -X "$plist" "$candidate/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :ShramkoGitRevision string $revision" "$candidate/Contents/Info.plist"
codesign --force --timestamp=none --sign "$identity" "$candidate" >&2
codesign --verify --strict "$candidate"
if [[ -e "$app" ]]; then
    mv "$app" "$stage/previous.app"
fi
mv "$candidate" "$app"
printf '%s\n' "$fingerprint" > "$stage/fingerprint"
mv "$stage/fingerprint" "$stamp"
printf '%s\n' "$app"
