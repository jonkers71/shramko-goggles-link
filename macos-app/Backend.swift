import Foundation

struct BackendEvent: Decodable {
    let event: String
    var state: String?
    var path: String?
    var elapsed_seconds: Double?
    var send_fps: Double?
    var avg_capture_fps: Double?
    var avg_encode_fps: Double?
    var latency_p95_ms: Double?
    var repeated_frames: Int?
    var skipped_frames: Int?
    var missed_slots: Int?
    var capture_fps: Double?
    var encode_fps: Double?
    var latency_ms: Double?
    var bitrate_mbps: Double?
    var average_mbps: Double?
    var peak_mbps: Double?
    var sample_seconds: Double?
    var sample_bytes: Int?
    var sample_idrs: Int?
    var max_send_ms: Double?
    var sent: Int?
    var frame_reports: Int?
    var dropped: Int?
    var decode_us: Int?
    var decoder: Int?
}

/// Coalesce pipe output so slow UI rendering cannot queue one task per line.
final class PendingLines: @unchecked Sendable {
    private let lock = NSLock()
    private var lines: [String] = []
    private var scheduled = false
    private let deliver: @MainActor @Sendable ([String]) -> Void

    init(deliver: @escaping @MainActor @Sendable ([String]) -> Void) {
        self.deliver = deliver
    }

    func append(_ line: String) {
        lock.lock()
        if lines.count == 200 { lines.removeFirst() }
        lines.append(line)
        let schedule = !scheduled
        scheduled = true
        lock.unlock()
        if schedule {
            DispatchQueue.main.async {
                self.lock.lock()
                let batch = self.lines
                self.lines.removeAll(keepingCapacity: true)
                self.scheduled = false
                self.lock.unlock()
                self.deliver(batch)
            }
        }
    }
}

/// Owns a single runner process. Reads and waits on background queues.
final class BackendProcess: @unchecked Sendable {
    private let lock = NSLock()
    private var process: Process?
    private var stopping = false

    func start(directory: URL, python: String, arguments: [String],
               line: @escaping @Sendable (String) -> Void,
               done: @escaping @Sendable (Int32, Bool) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async {
            let child = Process()
            let pipe = Pipe()
            child.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            child.arguments = [python, "-u", "scripts/macos_sender_demo.py"] + arguments
            child.currentDirectoryURL = directory
            child.standardOutput = pipe
            child.standardError = pipe
            self.lock.lock()
            if self.stopping {
                self.lock.unlock()
                done(0, true)
                return
            }
            do {
                try child.run()
                self.process = child
            } catch {
                self.lock.unlock()
                line(error.localizedDescription)
                done(1, false)
                return
            }
            self.lock.unlock()
            pipe.fileHandleForWriting.closeFile()
            var pending = Data()
            while true {
                let bytes = pipe.fileHandleForReading.availableData
                if bytes.isEmpty { break }
                pending.append(bytes)
                while let newline = pending.firstIndex(of: 10) {
                    line(String(decoding: pending[..<newline].prefix(8192), as: UTF8.self))
                    pending.removeSubrange(...newline)
                }
                if pending.count > 8192 {
                    line(String(decoding: pending.prefix(8192), as: UTF8.self))
                    pending.removeAll(keepingCapacity: true)
                }
            }
            if !pending.isEmpty { line(String(decoding: pending, as: UTF8.self)) }
            child.waitUntilExit()
            self.lock.lock()
            self.process = nil
            let wasStopped = self.stopping
            self.lock.unlock()
            done(child.terminationStatus, wasStopped)
        }
    }

    func stop() {
        DispatchQueue.global(qos: .userInitiated).async {
            self.lock.lock()
            defer { self.lock.unlock() }
            guard !self.stopping else { return }
            self.stopping = true
            if let child = self.process, child.isRunning { child.terminate() }
        }
    }
}
