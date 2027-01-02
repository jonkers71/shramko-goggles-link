"""Screen Cast timestamps on a private staged FFmpeg AVC copy. No edit list or picture reordering.

Times are relative to the first picture, in microseconds. There is no timestamp after the
last picture, so its duration repeats the preceding interval. The caller checks the source
order and discards the stage on any error. Only version 0 durations below 0xffffffff fit.
Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import os
import struct

from gui.recv import mp4clock


def _read(movie, pos, size):
    movie.seek(pos)
    block = movie.read(size)
    if len(block) != size:
        raise ValueError('truncated MP4 source clock')
    return block


def _layout(movie, pts, remaining):
    # Reject a bad original clock before changing anything, including a count mismatch.
    mp4clock.verify(movie, len(pts), remaining)
    if len(pts) < 2:
        raise ValueError('MP4 source clock needs two pictures')
    for i in range(1, len(pts)):
        if i % 4096 == 0:
            remaining()
        if pts[i] <= pts[i - 1]:
            raise ValueError('MP4 source clock is not strictly increasing')
    duration = (pts[-1] - pts[0]) + (pts[-1] - pts[-2])
    if duration >= 0xffffffff:
        raise ValueError('MP4 source clock exceeds the version 0 duration limit')

    # Only the single-track layout emitted by our stream copy. All boxes we resize have
    # 32-bit sizes. Only mdat may have a large size. Never move the media or chunk offsets.
    boxes = {}

    def scan(start, end, names, optional=()):
        pos = start
        while pos < end:
            remaining()
            size, name = struct.unpack('>I4s', _read(movie, pos, 8))
            if name == b'mdat' and size == 1:
                size, = struct.unpack('>Q', _read(movie, pos + 8, 8))
                if size < 16:
                    raise ValueError('invalid MP4 source clock media size')
            if size < 8 or pos + size > end or name in boxes or name not in names + optional:
                raise ValueError('unexpected MP4 source clock box %r' % name)
            boxes[name] = (pos, pos + size)
            pos += size
        if any(name not in boxes for name in names):
            raise ValueError('missing MP4 source clock box')

    def inside(name, names, optional=()):
        start, end = boxes[name]
        scan(start + 8, end, names, optional)

    end = movie.seek(0, os.SEEK_END)
    scan(0, end, (b'ftyp', b'mdat', b'moov'), (b'free',))
    if boxes[b'moov'][1] != end:
        raise ValueError('MP4 source clock needs a final moov')
    inside(b'moov', (b'mvhd', b'trak'), (b'udta',))
    inside(b'trak', (b'tkhd', b'mdia'))
    inside(b'mdia', (b'mdhd', b'hdlr', b'minf'))
    inside(b'minf', (b'vmhd', b'dinf', b'stbl'))
    inside(b'stbl', (b'stsd', b'stts', b'stsc', b'stsz'), (b'stss', b'stco', b'co64'))

    def field(name, offset, fmt):
        pos, stop = boxes[name]
        size = struct.calcsize(fmt)
        if pos + offset + size > stop:
            raise ValueError('short MP4 source clock box %r' % name)
        return struct.unpack(fmt, _read(movie, pos + offset, size))

    _check_samples(movie, len(pts), remaining, boxes, field)
    updates = {}
    for name, size, offset in ((b'mvhd', 108, 24), (b'tkhd', 92, 28), (b'mdhd', 32, 24)):
        start, stop = boxes[name]
        if (stop - start != size or start >= boxes[b'stts'][0] or field(name, 8, '>B') != (0,)
                or (name != b'tkhd' and field(name, 20, '>I') != (1000000,))):
            raise ValueError('unexpected MP4 source clock header %r' % name)
        updates[start + offset], = field(name, offset, '>I')
    if len(set(updates.values())) != 1:
        raise ValueError('inconsistent MP4 source clock durations')
    return boxes, updates, duration


def _check_samples(movie, pictures, remaining, boxes, field):
    flags, fixed, samples = field(b'stsz', 8, '>III')
    entry_size = boxes[b'stsd'][1] - boxes[b'stsd'][0] - 16
    if (field(b'stsd', 8, '>III4s') != (0, 1, entry_size, b'avc1')
            or flags or samples != pictures
            or (fixed and boxes[b'stsz'][1] - boxes[b'stsz'][0] != 20)
            or (b'stco' in boxes) == (b'co64' in boxes)):
        raise ValueError('unexpected MP4 source clock sample table')

    # FFmpeg can split even a single track into many chunks. Check that it maps
    # exactly these samples, in order, to the one contiguous media payload.
    def rows(name, fmt):
        pos, stop = boxes[name]
        header = 20 if name == b'stsz' else 16
        count, = field(name, header - 4, '>I')
        pos += header
        stride = struct.calcsize(fmt)
        if not count or stop - pos != count * stride:
            raise ValueError('invalid MP4 source clock sample table size')
        while pos < stop:
            remaining()
            size = min(stop - pos, stride * 2048)
            yield from struct.iter_unpack(fmt, _read(movie, pos, size))
            pos += size

    pos, stop = boxes[b'mdat']
    pos += 16 if field(b'mdat', 0, '>I') == (1,) else 8
    sizes = rows(b'stsz', '>I')
    groups = rows(b'stsc', '>III')
    group = next(groups)
    count = 0
    offsets = rows(b'stco', '>I') if b'stco' in boxes else rows(b'co64', '>Q')
    for chunk, (offset,) in enumerate(offsets, 1):
        if group and group[0] == chunk:
            _, count, index = group
            if not count or index != 1:
                raise ValueError('invalid MP4 source clock sample group')
            group = next(groups, None)
        if not count or offset != pos:
            raise ValueError('invalid MP4 source clock chunk offset')
        if count > samples:
            raise ValueError('invalid MP4 source clock chunk size')
        samples -= count
        if fixed:
            pos += count * fixed
        else:
            for _ in range(count):
                size, = next(sizes)
                if not size:
                    raise ValueError('invalid MP4 source clock sample size')
                pos += size
    if pos != stop or group or samples:
        raise ValueError('invalid MP4 source clock media extent')


def apply(movie, pts, remaining):
    """Replace stts in the private stage. One entry per picture, bounded working memory."""
    boxes, headers, duration = _layout(movie, pts, remaining)
    start, old_end = boxes[b'stts']
    growth = start + 16 + 8 * len(pts) - old_end  # each original run covers at least one picture
    if boxes[b'moov'][1] - boxes[b'moov'][0] + growth > 0xffffffff:
        raise ValueError('MP4 source clock table too large')

    def write(pos, data):
        remaining()
        movie.seek(pos)
        if movie.write(data) != len(data):
            raise OSError('short write to MP4 source clock')

    # Copy the tail backwards so overlapping moves are safe. Media is before moov.
    end = boxes[b'moov'][1]
    while growth and end > old_end:
        size = min(32768, end - old_end)
        end -= size
        write(end + growth, _read(movie, end, size))
    for name in (b'moov', b'trak', b'mdia', b'minf', b'stbl', b'stts'):
        pos, stop = boxes[name]
        write(pos, struct.pack('>I', stop - pos + growth))
    for pos in headers:
        write(pos, struct.pack('>I', duration))
    write(start + 12, struct.pack('>I', len(pts)))
    for first in range(0, len(pts), 4096):
        block = bytearray()
        for i in range(first, min(first + 4096, len(pts))):
            delta = pts[i + 1] - pts[i] if i + 1 < len(pts) else pts[-1] - pts[-2]
            block.extend(struct.pack('>II', 1, delta))
        write(start + 16 + first * 8, block)
    movie.flush()
    remaining()
    movie.seek(0)


def verify(movie, pts, remaining):
    """Read back the staged clock independently. Matching total duration alone is insufficient."""
    boxes, headers, duration = _layout(movie, pts, remaining)
    if duration not in headers.values():
        raise ValueError('MP4 source clock duration mismatch')
    start, end = boxes[b'stts']
    sample = ticks = 0
    for pos in range(start + 16, end, 32768):
        block = _read(movie, pos, min(32768, end - pos))
        for count, delta in struct.iter_unpack('>II', block):
            for _ in range(count):
                if sample % 4096 == 0:
                    remaining()
                if sample >= len(pts) or ticks != pts[sample] - pts[0]:
                    raise ValueError('MP4 source clock differs at picture %d' % (sample + 1))
                ticks += delta
                sample += 1
    if sample != len(pts) or ticks != duration:
        raise ValueError('MP4 source clock sample or duration mismatch')
    remaining()
    movie.seek(0)
