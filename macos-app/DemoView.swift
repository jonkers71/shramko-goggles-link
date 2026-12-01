import AppKit
import SwiftUI

enum SessionLength: String, CaseIterable, Identifiable {
    case continuous = "Continuous", timed = "Timed", fixed = "Fixed frames"
    var id: Self { self }
}

struct DemoView: View {
    @ObservedObject var session: Session
    @AppStorage("input") private var input: Input = .synthetic
    @AppStorage("fps") private var fps = 60
    @AppStorage("bitrateText") private var bitrateText = String(UserDefaults.standard.object(forKey: "bitrate") as? Int ?? 40)
    @AppStorage("sessionLength") private var length: SessionLength = .continuous
    @AppStorage("frameCountText") private var frameCountText = "600"
    @AppStorage("simulated") private var simulated = true
    @AppStorage("python") private var python = "python3"
    @AppStorage("adb") private var adb = ""
    @AppStorage("helper") private var helper = ""
    @AppStorage("durationText") private var durationText = String(UserDefaults.standard.object(forKey: "duration") as? Int ?? 10)
    @State private var resolution = "1920 × 1080"
    @State private var selectedDisplay: UInt32?
    @State private var selectedWindow: UInt32?
    @State private var serial = ""
    @State private var key = ""
    @State private var receiverReady = false
    @State private var validated60 = false
    @State private var showDiagnostics = false

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if let issue = session.issue {
                        Label(issue, systemImage: "exclamationmark.circle")
                            .foregroundStyle(.orange).textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    HStack(alignment: .top, spacing: 14) {
                        card("Capture", icon: "macwindow") { captureControls }
                        card("Receiver", icon: "cable.connector") { receiverControls }
                    }.disabled(session.running)
                    card("Performance", icon: "waveform.path") { metrics }
                    DisclosureGroup("Backend settings") {
                        VStack(alignment: .leading, spacing: 8) {
                            TextField("Python executable", text: $python)
                            TextField("ADB executable (defaults to PATH)", text: $adb)
                            TextField("Encoder executable (defaults to checkout build)", text: $helper)
                        }.textFieldStyle(.roundedBorder).padding(.top, 8)
                    }.disabled(session.running)
                    DisclosureGroup("Diagnostics", isExpanded: $showDiagnostics) {
                        HStack {
                            Button("Copy visible log", systemImage: "doc.on.doc") {
                                NSPasteboard.general.clearContents()
                                NSPasteboard.general.setString(diagnosticsText, forType: .string)
                            }
                            Button("Open log folder", systemImage: "folder") {
                                if let folder = session.logFolder { NSWorkspace.shared.open(folder) }
                            }.disabled(session.logFolder == nil)
                        }.padding(.top, 8)
                        ScrollView {
                            Text(diagnosticsText)
                                .font(.system(.caption, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(8)
                        }
                        .frame(height: 160)
                        .background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
                        .padding(.top, 8)
                    }
                }.padding(24)
            }
        }
        .frame(minWidth: 720, minHeight: 530)
        .background(Color(nsColor: .windowBackgroundColor))
        .onChange(of: serial) { _, _ in receiverReady = false; validated60 = false }
        .onChange(of: simulated) { _, simulation in
            if !simulation && !validated60 {
                input = .synthetic
                fps = 60
                length = .fixed
                frameCountText = "600"
            }
        }
    }

    private var header: some View {
        HStack {
            VStack(alignment: .leading, spacing: 5) {
                HStack(alignment: .firstTextBaseline) {
                    Text("Goggles Link").font(.system(size: 30, weight: .semibold))
                    Text(session.buildIdentity).font(.caption).foregroundStyle(.secondary)
                }
                Label("\(session.state.rawValue) · \(session.connection)",
                      systemImage: session.state == .streaming ? "dot.radiowaves.left.and.right" : "circle")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            Spacer()
            if let started = session.startedAt {
                if let stopped = session.stoppedAt {
                    Text("\(clock(max(0, started.duration(to: stopped).components.seconds))) elapsed")
                        .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                } else {
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        let seconds = max(0, started.duration(to: .now).components.seconds)
                        VStack(alignment: .trailing, spacing: 3) {
                            Text("\(clock(seconds)) elapsed")
                            if let duration = session.duration {
                                Text("\(clock(max(0, Int64(duration) - seconds))) remaining")
                            }
                        }.font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    }
                }
            }
            if session.running {
                Button("Stop", systemImage: "stop.fill") { session.stop() }
                    .disabled(session.state == .stopping)
                    .keyboardShortcut(".", modifiers: .command)
            } else {
                Button("Start streaming", systemImage: "play.fill", action: start)
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 16)
    }

    private func clock(_ seconds: Int64) -> String {
        String(format: "%lld:%02lld", seconds / 60, seconds % 60)
    }

    private func card<Content: View>(_ title: String, icon: String,
                                     @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            Label(title, systemImage: icon).font(.headline)
            content()
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 14))
        .overlay(RoundedRectangle(cornerRadius: 14).strokeBorder(.quaternary))
    }

    private var captureControls: some View {
        VStack(alignment: .leading, spacing: 9) {
            Picker("Source", selection: $input) {
                ForEach(Input.allCases) { Text($0.rawValue).tag($0) }
            }
            if input != .synthetic {
                if input == .desktop {
                    sourcePicker("Display", sources: session.displays, selection: $selectedDisplay)
                } else {
                    sourcePicker("Window", sources: session.windows, selection: $selectedWindow)
                }
                Button(session.loadingSources ? "Loading…" : session.sourceAccessDenied ? "Retry screen access" : "Refresh sources",
                       systemImage: "arrow.clockwise") {
                    Task { await session.refresh(retryDeniedAccess: session.sourceAccessDenied) }
                }.disabled(session.loadingSources)
            }
            Picker("Resolution", selection: $resolution) {
                Text("1920 × 1080").tag("1920 × 1080")
            }
            Picker("Frame rate", selection: $fps) {
                Text("60 FPS").tag(60)
                Text("100 FPS").tag(100)
            }.pickerStyle(.segmented)
            field("Bitrate (Mbit/s)", text: $bitrateText)
            Picker("Session length", selection: $length) {
                ForEach(SessionLength.allCases) { Text($0.rawValue).tag($0) }
            }
            if length == .timed { field("Duration (seconds)", text: $durationText) }
            if length == .fixed { field("Frame count (frames)", text: $frameCountText) }
        }
    }

    private func field(_ label: String, text: Binding<String>) -> some View {
        HStack {
            Text(label)
            Spacer()
            TextField("", text: text)
                .accessibilityLabel(label)
                .textFieldStyle(.roundedBorder)
                .frame(width: 90)
                .multilineTextAlignment(.trailing)
        }
    }

    private func sourcePicker(_ label: String, sources: [CaptureSource],
                              selection: Binding<UInt32?>) -> some View {
        Picker(label, selection: selection) {
            Text("Select \(label.lowercased())").tag(nil as UInt32?)
            ForEach(sources) { Text($0.title).tag(Optional($0.id)) }
        }
    }

    private var receiverControls: some View {
        VStack(alignment: .leading, spacing: 10) {
            Picker("Connection", selection: $simulated) {
                Text("Simulation").tag(true)
                Text("USB").tag(false)
            }.pickerStyle(.segmented)
            if simulated {
                Text("Exercises the native encoder and sender with a local fake receiver.").foregroundStyle(.secondary)
            } else {
                TextField("Authorized USB serial", text: $serial)
                TextField("Authorized ADB key path (optional)", text: $key)
                Toggle("Eyepiece is already running", isOn: $receiverReady)
                Toggle("First live 60 FPS trial passed", isOn: $validated60)
                if !validated60 {
                    Text("First trial: 600 test-pattern frames at 60 FPS.").font(.caption).foregroundStyle(.secondary)
                }
                Text("Live playback on macOS still needs hardware validation.").foregroundStyle(.secondary)
            }
        }.textFieldStyle(.roundedBorder)
    }

    private var metrics: some View {
        let encoder = session.encoder
        let ended = [.completed, .stopped, .failed].contains(session.state)
        let transport = ended ? session.average : session.transport
        return VStack(alignment: .leading, spacing: 12) {
            Text(ended ? "Session averages · latency shows last sample" : "Current sample · counts since start")
                .font(.caption).foregroundStyle(.secondary)
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 110), spacing: 10)], spacing: 12) {
                metric("Capture FPS", formatted(ended ? encoder?.avg_capture_fps : encoder?.capture_fps))
                metric("Encode FPS", formatted(ended ? encoder?.avg_encode_fps : encoder?.encode_fps))
                metric("Send FPS", formatted(transport?.send_fps))
                metric("Target bitrate", session.targetBitrate.map { "\($0) Mb/s" } ?? "—")
                metric(ended ? "Last send sample" : "Current send", formatted(session.transport?.bitrate_mbps, " Mb/s"))
                metric("Session average", formatted(transport?.average_mbps, " Mb/s"))
                metric("Peak send sample", formatted(transport?.peak_mbps, " Mb/s"))
                metric("Encode median", formatted(encoder?.latency_ms, " ms"))
                metric("Encode p95", formatted(encoder?.latency_p95_ms, " ms"))
                metric("Repeated frames", count(encoder?.repeated_frames))
                metric("Skipped capture", count(encoder?.skipped_frames))
                metric("Missed slots", count(encoder?.missed_slots))
                metric("FRAME reports", count(session.final?.frame_reports ?? transport?.frame_reports))
                metric("Receiver drops", count(transport?.dropped))
            }
            if let seconds = session.transport?.sample_seconds {
                Text("Send sample \(String(format: "%.2f", seconds)) s · peak uses samples of at least 1 s")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private var diagnosticsText: String {
        (["Build: \(session.buildIdentity)", "Bundle: \(Bundle.main.bundleURL.path)"] + session.lines).joined(separator: "\n")
    }

    private func count(_ value: Int?) -> String {
        value.map(String.init) ?? "—"
    }

    private func metric(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(value).font(.title3.monospacedDigit()).lineLimit(1).minimumScaleFactor(0.7)
            Text(title).font(.caption).foregroundStyle(.secondary)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func formatted(_ value: Double?, _ unit: String = "") -> String {
        value.map { String(format: "%.1f", $0) + unit } ?? "—"
    }

    private func start() {
        guard let bitrate = Int(bitrateText.trimmingCharacters(in: .whitespaces)),
              (1...100).contains(bitrate) else {
            session.issue = "Enter a bitrate from 1 to 100 Mbit/s."
            return
        }
        var args = [input.argument, "--telemetry-json", "--fps", String(fps), "--mbit", String(bitrate)]
        var timedDuration: Int?
        var frameCount: Int?
        switch length {
        case .continuous: args += ["--continuous"]
        case .timed:
            guard let seconds = Int(durationText.trimmingCharacters(in: .whitespaces)),
                  (1...300).contains(seconds) else {
                session.issue = "Enter a duration from 1 to 300 seconds."
                return
            }
            timedDuration = seconds
            args += ["--timed", "--seconds", String(seconds)]
        case .fixed:
            guard let frames = Int(frameCountText.trimmingCharacters(in: .whitespaces)),
                  (1...30000).contains(frames) else {
                session.issue = "Enter a frame count from 1 to 30,000."
                return
            }
            frameCount = frames
            args += ["--frame-count", String(frames)]
        }
        switch input {
        case .desktop:
            guard let id = selectedDisplay, session.displays.contains(where: { $0.id == id }) else {
                session.issue = "Refresh capture sources and select a display."
                return
            }
            args += ["--display-id", String(id)]
        case .window:
            guard let id = selectedWindow, session.windows.contains(where: { $0.id == id }) else {
                session.issue = "Refresh capture sources and select an application window."
                return
            }
            args += ["--window-id", String(id)]
        case .synthetic: break
        }
        if simulated {
            args += ["--simulate"]
        } else {
            guard !serial.isEmpty, receiverReady else {
                session.issue = "Enter the authorized USB serial and confirm that Eyepiece is already running."
                return
            }
            guard validated60 || (fps == 60 && input == .synthetic && frameCount == 600) else {
                session.issue = "Run the first live trial as a 600-frame test pattern at 60 FPS and confirm it passed before extending the session."
                return
            }
            args += ["--serial", serial, "--receiver-ready"]
            if validated60 { args += ["--validated-60fps", "--validated-live"] }
            if !key.isEmpty { args += ["--adb-key", key] }
            if !adb.isEmpty { args += ["--adb", adb] }
        }
        if !helper.isEmpty { args += ["--helper", helper] }
        session.start(python: python, arguments: args, simulated: simulated, timedDuration: timedDuration, bitrate: bitrate)
    }
}
