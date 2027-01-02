import Foundation
import Testing

@testable import GogglesLinkCore

@Suite("Empfang: Brille auf den Mac")
struct ReceiveStreamTests {
    private func framed(_ unit: [UInt8]) -> Data {
        let length = UInt32(unit.count)
        return Data([UInt8(length >> 24), UInt8((length >> 16) & 0xFF), UInt8((length >> 8) & 0xFF),
                     UInt8(length & 0xFF)] + unit)
    }

    @Test("Einheiten kommen ganz an, auch wenn die Pipe sie zerteilt")
    func unitsSurviveAnySplit() {
        let first: [UInt8] = [0, 0, 0, 1, 0x67, 1, 2, 3]
        let second: [UInt8] = [0, 0, 0, 1, 0x41, 9]
        let stream = framed(first) + framed(second)
        for cut in 0...stream.count {
            var buffer = UnitFrames()
            var units: [Data] = []
            for chunk in [stream.prefix(cut), stream.suffix(stream.count - cut)] {
                let result = buffer.appending(Data(chunk))
                units += result.units
                buffer = result.buffer
            }
            #expect(units == [Data(first), Data(second)], "cut at \(cut)")
        }
    }

    @Test("Eine unmögliche Länge hält den Strom an")
    func impossibleLengthStops() {
        let result = UnitFrames().appending(Data([0x7F, 0xFF, 0xFF, 0xFF, 1, 2, 3]))

        #expect(result.units.isEmpty)
        #expect(result.buffer.isBroken)
        #expect(result.buffer.appending(framed([1])).units.isEmpty)
    }

    @Test("NAL-Einheiten mit Startcodes aus drei und vier Bytes")
    func splitsNalUnits() {
        let data = Data([0, 0, 0, 1, 0x67, 0xAA, 0, 0, 1, 0x68, 0xBB, 0, 0, 0, 1, 0x65, 0x88, 0x01])
        let units = H264Units.nalUnits(data)

        #expect(units == [Data([0x67, 0xAA]), Data([0x68, 0xBB]), Data([0x65, 0x88, 0x01])])
        #expect(units.map(H264Units.type(of:)) == [7, 8, 5])
    }

    @Test("Längenpräfix statt Startcode, Bytes unverändert")
    func lengthPrefixed() {
        let out = H264Units.lengthPrefixed([Data([0x65, 0x88]), Data([0x06])])

        #expect(out == Data([0, 0, 0, 2, 0x65, 0x88, 0, 0, 0, 1, 0x06]))
    }

    @Test("Statuszeile liefert Phase, Größe, Bildrate und Mbit/s")
    func parsesStatus() throws {
        let line = #"{"v":1,"event":"receive","phase":"live","message":"live","detail":"","recording":true,"#
            + #""record_file":"/Users/x/Movies/Goggles Link/a.h264","folder":"/Users/x/Movies/Goggles Link","#
            + #""via":"usb","usb_problem":"","pipe_dropped":2,"width":1920,"height":1080,"fps":59.94,"mbps":12.5,"#
            + #""pictures":300,"dropped":1,"seconds":5.0}"#

        guard case .status(let status) = ReceiveLine.parse(line: line) else {
            Issue.record("not a status line")
            return
        }
        #expect(status.phase == .live)
        #expect(status.width == 1920 && status.height == 1080)
        #expect(status.fps == 59.94 && status.mbps == 12.5)
        #expect(status.recording && status.recordFile.hasSuffix("a.h264"))
        #expect(status.dropped == 1 && status.pipeDropped == 2)
    }

    @Test("Das Ergebnis jeder Aufnahme des Laufs kommt in der Statuszeile an")
    func parsesRecordingOutcomes() throws {
        let line = #"{"v":1,"event":"receive","phase":"idle","message":"record_incomplete","#
            + #""detail":"the units with pictures 4 and 5 never arrived File: /Users/x/a.h264","#
            + #""recordings":[{"result":"incomplete","file":"/Users/x/a.h264","detail":"never whole"},"#
            + #"{"result":"saved","file":"/Users/x/b.h264","detail":"ffmpeg was not found"}]}"#

        guard case .status(let status) = ReceiveLine.parse(line: line) else {
            Issue.record("not a status line")
            return
        }
        #expect(status.recordings.count == 2)
        #expect(status.recordings.map(\.result) == ["incomplete", "saved"])  // Reihenfolge, unvollständig ≠
        #expect(status.recordings[0].file == "/Users/x/a.h264")              // fehlgeschlagen, eine spätere
        #expect(status.recordings[0].detail == "never whole")                // gespeicherte verdeckt sie nicht
        #expect(status.hasRecordOutcome)
    }

    @Test("Ohne Ergebnisliste bleibt sie leer")
    func statusWithoutRecordings() {
        guard case .status(let status) = ReceiveLine.parse(line: #"{"v":1,"event":"receive","phase":"live"}"#) else {
            Issue.record("not a status line")
            return
        }
        #expect(status.recordings.isEmpty)
        #expect(!status.hasRecordOutcome)
    }

    @Test("Die speziellen Aufnahme-Meldungen sind dem Ende des Helfers gegenüber eigenständig",
          arguments: ["record_failed", "record_refused", "record_incomplete"])
    func recordOutcomeMessages(message: String) {
        var status = ReceiveStatus()
        status.message = message
        #expect(status.hasRecordOutcome)        // das Modell behält sie bei einem Exit-Code ≠ 0
        status.message = "saved"
        #expect(!status.hasRecordOutcome)
    }

    @Test("Ohne Messwerte bleiben die Zahlen leer")
    func statusWithoutNumbers() {
        let line = #"{"v":1,"event":"receive","phase":"waiting_link","message":"no_adapter","detail":"","#
            + #""width":null,"height":null,"fps":null,"mbps":null}"#

        guard case .status(let status) = ReceiveLine.parse(line: line) else {
            Issue.record("not a status line")
            return
        }
        #expect(status.phase == .waitingLink && status.message == "no_adapter")
        #expect(status.width == nil && status.fps == nil && status.mbps == nil)
        #expect(status.waitingLinkNotice == nil)      // kein Grund vom Helfer: der Tab behält seinen Kabel-Rat
    }

    @Test("Warten auf die Verbindung zeigt den Grund des Helfers (#437)")
    func waitingLinkNotice() {
        let two = #"{"v":1,"event":"receive","phase":"waiting_link","message":"several","detail":"2 devices show "#
            + #"the goggles' USB id 2CA3:0020 (bus 3 port 1.4, bus 3 port 1.5): the program does not guess which "#
            + #"one is yours. To choose one, set the environment variable SHRAMKO_USB_PORT to your goggles' port."}"#
        guard case .status(let ambiguous) = ReceiveLine.parse(line: two) else {
            Issue.record("not a status line")
            return
        }
        #expect(ambiguous.waitingLinkNotice == "2 devices show the goggles' USB id 2CA3:0020 (bus 3 port 1.4, "
                + "bus 3 port 1.5): the program does not guess which one is yours. To choose one, set the "
                + "environment variable SHRAMKO_USB_PORT to your goggles' port.")

        var stale = ReceiveStatus()      // eine alte SHRAMKO_USB_PORT-Wahl
        stale.phase = .waitingLink
        stale.detail = "The goggles are not on bus 9 port 1 (cable moved, or the bus numbered again differently "
            + "since); where this id is now: bus 3 port 1.4."
        #expect(stale.waitingLinkNotice == stale.detail)

        var picture = ReceiveStatus()    // nur das Warten auf die Verbindung zeigt den Grund hier
        picture.phase = .waitingPicture
        picture.detail = "no answer from 192.168.60.2:9003 in 15 s"
        #expect(picture.waitingLinkNotice == nil)
    }

    @Test("Jede Phase des Python-Empfängers wird erkannt",
          arguments: ["idle", "preparing", "waiting_link", "waiting_picture", "live", "stopping", "error"])
    func parsesEveryPhase(raw: String) {
        let parsed = ReceiveLine.parse(line: #"{"v":1,"event":"receive","phase":"\#(raw)"}"#)

        guard case .status(let status) = parsed else {
            Issue.record("phase \(raw) not recognised")
            return
        }
        #expect(status.phase.rawValue == raw)
    }

    @Test("Ende, Protokoll und fremde Zeilen")
    func otherLines() {
        #expect(ReceiveLine.parse(line: #"{"v":1,"event":"exit","code":3}"#) == .exit(3))
        #expect(ReceiveLine.parse(line: #"{"v":1,"event":"log","level":"info","text":"hi"}"#) == .log("hi"))
        #expect(ReceiveLine.parse(line: "Traceback (most recent call last):") == .unparsed("Traceback (most recent call last):"))
    }

    @Test("Die Kachel-Warnung der Statuszeile (T5): nur wenn der Helfer sie sendet")
    func parsesTileWarning() {
        let with = #"{"v":1,"event":"receive","phase":"waiting_picture","message":"waiting_picture","detail":"","#
            + #""tile_warning":"share tile: this program sent the switch-on but the tile could not be read back; "#
            + #"it may still be on"}"#
        guard case .status(let warned) = ReceiveLine.parse(line: with) else {
            Issue.record("not a status line")
            return
        }
        #expect(warned.tileWarning.hasPrefix("share tile:"))
        #expect(warned.tileWarning.contains("may still be on"))

        let without = #"{"v":1,"event":"receive","phase":"live","message":"live"}"#
        guard case .status(let clean) = ReceiveLine.parse(line: without) else {
            Issue.record("not a status line")
            return
        }
        #expect(clean.tileWarning.isEmpty)      // the key is optional: no warning stays an empty card
        #expect(ReceiveStatus().tileWarning.isEmpty)
    }

    @Test("Der Empfänger startet mit demselben Python wie der Sender")
    func receiveCommand() throws {
        let toolchain = Toolchain(paths: [
            .python: "/App/Resources/python/bin/python3", .backend: "/App/Resources/backend/gl_backend.py",
            .upstream: "/App/Resources/upstream", .pyusb: "/App/Resources/pydeps", .adb: "/App/Resources/bin/adb",
            .ffmpeg: "/App/Resources/bin/ffmpeg", .libusb: "/App/Resources/lib/libusb-1.0.dylib",
        ])

        let command = try #require(toolchain.receiveCommand(arguments: ["--watch-parent", "--record"],
                                                             baseEnvironment: [:]))

        #expect(command.executable == "/App/Resources/python/bin/python3")
        #expect(command.arguments == ["-B", "-s", "-u", "/App/Resources/backend/gl_receive.py",
                                      "--watch-parent", "--record"])
        #expect(command.environment["SHRAMKO_FFMPEG"] == "/App/Resources/bin/ffmpeg")
        #expect(Toolchain(paths: [:]).receiveCommand(arguments: [], baseEnvironment: [:]) == nil)
    }

    @Test("Ohne Zustimmung kein Start; mit Zustimmung trägt der Befehl die Flagge")
    func receiveConsent() {
        var consent = ReceiveConsent()
        #expect(!consent.isGiven)
        #expect(consent.arguments(folder: "/Users/x/Movies/Goggles Link") == nil)
        consent.give()
        #expect(consent.isGiven)
        #expect(consent.arguments(folder: "/Users/x/Movies/Goggles Link")
                == ["--watch-parent", "--consent-service-mode", "--folder", "/Users/x/Movies/Goggles Link"])
        #expect(ReceiveConsent.flag == "--consent-service-mode")
    }
}
