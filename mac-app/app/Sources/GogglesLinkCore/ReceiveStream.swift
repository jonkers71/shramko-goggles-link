import Foundation

/// The units backend/gl_receive.py writes to its stdout: each is a 4-byte big-endian length, then that many bytes
/// of H.264 Annex-B exactly as the goggles sent them. A pipe chunk can end anywhere, so bytes are kept until a
/// unit is whole.
public struct UnitFrames: Equatable, Sendable {
    /// No goggles unit comes near this (at most 127 datagrams); a bigger length means the stream is out of step.
    public static let maxUnitBytes = 8 << 20

    private let pending: Data
    /// A length beyond `maxUnitBytes` came: nothing more is read from this stream.
    public let isBroken: Bool

    public init() {
        self.pending = Data()
        self.isBroken = false
    }

    private init(pending: Data, isBroken: Bool) {
        self.pending = pending
        self.isBroken = isBroken
    }

    /// The whole units in `pending + chunk` and the buffer holding what is left.
    public func appending(_ chunk: Data) -> (units: [Data], buffer: UnitFrames) {
        guard !isBroken else { return ([], self) }
        let all = [UInt8](pending + chunk)
        var units: [Data] = []
        var at = 0
        while all.count - at >= 4 {
            let length = Int(all[at]) << 24 | Int(all[at + 1]) << 16 | Int(all[at + 2]) << 8 | Int(all[at + 3])
            guard length <= Self.maxUnitBytes else {
                return (units, UnitFrames(pending: Data(), isBroken: true))
            }
            guard all.count - at - 4 >= length else { break }
            units.append(Data(all[(at + 4)..<(at + 4 + length)]))
            at += 4 + length
        }
        return (units, UnitFrames(pending: Data(all[at...]), isBroken: false))
    }
}

/// H.264 Annex-B bytes taken apart into NAL units, and put together the way CoreMedia samples hold them.
public enum H264Units {
    public static let sequenceParameterSet: UInt8 = 7
    public static let pictureParameterSet: UInt8 = 8
    public static let accessUnitDelimiter: UInt8 = 9

    /// Each NAL unit in Annex-B bytes, from its header byte on (start codes left out).
    public static func nalUnits(_ data: Data) -> [Data] {
        let bytes = [UInt8](data)
        var starts: [(code: Int, payload: Int)] = []
        var index = 0
        while index + 2 < bytes.count {
            if bytes[index] == 0, bytes[index + 1] == 0, bytes[index + 2] == 1 {
                let code = index > 0 && bytes[index - 1] == 0 ? index - 1 : index
                starts.append((code, index + 3))
                index += 3
            } else {
                index += 1
            }
        }
        var units: [Data] = []
        for (number, start) in starts.enumerated() {
            let end = number + 1 < starts.count ? starts[number + 1].code : bytes.count
            if end > start.payload {
                units.append(Data(bytes[start.payload..<end]))
            }
        }
        return units
    }

    public static func type(of nal: Data) -> UInt8 {
        (nal.first ?? 0) & 0x1F
    }

    /// Every NAL unit behind a 4-byte big-endian length: the form a CoreMedia sample holds.
    public static func lengthPrefixed(_ nals: [Data]) -> Data {
        var out = Data()
        for nal in nals {
            var length = UInt32(nal.count).bigEndian
            withUnsafeBytes(of: &length) { out.append(contentsOf: $0) }
            out.append(nal)
        }
        return out
    }
}

/// What the receiving helper is doing (gui/recv/session.py PHASES).
public enum ReceivePhase: String, Sendable, Equatable, CaseIterable {
    case idle, preparing, live, stopping, error
    case waitingLink = "waiting_link"
    case waitingPicture = "waiting_picture"

    public var isRunning: Bool {
        switch self {
        case .preparing, .waitingLink, .waitingPicture, .live, .stopping: true
        case .idle, .error: false
        }
    }
}

/// The outcome of one recording of the helper's run (backend/gl_receive.py's `recordings`, from
/// gui/recv/session.py): every ended recording of the run is listed, and one entry per Record the run refused.
/// A later saved one never removes an earlier adverse entry.
public struct RecordingOutcome: Equatable, Sendable {
    /// 'saved', 'incomplete' (pictures never arrived: distinct from failed), 'failed', 'refused' (the Record
    /// never got a file: `file` is empty).
    public var result = ""
    /// The kept or saved file (the raw H.264 for a failed one; empty for a refused Record).
    public var file = ""
    /// The plain-language cause, or what the save reported.
    public var detail = ""

    public init() {}
}

/// One `receive` line of the helper: the phase and the numbers it measured.
public struct ReceiveStatus: Equatable, Sendable {
    public var phase: ReceivePhase = .idle
    /// 'live', 'no_adapter', 'waiting_picture', 'picture_stopped', 'saved', 'record_failed', 'record_refused',
    /// 'record_incomplete', 'busy', 'error', ...
    public var message = ""
    public var detail = ""
    public var width: Int?
    public var height: Int?
    public var fps: Double?
    public var mbps: Double?
    /// Units the goggles never got through whole, and units the app was too slow for.
    public var dropped = 0
    public var pipeDropped = 0
    public var recording = false
    public var recordFile = ""
    public var folder = ""
    /// This program switched the share tile on but could not confirm it off again (T5, gl-wp3-fix1,
    /// backend/gl_receive.py `tile_warning`): repeated with the same number until another incident.
    public var tileWarning = ""
    public var tileWarningSequence: Int?
    /// Every recording's outcome of this run, in the order they ended (empty until one ends).
    public var recordings: [RecordingOutcome] = []

    public init() {}
}

extension ReceiveStatus {
    /// The messages that already name the run's adverse recording outcome (record_failed also covers a Record
    /// that could not create its file). A non-zero exit of the helper then only repeats what the status line
    /// says, so the model keeps the line instead of overwriting it with the generic error.
    public static let recordOutcomeMessages: Set<String> = ["record_failed", "record_refused", "record_incomplete", "record_unknown"]

    /// True while `message` is one of the specific recording outcomes (see `recordOutcomeMessages`).
    public var hasRecordOutcome: Bool {
        Self.recordOutcomeMessages.contains(message)
    }
}

extension ReceiveStatus {
    /// The helper's own reason while it waits for the link (#437: two matching devices refused as ambiguous, a
    /// malformed or stale SHRAMKO_USB_PORT choice -- the `detail` of the waiting_link `receive` line); nil when
    /// the helper reports none, and the tab keeps its own cable advice.
    public var waitingLinkNotice: String? {
        phase == .waitingLink && !detail.isEmpty ? detail : nil
    }
}

/// A line the receiving helper wrote to its stderr.
public enum ReceiveLine: Equatable, Sendable {
    case status(ReceiveStatus)
    case tileWarning(Int, String)
    case log(String)
    case exit(Int)
    /// Anything else (a Python traceback, tool noise): shown as plain text.
    case unparsed(String)
    /// The line buffer dropped a line that grew beyond `LineBuffer.maxPendingBytes`: what that line
    /// reported is unrecoverable ("result unavailable"). Emitted by the stream reader, never parsed.
    case oversizedLine
    /// The stream ended in the middle of a line under `LineBuffer.maxPendingBytes`: the line never
    /// completed and never will, so what it reported is unrecoverable ("result unavailable").
    /// Emitted by the stream reader with the bytes that were left; never parsed.
    case truncatedLine(String)

    public static let protocolVersion = 1

    public static func parse(line: String) -> ReceiveLine {
        guard let data = line.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (object["v"] as? Int) == protocolVersion,
              let kind = object["event"] as? String
        else { return .unparsed(line) }
        switch kind {
        case "tile_warning":
            guard let number = object["tile_warn_seq"] as? Int, number > 0,
                  let text = object["tile_warning"] as? String, !text.isEmpty else { return .unparsed(line) }
            return .tileWarning(number, text)
        case "receive":
            guard let phase = (object["phase"] as? String).flatMap(ReceivePhase.init(rawValue:)) else {
                return .unparsed(line)
            }
            var status = ReceiveStatus()
            status.phase = phase
            status.message = object["message"] as? String ?? ""
            status.detail = object["detail"] as? String ?? ""
            status.width = object["width"] as? Int
            status.height = object["height"] as? Int
            status.fps = (object["fps"] as? NSNumber)?.doubleValue
            status.mbps = (object["mbps"] as? NSNumber)?.doubleValue
            status.dropped = object["dropped"] as? Int ?? 0
            status.pipeDropped = object["pipe_dropped"] as? Int ?? 0
            status.recording = object["recording"] as? Bool ?? false
            status.recordFile = object["record_file"] as? String ?? ""
            status.folder = object["folder"] as? String ?? ""
            status.tileWarning = object["tile_warning"] as? String ?? ""
            status.tileWarningSequence = object["tile_warn_seq"] as? Int
            // A malformed entry ends the usable prefix. A blank placeholder would prevent a later
            // complete snapshot from extending the same history.
            for item in object["recordings"] as? [Any] ?? [] {
                guard let entry = item as? [String: Any],
                      let result = entry["result"] as? String,
                      ["saved", "failed", "incomplete", "refused", "unknown"].contains(result),
                      let file = entry["file"] as? String,
                      let detail = entry["detail"] as? String else { break }
                var outcome = RecordingOutcome()
                outcome.result = result
                outcome.file = file
                outcome.detail = detail
                status.recordings.append(outcome)
            }
            return .status(status)
        case "log":
            return .log(object["text"] as? String ?? "")
        case "exit":
            return .exit(object["code"] as? Int ?? 1)
        default:
            return .unparsed(line)
        }
    }
}

extension Toolchain {
    /// The Goggles -> Mac helper (backend/gl_receive.py, next to gl_backend.py), with the same Python and
    /// environment as the sending helper. nil while something is missing.
    public func receiveCommand(arguments: [String], baseEnvironment: [String: String]) -> BackendCommand? {
        guard let backend = paths[.backend],
              let sending = command(backendArguments: arguments, baseEnvironment: baseEnvironment)
        else { return nil }
        let folder = (backend as NSString).deletingLastPathComponent as NSString
        let receiver = folder.appendingPathComponent("gl_receive.py")
        return BackendCommand(executable: sending.executable,
                              arguments: sending.arguments.map { $0 == backend ? receiver : $0 },
                              environment: sending.environment)
    }
}

/// What the "Goggles to Mac" tab asks before the first Start of an app session. Start puts the goggles into service
/// mode (they stay in it until powered off), switches DJI's tile "Share Liveview to Mobile Device via Wi-Fi" on (Stop
/// switches it back off if the app switched it on) and copies the small program ggl_lvrelay to /data/local/tmp on the
/// goggles (Stop deletes it). backend/gl_receive.py refuses to start without `flag` (its CONSENT_FLAG, same string).
public struct ReceiveConsent: Equatable, Sendable {
    public static let flag = "--consent-service-mode"

    /// The user confirmed in this app session; never kept between launches.
    public private(set) var isGiven = false

    public init() {}

    public mutating func give() {
        isGiven = true
    }

    /// The helper's arguments for one Start, or nil while the user has not confirmed.
    public func arguments(folder: String) -> [String]? {
        guard isGiven else { return nil }
        return ["--watch-parent", Self.flag, "--folder", folder]
    }
}
