# Native macOS development

**Live macOS video inside the goggles has not been validated.** This branch adds an Apple Silicon sender and a separate stock USB diagnostic. The existing Windows launcher remains the upstream hardware workflow. Offline development uses a fake receiver on loopback and requires no goggles, provisioning, or firmware changes.

## Architecture

ScreenCaptureKit captures a display or a selected application window. The Swift helper uses VideoToolbox hardware encoding and emits H.264 Annex-B to stdout. Its normalization produces access unit delimiters, repeats parameter sets at IDRs, and conforms to the Eyepiece decoder's one-reference, no-B-frame and four-bit frame-number requirements. The Python sender packages those access units in the existing Eyepiece TCP protocol. The USB diagnostic uses PyUSB and libusb to inspect descriptors or request stock identity. The diagnostic and sender run independently.

## Observed performance

These are host-side results from an M1 MacBook Pro at 1920×1080. The rates describe encoder output. Capture can repeat frames when the source delivers fewer fresh images.

| Input | Frames | Measured rate |
|---|---:|---:|
| Synthetic pattern | 7,200 | 59.95 fps |
| Display capture | 600 | 59.94 fps |
| Application window | 1,800 | 59.98 fps |
| Experimental synthetic run | 1,000 | 99.82 fps |

The measured rates cover a local test fixture. Simulator load, live receiver decoding, end-to-end latency, head tracking and sustained live 100 fps remain to be validated. A separate stock USB identity check observed Goggles 3 firmware 01.00.1600. That check established identity communication only.

## Build and test offline

Use Apple Silicon, macOS 14 or later, Xcode Command Line Tools with the macOS 14 SDK or later, Python 3.10 or later, and FFmpeg with ffprobe in the same directory. The synthetic source requires no Screen Recording permission. For display or window capture, grant Screen Recording to the invoking Terminal in System Settings.

Run from the repository root:

```bash
bash eyepiece-pc/macos/build.sh
python3 orchestrator/duml.py
python3 -m unittest discover -s tests -v
python3 eyepiece-pc/selftest.py --source test --frames 300 --fps 60 \
  --macos-helper ./work/macos/sckenc --require-eyepiece-info
python3 eyepiece-pc/macos/validate.py work/selftest.h264 300
```

The loopback test binds an ephemeral port on `127.0.0.1`, checks Eyepiece framing and IDR flags, and uses ffprobe to check the decoded stream. The validator separately checks Annex-B access units and H.264 header constraints, then decodes every frame using FFmpeg. Use a normal macOS Terminal for the loopback if your development sandbox denies local TCP listeners.

For capture smoke tests, use `--source desktop` in the loopback command. Add `--macos-window 'App or window title'` to select a window. Use `--fps 100` with the synthetic source for the short experimental test.

The standalone USB diagnostic requires PyUSB in your Python environment and libusb 1.0 installed on macOS. Run `python3 orchestrator/macos_usb_diagnostic.py --help` to see its options. Hardware checks are a separate activity from the offline suite.

## Sender-only demonstration

Use this runner only when a compatible Eyepiece video receiver is already running and waiting for a client on an explicitly selected, authorized USB device. It opens a scoped forward and checks the receiver's initial Eyepiece INFO on that same connection before sending STREAM or starting the encoder. INFO confirms the wire version and that the receiver advertises a video decoder. Live display and restoration still require direct observation. The runner performs no provisioning, activation, or firmware changes.

Use Google Android SDK Platform-Tools with `--one-device` support (`adb help`). The runner defaults to `adb` on PATH and the encoder at `work/macos/sckenc` under this checkout. Override these with `--adb` and `--helper`. The isolated server needs an already-authorized ADB key. Supply its existing private key file with `--adb-key` when needed and keep it local. Stop if the runner reports the device is unauthorized.

```bash
python3 scripts/macos_sender_demo.py synthetic --receiver-ready \
  --serial "$GOGGLES_SERIAL" --adb-key "$AUTHORIZED_ADB_KEY"
python3 scripts/macos_sender_demo.py desktop --receiver-ready --display 0 --seconds 10 \
  --serial "$GOGGLES_SERIAL" --adb-key "$AUTHORIZED_ADB_KEY"
python3 scripts/macos_sender_demo.py window --receiver-ready --window 'Simulator' \
  --serial "$GOGGLES_SERIAL" --adb-key "$AUTHORIZED_ADB_KEY"
```

Start with the 600-frame synthetic run at 1080p60. Use `--fps 100 --validated-60fps` only after successful live 60 fps playback and clean exit. Display and window modes require Screen Recording and run for ten seconds by default. The runner keeps its ADB socket and temporary state under the system temporary directory and cleans up its own processes and forward on exit or interruption. If the socket path is too long, select a shorter local `TMPDIR`.

Logs and encoder statistics are under ignored `work/macos/live/demo-*/`. Keep them local. The synthetic threshold is 600 frames sent and at least 570 FRAME reports. Confirm visible motion and a clean return to the stock UI separately. Stop with Ctrl-C if the display is blank, frozen or corrupt, or USB or UI behavior changes unexpectedly. The offline unit suite exercises the runner with mocked ADB and a fake Eyepiece peer without opening any device connection.

## Contributing

Start from `feature/macos-support`. Include your Mac model, macOS and toolchain versions, source type, requested and measured frame rate, and offline test results. Use synthetic patterns or a controlled window for reproducers and omit device identifiers from reports. Keep dependency caches, build products, and captures local.

Useful contributions include capture cadence and latency measurements, H.264 validation across Apple Silicon generations, and improvements to read-only USB diagnostics. Live qualification still needs a known receiver on the target firmware, a separately reviewed activation and recovery procedure, and verification of visible video and clean exit. Keep the offline commands independent of receiver deployment.

## Native SwiftUI application

See the [app guide](../macos-app/README.md) for the local ARM64 build, exact-executable launcher, capture selection, Screen Recording diagnostics, and Simulation mode. USB mode requires an authorized device with compatible Eyepiece already running. The app performs no receiver provisioning.

### M1 interactive Simulation results

These observations were made at 1920×1080 with a 40 Mbit/s encoder target. The fake receiver acknowledges Eyepiece messages without decoding or displaying video.

| Source and requested rate | Observed capture / encode fps | Median encode | Simulated FRAME reports |
|---|---|---:|---:|
| Synthetic at 60 fps | — / 60.0 | 6.9 ms | 600 |
| Synthetic at 100 fps | — / 100.0 | 7.1 ms | 600 |
| Moving window at 60 fps | 58.0 / 60.0 | 7.2 ms | 600 |
| Moving window at 100 fps, 60 seconds | 60.0 / 100.0 | 7.1 ms | 6,000 |

A separate continuous 100 fps window session was sampled at 11:31 with 60.1 capture fps, 100.2 encode fps, 99.9 send fps, 7.6 ms median and 10.4 ms p95 encoding time, and 68,842 cumulative simulated FRAME reports with zero reported drops. These figures are samples and counters. Live USB video, goggles hardware decode, and end-to-end display latency are still unverified for this app.
