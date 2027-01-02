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
