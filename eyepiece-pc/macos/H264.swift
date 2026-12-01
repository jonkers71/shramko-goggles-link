// SPS and slice transformation adapted from suhocki's MIT-licensed sckenc.
// See LICENSE.suhocki and NOTICE for the pinned source.
import Foundation

struct VideoError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

private func unescape(_ bytes: ArraySlice<UInt8>) -> [UInt8] {
    var result: [UInt8] = []
    result.reserveCapacity(bytes.count)
    var zeros = 0
    for byte in bytes {
        if zeros == 2 && byte == 3 {
            zeros = 0
            continue
        }
        result.append(byte)
        zeros = byte == 0 ? zeros + 1 : 0
    }
    return result
}

private func escape(_ bytes: [UInt8]) -> [UInt8] {
    var result: [UInt8] = []
    result.reserveCapacity(bytes.count)
    var zeros = 0
    for byte in bytes {
        if zeros == 2 && byte <= 3 {
            result.append(3)
            zeros = 0
        }
        result.append(byte)
        zeros = byte == 0 ? zeros + 1 : 0
    }
    return result
}

private struct Bits {
    var bytes: [UInt8]
    var position = 0

    mutating func read(_ width: Int) throws -> Int {
        guard position + width <= bytes.count * 8 else { throw VideoError("truncated H.264 header") }
        var value = 0
        for bit in position..<position + width {
            value = (value << 1) | Int((bytes[bit / 8] >> (7 - bit % 8)) & 1)
        }
        position += width
        return value
    }

    mutating func ue() throws -> Int {
        var zeros = 0
        while try read(1) == 0 {
            zeros += 1
            guard zeros <= 24 else { throw VideoError("invalid H.264 Exp-Golomb value") }
        }
        return (1 << zeros) - 1 + (try read(zeros))
    }

    func bits(_ range: Range<Int>) -> [UInt8] {
        range.map { (bytes[$0 / 8] >> (7 - $0 % 8)) & 1 }
    }
}

private func binary(_ value: Int, width: Int) -> [UInt8] {
    (0..<width).reversed().map { UInt8((value >> $0) & 1) }
}

private func expGolomb(_ value: Int) -> [UInt8] {
    let width = Int.bitWidth - (value + 1).leadingZeroBitCount
    return Array(repeating: 0, count: width - 1) + binary(value + 1, width: width)
}

private func pack(_ bits: [UInt8]) -> [UInt8] {
    var bytes = [UInt8](repeating: 0, count: (bits.count + 7) / 8)
    for (i, bit) in bits.enumerated() where bit != 0 { bytes[i / 8] |= 0x80 >> (i % 8) }
    return bytes
}

struct EyepieceH264 {
    private var spsID: Int?
    private var ppsID: Int?
    private var pocWidth = 0
    private var picture = 0

    private mutating func sps(_ nal: [UInt8]) throws -> [UInt8] {
        var bits = Bits(bytes: unescape(nal.dropFirst()))
        let profile = try bits.read(8)
        _ = try bits.read(16)
        spsID = try bits.ue()
        if profile == 100 {
            guard try bits.ue() == 1, try bits.ue() == 0, try bits.ue() == 0,
                  try bits.read(1) == 0, try bits.read(1) == 0 else {
                throw VideoError("expected High-profile 8-bit 4:2:0 without scaling lists")
            }
        } else if profile != 66 && profile != 77 {
            throw VideoError("unsupported H.264 profile \(profile)")
        }
        let start = bits.position
        guard try bits.ue() == 1, try bits.ue() == 0 else {
            throw VideoError("expected five-bit frame_num and POC type 0")
        }
        pocWidth = try bits.ue() + 4
        let end = bits.position
        guard pocWidth < 16, try bits.ue() == 1, try bits.read(1) == 0 else {
            throw VideoError("expected one reference, no frame-number gaps and room to widen POC")
        }
        _ = try bits.ue()
        _ = try bits.ue()
        guard try bits.read(1) == 1 else { throw VideoError("interlaced H.264 is unsupported") }

        var tail = bits.bits(end..<bits.bytes.count * 8)
        while tail.last == 0 { tail.removeLast() }
        guard tail.last == 1 else { throw VideoError("missing SPS stop bit") }
        let replacement = [UInt8(1), 1] + expGolomb(pocWidth - 3)
        return [nal[0]] + escape(pack(bits.bits(0..<start) + replacement + tail))
    }

    private mutating func pps(_ nal: [UInt8]) throws {
        var bits = Bits(bytes: unescape(nal.dropFirst()))
        let id = try bits.ue()
        guard try bits.ue() == spsID else { throw VideoError("PPS references unknown SPS") }
        _ = try bits.read(1)  // entropy coding mode
        guard try bits.read(1) == 0, try bits.ue() == 0 else {
            throw VideoError("unsupported PPS field order or slice groups")
        }
        ppsID = id
    }

    private func slice(_ nal: [UInt8]) throws -> [UInt8] {
        // Cut after a byte that ends the emulation-prevention context.
        var cut = min(32, nal.count)
        while cut < nal.count && (nal[cut - 1] == 0 || nal[cut - 1] == 3) { cut += 1 }
        var bits = Bits(bytes: unescape(nal[1..<cut]))
        _ = try bits.ue()
        let type = try bits.ue() % 5
        guard type == 0 || type == 2, try bits.ue() == ppsID, pocWidth > 0 else {
            throw VideoError("expected a P or I slice with a known PPS")
        }
        let frameStart = bits.position
        let frameNumber = try bits.read(5)
        guard frameNumber == picture % 32 else {
            throw VideoError("unexpected source frame_num \(frameNumber) at picture \(picture)")
        }
        if nal[0] & 31 == 5 { _ = try bits.ue() }
        let pocStart = bits.position
        _ = try bits.read(pocWidth)
        var header = bits.bits(0..<frameStart)
        header += binary(frameNumber % 16, width: 4)
        header += bits.bits(frameStart + 5..<pocStart)
        header += binary(picture % (1 << (pocWidth + 1)), width: pocWidth + 1)
        header += bits.bits(bits.position..<bits.bytes.count * 8)
        // Length-neutral rewrite preserves CABAC alignment and the original slice data.
        return [nal[0]] + escape(pack(header)) + Array(nal[cut...])
    }

    mutating func accessUnit(_ nals: [[UInt8]]) throws -> Data {
        guard nals.allSatisfy({ !$0.isEmpty }) else { throw VideoError("empty NAL") }
        let idr = nals.contains { $0[0] & 31 == 5 }
        if idr {
            guard nals.contains(where: { $0[0] & 31 == 7 }),
                  nals.contains(where: { $0[0] & 31 == 8 }) else {
                throw VideoError("IDR requires fresh SPS and PPS")
            }
            picture = 0
        } else if spsID == nil || ppsID == nil {
            throw VideoError("stream must begin with an IDR")
        }
        var output = Data([0, 0, 0, 1, 9, 0xf0])
        var slices = 0
        for nal in nals {
            let rewritten: [UInt8]
            switch nal[0] & 31 {
            case 7: rewritten = try sps(nal)
            case 8: try pps(nal); rewritten = nal
            case 1, 5: rewritten = try slice(nal); slices += 1
            case 2...4: throw VideoError("data-partitioned H.264 is unsupported")
            case 9: continue
            default: rewritten = nal
            }
            output.append(contentsOf: [0, 0, 0, 1])
            output.append(contentsOf: rewritten)
        }
        guard slices > 0 else { throw VideoError("access unit has no coded picture") }
        picture += 1
        return output
    }
}
