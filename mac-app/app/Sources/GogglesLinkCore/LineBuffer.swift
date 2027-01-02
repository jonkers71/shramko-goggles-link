import Foundation

/// Turns the chunks a pipe delivers into whole lines. A chunk can end in the middle of a line
/// (or of a UTF-8 character), so bytes are kept until their newline arrives.
public struct LineBuffer: Equatable, Sendable {
    public static let maxPendingBytes = 1_048_576   // a "line" beyond 1 MiB is not a protocol line

    /// What a consumer tells the user once `droppedOversizedLine` became true: the dropped line's
    /// content is unrecoverable, so whatever it reported (its result) is unavailable.
    public static var oversizedLineNotice: String {
        String(localized: "A line beyond 1 MiB was dropped; its result is unavailable.")
    }

    /// What a consumer tells the user about a `remainder` at the end of a stream: that line never
    /// got its newline and never will, so whatever it reported (its result) is unavailable.
    public static var truncatedLineNotice: String {
        String(localized: "The last line was cut off before its end; its result is unavailable.")
    }

    /// A line grew beyond `maxPendingBytes`, whether its newline ever came or not: sticky for the
    /// life of the buffer, like `UnitFrames.isBroken`. Such a line never comes out, whole or in
    /// fragments, so no fragment can pass for a result; later lines arrive exactly.
    public let droppedOversizedLine: Bool

    /// Bytes of the line being collected; nil while the rest of a dropped line is being skipped.
    private let pending: Data?

    public init() {
        self.init(pending: Data(), droppedOversizedLine: false)
    }

    private init(pending: Data?, droppedOversizedLine: Bool) {
        self.pending = pending
        self.droppedOversizedLine = droppedOversizedLine
    }

    /// The complete lines in `pending + chunk` and the buffer holding what is left. A line beyond
    /// `maxPendingBytes` is dropped whether its newline comes in this chunk or never: what a line
    /// does never depends on where the pipe cut the stream.
    public func appending(_ chunk: Data) -> (lines: [String], buffer: LineBuffer) {
        let newline = UInt8(ascii: "\n")
        guard let pending else {
            // Skipping a dropped line: everything up to the next newline is still part of it.
            guard let end = chunk.firstIndex(of: newline) else { return ([], self) }
            let result = LineBuffer().appending(Data(chunk[chunk.index(after: end)...]))
            return (result.lines, LineBuffer(pending: result.buffer.pending, droppedOversizedLine: true))
        }
        let all = pending + chunk
        guard let lastNewline = all.lastIndex(of: newline) else {
            guard all.count > Self.maxPendingBytes else {
                return ([], LineBuffer(pending: all, droppedOversizedLine: droppedOversizedLine))
            }
            // Not a protocol line: drop it, skip to its newline and report it as dropped.
            return ([], LineBuffer(pending: nil, droppedOversizedLine: true))
        }
        let complete = all[all.startIndex..<lastNewline]
        let rest = all[all.index(after: lastNewline)...]
        var dropped = droppedOversizedLine
        var lines: [String] = []
        for part in complete.split(separator: newline, omittingEmptySubsequences: true) {
            guard part.count <= Self.maxPendingBytes else {
                dropped = true      // the same rule as above, whatever chunk carried the newline
                continue
            }
            lines.append(String(decoding: part, as: UTF8.self))
        }
        guard rest.count <= Self.maxPendingBytes else {
            return (lines, LineBuffer(pending: nil, droppedOversizedLine: true))  // what is left is one too
        }
        return (lines, LineBuffer(pending: Data(rest), droppedOversizedLine: dropped))
    }

    /// What is left when the stream ends without a final newline.
    public var remainder: String? {
        guard let pending, !pending.isEmpty else { return nil }
        return String(decoding: pending, as: UTF8.self)
    }
}
