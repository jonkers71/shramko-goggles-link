#!/bin/bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd -P)"
if [[ "${1:-}" == --inspect ]]; then
    mkdir -p "$root/work/macos/cache"
    swift -module-cache-path "$root/work/macos/cache" "$root/macos-app/inspect-apps.swift"
    exit
fi
if [[ $# -ne 0 ]]; then
    printf 'Usage: %s [--inspect]\n' "$0" >&2
    exit 2
fi
app="$(bash "$root/macos-app/build.sh")"
codesign --verify --strict "$app"
revision="$(/usr/libexec/PlistBuddy -c 'Print :ShramkoGitRevision' "$app/Contents/Info.plist")"
printf 'Launching %s [%s]\n' "$app" "$revision" >&2
exec "$app/Contents/MacOS/ShramkoGogglesLink" --repo "$root"
