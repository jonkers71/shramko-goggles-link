import Foundation
import GogglesLinkCore

/// One run of the Python backend: starts it, turns its output into events, stops it.
@MainActor
final class BackendProcess {
    enum StartError: Error {
        case couldNotStart(String)
    }

    private static let drainGrace: Duration = .milliseconds(500)
    private static let exitPoll: Duration = .milliseconds(50)

    private let process = Process()
    private let stdinPipe = Pipe()
    private let onLine: (String) -> Void
    private let onLineDropped: () -> Void
    private let onEnd: (Int) -> Void
    private var reader: Task<Void, Never>?
    private var stopRequested = false

    convenience init(command: BackendCommand, onEvent: @escaping (BackendEvent) -> Void,
                     onEnd: @escaping (Int) -> Void, onLineDropped: @escaping () -> Void = {}) {
        self.init(command: command, onLine: { onEvent(BackendEvent.parse(line: $0)) }, onEnd: onEnd,
                  onLineDropped: onLineDropped)
    }

    /// Every output line as it comes (the Analog FPV panel parses its own: AnalogMessage).
    /// `onLineDropped` fires once a run when the line buffer had to drop a line beyond its limit:
    /// that line's content is gone, so whatever it reported is unavailable (never silent).
    init(command: BackendCommand, onLine: @escaping (String) -> Void, onEnd: @escaping (Int) -> Void,
         onLineDropped: @escaping () -> Void = {}) {
        self.onLine = onLine
        self.onLineDropped = onLineDropped
        self.onEnd = onEnd
        process.executableURL = URL(fileURLWithPath: command.executable)
        process.arguments = command.arguments
        process.environment = command.environment
        process.currentDirectoryURL = FileManager.default.temporaryDirectory
    }

    var isRunning: Bool {
        process.isRunning
    }

    func start() throws {
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output      // tracebacks and tool noise show up in the log as plain lines
        // The backend watches this pipe: when the app goes away for any reason, the pipe closes and
        // the backend does its checked stop by itself. Nothing is ever written to it.
        process.standardInput = stdinPipe

        let (chunks, continuation) = AsyncStream<Data>.makeStream()
        output.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                continuation.finish()
            } else {
                continuation.yield(data)
            }
        }
        // A grandchild that kept the pipe open must not keep the app waiting for an end that never comes.
        let outputHandle = output.fileHandleForReading
        process.terminationHandler = { _ in
            Task {
                try? await Task.sleep(for: Self.drainGrace)
                outputHandle.readabilityHandler = nil
                continuation.finish()
            }
        }
        do {
            try process.run()
        } catch {
            output.fileHandleForReading.readabilityHandler = nil
            continuation.finish()
            throw StartError.couldNotStart(error.localizedDescription)
        }
        reader = Task { [weak self] in
            await self?.consume(chunks)
        }
    }

    /// The checked stop: the backend ends the receiver and brings the DJI screen back (5-15 s).
    /// Sent at most once per run: the stop sequence restores the goggles and must not be disturbed.
    func requestStop() {
        guard process.isRunning, !stopRequested else { return }
        stopRequested = true
        kill(process.processIdentifier, SIGINT)
    }

    /// The Analog FPV panel's requests (`gl_backend.py analog` reads them on stdin, one per line). False when the
    /// helper is gone. The stream runs never get anything written: for them stdin is only the parent watch.
    func send(line: String) -> Bool {
        guard process.isRunning else { return false }
        do {
            try stdinPipe.fileHandleForWriting.write(contentsOf: Data((line + "\n").utf8))
            return true
        } catch {
            return false
        }
    }

    /// The end of the requests: the panel's helper then runs its own closing() and exits.
    func closeInput() {
        try? stdinPipe.fileHandleForWriting.close()
    }

    private func consume(_ chunks: AsyncStream<Data>) async {
        var buffer = LineBuffer()
        var announcedDrop = false
        for await chunk in chunks {
            let result = buffer.appending(chunk)
            buffer = result.buffer
            result.lines.forEach { onLine($0) }
            if buffer.droppedOversizedLine, !announcedDrop {
                announcedDrop = true
                onLineDropped()
            }
        }
        if let rest = buffer.remainder {
            onLine(rest)
        }
        while process.isRunning {
            try? await Task.sleep(for: Self.exitPoll)
        }
        onEnd(Int(process.terminationStatus))
    }
}

// The processes the app starts all live in this file (tests/test_mac_app_contract.py pins it): the sending
// helper above, the receiving helper below.

/// One run of the Goggles -> Mac helper (backend/gl_receive.py). Its stdout is the picture (each unit behind its
/// length), its stderr the status lines. Stop: SIGINT (a recording is finished first). Recording: SIGUSR1 on,
/// SIGUSR2 off; send those only after the first status line, when the helper listens to them.
@MainActor
final class ReceiveProcess {
    enum StartError: Error {
        case couldNotStart(String)
    }

    private static let drainGrace: Duration = .milliseconds(500)
    private static let exitPoll: Duration = .milliseconds(50)

    private let process = Process()
    private let stdinPipe = Pipe()
    private let onUnits: ([Data]) -> Void
    private let onLine: (ReceiveLine) -> Void
    private let onEnd: (Int) -> Void
    private var videoReader: Task<Void, Never>?
    private var statusReader: Task<Void, Never>?
    private var stopRequested = false

    init(command: BackendCommand, onUnits: @escaping ([Data]) -> Void, onLine: @escaping (ReceiveLine) -> Void,
         onEnd: @escaping (Int) -> Void) {
        self.onUnits = onUnits
        self.onLine = onLine
        self.onEnd = onEnd
        process.executableURL = URL(fileURLWithPath: command.executable)
        process.arguments = command.arguments
        process.environment = command.environment
        process.currentDirectoryURL = FileManager.default.temporaryDirectory
    }

    var isRunning: Bool {
        process.isRunning
    }

    func start() throws {
        let video = Pipe()
        let status = Pipe()
        process.standardOutput = video
        process.standardError = status
        // The helper watches this pipe: when the app goes away, it closes and the helper stops by itself.
        process.standardInput = stdinPipe

        let (videoChunks, videoContinuation) = Self.chunks(from: video.fileHandleForReading)
        let (statusChunks, statusContinuation) = Self.chunks(from: status.fileHandleForReading)
        let videoHandle = video.fileHandleForReading
        let statusHandle = status.fileHandleForReading
        process.terminationHandler = { _ in
            Task {
                try? await Task.sleep(for: Self.drainGrace)
                videoHandle.readabilityHandler = nil
                statusHandle.readabilityHandler = nil
                videoContinuation.finish()
                statusContinuation.finish()
            }
        }
        do {
            try process.run()
        } catch {
            videoHandle.readabilityHandler = nil
            statusHandle.readabilityHandler = nil
            videoContinuation.finish()
            statusContinuation.finish()
            throw StartError.couldNotStart(error.localizedDescription)
        }
        videoReader = Task { [weak self] in
            await self?.consumeVideo(videoChunks)
        }
        statusReader = Task { [weak self] in
            await self?.consumeStatus(statusChunks)
        }
    }

    func requestStop() {
        guard process.isRunning, !stopRequested else { return }
        stopRequested = true
        kill(process.processIdentifier, SIGINT)
    }

    func setRecording(_ on: Bool) {
        guard process.isRunning, !stopRequested else { return }
        kill(process.processIdentifier, on ? SIGUSR1 : SIGUSR2)
    }

    private nonisolated static func chunks(from handle: FileHandle)
        -> (AsyncStream<Data>, AsyncStream<Data>.Continuation) {
        let (chunks, continuation) = AsyncStream<Data>.makeStream()
        handle.readabilityHandler = { handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                continuation.finish()
            } else {
                continuation.yield(data)
            }
        }
        return (chunks, continuation)
    }

    private func consumeVideo(_ chunks: AsyncStream<Data>) async {
        var frames = UnitFrames()
        for await chunk in chunks {
            let result = frames.appending(chunk)
            frames = result.buffer
            if !result.units.isEmpty {
                onUnits(result.units)
            }
        }
    }

    private func consumeStatus(_ chunks: AsyncStream<Data>) async {
        var buffer = LineBuffer()
        var announcedDrop = false
        for await chunk in chunks {
            let result = buffer.appending(chunk)
            buffer = result.buffer
            result.lines.forEach { onLine(ReceiveLine.parse(line: $0)) }
            if buffer.droppedOversizedLine, !announcedDrop {
                announcedDrop = true
                onLine(.oversizedLine)
            }
        }
        if let rest = buffer.remainder {
            // The line never got its newline: it cannot be completed, so it is reported as
            // truncated ("result unavailable"), not parsed as if it were whole.
            onLine(.truncatedLine(rest))
        }
        while process.isRunning {
            try? await Task.sleep(for: Self.exitPoll)
        }
        // Status EOF can precede the final video callback. The termination
        // handler above already closes both streams after the drain grace.
        await videoReader?.value
        // Negative numbers distinguish a signal from an ordinary helper exit code.
        let status = Int(process.terminationStatus)
        onEnd(process.terminationReason == .uncaughtSignal ? -status : status)
    }
}
