import Foundation
import GogglesLinkCore
import Observation
import os

/// The "Goggles to Mac" tab: one run of backend/gl_receive.py at a time, what it reports, and the picture.
@MainActor
@Observable
final class ReceiveModel {
    private static let logger = Logger(subsystem: "app.goggleslink.mac", category: "receive")

    /// Where recordings go: Movies/Goggles Link.
    static let folder: String = {
        let movies = FileManager.default.urls(for: .moviesDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Movies")
        return movies.appendingPathComponent("Goggles Link").path
    }()

    private(set) var status = ReceiveStatus()
    /// From Start until the helper's process ended.
    private(set) var isRunning = false
    /// A status line came: the helper has its signal handlers, so recording can be switched.
    private(set) var isListening = false
    /// The last line that was not a status line (a Python error), shown when the run ends with a problem.
    private(set) var lastText = ""
    /// A status line could not be recovered: dropped as oversized, or cut off by the end of the
    /// stream (LineBuffer). Its result never arrives. Shown while the tab is open, next to whatever
    /// the later, valid status lines report.
    private(set) var resultUnavailable = false
    /// The lost line was the final one, cut off by the end of the stream (not an oversized drop):
    /// the notice says which of the two happened.
    private(set) var truncatedFinalLine = false
    /// The helper ended with a problem it could not describe in a status line, or a status line
    /// could not be recovered at all.
    private(set) var endedBadly = false
    /// Keep every incident until dismissed, including across Starts. Only the helper sequence resets.
    private var warnings: [String] = []
    private var seenWarning = 0
    private(set) var dismissalCount = 0
    var tileWarning: String { warnings.first ?? "" }

    let feeder = LiveVideoFeeder()
    private var process: ReceiveProcess?
    private var activity: (any NSObjectProtocol)?

    var canRecord: Bool {
        isRunning && isListening && status.phase.isRunning && status.phase != .stopping
    }

    /// The notice for `resultUnavailable`, naming the loss that happened.
    var unavailableNotice: String {
        truncatedFinalLine ? LineBuffer.truncatedLineNotice : LineBuffer.oversizedLineNotice
    }

    func start(command: BackendCommand) {
        guard !isRunning else { return }
        status = ReceiveStatus()
        status.phase = .preparing
        seenWarning = 0
        isListening = false
        lastText = ""
        resultUnavailable = false
        truncatedFinalLine = false
        endedBadly = false
        feeder.reset()
        let run = ReceiveProcess(
            command: command,
            onUnits: { [weak self] units in self?.show(units) },
            onLine: { [weak self] line in self?.receive(line) },
            onEnd: { [weak self] code in self?.ended(exitCode: code) })
        do {
            try run.start()
            process = run
            isRunning = true
            activity = ProcessInfo.processInfo.beginActivity(options: [.userInitiated, .latencyCritical],
                                                             reason: "Receiving the goggles' picture")
        } catch {
            Self.logger.error("receiver not started: \(String(describing: error), privacy: .public)")
            status.phase = .error
            status.message = "error"
            status.detail = String(describing: error)
        }
    }

    func stop() {
        process?.requestStop()
    }

    func dismissTileWarning(displayed: Int? = nil) {
        guard !warnings.isEmpty, displayed == nil || displayed == dismissalCount else { return }
        warnings.removeFirst()
        dismissalCount += 1
    }

    private func rememberWarning(_ text: String, number: Int?) {
        guard !text.isEmpty else { return }
        if let number {
            guard number > seenWarning else { return }
            seenWarning = number
        } else if !warnings.isEmpty {
            return  // legacy helpers sent unnumbered warnings only on first occurrence
        }
        warnings.append(text)
    }

    func setRecording(_ on: Bool) {
        guard canRecord else { return }
        process?.setRecording(on)
    }

    private func show(_ units: [Data]) {
        units.forEach { feeder.feed($0) }
    }

    private func receive(_ line: ReceiveLine) {
        switch line {
        case .status(var new):
            // Results only ever accumulate within one run. Keep accepting live state even when
            // a damaged snapshot drops or changes a result that the helper already reported.
            let lostHistory = !new.recordings.starts(with: status.recordings)
            if lostHistory {
                new.recordings = status.recordings
            }
            // The pinned warning can also be the only evidence of a file that could not be created.
            if status.hasRecordOutcome && new.phase != .error &&
                (lostHistory || !new.hasRecordOutcome || new.detail.isEmpty) {
                new.message = status.message
                new.detail = status.detail
            }
            status = new
            isListening = true
            rememberWarning(new.tileWarning, number: new.tileWarningSequence)
        case .tileWarning(let number, let text):
            rememberWarning(text, number: number)
        case .log(let text):
            Self.logger.info("\(text, privacy: .public)")
        case .unparsed(let text):
            lastText = text
            Self.logger.warning("\(text, privacy: .public)")
        case .oversizedLine:
            resultUnavailable = true
            Self.logger.warning("\(LineBuffer.oversizedLineNotice, privacy: .public)")
        case .truncatedLine(let text):
            resultUnavailable = true
            truncatedFinalLine = true
            Self.logger.warning("\(LineBuffer.truncatedLineNotice, privacy: .public) Last bytes: \(text, privacy: .public)")
        case .exit:
            break
        }
    }

    private func ended(exitCode: Int) {
        process = nil
        isRunning = false
        isListening = false
        feeder.reset()
        // A non-zero exit only repeats an outcome the helper's last status line already named (a failed,
        // refused or incomplete recording, or a Record that never got its file): keep that specific message
        // and detail. Only a problem the helper could not describe becomes the generic error.
        // A lost line or interrupted recording permits no clean end, even at exit zero.
        let interrupted = status.recording
        status.recording = false
        if exitCode < 0 {
            // Observation time only. The helper may have died before reporting a path.
            endedBadly = true
            status.phase = .error
            status.message = interrupted ? "record_failed" : "error"
            let cause = String(localized: "Helper termination observed at \(Date().ISO8601Format()) (signal \(-exitCode)).")
            let path = status.recordFile.isEmpty ? String(localized: "No recording path was reported.") : ""
            status.detail = [status.detail, cause, path].filter { !$0.isEmpty }.joined(separator: "\n")
        } else if status.phase != .error && (resultUnavailable || interrupted || (exitCode != 0 && !status.hasRecordOutcome)) {
            endedBadly = true
            status.phase = .error
            status.message = "error"
            if status.detail.isEmpty {
                status.detail = resultUnavailable ? unavailableNotice : lastText
            }
        } else if status.phase.isRunning {
            status.phase = .idle
        }
        if let activity {
            ProcessInfo.processInfo.endActivity(activity)
        }
        activity = nil
    }
}
