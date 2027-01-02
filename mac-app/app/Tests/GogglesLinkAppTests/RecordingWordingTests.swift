import Testing
import SwiftUI
@testable import GogglesLink
@testable import GogglesLinkCore

@MainActor
struct RecordingWordingTests {
    @Test func summaryAndRows() {
        let checked = "MP4 saved and playback verified. Recording completeness is unknown."
        for (word, file, detail, verified) in [
            ("unknown", "a.unknown.mp4", checked + " timing", true),
            ("unknown", "a.unknown.mp4", "timing", false),
            ("unknown", "a.unknown.mp4", "before recovery", false),
            ("unknown", "a.unknown.h264", "timing", false),
            ("unknown", "", "empty", false),
            ("failed", "a.part", "disk", false),
            ("refused", "", "busy", false),
            ("incomplete", "a.incomplete.mp4", "lost", false),
            ("saved", "a.mp4", "ok", false)
        ] {
            var row = RecordingOutcome()
            row.result = word
            row.file = file
            row.detail = detail
            var status = ReceiveStatus()
            status.message = word == "saved" ? "saved" : "record_" + word
            status.detail = detail + " File: " + file
            status.recordFile = "active.h264"
            status.recordings = [row]
            #expect(row.checkedReason == (verified ? "timing" : nil))
            #expect(status.checkedSummary == (verified ? "timing File: " + file : nil))
            if verified {
                status.recordings = []
                #expect(status.checkedSummary == nil)
                status.recordings = [row]
                status.detail = "other File: b.unknown.mp4"
                #expect(status.checkedSummary == nil)
                status.message = "record_failed"
                status.detail = detail + " File: " + file
                #expect(status.checkedSummary == nil)
            }
        }
    }
}
