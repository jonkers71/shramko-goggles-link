import Foundation
import GogglesLinkCore
import Observation
import os

/// The app's state and actions. Views read it; everything that changes it goes through here.
@MainActor
@Observable
final class AppModel {
    static let shared = AppModel()

    private static let settingsKey = "streamSettings.v1"
    private static let termsKey = "acceptedTermsVersion"
    private static let termsVersion = 1
    private static let guideKey = "hasSeenConnectGuide"
    private static let environmentPoll: Duration = .seconds(2)
    private static let logger = Logger(subsystem: "app.goggleslink.mac", category: "session")

    private(set) var snapshot = SessionSnapshot()
    private(set) var toolchain: Toolchain
    private(set) var djiDeviceOnUSB = false
    private(set) var screenRecordingAllowed = false
    private(set) var displays: [DisplayInfo] = []
    private(set) var windows: [WindowInfo] = []
    private(set) var hasAcceptedTerms: Bool
    /// The tutorial on plugging in the goggles: open at the first start and when asked for.
    private(set) var showsConnectGuide: Bool
    private(set) var settings: StreamSettings
    /// Where the chosen window is, while the source is one window.
    private(set) var windowPresence: WindowPresence = .onScreen
    /// The people who built this; nil when the app has no list.
    private(set) var community: Community?
    /// The sheet that is open over the window.
    var sheet: WindowSheet?
    /// The "Goggles to Mac" tab: never runs at the same time as a sending (or uninstall) helper.
    let receiver: ReceiveModel

    private let defaults: UserDefaults
    private let locator: ToolLocator
    private var backend: BackendProcess?
    private var poller: Task<Void, Never>?
    private var hasAskedForScreenRecording = false
    /// Held while a stream runs: macOS must not slow the app down because its window is not in front.
    private var streamActivity: (any NSObjectProtocol)?
    private static let runsAsApp = Bundle.main.bundlePath.hasSuffix(".app")

    init(defaults: UserDefaults = .standard, community: Community? = nil) {
        self.defaults = defaults
        self.locator = ToolLocator(resources: Self.resourcesRoot())
        self.toolchain = locator.locate()
        self.hasAcceptedTerms = defaults.integer(forKey: Self.termsKey) >= Self.termsVersion
        self.showsConnectGuide = !defaults.bool(forKey: Self.guideKey)
        self.settings = Self.loadSettings(from: defaults)
        self.community = community ?? Self.bundledCommunity()
        self.receiver = ReceiveModel()
        refreshEnvironment()
        poller = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: Self.environmentPoll)
                self?.refreshEnvironment()
            }
        }
    }

    // MARK: - What the views ask

    /// No helper is there. Its `exit` event comes a moment before its process ends: a start in between would lose
    /// the new helper when the old one's end arrives, and Stop would do nothing.
    private var isIdle: Bool { !snapshot.isRunning && backend == nil }

    var canStart: Bool {
        hasAcceptedTerms && toolchain.isComplete && isIdle && !receiver.isRunning
            && (settings.source == .test || screenRecordingAllowed)
            && (settings.source != .window || chosenWindow != nil)
    }

    var needsScreenRecordingPermission: Bool {
        settings.source != .test && !screenRecordingAllowed
    }

    /// The window the settings name, while it is open.
    var chosenWindow: WindowInfo? {
        windows.first { $0.id == settings.windowID }
    }

    /// The chosen window is open, but minimised or hidden: the goggles would see black.
    var isChosenWindowAway: Bool {
        settings.source == .window && windowPresence == .away
    }

    var peopleTitle: String {
        guard let count = community?.people.count, count > 0 else {
            return String(localized: "The people who built this")
        }
        return String(localized: "\(count) people built this")
    }

    /// Windows can only be shown by the app's own capture helper.
    var canShowWindows: Bool { Self.captureHelper != nil }

    // MARK: - Actions

    func acceptTerms() {
        defaults.set(Self.termsVersion, forKey: Self.termsKey)
        hasAcceptedTerms = true
    }

    func openConnectGuide() {
        showsConnectGuide = true
    }

    func closeConnectGuide() {
        defaults.set(true, forKey: Self.guideKey)
        showsConnectGuide = false
    }

    /// Opens a sheet, unless the first-start notes or the tutorial are in front.
    func open(_ sheet: WindowSheet) {
        guard hasAcceptedTerms, !showsConnectGuide else { return }
        self.sheet = sheet
        if sheet == .people { refreshCommunity() }
    }

    /// The Mac sees the goggles on USB (or is already talking to them).
    var isGogglesConnected: Bool {
        djiDeviceOnUSB || snapshot.device != nil || snapshot.isStreaming
    }

    func update(_ newSettings: StreamSettings) {
        guard newSettings != settings else { return }
        settings = newSettings
        refreshWindowPresence()
        do {
            defaults.set(try JSONEncoder().encode(newSettings), forKey: Self.settingsKey)
        } catch {
            Self.logger.error("settings not saved: \(error.localizedDescription, privacy: .public)")
        }
    }

    func startStream() {
        guard canStart else { return }
        launch(kind: .stream, arguments: settings.backendArguments(captureHelper: Self.captureHelper))
    }

    func uninstallReceiver() {
        guard hasAcceptedTerms, toolchain.isComplete, isIdle, !receiver.isRunning else { return }
        launch(kind: .uninstall, arguments: ["uninstall"])
    }

    func stop() {
        backend?.requestStop()
        receiver.stop()
    }

    /// A sending (or uninstall) helper runs: the "Goggles to Mac" tab cannot start.
    var isSending: Bool { !isIdle }

    var canStartReceiving: Bool {
        hasAcceptedTerms && toolchain.isComplete && isIdle && !receiver.isRunning
    }

    /// The user confirmed, in this app session, what Start does to the goggles (ReceiveTab's dialog).
    private(set) var receiveConsent = ReceiveConsent()

    /// Start opens the confirmation first: the first Start of each app session.
    var needsReceiveConsent: Bool {
        !receiveConsent.isGiven
    }

    /// The dialog's Start: the consent holds for this app session, then the receiver starts.
    func confirmReceiving() {
        receiveConsent.give()
        startReceiving()
    }

    /// Without the consent there are no arguments, so nothing starts (and gl_receive.py would refuse anyway).
    func startReceiving() {
        guard canStartReceiving,
              let arguments = receiveConsent.arguments(folder: ReceiveModel.folder),
              let command = toolchain.receiveCommand(arguments: arguments,
                                                     baseEnvironment: ProcessInfo.processInfo.environment)
        else { return }
        receiver.start(command: command)
    }

    func requestScreenRecording() {
        SystemProbes.requestScreenRecording()
        refreshEnvironment()
    }

    /// Brings up macOS's own permission dialog by itself, once per launch, as soon as the notes are
    /// accepted. macOS shows that dialog only the first time; after that the card in the window
    /// leads to System Settings. Only in the real app: a test run must not open system dialogs.
    func askForScreenRecordingIfNeeded() {
        guard hasAcceptedTerms, needsScreenRecordingPermission, !hasAskedForScreenRecording,
              Self.runsAsApp else { return }
        hasAskedForScreenRecording = true
        requestScreenRecording()
    }

    func refreshEnvironment() {
        let found = locator.locate()
        if found != toolchain { toolchain = found }
        let usb = SystemProbes.djiDeviceOnUSB()
        if usb != djiDeviceOnUSB { djiDeviceOnUSB = usb }
        let allowed = SystemProbes.screenRecordingAllowed()
        if allowed != screenRecordingAllowed { screenRecordingAllowed = allowed }
        let current = SystemProbes.displays()
        if current != displays { displays = current }
        let open = Self.captureHelper == nil ? [] : SystemProbes.windows()
        if open != windows { windows = open }
        refreshWindowPresence()
    }

    private func refreshWindowPresence() {
        let presence = settings.source == .window
            ? SystemProbes.presence(ofWindow: settings.windowID) : .onScreen
        if presence != windowPresence { windowPresence = presence }
    }

    /// The published list of people, when it is newer than the one in the app. Not in a test run.
    private func refreshCommunity() {
        guard Self.runsAsApp else { return }
        Task { [weak self] in
            guard let published = await CommunityFeed.load(), let self else { return }
            let newest = self.community?.orNewer(published) ?? published
            if newest != self.community { self.community = newest }
        }
    }

    // MARK: - Backend

    /// The helper's Analog FPV panel (`gl_backend.py analog`); nil while the toolchain is incomplete.
    var analogCommand: BackendCommand? {
        toolchain.command(backendArguments: ["analog"], baseEnvironment: ProcessInfo.processInfo.environment)
    }

    private func launch(kind: SessionKind, arguments: [String]) {
        guard let command = toolchain.command(backendArguments: ["--watch-parent"] + arguments,
                                              baseEnvironment: ProcessInfo.processInfo.environment)
        else { return }
        snapshot = SessionSnapshot.started(kind)
        let process = BackendProcess(
            command: command,
            onEvent: { [weak self] event in self?.receive(event) },
            onEnd: { [weak self] code in self?.backendEnded(exitCode: code) },
            onLineDropped: { [weak self] in self?.noteLineDropped() })
        do {
            try process.start()
            backend = process
            if kind == .stream {
                streamActivity = ProcessInfo.processInfo.beginActivity(options: [.userInitiated, .latencyCritical],
                                                                       reason: "Streaming to the goggles")
            }
        } catch {
            Self.logger.error("backend not started: \(String(describing: error), privacy: .public)")
            let text = String(localized: "The helper program could not be started.")
            snapshot = snapshot
                .applying(.error(code: "internal", text: text))
                .ended(exitCode: 1)
        }
    }

    private func receive(_ event: BackendEvent) {
        snapshot = snapshot.applying(event)
    }

    /// The line buffer dropped an oversized line of the helper's output: say so in the run's log;
    /// whatever that line reported is unavailable.
    private func noteLineDropped() {
        snapshot = snapshot.applying(.log(.warn, LineBuffer.oversizedLineNotice))
    }

    private func backendEnded(exitCode: Int) {
        snapshot = snapshot.ended(exitCode: exitCode)
        backend = nil
        if let streamActivity {
            ProcessInfo.processInfo.endActivity(streamActivity)
        }
        streamActivity = nil
    }

    // MARK: - Storage and paths

    private static func loadSettings(from defaults: UserDefaults) -> StreamSettings {
        guard let data = defaults.data(forKey: settingsKey),
              let stored = try? JSONDecoder().decode(StreamSettings.self, from: data)
        else { return StreamSettings() }
        return stored
    }

    /// The list scripts/build_app.sh copies into the app; in a development run, the repository's own.
    private static func bundledCommunity() -> Community? {
        guard let resources = resourcesRoot() else { return nil }
        let folder = URL(fileURLWithPath: resources)
        for path in ["community.json", "../gui/ui/community/snapshot.json"] {
            if let data = try? Data(contentsOf: folder.appendingPathComponent(path)),
               let community = Community.parse(data) {
                return community
            }
        }
        return nil
    }

    /// The capture helper next to the app's own program (scripts/build_app.sh puts it there);
    /// nil in a development run, where ffmpeg grabs the screen.
    private static let captureHelper: String? = {
        guard runsAsApp, let program = Bundle.main.executableURL else { return nil }
        let helper = program.deletingLastPathComponent().appendingPathComponent("gl-capture").path
        return FileManager.default.isExecutableFile(atPath: helper) ? helper : nil
    }()

    /// The app bundle's Resources; in a development run (`swift run`) the project folder named
    /// by GL_DEV_ROOT.
    private static func resourcesRoot() -> String? {
        if runsAsApp {
            return Bundle.main.resourcePath
        }
        return ProcessInfo.processInfo.environment["GL_DEV_ROOT"]
    }
}
