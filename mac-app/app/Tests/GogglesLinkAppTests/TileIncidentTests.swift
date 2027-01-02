import Foundation
import Testing
@testable import GogglesLink
@testable import GogglesLinkCore

@MainActor
struct TileIncidentTests {
    private func run(_ model: ReceiveModel, _ lines: [String]) async throws {
        let text = lines.joined(separator: "\n") + "\n"
        model.start(command: BackendCommand(executable: "/bin/sh", arguments: [
            "-c", "printf '%s' \"$1\" >&2", "fixture", text
        ], environment: ["PATH": "/usr/bin:/bin"]))
        for _ in 0..<500 where model.isRunning { try await Task.sleep(for: .milliseconds(10)) }
        try #require(!model.isRunning)
    }

    private let first = #"{"v":1,"event":"tile_warning","tile_warn_seq":1,"tile_warning":"first"}"#
    private let last = #"{"v":1,"event":"receive","phase":"idle","message":"record_failed","detail":"disk","tile_warn_seq":1,"tile_warning":"first"}"#
    private let second = #"{"v":1,"event":"tile_warning","tile_warn_seq":2,"tile_warning":"second"}"#

    @Test func lostStatusOrCompactCopy() async throws {
        for lines in [[first, first], [last], [first, last, first]] {
            let model = ReceiveModel()
            try await run(model, lines)
            #expect(model.tileWarning == "first")
            if lines.contains(last) {
                #expect(model.status.detail == "disk")
                #expect(model.status.message == "record_failed")
            }
            model.dismissTileWarning()
            #expect(model.tileWarning.isEmpty)
        }
    }

    @Test func retainEachIncidentAcrossRuns() async throws {
        let model = ReceiveModel()
        try await run(model, [first, last, first, second, second])
        #expect(model.tileWarning == "first")
        try await run(model, [first, last])
        #expect(model.tileWarning == "first")
        let displayed = model.dismissalCount
        model.dismissTileWarning(displayed: displayed)
        model.dismissTileWarning(displayed: displayed)
        #expect(model.tileWarning == "second")
        model.dismissTileWarning()
        #expect(model.tileWarning == "first")
        model.dismissTileWarning()
        #expect(model.tileWarning.isEmpty)
    }
}
