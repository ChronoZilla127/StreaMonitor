"""Read-only packet/NAL audit of existing recordings (no timestamp repair).

Usage: python dreamcam_audit.py --ffprobe PATH --output report.json FILE...
"""
import argparse
import json
import mmap
import subprocess
import tempfile
from pathlib import Path


def audit(path, ffprobe):
    metadata = json.loads(subprocess.check_output([
        ffprobe, '-v', 'error', '-show_streams', '-show_data', '-of', 'json', str(path)]))
    streams = {s['index']: s for s in metadata['streams']}
    result = {'file': str(path), 'streams': [], 'invalid_nal': [], 'gaps': [], 'overlaps': [],
              'long_samples': [], 'packets': 0}
    length_sizes = {}
    for index, stream in streams.items():
        result['streams'].append({k: stream.get(k) for k in (
            'index', 'codec_type', 'codec_name', 'time_base', 'start_time', 'duration', 'nb_frames')})
        if stream['codec_name'] == 'h264':
            # ffprobe's hex dump: bytes before the printable ASCII column.
            extra = bytes.fromhex(''.join(line.split(':', 1)[1].split('  ')[0].replace(' ', '')
                                         for line in stream['extradata'].splitlines() if ':' in line))
            length_sizes[index] = (extra[4] & 3) + 1
    previous = {}
    with path.open('rb') as media, mmap.mmap(media.fileno(), 0, access=mmap.ACCESS_READ) as data, tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen([ffprobe, '-v', 'error', '-show_packets', '-show_entries',
                                 'packet=stream_index,pts_time,dts_time,duration_time,pos,size',
                                 '-of', 'compact=p=0:nk=0', str(path)], stdout=subprocess.PIPE,
                                stderr=errors, text=True, encoding='utf-8')
        for line in proc.stdout:
            row = dict(item.split('=', 1) for item in line.strip().split('|') if '=' in item)
            if 'stream_index' not in row:
                continue
            result['packets'] += 1
            index = int(row['stream_index'])
            kind = streams[index]['codec_type']
            pts, dts = float(row['pts_time']), float(row['dts_time'])
            duration = float(row.get('duration_time', 0))
            if index in previous:
                prev_dts, prev_duration = previous[index]
                gap = dts - prev_dts - prev_duration
                if gap > (1 if kind == 'video' else 0.1):
                    result['gaps'].append({'track': kind, 'start': prev_dts + prev_duration, 'end': dts, 'duration': gap})
                if dts < prev_dts:
                    result['overlaps'].append({'track': kind, 'previous': prev_dts, 'current': dts})
            previous[index] = dts, duration
            if duration > (1 if kind == 'video' else 0.1):
                result['long_samples'].append({'track': kind, 'start': pts, 'duration': duration})
            if index in length_sizes:
                position, size = int(row['pos']), int(row['size'])
                cursor, end, picture = position, position + size, False
                width = length_sizes[index]
                reason = None
                while cursor < end:
                    if cursor + width > end:
                        reason = 'truncated NAL length prefix'
                        break
                    nal = int.from_bytes(data[cursor:cursor + width], 'big')
                    cursor += width
                    if not nal or cursor + nal > end:
                        reason = 'invalid NAL unit size'
                        break
                    header = data[cursor]
                    if header & 128 or not header & 31 or header & 31 >= 24:
                        reason = 'invalid NAL header'
                        break
                    picture |= header & 31 in (1, 2, 3, 4, 5)
                    cursor += nal
                if not picture:
                    reason = reason or 'missing picture'
                if reason:
                    result['invalid_nal'].append({'pts': pts, 'dts': dts, 'pos': position, 'size': size, 'reason': reason})
        result['ffprobe_exit'] = proc.wait()
        errors.seek(0)
        details = errors.read().decode(errors='replace').splitlines()
        result['ffprobe_error_lines'] = len(details)
        result['ffprobe_errors_tail'] = details[-12:]
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--ffprobe', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('files', nargs='+', type=Path)
    args = parser.parse_args()
    results = []
    for path in args.files:
        result = audit(path, args.ffprobe)
        results.append(result)
        args.output.write_text(json.dumps(results, indent=2), encoding='utf-8')
        print(path.name, 'packets=', result['packets'], 'invalid NAL=', len(result['invalid_nal']),
              'gaps=', len(result['gaps']), 'long samples=', len(result['long_samples']), flush=True)
