import Darwin
import Foundation

/// Exercises the same process controller used by the SwiftUI app without a WindowServer.
@main
struct Smoke {
    static func main() throws {
        let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
        let helper = root.appendingPathComponent("work/macos/fixture-encoder")
        try """
        #!/usr/bin/env python3
        import itertools, os, sys, time
        from pathlib import Path
        Path(__file__).with_suffix(".pid").write_text(str(os.getpid()))
        frames = int(sys.argv[3])
        duration = float(os.environ.get("SHRAMKO_CAPTURE_DURATION", "0"))
        started = time.monotonic()
        for i in itertools.count():
            if (frames and i >= frames) or (duration and time.monotonic() - started >= duration):
                break
            sys.stdout.buffer.write(bytes.fromhex('0000000109f0000000016588'))
            sys.stdout.buffer.flush()
            if i % 60 == 0:
                print('{"event":"encoder","encode_fps":60,"latency_ms":7.5}', file=sys.stderr, flush=True)
            time.sleep(0.002)
        """.write(to: helper, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: helper.path)
        let pidFile = helper.deletingPathExtension().appendingPathExtension("pid")
        defer {
            try? FileManager.default.removeItem(at: helper)
            try? FileManager.default.removeItem(at: pidFile)
        }
        let valid = ["synthetic", "--simulate", "--telemetry-json", "--helper", helper.path]
        run(root, valid, expected: 0)
        run(root, valid + ["--continuous"], expected: 130, stop: true)
        let pidText = try String(contentsOf: pidFile, encoding: .utf8)
        let pid = Int32(pidText)!
        for _ in 0..<40 {
            if kill(pid, 0) == -1 && errno == ESRCH { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        precondition(kill(pid, 0) == -1 && errno == ESRCH, "Fixture encoder survived Stop")
        print("PASS owned encoder process exited")
        run(root, valid + ["--mbit", "101"], expected: 2)
        run(root, valid + ["--helper", "/nonexistent"], expected: 1)
        run(root, valid + ["--timed", "--seconds", "1"], expected: 0)
        run(root, valid + ["--frame-count", "120"], expected: 0)
        var usage = rusage()
        if getrusage(RUSAGE_SELF, &usage) == 0 {
            print("Supervisor harness peak RSS: \(usage.ru_maxrss) bytes")
        }
    }

    static func run(_ root: URL, _ arguments: [String], expected: Int32, stop: Bool = false) {
        let finished = DispatchSemaphore(value: 0)
        let process = BackendProcess()
        process.start(directory: root, python: "python3", arguments: arguments) { line in
            if line.contains("\"event\":\"encoder\""), stop {
                process.stop()
            }
            if line.contains("sender_complete") {
                print(line)
            }
        } done: { code, stopped in
            let diagnostic = "process exit: \(code), stopped: \(stopped), expected: \(expected)\n"
            FileHandle.standardError.write(Data(diagnostic.utf8))
            precondition(code == expected && stopped == stop)
            finished.signal()
        }
        precondition(finished.wait(timeout: .now() + 12) == .success, "Backend process timed out")
        print("PASS exit \(expected)\(stop ? " after Stop" : "")")
    }
}
