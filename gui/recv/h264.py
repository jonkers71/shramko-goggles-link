"""H.264 Annex-B helpers for the Goggles -> PC receiver: NAL units, pictures, the picture size in an SPS.

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""

#: NAL unit types used here.
NAL_SLICE, NAL_IDR, NAL_SEI, NAL_SPS, NAL_PPS = 1, 5, 6, 7, 8

#: SEI payload type of a recovery point (H.264 D.1.8).
SEI_RECOVERY_POINT = 6

#: Pictures after a recovery point until the picture is whole: DJI's intra refresh measured 18.12.2026 on a Goggles 3
#: (01.00.16.00) cleans the picture about 17 pictures after the first SPS; 20 leaves a margin.
RECOVERY_FRAMES = 20

#: A recovery point SEI NAL (start code first) for RECOVERY_FRAMES: payload type 6, size 2, recovery_frame_cnt
#: ue(20) = 000010101, exact_match_flag 0, broken_link_flag 0, changing_slice_group_idc 00, the payload's alignment
#: bits (a 1, then 0s), the rbsp trailing byte 0x80. Standard H.264 metadata that ffmpeg and players read as "the
#: picture can be decoded from here"; the video bytes around it are not changed.
RECOVERY_POINT_SEI = bytes.fromhex('00000001 06 06 02 0a84 80'.replace(' ', ''))

_HIGH_PROFILES = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)


def _nal_spans(data):
    """(begin, start, end) of each NAL unit in Annex-B bytes: begin = its start code (the leading zero of a 4-byte
    one included), start = its header byte, end = where its bytes end."""
    at = data.find(b'\x00\x00\x01')
    while at >= 0:
        start = at + 3
        begin = at - 1 if at > 0 and data[at - 1] == 0 else at
        nxt = data.find(b'\x00\x00\x01', start)
        end = len(data) if nxt < 0 else nxt
        if nxt >= 0 and end > start and data[end - 1] == 0:
            end -= 1                        # the 4-byte start code's leading zero belongs to the next unit
        if end > start:
            yield begin, start, end
        at = nxt


def nal_units(data):
    """Each NAL unit in Annex-B bytes, from its header byte on (start codes left out)."""
    for _begin, start, end in _nal_spans(data):
        yield data[start:end]


def pictures(unit):
    """How many H.264 pictures start in these bytes (slices that begin at macroblock 0)."""
    count, at = 0, unit.find(b'\x00\x00\x01')
    while at >= 0:
        if at + 4 < len(unit) and unit[at + 3] & 0x1f in (NAL_SLICE, NAL_IDR) and unit[at + 4] & 0x80:
            count += 1
        at = unit.find(b'\x00\x00\x01', at + 3)
    return count


class RecordingHeader:
    """Check the first slice's settings in receive order. No decoder or playback claim.

    Like pictures(), work on Annex-B units. An unreadable start stays unconfirmed
    even if another picture arrives later with its own settings.
    """

    def __init__(self):
        self._sizes = set()
        self._pps = {}
        self.usable = None

    def observe(self, unit):
        if self.usable is not None:
            return
        for nal in nal_units(unit):
            kind = nal[0] & 31
            if kind not in (NAL_SPS, NAL_PPS, NAL_SLICE, NAL_IDR):
                continue
            try:
                bits = _Bits(_rbsp(nal[1:33]))
                if nal[0] & 0x80:
                    raise ValueError('forbidden bit')
                if kind == NAL_SPS:
                    bits.u(24)
                    seq = bits.ue()
                    if seq > 31 or not sps_size(nal):
                        raise ValueError('unreadable SPS')
                    self._sizes.add(seq)
                elif kind == NAL_PPS:
                    pic, seq = bits.ue(), bits.ue()
                    if pic > 255 or seq > 31 or len(nal) < 4:
                        raise ValueError('unreadable PPS')
                    self._pps[pic] = seq
                else:
                    first, coding, pic = bits.ue(), bits.ue(), bits.ue()
                    self.usable = first == 0 and coding <= 9 and self._pps.get(pic) in self._sizes
                    return
            except (IndexError, ValueError):
                if kind in (NAL_SLICE, NAL_IDR):
                    self.usable = False
                    return
                # A replacement parameter set could invalidate an earlier one.
                self._sizes.clear()
                self._pps.clear()


def has_sps(unit):
    """True when these bytes carry a sequence parameter set (a point where a decoder or a file can start)."""
    return any(nal[0] & 0x1f == NAL_SPS for nal in nal_units(unit))


def has_idr(unit):
    """True when these bytes carry an IDR slice (NAL type 5)."""
    return any(nal[0] & 0x1f == NAL_IDR for nal in nal_units(unit))


def sei_payload_types(nal):
    """The payload types of the SEI messages in one SEI NAL unit (header byte first); stops at unreadable bytes."""
    if not nal or nal[0] & 0x1f != NAL_SEI:
        return []
    rbsp, at, types = _rbsp(nal[1:]), 0, []
    while at < len(rbsp) and rbsp[at] != 0x80:
        kind = size = 0
        while at < len(rbsp) and rbsp[at] == 0xff:
            kind, at = kind + 255, at + 1
        if at >= len(rbsp):
            break
        kind, at = kind + rbsp[at], at + 1
        while at < len(rbsp) and rbsp[at] == 0xff:
            size, at = size + 255, at + 1
        if at >= len(rbsp):
            break
        size, at = size + rbsp[at], at + 1
        types.append(kind)
        at += size
    return types


def has_recovery_point(unit):
    """True when these bytes carry a recovery point SEI."""
    return any(SEI_RECOVERY_POINT in sei_payload_types(nal) for nal in nal_units(unit)
               if nal[0] & 0x1f == NAL_SEI)


def with_recovery_point(unit):
    """`unit` with RECOVERY_POINT_SEI right after its SPS/PPS run, when it has an SPS but no IDR and no recovery point
    SEI; else `unit` itself, byte for byte.

    Why: a session that joins DJI's running encoder gets no IDR at all (measured 18.12.2026, Goggles 3 in service
    mode, 20 s), only non-IDR slices with intra refresh. `ffmpeg -c copy` to MP4 drops every packet before the first
    keyframe, so the MP4 came out empty. With this SEI ffmpeg marks that picture as the keyframe and keeps the whole
    stream; players start there and the picture is whole after RECOVERY_FRAMES pictures."""
    if not has_sps(unit) or has_idr(unit) or has_recovery_point(unit):
        return unit
    after = None
    for _begin, start, end in _nal_spans(unit):
        kind = unit[start] & 0x1f
        if kind in (NAL_SPS, NAL_PPS):
            after = end
        elif after is not None:
            break                           # the end of the first SPS/PPS run
    return unit[:after] + RECOVERY_POINT_SEI + unit[after:]


class _Bits:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]          # IndexError past the end: the caller's "not an SPS"
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self):
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError('exp-Golomb code too long')
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _rbsp(payload):
    """The payload with the emulation-prevention bytes (00 00 03) taken out."""
    out, zeros = bytearray(), 0
    for b in payload:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def has_b_slice(unit):
    """The timed Screen Cast copy supports pictures already in presentation order."""
    for nal in nal_units(unit):
        if nal[0] & 31 in (NAL_SLICE, NAL_IDR):
            bits = _Bits(_rbsp(nal[1:32]))
            bits.ue()  # first_mb_in_slice
            if bits.ue() % 5 == 1:
                return True
    return False


def sps_size(nal):
    """(width, height) in pixels of an SPS NAL unit (header byte first), cropping applied; None if unreadable."""
    settings = _sps(nal)
    return settings[0] if settings else None


def _sps(nal):
    if not nal or nal[0] & 0x1f != NAL_SPS:
        return None
    try:
        b = _Bits(_rbsp(nal[1:]))
        profile = b.u(8)
        b.u(16)                             # constraint flags, level
        seq = b.ue()
        chroma, separate = 1, 0
        if profile in _HIGH_PROFILES:
            chroma = b.ue()
            if chroma == 3:
                separate = b.u(1)
            b.ue()                          # bit_depth_luma_minus8
            b.ue()                          # bit_depth_chroma_minus8
            b.u(1)                          # qpprime_y_zero_transform_bypass_flag
            if b.u(1):                      # seq_scaling_matrix_present_flag
                for i in range(8 if chroma != 3 else 12):
                    if b.u(1):
                        last = nxt = 8
                        for _ in range(16 if i < 6 else 64):
                            if nxt:
                                nxt = (last + b.se() + 256) % 256
                            last = nxt or last
        frame_bits = 4 + b.ue()
        poc = b.ue()
        if poc == 0:
            b.ue()
        elif poc == 1:
            b.u(1)
            b.se()
            b.se()
            for _ in range(b.ue()):
                b.se()
        b.ue()                              # max_num_ref_frames
        gaps = b.u(1)
        width = (b.ue() + 1) * 16
        map_units = b.ue() + 1
        frame_only = b.u(1)
        if not frame_only:
            b.u(1)                          # mb_adaptive_frame_field_flag
        b.u(1)                              # direct_8x8_inference_flag
        height = (2 - frame_only) * map_units * 16
        if b.u(1):                          # frame_cropping_flag
            left, right, top, bottom = b.ue(), b.ue(), b.ue(), b.ue()
            if chroma == 0 or separate:
                cx, cy = 1, 2 - frame_only
            else:
                cx = 2 if chroma in (1, 2) else 1
                cy = (2 if chroma == 1 else 1) * (2 - frame_only)
            width -= (left + right) * cx
            height -= (top + bottom) * cy
    except (IndexError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    if separate or not frame_only or gaps or frame_bits > 16:
        frame_bits = None
    return (width, height), seq, frame_bits


class FrameNumbers:
    """Observe reference-picture numbering within one recording.

    Only progressive pictures with forbidden gaps and a known PPS/SPS pair
    qualify. A jump is a discontinuity, not a count of lost pictures. A whole
    modulus can disappear without any jump. Never use continuity as proof.
    """

    def __init__(self):
        self._sets = {}
        self._pps = {}
        self._last = None

    def jumps(self, unit):
        for nal in nal_units(unit):
            kind = nal[0] & 31
            if kind not in (NAL_SPS, NAL_PPS, NAL_SLICE, NAL_IDR):
                continue
            try:
                bits = _Bits(_rbsp(nal[1:33]))
                if nal[0] & 0x80:
                    raise ValueError('forbidden bit')
                if kind == NAL_SPS:
                    settings = _sps(nal)
                    if not settings or settings[1] > 31:
                        raise ValueError('unreadable SPS')
                    _, seq, width = settings
                    self._sets[seq] = width
                    self._last = None
                elif kind == NAL_PPS:
                    pic, seq = bits.ue(), bits.ue()
                    if pic > 255 or seq > 31:
                        raise ValueError('unreadable PPS')
                    self._pps[pic] = seq
                elif bits.ue() == 0:  # first_mb_in_slice, once per picture
                    coding, pic = bits.ue(), bits.ue()
                    seq = self._pps.get(pic)
                    width = self._sets.get(seq)
                    if not width or not nal[0] & 0x60 or coding not in (0, 2, 5, 7):
                        self._last = None
                        continue
                    number = bits.u(width)
                    if kind != NAL_IDR and self._last and self._last[0] == seq:
                        before = self._last[1]
                        if number != (before + 1) % (1 << width):
                            yield before, number, 1 << width
                    self._last = seq, number
            except (IndexError, ValueError):
                self._last = None
                if kind in (NAL_SPS, NAL_PPS):
                    self._sets.clear()
                    self._pps.clear()


def unit_size(unit):
    """(width, height) from the first readable SPS in these Annex-B bytes, or None."""
    for nal in nal_units(unit):
        if nal[0] & 0x1f == NAL_SPS:
            size = sps_size(nal)
            if size:
                return size
    return None
