import os
import shutil
import subprocess
import tempfile
from collections import Counter, deque
from concurrent.futures import Future
from dataclasses import dataclass
from hashlib import sha256
from math import ceil, isfinite
from pathlib import Path
from queue import Empty, Queue, SimpleQueue
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit

import requests
from urllib3.exceptions import HTTPError as ResponseReadError

from parameters import CONTAINER, FFMPEG_PATH, SEGMENT_TIME
from streamonitor.downloaders.hls import _invalid_fmp4_fragment_reason, _iter_mp4_boxes
from streamonitor.downloaders.dreamcam_mp4 import inspect_init, inspect_fragment
from streamonitor.enums import Status


POLL_INTERVAL = 0.75
VIDEO_TIMEOUT = 15
MAX_PENDING = 12
RECENT_SEGMENTS = 64
FRAGMENT_TIMEOUT = 8
FRAGMENT_SOCKET_TIMEOUT = 3
FRAGMENT_ATTEMPTS = 3


@dataclass(frozen=True)
class _Fragment:
    sequence: int
    url: str
    path: Path
    init: Path
    duration: float
    discontinuity: bool
    tracks: dict = None
    timeline: float = 0


def _interval(start, duration):
    return f'{start:.3f}..{start + duration:.3f}s' if isfinite(start) else 'unknown'


@dataclass(frozen=True)
class _Resource:
    content: bytes
    url: str

    @property
    def text(self):
        return self.content.decode('utf-8-sig')


def _complete_mp4(data, *required):
    boxes = list(_iter_mp4_boxes(data))
    return sum(size for _, _, _, size in boxes) == len(data) and set(required) <= {box[0] for box in boxes}


def _ffmpeg(directory, args, input_data=None, timeout=None):
    executable = shutil.which(FFMPEG_PATH) or FFMPEG_PATH
    if os.path.dirname(executable):
        executable = os.path.abspath(executable)
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    result = subprocess.run([executable, '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror', '-n', *args],
                            cwd=directory, input=input_data, stdin=subprocess.DEVNULL if input_data is None else None,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=timeout,
                            creationflags=flags, start_new_session=os.name != 'nt')
    if result.stderr.strip():
        raise subprocess.CalledProcessError(1, result.args, stderr=result.stderr)


def _assemble(directory, fragments, filename, timings):
    groups = []
    for fragment in fragments:
        if not groups or fragment.discontinuity or fragment.init != groups[-1][-1].init:
            groups.append([])
        groups[-1].append(fragment)

    inputs = []
    for index, group in enumerate(groups):
        playlist = directory / f'part-{index}.m3u8'
        target = max(1, ceil(max(fragment.duration for fragment in group)))
        lines = ['#EXTM3U', '#EXT-X-VERSION:7', f'#EXT-X-TARGETDURATION:{target}',
                 '#EXT-X-PLAYLIST-TYPE:VOD', f'#EXT-X-MAP:URI="{group[0].init.name}"']
        for fragment in group:
            lines.extend((f'#EXTINF:{fragment.duration},', fragment.path.name))
        playlist.write_text('\n'.join([*lines, '#EXT-X-ENDLIST']) + '\n', encoding='ascii')
        # copyts also disables FFmpeg's automatic HLS discontinuity healing.
        # The actual tfdt/PTS intervals must survive even when EXTINF disagrees.
        inputs.append(['-copyts', '-start_at_zero', '-protocol_whitelist', 'file',
                       '-allowed_extensions', 'mp4,m4s', '-i', playlist.name])

    if len(inputs) == 1:
        command = inputs[0]
    else:
        parts = []
        signature = None
        for index, source in enumerate(inputs):
            group = groups[index]
            current_signature = sorted((t.kind, t.timescale, t.config, t.shift) for t in group[0].tracks.values())
            if signature is not None and signature != current_signature:
                raise ValueError('DreamCam codec configuration changed; retained separate playlists for review')
            signature = current_signature
            part = f'part-{index}.mp4'
            _ffmpeg(directory, [*source, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', part])
            parts.append(f"file '{part}'")
            if index + 1 < len(groups):
                first = min(t.start for t in timings[group[0].sequence].values())
                following = groups[index + 1][0]
                next_timing = timings[following.sequence]
                last_timing = timings[group[-1].sequence]
                for track_id, timing in next_timing.items():
                    prior = last_timing.get(track_id)
                    if prior is None or timing.decode_start < prior.decode_end - 0.001:
                        raise ValueError('DreamCam source clock reset; retained periods rather than guessing elapsed time')
                next_start = min(t.start for t in next_timing.values())
                # A/V tracks need not end together. This is the difference
                # between common origins, not the maximum duration of a part.
                parts.append(f'duration {next_start - first:.9f}')
        (directory / 'parts.ffconcat').write_text('ffconcat version 1.0\n' + '\n'.join(parts) + '\n', encoding='ascii')
        command = ['-protocol_whitelist', 'file', '-f', 'concat', '-safe', '1', '-i', 'parts.ffconcat']

    command.extend(['-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy'])
    destination = Path(filename).absolute()
    output = 'assembled.' + CONTAINER
    if SEGMENT_TIME is not None:
        command.extend(['-f', 'segment', '-reset_timestamps', '1', '-segment_time', str(SEGMENT_TIME)])
        output = f'assembled_%03d.{CONTAINER}'
    _ffmpeg(directory, [*command, output])
    outputs = sorted(directory.glob('assembled*.' + CONTAINER))
    if not outputs or any(not path.stat().st_size for path in outputs):
        raise ValueError('DreamCam assembly produced no media')
    destinations = [(path, destination if SEGMENT_TIME is None else
                     destination.with_name(destination.stem + path.stem[len('assembled'):] + '.' + CONTAINER))
                    for path in outputs]
    if any(target.exists() for _, target in destinations):
        raise FileExistsError('DreamCam output already exists')
    for path, target in destinations:
        path.rename(target)


def getVideoDreamCam(self, url, filename):
    stop = Event()
    self.stopDownload = stop.set
    directory = None
    saved = False
    recorded = []
    pending = deque()
    jobs = Queue()
    progress = SimpleQueue()
    workers = []
    last_progress = monotonic()
    init_url = None
    init_path = None
    init_number = 0
    playlist_id = urlsplit(url).path
    prior_playlist, prior_fingerprints = getattr(self, '_dreamcam_saved_fragments', (None, ()))
    saved_fingerprints = deque(prior_fingerprints if prior_playlist == playlist_id else (), maxlen=RECENT_SEGMENTS)
    already_saved = set(saved_fingerprints)
    recorded_fingerprints = deque(maxlen=RECENT_SEGMENTS)
    duplicates = 0
    next_sequence = None
    timeline = 0
    tracks = None
    outcomes = Counter()
    timings = {}
    needs_keyframe = True
    previous = None

    def stopping():
        return stop.is_set() or not self.running or self.quitting

    def fetch(session, target):
        return _Resource(*read_resource(session, target, monotonic() + FRAGMENT_TIMEOUT))

    def read_resource(session, url, deadline):
        timeout = min(FRAGMENT_SOCKET_TIMEOUT, max(0.01, deadline - monotonic()))
        with session.get(url, headers=self.headers, cookies=self.cookies, stream=True,
                         timeout=timeout) as response:
            response.raise_for_status()
            read1 = getattr(response.raw, 'read1', None)
            # Read available bytes so a slow response cannot keep filling a large chunk indefinitely.
            chunks = (iter(lambda: read1(65536, decode_content=True), b'')
                      if read1 else response.iter_content(chunk_size=8192))
            data = bytearray()
            for chunk in chunks:
                if monotonic() >= deadline:
                    raise requests.Timeout('DreamCam fragment download deadline reached')
                data.extend(chunk)
            if monotonic() >= deadline:
                raise requests.Timeout('DreamCam fragment download deadline reached')
            return bytes(data), response.url

    def load_init(session, target):
        deadline = monotonic() + FRAGMENT_TIMEOUT
        reason = 'initialization deadline reached'
        for attempt in range(FRAGMENT_ATTEMPTS):
            if monotonic() >= deadline:
                break
            try:
                data, _ = read_resource(session, target, deadline)
                if not _complete_mp4(data, b'moov'):
                    raise ValueError('incomplete initialization segment')
                result = inspect_init(data)
                if attempt:
                    self.logger.info('DreamCam initialization recovered on attempt %s (%s)', attempt + 1, reason)
                return data, result
            except requests.HTTPError as error:
                if error.response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise
                reason = f'HTTP {error.response.status_code}'
            except (requests.RequestException, ResponseReadError, ValueError) as error:
                reason = str(error)
        raise ValueError('DreamCam initialization unavailable: ' + reason)

    def download(session, fragment):
        deadline = monotonic() + FRAGMENT_TIMEOUT
        reason = 'download deadline reached'
        attempts = 0
        for attempt in range(FRAGMENT_ATTEMPTS):
            if monotonic() >= deadline:
                break
            if attempt:
                sleep(min(0.15 * attempt, max(0, deadline - monotonic())))
                if monotonic() >= deadline:
                    break
            attempts += 1
            try:
                data, _ = read_resource(session, fragment.url, deadline)
            except requests.HTTPError as error:
                status = error.response.status_code
                reason = f'HTTP {status}'
                if status not in (408, 429, 500, 502, 503, 504):
                    break
            except (requests.RequestException, ResponseReadError) as error:
                reason = type(error).__name__
            else:
                try:
                    if not _complete_mp4(data, b'moof', b'mdat'):
                        raise ValueError('incomplete moof/mdat')
                    invalid = _invalid_fmp4_fragment_reason(data)
                    if invalid:
                        raise ValueError(invalid)
                    timing = inspect_fragment(data, fragment.tracks)
                    if any(track.kind == 'audio' for track in fragment.tracks.values()):
                        # Raw AAC has no independent length prefix like AVC.
                        # Decode only audio: bounded, inexpensive, and catches
                        # damaged payloads whose MP4 sample sizes are intact.
                        try:
                            _ffmpeg(directory, ['-nofind_stream_info', '-err_detect', 'explode', '-threads', '1', '-i', 'pipe:0',
                                                '-map', '0:a:0', '-vn', '-f', 'null', '-'],
                                    input_data=fragment.init.read_bytes() + data,
                                    timeout=max(0.01, deadline - monotonic()))
                        except subprocess.CalledProcessError:
                            raise ValueError('AAC decode validation failed') from None
                        except subprocess.TimeoutExpired:
                            raise ValueError('AAC validation deadline reached') from None
                        except OSError as error:
                            raise ValueError(f'AAC validation unavailable ({type(error).__name__})') from None
                except ValueError as error:
                    reason = str(error)
                    # Retain one defective copy, never overwrite a recovered valid copy.
                    bad = fragment.path.with_suffix('.bad')
                    if not bad.exists():
                        bad.write_bytes(data)
                        bad.with_suffix('.init.mp4').write_bytes(fragment.init.read_bytes())
                else:
                    fingerprint = sha256(fragment.init.read_bytes() + data).digest()
                    fragment.path.write_bytes(data)
                    completed = monotonic()
                    if fingerprint not in already_saved:
                        progress.put(completed)
                    if attempts > 1:
                        self.logger.info('DreamCam sequence %s recovered on attempt %s, playlist interval %s (%s)',
                                         fragment.sequence, attempts, _interval(fragment.timeline, fragment.duration), reason)
                    return completed, fingerprint, timing, attempts, reason if attempts > 1 else None
        self.logger.warning('DreamCam sequence %s unavailable, playlist interval %s, attempts=%s (%s)',
                            fragment.sequence, _interval(fragment.timeline, fragment.duration), attempts, reason)
        return None, None, None, attempts, reason

    def worker():
        with requests.Session() as session:
            while (job := jobs.get()) is not None:
                result, fragment = job
                if not result.set_running_or_notify_cancel():
                    continue
                try:
                    result.set_result(download(session, fragment))
                except Exception as error:
                    result.set_exception(error)

    def collect():
        nonlocal duplicates, last_progress, needs_keyframe, previous
        while True:
            try:
                last_progress = max(last_progress, progress.get_nowait())
            except Empty:
                break
        while pending and pending[0][0].done():
            future, fragment = pending.popleft()
            try:
                result = None if future.cancelled() else future.result()
            except Exception as error:
                self.logger.error('DreamCam sequence %s failed (%s: %s)', fragment.sequence, type(error).__name__, error)
                result = None
            if result is None or result[0] is None:
                outcomes['omitted'] += 1
                needs_keyframe = True
                continue
            completed, fingerprint, timing, attempts, reason = result
            if fingerprint in already_saved:
                duplicates += 1
                continue
            same_epoch = previous is not None and fragment.init == previous.init and not fragment.discontinuity
            if previous is None or not same_epoch or fragment.sequence != previous.sequence + 1:
                needs_keyframe = True
            prior_timing = timings.get(previous.sequence, {}) if same_epoch else {}
            overlap = False
            for track_id, current in timing.items():
                prior = prior_timing.get(track_id)
                if prior and current.kind == 'video':
                    delta = (current.moof_sequences[0] - prior.moof_sequences[-1]) % (1 << 32)
                    if delta != 1:
                        self.logger.warning('DreamCam sequence %s source moof counter %s -> %s, attempts=%s',
                                            fragment.sequence, prior.moof_sequences[-1], current.moof_sequences[0], attempts)
                if prior and current.decode_start < prior.decode_end - 0.001:
                    overlap = True
                gaps = list(current.gaps)
                if prior and current.start - prior.end > (0.1 if current.kind == 'audio' else 1):
                    gaps.insert(0, (prior.end, current.start))
                if gaps:
                    self.logger.warning('DreamCam sequence %s %s gaps=%s, interval %.3f..%.3fs, max=%.3fs, attempts=%s',
                                        fragment.sequence, current.kind, len(gaps), gaps[0][0], gaps[-1][1],
                                        max(b - a for a, b in gaps), attempts)
            if overlap:
                self.logger.warning('DreamCam sequence %s has overlapping decode timestamps; awaiting IDR', fragment.sequence)
                outcomes['omitted'] += 1
                needs_keyframe = True
                continue
            if needs_keyframe and not all(t.keyframe for t in timing.values() if t.kind == 'video'):
                self.logger.warning('DreamCam sequence %s skipped until an IDR, playlist interval %s',
                                    fragment.sequence, _interval(fragment.timeline, fragment.duration))
                outcomes['omitted'] += 1
                continue
            needs_keyframe = False
            recorded.append(fragment)
            timings[fragment.sequence] = timing
            previous = fragment
            already_saved.add(fingerprint)
            outcomes['recovered'] += attempts > 1
            recorded_fingerprints.append(fingerprint)
            last_progress = max(last_progress, completed)

    try:
        if stopping():
            return True
        directory = Path(tempfile.mkdtemp(prefix='.dreamcam-', dir=Path(filename).parent))
        try:
            for _ in range(2):
                thread = Thread(target=worker, name='dreamcam-hls')
                thread.start()
                workers.append(thread)

            with requests.Session() as session:
                while not stopping():
                    collect()
                    if monotonic() - last_progress >= VIDEO_TIMEOUT:
                        self.logger.warning('DreamCam HLS supplied no new complete segments for %s seconds (%s already saved)',
                                            VIDEO_TIMEOUT, duplicates)
                        break
                    reading_playlist = True
                    try:
                        response = fetch(session, url)
                        reading_playlist = False
                        playlist = self._load_m3u8(response.text)
                        if not response.text.lstrip('\ufeff').startswith('#EXTM3U') or playlist.is_variant:
                            raise ValueError('Expected a DreamCam HLS media playlist')
                        segments = [segment for segment in playlist.segments if segment.uri]
                        if segments:
                            if next_sequence is not None and segments[-1].media_sequence < next_sequence - 1:
                                self.logger.warning('DreamCam media sequence reset; finishing the current capture')
                                break
                            if next_sequence is None:
                                start = segments if playlist.is_endlist else segments[-2:]
                                next_sequence = start[0].media_sequence

                        for segment in segments:
                            if stopping() or len(pending) >= MAX_PENDING:
                                break
                            if segment.media_sequence < next_sequence:
                                continue
                            if segment.media_sequence > next_sequence:
                                self.logger.warning('DreamCam sequences %s..%s left the playlist before download; interval unknown',
                                                    next_sequence, segment.media_sequence - 1)
                                outcomes['omitted'] += segment.media_sequence - next_sequence
                                timeline = float('nan')
                            if segment.gap_tag:
                                self.logger.warning('DreamCam sequence %s advertised GAP, playlist interval %s, attempts=0',
                                                    segment.media_sequence, _interval(timeline, segment.duration))
                                outcomes['omitted'] += 1
                                next_sequence = segment.media_sequence + 1
                                timeline += segment.duration
                                continue
                            init = segment.init_section
                            if (not init or init.byterange or segment.byterange
                                    or (segment.key and segment.key.method != 'NONE')):
                                raise ValueError('Expected unencrypted DreamCam fMP4 segments')
                            segment_init = urljoin(response.url, init.uri)
                            if segment_init != init_url or segment.discontinuity:
                                data, tracks = load_init(session, segment_init)
                                init_number += 1
                                init_path = directory / f'init-{init_number}.mp4'
                                init_path.write_bytes(data)
                                init_url = segment_init
                            sequence = segment.media_sequence
                            fragment = _Fragment(sequence, urljoin(response.url, segment.uri),
                                                 directory / f'segment-{sequence}.m4s', init_path,
                                                 segment.duration, segment.discontinuity, tracks, timeline)
                            result = Future()
                            pending.append((result, fragment))
                            jobs.put((result, fragment))
                            next_sequence = sequence + 1
                            timeline += segment.duration
                        if playlist.is_endlist and (not segments or next_sequence > segments[-1].media_sequence):
                            break
                    except requests.HTTPError as error:
                        status = error.response.status_code
                        if reading_playlist and status in (403, 404, 410, 429):
                            if status == 429:
                                self.sc = Status.RATELIMIT
                                self.ratelimit = True
                            self.logger.info('DreamCam playlist returned HTTP %s', status)
                            break
                    except (requests.RequestException, ResponseReadError) as error:
                        self.logger.debug('DreamCam HLS request failed (%s)', type(error).__name__)
                    stop.wait(POLL_INTERVAL)
        except (OSError, ValueError, KeyError) as error:
            self.logger.warning('DreamCam capture ended (%s: %s)', type(error).__name__, error)
        finally:
            # Each queued download gets its own bounded deadline. Do not discard
            # valid work merely because stop was requested during another job.
            if pending:
                self.logger.info('DreamCam finishing %s pending fragment(s) before assembly', len(pending))
            for thread in workers:
                jobs.put(None)
            for thread in workers:
                thread.join()
            collect()

        self.logger.info('DreamCam capture: accepted=%s, duplicates=%s, omitted=%s, recovered=%s', len(recorded), duplicates,
                         outcomes['omitted'], outcomes['recovered'])

        if not recorded:
            if not stopping() and self.sc == Status.PUBLIC:
                self.defer_download_attempt(2)
            return stopping() and not outcomes['omitted']
        _assemble(directory, recorded, filename, timings)
        saved_fingerprints.extend(recorded_fingerprints)
        self._dreamcam_saved_fragments = (playlist_id, saved_fingerprints)
        saved = True
        return True
    except subprocess.CalledProcessError as error:
        self.logger.error('DreamCam MP4 assembly failed: %s', error.stderr.decode(errors='replace').strip())
    except (OSError, ValueError) as error:
        self.logger.error('DreamCam HLS capture failed (%s: %s)', type(error).__name__, error)
    finally:
        self.stopDownload = None
        if directory is not None:
            try:
                bad_files = set(directory.glob('*.bad'))
                if saved and bad_files:
                    # A successful remux needs no second copy of the entire
                    # recording. Keep only defective/recovered pairs and init.
                    keep = bad_files | {p.with_suffix('.m4s') for p in bad_files} | {
                        p.with_suffix('.init.mp4') for p in bad_files}
                    for path in directory.iterdir():
                        if path not in keep:
                            path.unlink()
                    self.logger.warning('DreamCam kept defective/recovered fragment evidence in %s', directory)
                elif saved or (not any(directory.glob('*.m4s')) and not bad_files):
                    shutil.rmtree(directory)
                else:
                    self.logger.warning('DreamCam kept downloaded fragments in %s', directory)
            except OSError:
                self.logger.warning('Could not clean DreamCam capture directory %s', directory)
    return False
