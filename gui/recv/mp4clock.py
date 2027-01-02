"""Check the media duration of the single, non-fragmented video track made by remux_command.

The decoder can recover every picture from a contradictory time table. Check the table itself
in media ticks, without rounding or assuming constant cadence. This cannot prove each timestamp.
Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import os
import struct


def verify(movie, pictures, remaining):
    """Read only bounded metadata from the same open file supplied to the decoder."""
    def read(offset, size, end):
        remaining()
        if offset + size > end:
            raise ValueError('MP4 clock field outside its box')
        movie.seek(offset)
        data = movie.read(size)
        if len(data) != size:
            raise ValueError('truncated MP4 clock')
        return data

    def children(parent, *required):
        # Walk direct siblings only. A name in compressed video or another track is not evidence.
        pos, end = parent
        found = {}
        while pos < end:
            size, kind = struct.unpack('>I4s', read(pos, 8, end))
            start = pos + 8
            if size == 1:
                size, = struct.unpack('>Q', read(start, 8, end))
                start += 8
            if size < start - pos or pos + size > end:
                raise ValueError('invalid MP4 clock box size')
            pos += size
            if kind in (b'moof', b'mvex'):
                raise ValueError('unexpected fragmented MP4 clock')
            if kind in required:
                if kind in found:
                    raise ValueError('duplicate MP4 clock box %r' % kind)
                found[kind] = start, pos
        for kind in required:
            if kind not in found:
                raise ValueError('missing MP4 clock box %r' % kind)
        return tuple(found[kind] for kind in required)

    moov, = children((0, movie.seek(0, os.SEEK_END)), b'moov')
    trak, = children(moov, b'trak')
    mdia, = children(trak, b'mdia')
    handler, header, media = children(mdia, b'hdlr', b'mdhd', b'minf')
    if read(handler[0], 24, handler[1])[8:12] != b'vide':
        raise ValueError('MP4 clock is not for video')

    start, end = header
    version, = struct.unpack('>I', read(start, 4, end))  # version and zero flags
    if version == 0 and end - start == 24:
        scale, duration = struct.unpack('>II', read(start + 12, 8, end))
    elif version == 1 << 24 and end - start == 36:
        scale, duration = struct.unpack('>IQ', read(start + 20, 12, end))
    else:
        raise ValueError('invalid MP4 clock header')
    if not scale or duration in (0, 0xffffffffffffffff if version else 0xffffffff):
        raise ValueError('missing MP4 clock scale or duration')

    table, = children(media, b'stbl')
    (pos, end), (start, limit) = children(table, b'stts', b'stsz')
    # A recovery decoder may withhold early frames. Count stored samples independently of playback.
    flags, fixed, count = struct.unpack('>III', read(start, 12, limit))
    if flags or count != pictures or limit - start != 12 + (0 if fixed else 4 * count):
        raise ValueError('invalid MP4 clock sample count or size table')
    flags, runs = struct.unpack('>II', read(pos, 8, end))
    pos += 8
    if flags or not runs or end - pos != runs * 8:
        raise ValueError('invalid MP4 clock table')
    samples = ticks = 0
    while pos < end:
        block = read(pos, min(32768, end - pos), end)
        for count, delta in struct.iter_unpack('>II', block):
            if not count or not delta:
                raise ValueError('empty MP4 clock run or zero sample duration')
            samples += count
            ticks += count * delta
        pos += len(block)
    if samples != pictures or ticks != duration:
        raise ValueError('MP4 clock covers %d pictures and %d ticks, expected %d pictures and %d ticks'
                         % (samples, ticks, pictures, duration))
    remaining()
    movie.seek(0)
