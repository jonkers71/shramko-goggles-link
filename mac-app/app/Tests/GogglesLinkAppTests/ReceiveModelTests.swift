import Foundation
import Testing
@testable import GogglesLink
@testable import GogglesLinkCore

@MainActor
struct ReceiveModelTests {
    private let failed = #"{"result":"failed","file":"first.h264","detail":"disk"}"#
    private let saved = #"{"result":"saved","file":"second.mp4","detail":""}"#

    private func status(_ message: String, _ list: String?, detail: String = "") -> String {
        let rows = list.map { #","recordings":\#($0)"# } ?? ""
        return #"{"v":1,"event":"receive","phase":"idle","message":"\#(message)","detail":"\#(detail)"\#(rows)}"# + "\n"
    }

    private func run(_ model: ReceiveModel, _ lines: String, exit: Int) async throws {
        // Real process and parser, synthetic status lines on stderr.
        model.start(command: BackendCommand(executable: "/bin/sh", arguments: [
            "-c", "printf '%s' \"$1\" >&2; exit \"$2\"", "fixture", lines, String(exit)
        ], environment: ["PATH": "/usr/bin:/bin"]))
        for _ in 0..<500 where model.isRunning { try await Task.sleep(for: .milliseconds(10)) }
        try #require(!model.isRunning)
    }

    @Test func damagedStatusKeepsFailure() async throws {
        let first = status("record_failed", "[\(failed)]", detail: "disk")
        for (list, message, code) in [
            ("[null]" as String?, "record_failed", 1), (#""damaged""#, "idle", 0),
            ("[{}]", "saved", 0), ("[]", "idle", 1), (nil, "idle", 0),
            ("[\(saved)]", "saved", 0), ("[\(failed)]", "saved", 0),
            ("[\(failed),{}]", "idle", 0), ("[\(failed),\(saved)]", "saved", 0)
        ] {
            let model = ReceiveModel()
            try await run(model, first + status(message, list), exit: code)
            let final = model.status
            let expected = list == "[\(failed),\(saved)]" ? ["failed", "saved"] : ["failed"]
            #expect(final.recordings.map(\.result) == expected)
            #expect(final.recordings.first?.file == "first.h264")
            #expect(final.message == "record_failed")
            #expect(final.detail == "disk")
        }
    }

    @Test func recoveryAndRestart() async throws {
        let model = ReceiveModel()
        let first = status("record_failed", "[\(failed)]", detail: "disk")
        let later = status("record_failed", "[\(failed),\(saved)]", detail: "disk")
        try await run(model, first + status("idle", "[null]") + later, exit: 1)
        #expect(model.status.recordings.map(\.result) == ["failed", "saved"])
        #expect(model.status.message == "record_failed")
        try await run(model, status("saved", "[\(saved)]"), exit: 0)
        #expect(model.status.recordings.map(\.result) == ["saved"])
        #expect(model.status.message == "saved")
        #expect(!model.endedBadly)
    }

    @Test func failureWithoutAFileStaysVisible() async throws {
        let model = ReceiveModel()
        try await run(model, status("record_failed", "[]", detail: "create") + status("saved", nil), exit: 0)
        #expect(model.status.recordings.isEmpty)
        #expect(model.status.message == "record_failed")
        #expect(model.status.detail == "create")
    }
}

/// The end of a receive run: a truncated final line and a dropped oversized line make the result
/// unavailable, and an unavailable result never ends as success — not even when the helper exits 0.
/// The helper is a shell script here: offline, no goggles, no USB. It writes to stderr, which is the
/// helper's status pipe (ReceiveProcess); its stdout is the picture and stays empty.
@MainActor
@Suite("Empfang: Ende eines Laufs")
struct ReceiveModelLineLossTests {
    /// Starts `script` as the helper and returns the model after the run ended.
    private func run(_ script: String) async throws -> ReceiveModel {
        let model = ReceiveModel()
        model.start(command: BackendCommand(executable: "/bin/sh", arguments: ["-c", script],
                                            environment: ["PATH": "/usr/bin:/bin"]))
        var polls = 0
        while model.isRunning, polls < 500 {
            polls += 1
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(!model.isRunning)
        return model
    }

    @Test("Eine abgeschnittene letzte Zeile: Ergebnis nicht verfügbar, kein Erfolg")
    func truncatedFinalLineIsNotSuccess() async throws {
        let model = try await run("""
            printf '{"v":1,"event":"receive","phase":"live","message":"live"}\\n' >&2
            printf '{"v":1,"event":"recei' >&2
            """)

        #expect(model.resultUnavailable)      // the line never completed: it cannot be recovered
        #expect(model.endedBadly)             // ... so the run does not end as success,
        #expect(model.status.phase == .error) // ... even though the helper exited 0
    }

    @Test("Eine verworfene überlange Zeile: kein Erfolg, auch nicht bei Exit 0")
    func droppedLineIsNotSuccess() async throws {
        let model = try await run("""
            printf '{"v":1,"event":"receive","phase":"live","message":"live"}\\n' >&2
            head -c 1048577 /dev/zero | tr '\\0' 'x' >&2
            printf '\\n{"v":1,"event":"receive","phase":"live","message":"saved","record_file":"/tmp/a.mp4"}\\n' >&2
            """)

        #expect(model.resultUnavailable)      // the drop was known (on the base: a warning alone)...
        #expect(model.endedBadly)             // ... but the run still ended as success on the base,
        #expect(model.status.phase == .error) // ... although a result never arrived
    }

    @Test("Eine überlange Zeile ohne Zeilenende: kein Erfolg, auch nicht bei sofortigem Ende")
    func oversizedUnterminatedLineAtEndIsNotSuccess() async throws {
        let model = try await run("""
            printf '{"v":1,"event":"receive","phase":"live","message":"live"}\\n' >&2
            head -c 1048577 /dev/zero | tr '\\0' 'x' >&2
            """)

        #expect(model.resultUnavailable)
        #expect(model.endedBadly)
        #expect(model.status.phase == .error)
    }

    /// Healthy control: a run whose lines all arrive, and whose helper exits 0, ends as before.
    @Test("Kontrolle: ganze Zeilen und Exit 0 enden weiter als bereit")
    func completeLinesStillEndIdle() async throws {
        let model = try await run("""
            printf '{"v":1,"event":"receive","phase":"live","message":"saved","record_file":"/tmp/a.mp4"}\\n' >&2
            """)

        #expect(!model.resultUnavailable)
        #expect(!model.endedBadly)
        #expect(model.status.phase == .idle)
        #expect(model.status.message == "saved")
    }

    @Test func endWaitsForTheOldVideoReader() async throws {
        // The helper exits with status at EOF. Another descriptor still owns
        // the last video unit during the existing half-second drain grace.
        let script = #"(exec 2>/dev/null; /bin/sleep 0.16; printf '\000\000\000\001A') & exit 0"#
        let command = BackendCommand(executable: "/bin/sh", arguments: ["-c", script],
                                     environment: ["PATH": "/usr/bin:/bin"])
        var events = [String]()
        let run = ReceiveProcess(command: command, onUnits: { units in
            if units == [Data([65])] { events.append("video") }
        }, onLine: { _ in }, onEnd: { events.append("end \($0)") })
        try run.start()
        for _ in 0..<300 where events.count < 2 { try await Task.sleep(for: .milliseconds(10)) }
        #expect(events == ["video", "end 0"])
    }
}

@MainActor
struct ReceiveDeathTests {
    private func drive(_ model: ReceiveModel, _ lines: String, _ end: String) async throws {
        model.start(command: BackendCommand(executable: "/bin/sh", arguments: [
            "-c", "printf '%s' \"$1\" >&2; " + end, "fixture", lines
        ], environment: ["PATH": "/usr/bin:/bin"]))
        for _ in 0..<500 where model.isRunning { try await Task.sleep(for: .milliseconds(10)) }
        try #require(!model.isRunning)
        #expect(!model.isListening && !model.canRecord && !model.status.recording)
    }

    @Test func helperKilledWithOrWithoutAPath() async throws {
        let active = #"{"v":1,"event":"receive","phase":"live","message":"record_failed","detail":"prior open","recording":true,"record_file":"flight.h264","recordings":[{"result":"saved","file":"prior.mp4","detail":""}]}"#
        let model = ReceiveModel()
        for line in [active, ""] {
            let before = Date()
            try await drive(model, line.isEmpty ? "" : line + "\n", "kill -KILL $$")
            #expect(model.endedBadly && model.status.phase == .error)
            #expect(model.status.message == (line.isEmpty ? "error" : "record_failed"))
            #expect(model.status.detail.contains(" 9)"))
            #expect(model.status.detail.contains(String(localized: "No recording path was reported.")) == line.isEmpty)
            #expect(model.status.recordFile == (line.isEmpty ? "" : "flight.h264"))
            #expect(model.status.recordings.map(\.file) == (line.isEmpty ? [] : ["prior.mp4"]))
            if !line.isEmpty { #expect(model.status.detail.contains("prior open")) }
            let lower = String(before.ISO8601Format().prefix(16))
            let upper = String(Date().ISO8601Format().prefix(16))
            #expect(model.status.detail.contains(lower) || model.status.detail.contains(upper))
            print("RECEIVER-DEATH", model.status.detail, model.status.recordFile, model.status.recordings.map(\.file))
        }
        let idle = #"{"v":1,"event":"receive","phase":"idle","message":"idle"}"#
        try await drive(model, idle + "\n", "exit 0")
        #expect(!model.endedBadly && model.status.phase == .idle && model.status.detail.isEmpty)
    }
}
