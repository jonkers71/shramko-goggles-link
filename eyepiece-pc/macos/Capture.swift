import AppKit
import CoreGraphics
import CoreMedia
import CoreVideo
import Darwin
import Foundation
import ScreenCaptureKit
import VideoToolbox

private let width = 1920
private let height = 1080
private let pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange

private func log(_ message: String) {
    FileHandle.standardError.write(Data((message + "\n").utf8))
}

private func check(_ status: OSStatus, _ operation: String) throws {
    guard status == noErr else { throw VideoError("\(operation) failed (\(status))") }
}

private struct Options {
    let source: String
    let fps: Int
    let frames: Int
    let display: Int
    let mbit: Int
    let gop: Int
    let window: String

    init(_ args: [String]) throws {
        guard args.count == 6 || args.count == 7,
              ["test", "desktop"].contains(args[0]),
              let fps = Int(args[1]), [60, 100].contains(fps),
              let frames = Int(args[2]), frames >= 0,
              let display = Int(args[3]), display >= 0,
              let mbit = Int(args[4]), (1...100).contains(mbit),
              let seconds = Int(args[5]), (1...3).contains(seconds) else {
            throw VideoError("usage: sckenc test|desktop 60|100 frames display-index mbit keyframe-seconds [window-match]")
        }
        self.source = args[0]
        self.fps = fps
        self.frames = frames
        self.display = display
        self.mbit = mbit
        self.gop = fps * seconds
        self.window = args.count == 7 ? args[6] : ""
        guard source == "desktop" || window.isEmpty else { throw VideoError("window selection requires desktop capture") }
    }
}

private func nals(in sample: CMSampleBuffer) throws -> [[UInt8]] {
    guard let format = CMSampleBufferGetFormatDescription(sample),
          let block = CMSampleBufferGetDataBuffer(sample) else { throw VideoError("missing H.264 sample data") }
    var count = 0
    var lengthWidth: Int32 = 0
    try check(CMVideoFormatDescriptionGetH264ParameterSetAtIndex(format, parameterSetIndex: 0,
        parameterSetPointerOut: nil, parameterSetSizeOut: nil, parameterSetCountOut: &count,
        nalUnitHeaderLengthOut: &lengthWidth), "read AVC format")
    guard [1, 2, 4].contains(lengthWidth) else { throw VideoError("invalid AVC NAL-length width") }
    var bytes = [UInt8](repeating: 0, count: CMBlockBufferGetDataLength(block))
    try check(bytes.withUnsafeMutableBytes { raw in
        guard let base = raw.baseAddress else { return -1 }
        return CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: raw.count, destination: base)
    }, "copy AVC sample")
    var nals: [[UInt8]] = []
    var offset = 0
    let header = Int(lengthWidth)
    while offset < bytes.count {
        guard offset + header <= bytes.count else { throw VideoError("truncated AVC length") }
        let length = bytes[offset..<offset + header].reduce(0) { ($0 << 8) | Int($1) }
        offset += header
        guard length > 0, length <= bytes.count - offset else { throw VideoError("truncated AVC NAL") }
        nals.append(Array(bytes[offset..<offset + length]))
        offset += length
    }
    if nals.contains(where: { $0[0] & 31 == 5 }) {
        let parameters = try (0..<count).map { index -> [UInt8] in
            var pointer: UnsafePointer<UInt8>?
            var size = 0
            try check(CMVideoFormatDescriptionGetH264ParameterSetAtIndex(format, parameterSetIndex: index,
                parameterSetPointerOut: &pointer, parameterSetSizeOut: &size, parameterSetCountOut: nil,
                nalUnitHeaderLengthOut: nil), "read AVC parameter set")
            guard let pointer, size > 0 else { throw VideoError("empty AVC parameter set") }
            return Array(UnsafeBufferPointer(start: pointer, count: size))
        }
        nals.insert(contentsOf: parameters, at: 0)
    }
    return nals
}

private final class Encoded {
    var sample: CMSampleBuffer?
    var status: OSStatus = noErr
    var callbackTime: UInt64 = 0
}

private final class Encoder {
    let session: VTCompressionSession
    private let result = Encoded()
    private var rewrite = EyepieceH264()

    init(_ options: Options) throws {
        let specification = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true] as CFDictionary
        var output: VTCompressionSession?
        try check(VTCompressionSessionCreate(allocator: nil, width: Int32(width), height: Int32(height),
            codecType: kCMVideoCodecType_H264, encoderSpecification: specification, imageBufferAttributes: nil,
            compressedDataAllocator: nil, outputCallback: { _, context, status, _, sample in
                guard let context else { return }
                let result = Unmanaged<Encoded>.fromOpaque(context).takeUnretainedValue()
                result.status = status
                result.sample = sample
                result.callbackTime = DispatchTime.now().uptimeNanoseconds
            }, refcon: nil, compressionSessionOut: &output), "create hardware H.264 encoder")
        guard let output else { throw VideoError("missing compression session") }
        session = output
        let properties: [(CFString, Any)] = [
            (kVTCompressionPropertyKey_AllowFrameReordering, false),
            (kVTCompressionPropertyKey_ExpectedFrameRate, options.fps),
            (kVTCompressionPropertyKey_AverageBitRate, options.mbit * 1_000_000),
            (kVTCompressionPropertyKey_MaxKeyFrameInterval, options.gop),
            (kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel),
        ]
        for (key, value) in properties {
            try check(VTSessionSetProperty(output, key: key, value: value as CFTypeRef), "set \(key)")
        }
        try check(VTCompressionSessionPrepareToEncodeFrames(output), "prepare encoder")
    }

    deinit { VTCompressionSessionInvalidate(session) }

    func encode(_ image: CVPixelBuffer, index: Int, fps: Int) throws -> (Data, Double) {
        result.sample = nil
        result.status = noErr
        let start = DispatchTime.now().uptimeNanoseconds
        let pts = CMTime(value: Int64(index), timescale: Int32(fps))
        try check(VTCompressionSessionEncodeFrame(session, imageBuffer: image, presentationTimeStamp: pts,
            duration: CMTime(value: 1, timescale: Int32(fps)), frameProperties: nil,
            sourceFrameRefcon: Unmanaged.passUnretained(result).toOpaque(), infoFlagsOut: nil), "encode frame")
        try check(VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: pts), "complete frame")
        try check(result.status, "encoder callback")
        guard let sample = result.sample else { throw VideoError("encoder dropped frame \(index)") }
        return (try rewrite.accessUnit(nals(in: sample)), Double(result.callbackTime - start) / 1e6)
    }
}

private final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    private let background = CGColor(gray: 0, alpha: 1)
    private let lock = NSLock()
    private var image: CVPixelBuffer?
    private var sequence = 0
    private var failure: Error?

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, let buffer = CMSampleBufferGetImageBuffer(sample),
              let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
              attachments.first?[.status] as? Int == SCFrameStatus.complete.rawValue else { return }
        lock.lock()
        image = buffer
        sequence += 1
        lock.unlock()
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        lock.lock()
        failure = error
        lock.unlock()
    }

    func latest() throws -> (CVPixelBuffer?, Int) {
        lock.lock()
        defer { lock.unlock() }
        if let failure { throw failure }
        return (image, sequence)
    }

    private func captureFailure(_ stage: String, _ error: Error) -> VideoError {
        let failure = error as NSError
        return VideoError("ScreenCaptureKit helper \(stage) failed (\(failure.domain) \(failure.code), preflight=\(CGPreflightScreenCaptureAccess())): \(failure.localizedDescription)")
    }

    @MainActor
    func start(_ options: Options) async throws -> SCStream {
        log("Capture helper: preflight=\(CGPreflightScreenCaptureAccess()), executable=\(CommandLine.arguments[0])")
        let content: SCShareableContent
        do {
            content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: false)
        } catch {
            throw captureFailure("source enumeration", error)
        }
        let filter: SCContentFilter
        let environment = ProcessInfo.processInfo.environment
        if let id = environment["SHRAMKO_CAPTURE_WINDOW_ID"] {
            guard let window = content.windows.first(where: { String($0.windowID) == id }) else {
                throw VideoError("selected window is no longer available; refresh sources")
            }
            filter = SCContentFilter(desktopIndependentWindow: window)
        } else if let id = environment["SHRAMKO_CAPTURE_DISPLAY_ID"] {
            guard let display = content.displays.first(where: { String($0.displayID) == id }) else {
                throw VideoError("selected display is no longer available; refresh sources")
            }
            filter = SCContentFilter(display: display, excludingWindows: [])
        } else if options.window.isEmpty {
            let displays = content.displays.sorted { $0.displayID < $1.displayID }
            guard options.display < displays.count else { throw VideoError("display index out of range") }
            filter = SCContentFilter(display: displays[options.display], excludingWindows: [])
        } else {
            let matches = content.windows.filter { window in
                [window.title, window.owningApplication?.applicationName, window.owningApplication?.bundleIdentifier]
                    .compactMap { $0 }.contains { $0.localizedCaseInsensitiveContains(options.window) }
            }
            guard let window = matches.max(by: {
                $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height
            }) else { throw VideoError("no matching capture window") }
            filter = SCContentFilter(desktopIndependentWindow: window)
        }
        let config = SCStreamConfiguration()
        config.width = width
        config.height = height
        config.pixelFormat = pixelFormat
        config.minimumFrameInterval = CMTime(value: 1, timescale: Int32(options.fps))
        config.queueDepth = 3
        config.scalesToFit = true
        config.preservesAspectRatio = true
        config.backgroundColor = background
        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: DispatchQueue(label: "capture"))
        do {
            try await stream.startCapture()
        } catch {
            throw captureFailure("stream start", error)
        }
        return stream
    }
}

private func makePattern() throws -> CVPixelBuffer {
    var buffer: CVPixelBuffer?
    try check(CVPixelBufferCreate(nil, width, height, pixelFormat,
        [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &buffer), "create test buffer")
    guard let buffer else { throw VideoError("missing test buffer") }
    return buffer
}

private func paint(_ buffer: CVPixelBuffer, frame: Int) throws {
    try check(CVPixelBufferLockBaseAddress(buffer, []), "lock test buffer")
    defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
    guard let luma = CVPixelBufferGetBaseAddressOfPlane(buffer, 0),
          let chroma = CVPixelBufferGetBaseAddressOfPlane(buffer, 1) else { throw VideoError("missing NV12 planes") }
    let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
    let position = (frame * 13) % (width - 160)
    for row in 0..<height {
        let line = luma + row * stride
        memset(line, Int32(32 + (row / 54) * 8), stride)
        if (300..<780).contains(row) { memset(line + position, 224, 160) }
    }
    memset(chroma, 128, CVPixelBufferGetBytesPerRowOfPlane(buffer, 1) * height / 2)
}

@main
@MainActor
private struct Main {
    static func main() async {
        do {
            try await run(Options(Array(CommandLine.arguments.dropFirst())))
        } catch {
            log("sckenc: \(error)")
            exit(1)
        }
    }

    static func run(_ options: Options) async throws {
        if options.source == "desktop" {
            // ScreenCaptureKit teardown uses the application WindowServer connection.
            NSApplication.shared.setActivationPolicy(.prohibited)
        }
        let capture = Capture()
        let stream = options.source == "desktop" ? try await capture.start(options) : nil
        let pattern = stream == nil ? try makePattern() : nil
        let encoder = try Encoder(options)
        let interval = UInt64(1_000_000_000 / options.fps)
        let waitingSince = DispatchTime.now().uptimeNanoseconds
        var due = waitingSince
        var start = waitingSince
        var frames = 0
        var repeats = 0
        var skipped = 0
        var missedSlots = 0
        var lastSequence = 0
        var elapsed: [Double] = []
        let structured = ProcessInfo.processInfo.environment["SHRAMKO_TELEMETRY_JSON"] == "1"
        var sampleStart = start
        var previousSequence = 0
        var initialSequence = 0
        let duration = ProcessInfo.processInfo.environment["SHRAMKO_CAPTURE_DURATION"]
            .flatMap(UInt64.init).map { min($0, 300) * 1_000_000_000 }

        func emitSample() {
            guard !elapsed.isEmpty else { return }
            let sorted = elapsed.sorted()
            let seconds = Double(DispatchTime.now().uptimeNanoseconds - start) / 1e9
            if !structured { log(String(format: "frames=%d fps=%.2f capture=%d repeats=%d skipped=%d missed_slots=%d encode_ms_p50=%.2f p95=%.2f", frames, Double(frames) / seconds, lastSequence, repeats, skipped, missedSlots, sorted[sorted.count / 2], sorted[(sorted.count - 1) * 95 / 100])) }
            if structured {
                let now = DispatchTime.now().uptimeNanoseconds
                let sampleSeconds = max(0.001, Double(now - sampleStart) / 1e9)
                var fields: [String: Any] = [
                    "event": "encoder", "elapsed_seconds": seconds,
                    "encode_fps": Double(elapsed.count) / sampleSeconds,
                    "latency_ms": sorted[sorted.count / 2],
                    "latency_p95_ms": sorted[(sorted.count - 1) * 95 / 100],
                    "avg_encode_fps": Double(frames) / max(0.001, seconds),
                    "missed_slots": missedSlots,
                ]
                if pattern == nil {
                    fields["capture_fps"] = Double(lastSequence - previousSequence) / sampleSeconds
                    fields["avg_capture_fps"] = Double(lastSequence - initialSequence) / max(0.001, seconds)
                    fields["repeated_frames"] = repeats
                    fields["skipped_frames"] = skipped
                }
                if let data = try? JSONSerialization.data(withJSONObject: fields),
                   let line = String(data: data, encoding: .utf8) {
                    log(line)
                }
                sampleStart = now
                previousSequence = lastSequence
            }
            elapsed.removeAll(keepingCapacity: true)
        }

        while options.frames == 0 || frames < options.frames {
            if let duration, frames > 0, DispatchTime.now().uptimeNanoseconds - start >= duration {
                break
            }
            let (captured, sequence) = try capture.latest()
            guard let buffer = pattern ?? captured else {
                guard DispatchTime.now().uptimeNanoseconds - waitingSince < 10_000_000_000 else {
                    throw VideoError("no complete screen frame after 10 seconds")
                }
                try await Task.sleep(nanoseconds: interval)
                continue
            }
            let now = DispatchTime.now().uptimeNanoseconds
            if frames == 0 { start = now; due = now; sampleStart = now; previousSequence = sequence; initialSequence = sequence }
            if now > due + interval {
                let overdue = (now - due) / interval
                missedSlots += Int(overdue)
                due += overdue * interval
            }
            if pattern != nil {
                try paint(buffer, frame: frames)
            } else {
                repeats += sequence == lastSequence ? 1 : 0
                skipped += max(0, sequence - lastSequence - 1)
                lastSequence = sequence
            }
            let (au, latency) = try encoder.encode(buffer, index: frames, fps: options.fps)
            try FileHandle.standardOutput.write(contentsOf: au)
            elapsed.append(latency)
            frames += 1
            if elapsed.count == options.fps * (structured ? 1 : 10) || frames == options.frames {
                emitSample()
            }
            due += interval
            let after = DispatchTime.now().uptimeNanoseconds
            if due > after && frames != options.frames { try await Task.sleep(nanoseconds: due - after) }
        }
        if structured { emitSample() }
        if let stream { try await stream.stopCapture() }
    }
}
