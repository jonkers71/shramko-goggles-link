# Native macOS sender prototype

Run from this isolated checkout on Apple Silicon with macOS 14 or later, the Xcode Command Line Tools, and Python 3.10 or later.

```bash
bash eyepiece-pc/macos/build.sh
bash macos-app/launch.sh
```

The build script installs to `~/Library/Application Support/Shramko Goggles Link/Development/` by default. An unchanged build reuses the same verified bundle and signature. Use `SHRAMKO_APP_OUTPUT_DIR` for a different persistent directory. Quit the app before rebuilding and launch the exact bundle path printed by the script. Use a normal macOS Terminal with an active GUI session.

Ad hoc signing is the default. A changed binary may have a new designated requirement even at the same path and bundle ID. If you have an Apple Development signing identity, set `SHRAMKO_CODESIGN_IDENTITY` to its certificate hash from `security find-identity -v -p codesigning` and use that identity consistently. Inspect the installed requirement with `codesign -d -r- -vv "$app"`.

If source enumeration fails, expand **Diagnostics** to see the app path, bundle ID, CoreGraphics preflight result, and ScreenCaptureKit's own result. A false preflight is diagnostic. The app and helper attempt ScreenCaptureKit without issuing a separate CoreGraphics permission request. After an explicit denial, review Screen & System Audio Recording in System Settings, reopen the same bundle if macOS asks, and choose **Retry screen access**. The helper reports its own preflight and whether source enumeration or stream startup failed.

Choose **Simulation → Test pattern → Start streaming**. The simulator needs no ADB, credentials, USB device, or LAN listener. It uses a socket pair and replies with synthetic Eyepiece FRAME acknowledgements. It exercises the qualified sender and encoder but does not decode or display video. Display and application window modes require Screen Recording permission for the app and any helper attribution shown by macOS. Click **Refresh sources** and choose a listed source. Start defaults to 1920×1080 at 60 fps and 40 Mbit/s. Simulation defaults to **Continuous**. Stop ends the current session. **Timed** ends after the chosen elapsed capture time. **Fixed frames** ends at the requested number of encoded frames. The USB gate requires a 600-frame synthetic 60 fps first trial before extended modes are available. Confirmation is scoped to the entered USB serial and the app session.

USB mode is for a separately approved test with an already-authorized USB device and a compatible receiver already waiting. The runner checks Eyepiece INFO before sending video. Enter the intended USB serial and provide its already-authorized key if needed. The optional ADB, encoder and Python paths are under **Backend settings**. ADB defaults to PATH. The encoder defaults to the checkout build. Confirm live 60 fps success before selecting 100 fps for USB. The app performs no provisioning or activation.

## Interface and process boundaries

- **SwiftUI and ScreenCaptureKit** present configuration and source IDs. UserDefaults stores capture mode, bitrate, duration, requested rate, simulation preference, and executable paths. The device serial, key path, and readiness and validation confirmations stay in memory.
- **BackendProcess** starts the Python runner, relays its pipe off the main thread, and reports completion back to the UI. Stop sends SIGTERM to that exact runner. Normal app quit waits for the owned runner to finish cleanup.
- **Sender-only runner** validates settings and selects either an isolated ADB forward for authorized USB or a socket-pair fake receiver. It owns sender and, in USB mode, ADB cleanup. The existing sender and encoder still encode, frame, and transmit video.
- **Telemetry** travels as newline-delimited JSON for connection state, per-window capture and encoding rates, median encode latency, bitrate and receiver counters. Plain lines remain diagnostic text. Existing CLI output remains available. Synthetic capture has no measured ScreenCaptureKit FPS, so that field stays empty.
- The header stays visible while scrolling and shows elapsed time and remaining time for timed runs. The performance card shows current sample rates and cumulative counters while streaming, then session rate averages when available. Median and p95 describe the latest encoder sample. Encoder averages and counts reflect samples received before stop. Capture FPS measures fresh ScreenCaptureKit buffers. Repeated frames, skipped source frames, missed encode scheduling slots and receiver-reported drops describe different stages. Send bitrate counts the Annex-B video payload.

  The visible log retains 200 recent lines with a per-line cap. Copy the visible log or open the per-run folder from Diagnostics. Complete per-run logs are in ignored `work/macos/live/demo-*/`.

## Device-free validation

Select **Simulation** before starting or changing any capture settings. Stop mid-stream, start again, set an invalid encoder path and restore it, then close the window during a session. The app should stop only its owned runner. Use the normal app quit command for this check.

The headless smoke harness drives the same Swift process controller with a fixture encoder. It exercises completion, stop, invalid configuration, encoder launch failure and a successful retry. Fixture access units exercise transport only.

```bash
mkdir -p work/macos/cache
swiftc -O -target arm64-apple-macos14.0 -module-cache-path "$PWD/work/macos/cache" \
  macos-app/Backend.swift macos-app/smoke.swift -o work/macos/gui-smoke
work/macos/gui-smoke
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

Live display, actual USB forwarding, and stock receiver activation and restoration remain separate hardware gates.

## Development launch and bitrate checks

Use `bash macos-app/launch.sh` to build, verify the signature, and execute the exact binary. This avoids Launch Services selection between copies with the same bundle ID. Use `bash macos-app/launch.sh --inspect` to list Launch Services' preferred registration, duplicate registrations and running instances. Inspection leaves existing bundles in place. The header and Diagnostics show the running version and Git revision. A dirty build is marked explicitly.

VideoToolbox uses `AverageBitRate` as a long-term target. This prototype leaves `DataRateLimits` unset. The sender counts Annex-B bytes accepted by the socket, excluding protocol headers. The current rate uses the actual duration of a non-overlapping monotonic sample of at least one second. The peak is the largest eligible sample. The completed average includes every successful video write, including a partial final sample. Transport event fields include byte count, sample duration, IDR count and longest `sendall` duration. A long send suggests possible backpressure. Socket acceptance and synthetic acknowledgements cannot establish actual USB throughput or display latency.

For a controlled interactive check, use Simulation at one fixed rate and target, stream an unchanged window, then a moving scene, then switch abruptly between the two. Compare logged `sample_bytes × 8 / sample_seconds / 1,000,000` with `bitrate_mbps`. Compare IDR counts and longest send times in the same windows. Sample the GUI process with Diagnostics open and closed using identical content before attributing a CPU difference to rendering. Test a supported VideoToolbox data-rate limit separately before considering any default change.
