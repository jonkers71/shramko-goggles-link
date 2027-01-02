import Foundation
import GogglesLinkCore
import Observation
import SwiftUI

/// The helper's Analog FPV panel (`gl_backend.py analog`: the Windows window's gui/analog.py), one process while the
/// sheet is open. Requests go to its stdin, its answers and snapshots come on stdout. Closing stdin tells it the app
/// closed the panel: it runs the panel's own closing() (one Stop during a Try; a write step is waited for, never ended).
@MainActor
@Observable
final class AnalogPanelModel {
    var state = AnalogPanelState()
    private(set) var helperMissing: Bool
    private let command: BackendCommand?
    private var backend: BackendProcess?
    private var nextID = 1

    init(command: BackendCommand?) {
        self.command = command
        helperMissing = command == nil
    }

    func start() {
        guard backend == nil, let command else { return }
        signal(SIGPIPE, SIG_IGN)        // a helper that already ended must not end the app when a request is written
        let backend = BackendProcess(command: command, onLine: { [weak self] line in self?.receive(line) },
                                     onEnd: { [weak self] _ in self?.ended() },
                                     onLineDropped: { [weak self] in
                                         self?.state.helperError = LineBuffer.oversizedLineNotice
                                     })
        do {
            try backend.start()
        } catch {
            helperMissing = true
            return
        }
        self.backend = backend
        press(.retry)                   // the page's open(): reads the USB list only
    }

    func press(_ verb: AnalogVerb) {
        guard state.canPress(verb) else { return }
        let consent = verb.consentKey.map { state.consentGiven($0) } ?? false
        state.lastCode = nil
        send(verb.request(id: takeID(), consent: consent), waits: true)
    }

    func setConsent(_ key: String, _ on: Bool) {
        if key == AnalogVerb.start.consentKey {
            state.tryConsent = on
        } else {
            state.keepConsent = on
        }
    }

    func close() {
        backend?.closeInput()
    }

    private func takeID() -> Int {
        defer { nextID += 1 }
        return nextID
    }

    private func send(_ line: String, waits: Bool) {
        guard let backend, !line.isEmpty else { return }
        if waits { state.waiting = true }
        if !backend.send(line: line) {
            state.waiting = false
            helperMissing = true
        }
    }

    private func ended() {
        backend = nil
        state.waiting = false
        helperMissing = true
    }

    private func receive(_ line: String) {
        let message = AnalogMessage.parse(line: line)
        state.apply(message)
        if case let .reply(_, _, _, snapshot) = message, snapshot == nil {
            send(AnalogRequest.snapshot(id: takeID()), waits: false)     // the row after a verb's answer
        }
    }
}

struct AnalogPanelView: View {
    @State private var panel: AnalogPanelModel
    private let texts: AnalogTexts

    init(command: BackendCommand?, texts: AnalogTexts) {
        _panel = State(initialValue: AnalogPanelModel(command: command))
        self.texts = texts
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Analog FPV on these goggles").font(.headline)
            if panel.helperMissing {
                Text("The helper program could not be started.").foregroundStyle(.secondary)
            }
            if let error = panel.state.helperError {
                Text(verbatim: error).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            }
            if let snapshot = panel.state.snapshot {
                Text(verbatim: texts.text("analog.row.\(snapshot.row)", snapshot.params))
                    .fixedSize(horizontal: false, vertical: true)
                if let model = snapshot.modelName {
                    Text(verbatim: texts.text("analog.model_note", ["model": model]))
                        .font(.callout).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                }
                if let version = snapshot.mainVersion, !snapshot.mainWrites.isEmpty {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(verbatim: version).font(.callout.weight(.medium))
                        ForEach(snapshot.mainWrites, id: \.self) { path in
                            Text(verbatim: path).font(.caption.monospaced()).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            ForEach(panel.state.consentBoxes, id: \.self) { key in
                Toggle(isOn: Binding(get: { panel.state.consentGiven(key) }, set: { panel.setConsent(key, $0) })) {
                    Text(verbatim: texts.text(key)).fixedSize(horizontal: false, vertical: true)
                }
                .toggleStyle(.checkbox)
            }
            if let code = panel.state.lastCode {
                Text(verbatim: texts.text("analog.code.\(code)")).font(.callout).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 8) { buttons }
                VStack(alignment: .leading, spacing: 6) { buttons }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .panel(tint: Theme.accent, padding: 12)
        .task { panel.start() }
        .onDisappear { panel.close() }
    }

    private var buttons: some View {
        ForEach(panel.state.verbs) { verb in
            Button(texts.text(verb.buttonKey, panel.state.snapshot?.params ?? [:])) { panel.press(verb) }
                .disabled(!panel.state.canPress(verb))
        }
    }
}

extension AnalogTexts {
    /// The Windows panel's texts as the app ships them (scripts/build_app.sh copies gui/ui/i18n into
    /// upstream/); in a development run the repository's own. German when the app shows German, else English.
    static func bundled() -> AnalogTexts {
        let runsAsApp = Bundle.main.bundlePath.hasSuffix(".app")
        let root = runsAsApp ? Bundle.main.resourcePath : ProcessInfo.processInfo.environment["GL_DEV_ROOT"]
        let language = Bundle.main.preferredLocalizations.first == "de" ? "de" : "en"
        guard let root else { return AnalogTexts(english: [:]) }
        for path in ["upstream/gui/ui/i18n", "../../../gui/ui/i18n"] {
            let folder = URL(fileURLWithPath: root).appendingPathComponent(path).standardizedFileURL
            if let texts = AnalogTexts.load(folder: folder, language: language) {
                return texts
            }
        }
        return AnalogTexts(english: [:])
    }
}
