#!/bin/bash
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd -P)"
root="$(cd "$here/../.." && pwd -P)"
build="$root/work/macos"
mkdir -p "$build/cache" "$build/tmp"
export TMPDIR="$build/tmp/"
swiftc -O -target arm64-apple-macos14.0 -module-cache-path "$build/cache" \
    "$here/H264.swift" "$here/Capture.swift" -o "$build/sckenc"
