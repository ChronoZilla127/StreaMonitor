"""Strict, read-only inspection of DreamCam's AVC/AAC fMP4 fragments.

Keep this separate from native HLS: a complete box is not necessarily a
complete sample, and a complete sample is not necessarily a decodable picture.
"""
from dataclasses import dataclass

from streamonitor.downloaders.hls import _iter_mp4_boxes


def _boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    boxes = list(_iter_mp4_boxes(data, start, end))
    if sum(box[3] for box in boxes) != end - start:
        raise ValueError('truncated MP4 box')
    return boxes


def _uint(data, offset, end, size=4, signed=False):
    if offset < 0 or offset + size > end:
        raise ValueError('truncated MP4 field')
    return int.from_bytes(data[offset:offset + size], 'big', signed=signed)


def _child(data, start, end, kind):
    matches = [(offset + header, offset + size) for box, offset, header, size in _boxes(data, start, end)
               if box == kind]
    if len(matches) != 1:
        raise ValueError('missing or repeated ' + kind.decode('ascii'))
    return matches[0]


@dataclass(frozen=True)
class Track:
    kind: str
    timescale: int
    duration: int
    size: int
    flags: int
    nal_size: int = 0
    config: bytes = b''
    shift: float = 0


@dataclass(frozen=True)
class Timing:
    kind: str
    start: float
    end: float
    decode_start: float
    decode_end: float
    keyframe: bool
    gaps: tuple
    moof_sequences: tuple = ()


def inspect_init(data):
    moov, moov_end = _child(data, 0, len(data), b'moov')
    mvhd, mvhd_end = _child(data, moov, moov_end, b'mvhd')
    version = _uint(data, mvhd, mvhd_end) >> 24
    if version not in (0, 1):
        raise ValueError('unsupported mvhd version')
    movie_scale = _uint(data, mvhd + (20 if version else 12), mvhd_end)
    if not movie_scale:
        raise ValueError('invalid movie timescale')
    mvex, mvex_end = _child(data, moov, moov_end, b'mvex')
    defaults = {}
    for kind, offset, header, size in _boxes(data, mvex, mvex_end):
        if kind == b'trex':
            p, end = offset + header, offset + size
            values = [_uint(data, p + n, end) for n in (4, 8, 12, 16, 20)]
            if values[1] != 1:
                raise ValueError('unsupported sample description index')
            defaults[values[0]] = values[2:]
    tracks = {}
    for kind, offset, header, size in _boxes(data, moov, moov_end):
        if kind != b'trak':
            continue
        start, end = offset + header, offset + size
        tkhd, tkhd_end = _child(data, start, end, b'tkhd')
        version = _uint(data, tkhd, tkhd_end) >> 24
        if version not in (0, 1):
            raise ValueError('unsupported tkhd version')
        track_id = _uint(data, tkhd + (20 if version else 12), tkhd_end)
        mdia, mdia_end = _child(data, start, end, b'mdia')
        mdhd, mdhd_end = _child(data, mdia, mdia_end, b'mdhd')
        version = _uint(data, mdhd, mdhd_end) >> 24
        if version not in (0, 1):
            raise ValueError('unsupported mdhd version')
        timescale = _uint(data, mdhd + (20 if version else 12), mdhd_end)
        hdlr, hdlr_end = _child(data, mdia, mdia_end, b'hdlr')
        handler = data[hdlr + 8:hdlr + 12]
        if hdlr + 12 > hdlr_end or handler not in (b'vide', b'soun') or not timescale:
            raise ValueError('unsupported DreamCam track')
        minf, minf_end = _child(data, mdia, mdia_end, b'minf')
        stbl, stbl_end = _child(data, minf, minf_end, b'stbl')
        stsd, stsd_end = _child(data, stbl, stbl_end, b'stsd')
        if _uint(data, stsd + 4, stsd_end) != 1:
            raise ValueError('unsupported sample descriptions')
        entries = _boxes(data, stsd + 8, stsd_end)
        if len(entries) != 1:
            raise ValueError('invalid sample description')
        codec, entry, entry_header, entry_size = entries[0]
        nal_size, config = 0, data[entry:entry + entry_size]
        if handler == b'vide':
            if codec not in (b'avc1', b'avc3'):
                raise ValueError('unsupported DreamCam video codec')
            avcc, avcc_end = _child(data, entry + entry_header + 78, entry + entry_size, b'avcC')
            if avcc + 7 > avcc_end or data[avcc] != 1:
                raise ValueError('invalid AVC configuration')
            nal_size = (data[avcc + 4] & 3) + 1
        elif codec != b'mp4a':
            raise ValueError('unsupported DreamCam audio codec')
        if track_id not in defaults or track_id in tracks:
            raise ValueError('missing defaults or repeated track')
        shift = 0
        for box, child, child_header, child_size in _boxes(data, start, end):
            if box != b'edts':
                continue
            elst, elst_end = _child(data, child + child_header, child + child_size, b'elst')
            version = _uint(data, elst, elst_end) >> 24
            if version not in (0, 1):
                raise ValueError('unsupported edit list version')
            count = _uint(data, elst + 4, elst_end)
            cursor, empty, media = elst + 8, 0, None
            width = 8 if version else 4
            for _ in range(count):
                duration = _uint(data, cursor, elst_end, width)
                media_time = _uint(data, cursor + width, elst_end, width, signed=True)
                rate = _uint(data, cursor + 2 * width, elst_end)
                cursor += 2 * width + 4
                if rate != 0x10000 or media is not None:
                    raise ValueError('unsupported DreamCam edit list')
                if media_time == -1:
                    empty += duration
                elif media_time >= 0:
                    media = media_time
                else:
                    raise ValueError('invalid media edit time')
            if cursor != elst_end or media is None:
                raise ValueError('invalid edit list')
            shift = empty / movie_scale - media / timescale
        tracks[track_id] = Track('video' if handler == b'vide' else 'audio', timescale,
                                 *defaults[track_id], nal_size, config, shift)
    if sum(track.kind == 'video' for track in tracks.values()) != 1:
        raise ValueError('expected one DreamCam video track')
    return tracks


def _avc_sample(data, start, end, length_size):
    picture, idr = False, False
    while start < end:
        size = _uint(data, start, end, length_size)
        start += length_size
        if not size or start + size > end:
            raise ValueError('invalid NAL unit size')
        header = data[start]
        kind = header & 31
        if header & 128 or kind == 0 or kind >= 24:
            raise ValueError('invalid AVC NAL header')
        picture |= kind in (1, 2, 3, 4, 5)
        idr |= kind == 5
        start += size
    if not picture:
        raise ValueError('missing picture in AVC sample')
    return idr


def inspect_fragment(data, tracks):
    boxes = _boxes(data)
    mdats = [(offset + header, offset + size) for kind, offset, header, size in boxes if kind == b'mdat']
    samples = {track_id: [] for track_id in tracks}
    occupied = []
    sequences = []
    for kind, moof, header, size in boxes:
        if kind != b'moof':
            continue
        mfhd, mfhd_end = _child(data, moof + header, moof + size, b'mfhd')
        if _uint(data, mfhd, mfhd_end) != 0:
            raise ValueError('invalid mfhd version/flags')
        sequence = _uint(data, mfhd + 4, mfhd_end)
        if sequences and (sequence - sequences[-1]) % (1 << 32) != 1:
            raise ValueError('non-consecutive moof sequence inside fragment')
        sequences.append(sequence)
        implicit_base = moof
        for kind, offset, header, size in _boxes(data, moof + header, moof + size):
            if kind != b'traf':
                continue
            traf, traf_end = offset + header, offset + size
            tfhd, tfhd_end = _child(data, traf, traf_end, b'tfhd')
            version_flags = _uint(data, tfhd, tfhd_end)
            flags = version_flags & 0xffffff
            if version_flags >> 24 or flags & ~0x02003b:
                raise ValueError('unsupported tfhd fields')
            track_id = _uint(data, tfhd + 4, tfhd_end)
            if track_id not in tracks:
                raise ValueError('unknown fragment track')
            track = tracks[track_id]
            cursor = tfhd + 8
            base = moof if flags & 0x020000 else implicit_base
            if flags & 1:
                base = _uint(data, cursor, tfhd_end, 8)
                cursor += 8
            if flags & 2:
                if _uint(data, cursor, tfhd_end) != 1:
                    raise ValueError('unsupported sample description index')
                cursor += 4
            defaults = [track.duration, track.size, track.flags]
            for index, flag in enumerate((8, 16, 32)):
                if flags & flag:
                    defaults[index] = _uint(data, cursor, tfhd_end)
                    cursor += 4
            if cursor != tfhd_end:
                raise ValueError('invalid tfhd fields')
            tfdt, tfdt_end = _child(data, traf, traf_end, b'tfdt')
            version = _uint(data, tfdt, tfdt_end) >> 24
            if version not in (0, 1):
                raise ValueError('unsupported tfdt version')
            timestamp = _uint(data, tfdt + 4, tfdt_end, 8 if version else 4)
            position = base
            for kind, offset, header, size in _boxes(data, traf, traf_end):
                if kind != b'trun':
                    continue
                p, end = offset + header, offset + size
                version_flags = _uint(data, p, end)
                flags, version = version_flags & 0xffffff, version_flags >> 24
                if version not in (0, 1) or flags & ~0x000f05 or flags & 4 and flags & 0x400:
                    raise ValueError('unsupported trun fields')
                count = _uint(data, p + 4, end)
                cursor = p + 8
                if flags & 1:
                    position = base + _uint(data, cursor, end, signed=True)
                    cursor += 4
                first_flags = defaults[2]
                if flags & 4:
                    first_flags = _uint(data, cursor, end)
                    cursor += 4
                # Also bounds work for a malicious count with all defaults.
                # A run may contain no samples for this track in one moof.
                # Reject zero-sized samples, not a legitimate empty run; the
                # entire fragment must still contain samples for every track.
                if count > len(data):
                    raise ValueError('invalid sample count')
                for index in range(count):
                    values = [*defaults, 0]
                    values[2] = first_flags if index == 0 else defaults[2]
                    for field, flag in enumerate((0x100, 0x200, 0x400, 0x800)):
                        if flags & flag:
                            values[field] = _uint(data, cursor, end, signed=field == 3 and version == 1)
                            cursor += 4
                    duration, sample_size, sample_flags, cto = values
                    sample_end = position + sample_size
                    if not duration or not sample_size or not any(a <= position < sample_end <= b for a, b in mdats):
                        raise ValueError('empty sample or sample outside mdat')
                    keyframe = False
                    if track.kind == 'video':
                        keyframe = _avc_sample(data, position, sample_end, track.nal_size)
                        if keyframe and sample_flags & 0x10000:
                            raise ValueError('IDR marked as non-sync sample')
                    samples[track_id].append((timestamp, duration, timestamp + cto, keyframe))
                    occupied.append((position, sample_end))
                    timestamp += duration
                    position = sample_end
                if cursor != end:
                    raise ValueError('invalid trun fields')
            implicit_base = position
    occupied.sort()
    if any(right[0] < left[1] for left, right in zip(occupied, occupied[1:])):
        raise ValueError('overlapping sample offsets')
    result = {}
    for track_id, items in samples.items():
        if not items:
            raise ValueError('missing fragment track samples')
        track = tracks[track_id]
        gaps = []
        for left, right in zip(items, items[1:]):
            delta = right[0] - left[0] - left[1]
            if delta < 0:
                raise ValueError('overlapping decode timestamps')
            if delta / track.timescale > 0.1:
                gaps.append(((left[0] + left[1]) / track.timescale, right[0] / track.timescale))
        # PTS cadence catches a long video sample too; DTS remains authoritative
        # for dependencies and overlapping fragments (B frames can reorder PTS).
        presentation = sorted((pts, duration) for _, duration, pts, _ in items)
        for index, (pts, duration) in enumerate(presentation):
            next_pts = presentation[index + 1][0] if index + 1 < len(presentation) else pts + duration
            threshold = 1 if track.kind == 'video' else 0.1
            if (next_pts - pts) / track.timescale > threshold:
                gaps.append((pts / track.timescale, next_pts / track.timescale))
        scale = track.timescale
        result[track_id] = Timing(track.kind, min(i[2] for i in items) / scale + track.shift,
                                  max(i[2] + i[1] for i in items) / scale + track.shift,
                                  items[0][0] / scale, (items[-1][0] + items[-1][1]) / scale,
                                  items[0][3], tuple(sorted(set((a + track.shift, b + track.shift) for a, b in gaps))),
                                  tuple(sequences))
    return result
