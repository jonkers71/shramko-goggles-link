import AppKit
import GogglesLinkCore
import SwiftUI

/// The second tab: the live picture DJI Goggles 3 share over USB, shown and recorded on this Mac
/// (backend/gl_receive.py does the USB link and the goggles' protocol; the picture is decoded here).
/// Never at the same time as sending: Start is off while the first tab's helper runs, and the other way round.
struct ReceiveTab: View {
    let model: AppModel
    /// The confirmation before the first Start of an app session (AppModel.needsReceiveConsent).
    @State private var showsReceiveConsent = false

    private var receiver: ReceiveModel { model.receiver }

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.spacing) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Text("Goggles to Mac").font(Theme.headline)
                    Badge(text: "beta", tint: .orange)
                }
                Text("""
                    Beta: not yet checked on a Mac with real goggles. Shows and records the live picture \
                    DJI Goggles 3 share over the USB cable.
                    """)
                    .font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            picture
            controls
            if !receiver.tileWarning.isEmpty {
                tileWarningCard
            }
            RecordingResults(status: receiver.status, interrupted: receiver.endedBadly)
            if let line = statusText {
                line.font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            if receiver.resultUnavailable {
                Text(verbatim: receiver.unavailableNotice)
                    .font(.callout).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            VStack(alignment: .leading, spacing: 8) {
                SectionTitle(text: "How to start")
                Step(number: 1, text: """
                    Unplug the goggles from the computer: DJI greys out the next setting while the cable \
                    is in.
                    """)
                Step(number: 2, text: """
                    On the goggles: “Settings” → “About” → “OTG Wired Connection to Computer”: open it and \
                    turn it on.
                    """)
                Step(number: 3, text: """
                    Turn on “Share Liveview to Mobile Device via Wi-Fi” (5D button backward, third tile): \
                    in OTG mode it shares the picture over the cable, despite the name.
                    """)
                Step(number: 4, text: "Plug the goggles into this Mac with a USB-C data cable, then turn the drone on.")
                Step(number: 5, text: "Close DJI Assistant, then press Start here.")
                Text("No picture after 10 seconds: switch that tile off and on again, then press Start.")
                    .font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            }
            VStack(alignment: .leading, spacing: 8) {
                Fact(text: """
                    Sending to the goggles and receiving from them never run at the same time: Start here is off \
                    while your picture goes to the goggles, and sending is off while this tab receives.
                    """)
                Fact(text: """
                    The picture is copied as the goggles send it, never re-encoded. Recordings go to \
                    Movies › Goggles Link as .mp4, also copied.
                    """)
            }
            VStack(alignment: .leading, spacing: 8) {
                SectionTitle(text: "What we need from Mac people")
                TaskCard(symbol: "eye", title: "See what your Mac sees",
                         detail: "10 minutes, no code. Your Goggles 3 and your Mac.", link: .whatYourMacSees)
                TaskCard(symbol: "record.circle", title: "Record the goggles' picture",
                         detail: "For a programmer, or for you and a strong coding agent.", link: .recorder)
                TaskCard(symbol: "play.rectangle", title: "Build the player",
                         detail: "A player and a recorder in Swift. You can start without goggles.", link: .player)
            }
            HStack(spacing: 8) {
                ChipLink(symbol: "map", text: "Read the plan", link: .receivePlan)
                ChipLink(symbol: "sparkles", text: "Prompt for your AI agent", link: .receivePrompt)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var picture: some View {
        ZStack {
            LiveVideoView(feeder: receiver.feeder)
            if receiver.status.phase != .live {
                Text(pictureHint).font(.callout).foregroundStyle(Color.white.opacity(0.75))
            }
        }
        .aspectRatio(16.0 / 9.0, contentMode: .fit)
        .frame(maxWidth: .infinity)
        .background(Color.black)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("The goggles' picture")
    }

    private var pictureHint: LocalizedStringKey {
        receiver.isRunning ? "Waiting for the picture" : "No picture"
    }

    private var controls: some View {
        HStack(spacing: 10) {
            if receiver.isRunning {
                Button("Stop", action: receiver.stop)
                    .disabled(receiver.status.phase == .stopping)
            } else {
                Button("Start") {
                    if model.needsReceiveConsent {
                        showsReceiveConsent = true
                    } else {
                        model.startReceiving()
                    }
                }
                .disabled(!model.canStartReceiving)
            }
            if receiver.status.recording {
                Button("Stop recording") { receiver.setRecording(false) }
                    .disabled(!receiver.canRecord)
            } else {
                Button("Record") { receiver.setRecording(true) }
                    .disabled(!receiver.canRecord)
            }
            if !receiver.status.recordFile.isEmpty && !receiver.status.recording {
                Button("Show in Finder") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: receiver.status.recordFile)])
                }
            }
            Spacer(minLength: 8)
            if let numbers {
                Text(verbatim: numbers).font(.callout.monospacedDigit()).foregroundStyle(.secondary)
            }
        }
        .confirmationDialog("Start receiving from the goggles?", isPresented: $showsReceiveConsent) {
            Button("Start", action: model.confirmReceiving)
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("""
                Start changes three things on the goggles. Service mode: the goggles stay in it until you \
                switch them off. The “Share Liveview to Mobile Device via Wi-Fi” tile is switched on; Stop \
                switches it back off if this app switched it on. The small program ggl_lvrelay is copied to \
                /data/local/tmp on the goggles; Stop deletes it. If the app crashes or the cable is pulled, \
                ggl_lvrelay stays on the goggles until the next Start and Stop, or until you delete it; \
                switching the goggles off still ends service mode and switches the tile off.
                """)
        }
    }

    /// The measured size, pictures a second and Mbit/s of what arrives (the helper measures them).
    private var numbers: String? {
        let status = receiver.status
        guard receiver.isRunning, status.phase == .live else { return nil }
        var parts: [String] = []
        if let width = status.width, let height = status.height {
            parts.append("\(width) × \(height)")
        }
        if let fps = status.fps {
            parts.append(String(format: "%.1f fps", fps))
        }
        if let mbps = status.mbps {
            parts.append(String(format: "%.1f Mbit/s", mbps))
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// review aba57bae #5: the goggles are on USB but silent (backend/gl_receive.py message 'goggles_off', the same
    /// detection as the Windows tab's rx_msg_goggles_off).
    private var gogglesOffText: Text {
        Text("""
            The goggles are on USB but do not answer: most likely they are switched off and only charging, which \
            still looks connected. Switch them on: press the power button once, then press it again and hold it \
            for 2 seconds. If they are on, switch them off and on again.
            """)
    }

    /// gl-wp3-fix1 (T5): the app switched the share tile on but could not confirm it off again. Kept apart from
    /// the status line, in the user's language (the helper's own technical line stays as it came), until Dismiss.
    private var tileWarningCard: some View {
        let displayed = receiver.dismissalCount
        return HStack(alignment: .top, spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill").font(.title3).foregroundStyle(.orange)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 6) {
                Text("The “Share Liveview to Mobile Device via Wi-Fi” tile may still be on")
                    .font(.callout.weight(.semibold))
                Text("""
                    The app switched this tile on but could not confirm it is off again. The goggles may still \
                    share their liveview with other devices. Switch the goggles off and on, then check \
                    that the tile is off.
                    """)
                    .font(.callout).fixedSize(horizontal: false, vertical: true)
                Text(verbatim: receiver.tileWarning)
                    .font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary)
                    .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Spacer(minLength: 8)
                    Button("Understood") { receiver.dismissTileWarning(displayed: displayed) }.controlSize(.small)
                }
            }
            Spacer(minLength: 0)
        }
        .panel(tint: .orange)
    }

    private var statusText: Text? {
        let status = receiver.status
        if model.isSending && !receiver.isRunning {
            return Text("Start is off while your picture goes to the goggles. Stop sending first.")
        }
        // The specific outcome of a recording comes before the generic error text: the helper pins it (it
        // stays visible until the next run), and a non-zero exit keeps it (ReceiveModel.ended).
        if status.message == "record_failed" {
            return Text("Recording failed: \(status.detail)")
        }
        if status.message == "record_refused" {
            return Text("Recording was not started: \(status.detail)")
        }
        if status.message == "record_incomplete" {
            return Text("Recording is incomplete: \(status.detail)")
        }
        if let detail = status.checkedSummary {
            return Text("MP4 saved and playback verified. Recording completeness is unknown. \(detail)")
        }
        if status.message == "record_unknown" {
            return Text("Recording completeness unknown: \(status.detail)")
        }
        if status.phase == .error {
            if status.message == "busy" {
                return Text("Another Goggles Link session is using the goggles. Stop it first.")
            }
            if status.message == "goggles_off" {
                return gogglesOffText
            }
            return Text("Receiving stopped: \(status.detail)")
        }
        if status.message == "saved" {
            return Text("Saved: \(status.recordFile)")
        }
        switch status.phase {
        case .idle, .error:
            return receiver.isRunning ? nil : Text("Press Start when the goggles are ready.")
        case .preparing:
            return status.message == "goggles_off" ? gogglesOffText : Text("Starting…")
        case .waitingLink:
            if let notice = status.waitingLinkNotice {
                return Text(verbatim: notice)     // the helper's own reason (#437), e.g. two devices refused as
            }                                     // ambiguous or a stale SHRAMKO_USB_PORT; else the cable advice:
            return Text("""
                Looking for the goggles on USB. Use a data cable. Is “OTG Wired Connection to Computer” on? \
                DJI lets you change it only with the cable out.
                """)
        case .waitingPicture:
            if status.message == "picture_stopped" {
                return Text("The picture stopped. Asking the goggles for it again.")
            }
            if status.message == "goggles_silent" {     // backend/gl_receive.py: the RNDIS path heard nothing
                return Text("""
                    No answer from the goggles over USB. Goggles that are switched off and only charging still \
                    look connected: switch them on and wait for their normal view. Then check that “OTG Wired \
                    Connection to Computer” is on. The app keeps asking every second.
                    """)
            }
            return Text("""
                Goggles found. Waiting for the picture: is the drone on, and “Share Liveview to Mobile \
                Device via Wi-Fi” on?
                """)
        case .live:
            return status.recording ? Text("Receiving and recording.") : Text("Receiving.")
        case .stopping:
            return Text("Stopping. A recording is finished first.")
        }
    }
}

/// One numbered step of the way to the picture.
private struct Step: View {
    let number: Int
    let text: LocalizedStringKey

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(verbatim: "\(number).").foregroundStyle(.secondary).monospacedDigit().accessibilityHidden(true)
            Text(text).font(.callout).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// One task: what it is, for whom, and the way to it.
private struct TaskCard: View {
    let symbol: String
    let title: LocalizedStringKey
    let detail: LocalizedStringKey
    let link: ProjectLink

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: symbol).font(.title3).foregroundStyle(Theme.accent).frame(width: 26)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.callout.weight(.semibold))
                Text(detail).font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 8)
            ChipLink(symbol: "arrow.up.right", text: "Open the task", link: link)
        }
        .panel()
        .accessibilityElement(children: .combine)
    }
}

struct SectionTitle: View {
    let text: LocalizedStringKey

    var body: some View {
        Text(text).font(.headline).accessibilityAddTraits(.isHeader)
    }
}

/// One point of a list.
struct Fact: View {
    let text: LocalizedStringKey

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(verbatim: "•").foregroundStyle(.secondary).accessibilityHidden(true)
            Text(text).font(.callout).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// A chip that opens a page of the project.
struct ChipLink: View {
    let symbol: String
    let text: LocalizedStringKey
    let link: ProjectLink

    var body: some View {
        Link(destination: link.url) {
            ChipFace(symbol: symbol) {
                Text(text)
            }
        }
        .buttonStyle(.plain)
        .accessibilityHint("Opens the page on GitHub")
    }
}

/// The face of a chip that is as wide as what it holds.
struct ChipFace<Content: View>: View {
    let symbol: String
    @ViewBuilder let content: Content

    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: symbol).foregroundStyle(.secondary).accessibilityHidden(true)
            content
        }
        .font(.callout)
        .foregroundStyle(Color.primary)
        .lineLimit(1)
        .fixedSize()
        .padding(.horizontal, 10)
        .frame(height: 30)
        .background(Theme.chipFill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        .contentShape(Rectangle())
    }
}

// The helper only includes this sentence after checking the published MP4.
private let checkedPrefix = "MP4 saved and playback verified. Recording completeness is unknown. "

extension RecordingOutcome {
    var checkedReason: String? {
        guard result == "unknown", file.hasSuffix(".unknown.mp4"), detail.hasPrefix(checkedPrefix) else {
            return nil
        }
        return String(detail.dropFirst(checkedPrefix.count))
    }
}

extension ReceiveStatus {
    var checkedSummary: String? {
        // A newer recording can already own recordFile. Match the pinned row instead.
        guard message == "record_unknown", detail.hasPrefix(checkedPrefix),
              recordings.contains(where: { row in
                  row.checkedReason != nil && detail.hasPrefix(row.detail + " File: " + row.file)
              }) else { return nil }
        return String(detail.dropFirst(checkedPrefix.count))
    }
}

/// One row per entry, even when two entries have identical text or no path.
struct RecordingResults: View {
    let status: ReceiveStatus
    let interrupted: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !status.folder.isEmpty {
                Text("Recording folder").font(.callout.bold())
                Text(verbatim: status.folder)
            }
            if interrupted && !status.recordFile.isEmpty &&
                !status.recordings.contains(where: { $0.file == status.recordFile }) {
                Text("Last reported file").font(.callout.bold())
                Text(verbatim: status.recordFile)
            }
            ForEach(status.recordings.indices, id: \.self) { index in
                let row = status.recordings[index]
                VStack(alignment: .leading, spacing: 3) {
                    Divider()
                    if row.checkedReason != nil {
                        Text("MP4 saved and playback verified. Recording completeness is unknown.").font(.callout.bold())
                    } else {
                        label(row.result).font(.callout.bold())
                    }
                    if !row.file.isEmpty {
                        Text(verbatim: row.file).font(.callout.monospaced())
                    }
                    let reason = row.checkedReason ?? row.detail
                    if !reason.isEmpty {
                        Text(verbatim: reason).font(.callout).foregroundStyle(.secondary)
                    }
                }
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityElement(children: .combine)
            }
        }
        .textSelection(.enabled)
    }

    private func label(_ result: String) -> Text {
        switch result {
        case "saved": Text("Saved")
        case "incomplete": Text("Incomplete")
        case "unknown": Text("Completeness unknown")
        case "failed": Text("Failed")
        case "refused": Text("Recording refused")
        case "empty": Text("No video recorded")
        default: Text("Result unavailable")
        }
    }
}
