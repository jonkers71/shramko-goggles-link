import AppKit
import CoreGraphics
import ScreenCaptureKit
import SwiftUI

enum Input: String, CaseIterable, Identifiable {
    case synthetic = "Test pattern", desktop = "Display", window = "Application window"
    var id: Self { self }
    var argument: String {
        switch self {
        case .synthetic: return "synthetic"
        case .desktop: return "desktop"
        case .window: return "window"
        }
    }
}

struct CaptureSource: Identifiable {
    let id: UInt32
    let title: String
}

enum StreamingState: String {
    case idle = "Idle", starting = "Starting", streaming = "Streaming"
    case stopping = "Stopping", stopped = "Stopped", completed = "Completed", failed = "Failed"
}

@MainActor
final class Session: ObservableObject {
    @Published var state: StreamingState = .idle
    @Published var connection = "Disconnected"
    @Published var logFolder: URL?
    @Published var targetBitrate: Int?
    let buildIdentity = "v\(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "dev") · \(Bundle.main.object(forInfoDictionaryKey: "ShramkoGitRevision") as? String ?? "unknown")"
    @Published var average: BackendEvent?
    @Published var startedAt: ContinuousClock.Instant?
    @Published var stoppedAt: ContinuousClock.Instant?
    @Published var duration: Int?
    private var simulation = true
    @Published var issue: String?
    @Published var lines: [String] = []
    @Published var displays: [CaptureSource] = []
    @Published var windows: [CaptureSource] = []
    @Published var loadingSources = false
    @Published var sourceAccessDenied = false
    @Published var running = false
    @Published var encoder: BackendEvent?
    @Published var transport: BackendEvent?
    @Published var final: BackendEvent?
    private var backend: BackendProcess?
    var onStopped: (() -> Void)?

    let directory: URL = {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--repo"), i + 1 < args.count {
            return URL(fileURLWithPath: args[i + 1], isDirectory: true).standardizedFileURL
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
    }()

    func refresh(retryDeniedAccess: Bool = false) async {
        guard !loadingSources else { return }
        let preflight = CGPreflightScreenCaptureAccess()
        if sourceAccessDenied && !preflight && !retryDeniedAccess {
            issue = "ScreenCaptureKit previously reported denied access. Check Screen & System Audio Recording, or choose Retry screen access."
            return
        }
        loadingSources = true
        let bundle = Bundle.main
        appendDiagnostic("Sources: preflight=\(preflight), bundle=\(bundle.bundleIdentifier ?? "none"), path=\(bundle.bundleURL.path)")
        defer { loadingSources = false }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
            displays = content.displays.map { display in
                let name = NSScreen.screens.first {
                    ($0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value == display.displayID
                }?.localizedName ?? "Display \(display.displayID)"
                return CaptureSource(id: display.displayID, title: "\(name) · \(display.width)×\(display.height)")
            }
            windows = content.windows.compactMap { window in
                guard window.windowLayer == 0, let app = window.owningApplication,
                      app.processID != ProcessInfo.processInfo.processIdentifier,
                      window.frame.width >= 100, window.frame.height >= 100 else { return nil }
                let title = window.title.flatMap { $0.isEmpty ? nil : $0 }
                return CaptureSource(id: window.windowID, title: title.map { "\(app.applicationName) — \($0)" } ?? app.applicationName)
            }.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
            sourceAccessDenied = false
            appendDiagnostic("Sources: ScreenCaptureKit succeeded; \(content.displays.count) displays, \(content.windows.count) windows (\(windows.count) selectable); preflight after=\(CGPreflightScreenCaptureAccess())")
            issue = displays.isEmpty && windows.isEmpty ? "ScreenCaptureKit returned no selectable sources." : nil
        } catch {
            let failure = error as NSError
            displays = []
            windows = []
            sourceAccessDenied = (error as? SCStreamError)?.code == .userDeclined
            appendDiagnostic("Sources: ScreenCaptureKit failed; domain=\(failure.domain), code=\(failure.code), preflight after=\(CGPreflightScreenCaptureAccess()); \(failure.localizedDescription)")
            issue = sourceAccessDenied
                ? "macOS denied screen capture for this app. Check Screen & System Audio Recording, then retry."
                : "ScreenCaptureKit could not list sources (\(failure.domain) \(failure.code)). See Diagnostics."
        }
    }

    private func appendDiagnostic(_ line: String) {
        if lines.count >= 200 { lines.removeFirst() }
        if !line.isEmpty { lines.append(String(line.prefix(2048))) }
    }

    func start(python: String, arguments: [String], simulated: Bool, timedDuration: Int?, bitrate: Int) {
        guard !running else { return }
        guard FileManager.default.isReadableFile(atPath: directory.appendingPathComponent("scripts/macos_sender_demo.py").path) else {
            issue = "Backend checkout could not be found. Launch with --repo pointing to this checkout."
            return
        }
        guard !python.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            issue = "Set a Python executable under Backend settings."
            return
        }
        issue = nil
        encoder = nil
        transport = nil
        final = nil
        state = .starting
        connection = "Starting backend"
        simulation = simulated
        average = nil
        logFolder = nil
        startedAt = nil
        stoppedAt = nil
        duration = timedDuration
        targetBitrate = bitrate
        running = true
        let process = BackendProcess()
        let pending = PendingLines { [weak self] lines in
            for line in lines { self?.consume(line) }
        }
        backend = process
        process.start(directory: directory, python: (python as NSString).expandingTildeInPath, arguments: arguments) { [weak self] line in
            if self != nil { pending.append(line) }
        } done: { [weak self] code, stopped in
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.backend = nil
                self.running = false
                if let start = self.startedAt, let elapsed = self.average?.elapsed_seconds {
                    self.stoppedAt = start.advanced(by: .seconds(elapsed))
                } else {
                    self.stoppedAt = .now
                }
                if stopped && (code == 0 || code == 130) {
                    self.state = .stopped
                } else {
                    self.state = code == 0 ? .completed : .failed
                }
                self.connection = "Disconnected"
                if self.state == .failed {
                    self.issue = self.lines.last ?? "Backend exited with status \(code). Open Diagnostics for details."
                }
                if let done = self.onStopped {
                    self.onStopped = nil
                    done()
                }
            }
        }
    }

    func stop() {
        if running {
            state = .stopping
            backend?.stop()
        }
    }

    private func consume(_ line: String) {
        if let event = try? JSONDecoder().decode(BackendEvent.self, from: Data(line.utf8)) {
            switch event.event {
            case "phase":
                if state != .stopping { connection = event.state ?? connection }
            case "receiver":
                if state != .stopping { connection = simulation ? "Simulated receiver" : "Eyepiece connected" }
            case "logs":
                logFolder = event.path.map { URL(fileURLWithPath: $0, isDirectory: true) }
            case "session_average": average = event
            case "encoder":
                encoder = event
                if state == .starting {
                    startedAt = .now.advanced(by: .seconds(-(event.elapsed_seconds ?? 0)))
                    state = .streaming
                }
            case "transport":
                transport = event
                if state == .starting {
                    startedAt = .now.advanced(by: .seconds(-(event.elapsed_seconds ?? 0)))
                    state = .streaming
                }
            case "sender_complete": final = event
            default: break
            }
        } else {
            appendDiagnostic(line)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    var session: Session?
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let session, session.running else { return .terminateNow }
        session.onStopped = { sender.reply(toApplicationShouldTerminate: true) }
        session.stop()
        return .terminateLater
    }
}

@main
struct LensLinkApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var session = Session()
    var body: some Scene {
        Window("Shramko Goggles Link", id: "main") {
            DemoView(session: session)
                .onAppear { delegate.session = session }
                .onDisappear { session.stop() }
        }
        .defaultSize(width: 850, height: 690)
    }
}
