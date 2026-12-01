"""Verify the native Annex-B stream with FFmpeg's independent H.264 parser and decoder."""
import argparse
import json
import re
import subprocess
from pathlib import Path


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def validate_annexb(path):
    start = b'\0\0\0\1'
    first, *nals = Path(path).read_bytes().split(start)
    require(not first and nals, 'expected a four-byte Annex-B start code')
    forbidden = re.compile(rb'\x00\x00[\x00-\x02]|\x00\x00\x03[\x04-\xff]')
    escapes = 0
    for nal in nals:
        require(nal and not (nal[0] & 0x80), 'invalid NAL header')
        require(not forbidden.search(nal[1:]), 'invalid emulation prevention')
        escapes += nal[1:].count(b'\0\0\3')
    print(f'{len(nals)} Annex-B NAL units, {escapes} emulation-prevention bytes')


def validate_trace(lines, expected):
    field = re.compile(r'\]\s+\d+\s+(\w+)\s+([01]+)\s+=\s+(\d+)\s*$')
    nal = None
    picture = -1
    frames = keys = wraps = 0
    seen = []
    sps = pps = None

    for line in lines:
        match = field.search(line)
        if not match:
            continue
        name, bits, value = match.groups()
        value = int(value)
        if name == 'nal_unit_type':
            nal = value
            if nal == 9:
                require(frames == 0 or picture >= 0, 'access unit has no slices')
                frames += 1
                picture = -1
                seen.clear()
            if frames:
                seen.append(nal)
        elif name == 'seq_parameter_set_id':
            if nal == 7:
                sps = value
            elif nal == 8:
                require(value == sps, 'PPS references unknown SPS')
        elif name == 'pic_parameter_set_id':
            if nal == 8:
                pps = value
            elif nal in (1, 5):
                require(value == pps, 'slice references unknown PPS')
        elif name in ('log2_max_frame_num_minus4', 'max_num_ref_frames',
                      'frame_mbs_only_flag', 'num_ref_idx_l0_default_active_minus1'):
            require(value == int(name in ('max_num_ref_frames', 'frame_mbs_only_flag')), name)
        elif name == 'slice_type':
            require(value % 5 in (0, 2), 'unexpected slice type')
        elif name == 'frame_num':
            if picture < 0:
                if nal == 5:
                    require(seen[:3] == [9, 7, 8], 'IDR must have preceding AUD, SPS and PPS')
                    keys += 1
                    since_idr = 0
                else:
                    require(keys > 0, 'stream did not begin with an IDR')
                    since_idr += 1
                    wraps += since_idr % 16 == 0
                picture = since_idr
            require(len(bits) == 4 and value == picture % 16, 'frame number mismatch')
        elif name == 'pic_order_cnt_lsb':
            require(picture >= 0 and value == picture % (1 << len(bits)), 'picture order mismatch')

    require(frames == expected and picture >= 0 and keys > 0, 'incomplete stream')
    print(f'{frames} Annex-B access units, {keys} IDRs, {wraps} frame-number wraps')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stream')
    parser.add_argument('frames', type=int)
    parser.add_argument('--ffmpeg', default='ffmpeg')
    args = parser.parse_args()
    validate_annexb(args.stream)
    with subprocess.Popen([args.ffmpeg, '-nostdin', '-v', 'info', '-xerror', '-i', args.stream,
                           '-map', '0:v:0', '-c:v', 'copy', '-bsf:v', 'trace_headers', '-f', 'null', '-'],
                          stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True) as proc:
        validate_trace(proc.stderr, args.frames)
        require(proc.wait() == 0, 'FFmpeg header parsing failed')
    decoded = subprocess.check_output(
        [args.ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-c:v', 'h264', '-i', args.stream,
         '-map', '0:v:0', '-f', 'framehash', '-'], text=True)
    require('#dimensions 0: 1920x1080' in decoded, 'unexpected decoded dimensions')
    pictures = [line for line in decoded.splitlines() if line and not line.startswith('#')]
    require(len(pictures) == args.frames, 'software decoder frame count mismatch')
    print(json.dumps(dict(decoded=len(pictures), distinct=len({line.rsplit(',', 1)[-1] for line in pictures}))))


if __name__ == '__main__':
    main()
