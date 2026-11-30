import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import m3u8

from streamonitor.downloaders import dreamcam_hls as dc
from streamonitor.downloaders.dreamcam_mp4 import Track, inspect_init, inspect_fragment, _avc_sample
from streamonitor.downloaders.hls import _invalid_fmp4_fragment_reason, _iter_mp4_boxes
from streamonitor.enums import Status
from streamonitor.clean_exit import CleanExit
from streamonitor.sites.dreamcam import DreamCam


FFMPEG = os.environ.get('DREAMCAM_TEST_FFMPEG', shutil.which('ffmpeg'))
FFPROBE = os.environ.get('DREAMCAM_TEST_FFPROBE', shutil.which('ffprobe'))


@dataclass(frozen=True)
class _SlowResponse:
    data: bytes
    delay: float
    chunks: int = 12


@dataclass(frozen=True)
class _TruncatedResponse:
    data: bytes


def box(kind, payload):
    return (len(payload) + 8).to_bytes(4, 'big') + kind + payload


class MP4StructureTests(unittest.TestCase):
    track = Track('video', 1000, 40, 6, 0, 4)
    sample = b'\x00\x00\x00\x02\x65\x80'

    def fragment(self, count=1, timestamp=0, sequence=1, before=False, overlap=False):
        mfhd = box(b'mfhd', b'\0' * 4 + sequence.to_bytes(4, 'big'))
        tfhd = box(b'tfhd', (0x020000).to_bytes(4, 'big') + (1).to_bytes(4, 'big'))
        tfdt = box(b'tfdt', b'\1\0\0\0' + timestamp.to_bytes(8, 'big'))
        def moof(offset):
            trun = box(b'trun', (1).to_bytes(4, 'big') + count.to_bytes(4, 'big') + offset.to_bytes(4, 'big', signed=True))
            return box(b'moof', mfhd + box(b'traf', tfhd + tfdt + trun * (2 if overlap else 1)))
        mdat = box(b'mdat', self.sample)
        offset = 8 - len(mdat) if before else len(moof(0)) + 8
        return mdat + moof(offset) if before else moof(offset) + mdat

    def test_default_sample_fields_and_signed_offsets(self):
        for before in (False, True):
            timing = inspect_fragment(self.fragment(before=before), {1: self.track})[1]
            self.assertTrue(timing.keyframe)
            self.assertEqual(timing.decode_end, 0.04)
        with self.assertRaisesRegex(ValueError, 'empty sample'):
            inspect_fragment(self.fragment(), {1: Track('video', 1000, 40, 0, 0, 4)})

    def test_sample_count_and_overlapping_offsets_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'outside mdat'):
            inspect_fragment(self.fragment(count=2), {1: self.track})
        with self.assertRaisesRegex(ValueError, 'overlapping sample offsets'):
            inspect_fragment(self.fragment(overlap=True), {1: self.track})

    def test_tfdt_regression_and_moof_counter_wrap(self):
        data = self.fragment(sequence=0xffffffff) + self.fragment(timestamp=40, sequence=0)
        timing = inspect_fragment(data, {1: self.track})[1]
        self.assertEqual(timing.decode_end, 0.08)
        self.assertEqual(timing.moof_sequences, (0xffffffff, 0))
        with self.assertRaisesRegex(ValueError, 'overlapping decode timestamps'):
            inspect_fragment(self.fragment(sequence=1) + self.fragment(sequence=2), {1: self.track})
        with self.assertRaisesRegex(ValueError, 'moof sequence'):
            inspect_fragment(self.fragment(sequence=1) + self.fragment(timestamp=40, sequence=3), {1: self.track})

    def test_empty_audio_run_between_nonempty_movie_fragments_is_valid(self):
        def movie(sequence, video_time, audio_count):
            mfhd = box(b'mfhd', b'\0' * 4 + sequence.to_bytes(4, 'big'))
            def traf(track_id, timestamp, count, offset):
                tfhd = box(b'tfhd', (0x020000).to_bytes(4, 'big') + track_id.to_bytes(4, 'big'))
                tfdt = box(b'tfdt', b'\1\0\0\0' + timestamp.to_bytes(8, 'big'))
                trun = box(b'trun', (1).to_bytes(4, 'big') + count.to_bytes(4, 'big') + offset.to_bytes(4, 'big'))
                return box(b'traf', tfhd + tfdt + trun)
            def moof(video_offset, audio_offset):
                return box(b'moof', mfhd + traf(1, video_time, 1, video_offset) + traf(2, 0, audio_count, audio_offset))
            start = len(moof(0, 0)) + 8
            return moof(start, start + len(self.sample)) + box(b'mdat', self.sample + b'aac' * audio_count)
        tracks = {1: self.track, 2: Track('audio', 1000, 40, 3, 0)}
        timing = inspect_fragment(movie(1, 0, 0) + movie(2, 40, 1), tracks)
        self.assertEqual(timing[1].decode_end, 0.08)
        self.assertEqual(timing[2].decode_end, 0.04)
        with self.assertRaisesRegex(ValueError, 'missing fragment track samples'):
            inspect_fragment(self.fragment(count=0), {1: self.track})


class DreamCamStatusTests(unittest.TestCase):
    def status(self, info, stream_type='video2D'):
        bot = DreamCam.__new__(DreamCam)
        bot.username, bot._stream_type = 'test', stream_type
        bot.logger, bot.session = Mock(), Mock()
        bot.session.get.return_value = SimpleNamespace(status_code=200, json=lambda: info)
        return bot.getStatus()

    def test_public_room_without_online_2d_is_not_a_download_error(self):
        info = {'broadcastStatus': 'public', 'streams': [
            {'streamType': 'video3D', 'status': 'online', 'url': 'https://example.test/vr'},
            {'streamType': 'video2D', 'status': 'offline', 'url': None}]}
        self.assertEqual(self.status(info), Status.OFFLINE)
        self.assertEqual(self.status(info, 'video3D'), Status.PUBLIC)
        self.assertEqual(self.status({'broadcastStatus': 'public', 'streams': []}), Status.OFFLINE)

    def test_online_2d_and_private_room_statuses_are_preserved(self):
        info = {'broadcastStatus': 'public', 'streams': [
            {'streamType': 'video2D', 'status': 'online', 'url': 'https://example.test/2d'}]}
        self.assertEqual(self.status(info), Status.PUBLIC)
        info['broadcastStatus'] = 'private'
        self.assertEqual(self.status(info), Status.PRIVATE)


def walk(data, kind, start=0, end=None):
    for box, offset, header, size in _iter_mp4_boxes(data, start, end):
        if box == kind:
            yield offset + header, offset + size
        if box in (b'moof', b'traf'):
            yield from walk(data, kind, offset + header, offset + size)


def shift(data, seconds, tracks):
    data = bytearray(data)
    for (start, end), track in zip(walk(data, b'tfdt'), tracks.values()):
        width = 8 if data[start] == 1 else 4
        value = int.from_bytes(data[start + 4:start + 4 + width], 'big')
        data[start + 4:start + 4 + width] = (value + round(seconds * track.timescale)).to_bytes(width, 'big')
    return bytes(data)


@unittest.skipUnless(FFMPEG and FFPROBE, 'set DREAMCAM_TEST_FFMPEG and DREAMCAM_TEST_FFPROBE')
class DreamCamStability(unittest.TestCase):
    def observe_pending(self):
        sizes = []

        class ObservedDeque(deque):
            def append(self, item):
                super().append(item)
                if self.maxlen is None:
                    sizes.append((sum(not future.done() for future, _ in self), len(self)))

        return patch.object(dc, 'deque', ObservedDeque), sizes

    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory()
        cls.source = Path(cls.fixture.name)
        subprocess.run([FFMPEG, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=10',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '6',
                        '-c:v', 'libx264', '-g', '20', '-bf', '2', '-c:a', 'aac', '-f', 'hls', '-hls_time', '2',
                        '-hls_segment_type', 'fmp4', '-hls_flags', 'independent_segments', 'live.m3u8'],
                       cwd=cls.source, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        cls.init = (cls.source / 'init.mp4').read_bytes()
        cls.tracks = inspect_init(cls.init)
        cls.segments = [(cls.source / f'live{i}.m4s').read_bytes() for i in range(3)]

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def setUp(self):
        for name, value in (('FFMPEG_PATH', FFMPEG), ('POLL_INTERVAL', 0.01)):
            patcher = patch.object(dc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.bot = SimpleNamespace(running=True, quitting=False, headers={}, cookies={}, sc=Status.PUBLIC,
                                   logger=logging.getLogger('dreamcam-test'), _load_m3u8=m3u8.loads,
                                   defer_download_attempt=Mock())

    def tearDown(self):
        self.temp.cleanup()

    def playlist(self, names=('s0', 's1', 's2'), end=True):
        return ('#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n'
                '#EXT-X-MAP:URI="init"\n' + ''.join(f'#EXTINF:2,\n{name}\n' for name in names)
                + ('#EXT-X-ENDLIST\n' if end else '')).encode()

    def capture(self, routes, stop_on=None, slow_on=None, clean_exit=False, bot=None, directory=None):
        bot = self.bot if bot is None else bot
        directory = self.directory if directory is None else directory
        calls = {}
        entered, release = Event(), Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                calls[handler.path] = calls.get(handler.path, 0) + 1
                if handler.path == stop_on:
                    entered.set()
                    release.wait(3)
                value = routes.get(handler.path, 404)
                if callable(value):
                    value = value(calls[handler.path])
                if isinstance(value, list):
                    value = value[min(calls[handler.path] - 1, len(value) - 1)]
                if isinstance(value, int):
                    handler.send_error(value)
                    return
                slow_response = value if isinstance(value, _SlowResponse) else None
                truncated_response = value if isinstance(value, _TruncatedResponse) else None
                if slow_response or truncated_response:
                    value = value.data
                handler.send_response(200)
                handler.send_header('Content-Length', str(len(value)))
                handler.end_headers()
                if truncated_response:
                    handler.wfile.write(value[:len(value) // 2])
                    handler.wfile.flush()
                    return
                elif slow_response:
                    chunk = max(1, len(value) // slow_response.chunks)
                    try:
                        for start in range(0, len(value), chunk):
                            handler.wfile.write(value[start:start + chunk])
                            handler.wfile.flush()
                            time.sleep(slow_response.delay)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        # A bounded client deliberately disconnects slow attempts.
                        pass
                elif handler.path == slow_on:
                    entered.set()
                    chunk = max(1, len(value) // 12)
                    for start in range(0, len(value), chunk):
                        handler.wfile.write(value[start:start + chunk])
                        handler.wfile.flush()
                        time.sleep(0.45)
                else:
                    handler.wfile.write(value)
            def log_message(handler, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever)
        thread.start()
        result = []
        try:
            job = Thread(target=lambda: result.append(dc.getVideoDreamCam(
                bot, f'http://127.0.0.1:{server.server_port}/live', str(directory / 'out.mp4'))))
            job.start()
            if stop_on or slow_on:
                self.assertTrue(entered.wait(3))
                def stop(*args):
                    bot.quitting = True
                    bot.running = False
                    bot.stopDownload()
                release.set()
                if clean_exit:
                    cleaner = CleanExit.__new__(CleanExit)
                    cleaner.streamers = [SimpleNamespace(stop=stop, is_alive=job.is_alive)]
                    cleaner.dummy_thread = SimpleNamespace(stop=lambda: None)
                    cleaner.clean_exit()
                    self.assertFalse(job.is_alive())
                else:
                    stop()
            job.join(20)
            self.assertFalse(job.is_alive(), 'capture/shutdown did not finish')
        finally:
            release.set()
            bot.quitting = True
            if getattr(bot, 'stopDownload', None):
                bot.stopDownload()
            if 'job' in locals():
                job.join(20)
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(len(result), 1)
        return result[0], calls

    def routes(self):
        return {'/live': self.playlist(), '/init': self.init,
                **{f'/s{i}': data for i, data in enumerate(self.segments)}}

    def long_routes(self):
        source = self.directory / 'long-source'
        source.mkdir()
        subprocess.run([FFMPEG, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=10',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '16',
                        '-c:v', 'libx264', '-g', '20', '-bf', '2', '-c:a', 'aac', '-f', 'hls', '-hls_time', '2',
                        '-hls_segment_type', 'fmp4', '-hls_flags', 'independent_segments', 'live.m3u8'],
                       cwd=source, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        fragments = [(source / f'live{i}.m4s').read_bytes() for i in range(8)]
        init = (source / 'init.mp4').read_bytes()
        routes = {'/live': self.playlist(names=tuple(f's{i}' for i in range(8))), '/init': init,
                  **{f'/s{i}': data for i, data in enumerate(fragments)}}
        return routes, fragments, init

    def packets(self, path=None):
        return json.loads(subprocess.check_output([
            FFPROBE, '-v', 'error', '-show_packets', '-show_entries',
            'packet=stream_index,pts_time,dts_time,duration_time', '-of', 'json', str(path or self.directory / 'out.mp4')]))['packets']

    def decode(self, path=None):
        result = subprocess.run([FFMPEG, '-nostdin', '-v', 'error', '-xerror', '-i',
                                 str(path or self.directory / 'out.mp4'), '-f', 'null', '-'], stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertFalse(result.stderr)

    def assert_source_timeline(self, segments, directory=None):
        directory = self.directory if directory is None else directory
        source = directory / 'reference.mp4'
        source.write_bytes(self.init + b''.join(segments))
        expected, actual = self.packets(source), self.packets(directory / 'out.mp4')
        # A single common origin shift is allowed; relative PTS/DTS and the
        # audio/video offset must remain identical, including across epochs.
        origin = float(expected[0]['pts_time']) - float(actual[0]['pts_time'])
        for index in (0, 1):
            before = [p for p in expected if p['stream_index'] == index]
            after = [p for p in actual if p['stream_index'] == index]
            self.assertEqual(len(before), len(after))
            for first, second in zip(before, after):
                for field in ('pts_time', 'dts_time'):
                    self.assertAlmostEqual(float(first[field]) - origin, float(second[field]), delta=0.001)

    def test_strict_boxes_offsets_and_nals(self):
        for data in self.segments:
            timing = inspect_fragment(data, self.tracks)
            self.assertTrue(timing[1].keyframe)
        # Shared d6622ab accepts these; DreamCam must reject them.
        truncated = self.segments[0][:-1]
        self.assertIsNone(_invalid_fmp4_fragment_reason(truncated))
        with self.assertRaises(ValueError):
            inspect_fragment(truncated, self.tracks)
        bad = bytearray(self.segments[0])
        trun, _ = next(walk(bad, b'trun'))
        bad[trun + 8:trun + 12] = (0x7fffffff).to_bytes(4, 'big')
        with self.assertRaisesRegex(ValueError, 'outside mdat'):
            inspect_fragment(bad, self.tracks)
        bad = self.corrupt_nal(self.segments[0])
        self.assertIsNone(_invalid_fmp4_fragment_reason(bad))
        with self.assertRaisesRegex(ValueError, 'NAL unit size'):
            inspect_fragment(bad, self.tracks)
        with self.assertRaisesRegex(ValueError, 'missing picture'):
            _avc_sample(b'\x00\x00\x00\x02\x06\x80', 0, 6, 4)
        # NAL length prefix widths come from avcC, not a hard-coded 4.
        for width in (1, 2, 4):
            data = (2).to_bytes(width, 'big') + b'\x65\x80'
            self.assertTrue(_avc_sample(data, 0, len(data), width))

    def corrupt_nal(self, data):
        bad = bytearray(data)
        start, _ = next((o + h, o + s) for k, o, h, s in _iter_mp4_boxes(bad) if k == b'mdat')
        bad[start:start + 4] = (0x7fffffff).to_bytes(4, 'big')
        return bytes(bad)

    def test_recovered_copy_is_used_and_bad_copy_retained(self):
        routes = self.routes()
        routes['/s1'] = [self.corrupt_nal(self.segments[1]), self.segments[1]]
        ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s1'], 2)
        retained = next(self.directory.glob('.dreamcam-*'))
        self.assertEqual((retained / 'segment-1.m4s').read_bytes(), self.segments[1])
        self.assertTrue((retained / 'segment-1.bad').exists())
        self.assertEqual((retained / 'segment-1.init.mp4').read_bytes(), self.init)
        self.assertFalse((retained / 'segment-0.m4s').exists())
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 60)
        self.decode()

    def test_initialization_and_http_errors_are_retried(self):
        routes = self.routes()
        routes['/init'] = [self.init[:-1], self.init]
        routes['/s1'] = [503, self.segments[1]]
        ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/init'], 2)
        self.assertEqual(calls['/s1'], 2)
        self.assert_source_timeline(self.segments)
        self.decode()

    def test_retry_reserve_recovers_after_first_http_deadline(self):
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init,
                  '/s0': [_SlowResponse(self.segments[0], 0.045), self.segments[0]]}
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 2)
        recovered = next(line for line in logs.output if 'recovered on attempt 2' in line)
        for field in ('download deadline reached', 'queue=', 'http=', 'validation=', 'bytes=', 'received_total=', 'budget='):
            self.assertIn(field, recovered)
        self.assertFalse(list(self.directory.glob('.dreamcam-*')))
        self.assert_source_timeline(self.segments[:1])
        self.decode()

    def test_retry_reserve_stops_when_the_fragment_is_gone(self):
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init,
                  '/s0': [_SlowResponse(self.segments[0], 0.045), 404]}
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, calls = self.capture(routes)
        self.assertFalse(ok)
        self.assertEqual(calls['/s0'], 2)
        self.assertTrue(any('attempts=2 (HTTP 404)' in line for line in logs.output))
        self.assertFalse((self.directory / 'out.mp4').exists())

    def test_persistent_slow_response_exhausts_a_bounded_retry_budget(self):
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init,
                  '/s0': _SlowResponse(self.segments[0], 0.04)}
        started = time.monotonic()
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.16), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.12), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.08), self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, calls = self.capture(routes)
        self.assertFalse(ok)
        self.assertGreaterEqual(calls['/s0'], 2)
        self.assertLessEqual(calls['/s0'], dc.FRAGMENT_ATTEMPTS)
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(any('download deadline reached' in line for line in logs.output))
        self.assertFalse(list(self.directory.glob('.dreamcam-*')))

    def test_queued_fragment_does_not_renew_its_full_http_budget(self):
        routes = self.routes()
        routes['/s0'] = [_SlowResponse(self.segments[0], 0.045), self.segments[0]]
        routes['/s1'] = [_SlowResponse(self.segments[1], 0.045), self.segments[1]]
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), patch.object(dc, 'RETRY_QUEUE_LIMIT', 0.03), \
                self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s2'], 1)
        delayed = next(line for line in logs.output if 'sequence 2 slow processing' in line)
        budget = float(delayed.split('budget=')[1].split('s')[0])
        self.assertLess(budget, 0.48)
        self.assertGreaterEqual(budget, 0.1)
        self.assertIn('queue=', delayed)
        self.assert_source_timeline(self.segments)
        self.decode()

    def test_failed_attempts_yield_to_waiting_fragments_before_retry(self):
        routes = self.routes()
        order = []
        def response(number, attempt):
            order.append((number, attempt))
            if number < 2 and attempt == 1:
                return _SlowResponse(self.segments[number], 0.045)
            return self.segments[number]
        for number in range(3):
            routes[f'/s{number}'] = lambda attempt, number=number: response(number, attempt)
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 1), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1):
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 2)
        self.assertEqual(calls['/s1'], 2)
        self.assertLess(order.index((2, 1)), order.index((0, 2)))
        self.assertLess(order.index((2, 1)), order.index((1, 2)))
        self.assert_source_timeline(self.segments)
        self.decode()

    def test_retry_backlog_leaves_bounded_room_for_first_attempts(self):
        routes, fragments, init = self.long_routes()
        for number in range(dc.MAX_PENDING):
            routes[f'/s{number}'] = [_TruncatedResponse(fragments[number]), fragments[number]]
        observe, sizes = self.observe_pending()
        with observe:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        for number in range(dc.MAX_PENDING):
            self.assertEqual(calls[f'/s{number}'], 2)
        pending = max(count for count, _ in sizes)
        self.assertGreater(pending, dc.MAX_PENDING)
        self.assertLessEqual(pending, dc.MAX_BUFFERED)
        with patch.object(self, 'init', init):
            self.assert_source_timeline(fragments)
        self.decode()

    def test_old_queued_media_gets_a_short_first_chance(self):
        fragment = dc._Fragment
        def old_fragment(*args, **kwargs):
            return fragment(*args, **kwargs, queued_at=time.monotonic() - 20)
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init, '/s0': self.segments[0]}
        with patch.object(dc, '_Fragment', old_fragment), patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.08), \
                self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 1)
        delayed = next(line for line in logs.output if 'slow processing' in line)
        self.assertIn('budget=0.1s', delayed)
        self.assert_source_timeline(self.segments[:1])
        self.decode()

    def test_multiple_captures_recover_simultaneous_slow_requests(self):
        captures = []
        for number in range(5):
            directory = self.directory / f'model-{number}'
            directory.mkdir()
            bot = SimpleNamespace(running=True, quitting=False, headers={}, cookies={}, sc=Status.PUBLIC,
                                  logger=logging.getLogger('dreamcam-test'), _load_m3u8=m3u8.loads,
                                  defer_download_attempt=Mock())
            routes = self.routes()
            routes['/s0'] = [_SlowResponse(self.segments[0], 0.065), self.segments[0]]
            routes['/s1'] = [_TruncatedResponse(self.segments[1]), self.segments[1]]
            captures.append((bot, directory, routes))
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.35), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.35), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.15), ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(self.capture, routes, bot=bot, directory=directory)
                       for bot, directory, routes in captures]
            results = [future.result(timeout=20) for future in futures]
        for (_, directory, _), (ok, calls) in zip(captures, results):
            self.assertTrue(ok)
            self.assertEqual(calls['/s0'], 2)
            self.assertEqual(calls['/s1'], 2)
            self.assertFalse(list(directory.glob('.dreamcam-*')))
            self.assert_source_timeline(self.segments, directory=directory)
            self.decode(directory / 'out.mp4')

    def test_pending_limit_drains_a_long_playlist_without_losing_samples(self):
        routes, fragments, init = self.long_routes()
        for number in (0, 1):
            routes[f'/s{number}'] = [_SlowResponse(fragments[number], 0.045), fragments[number]]
        observe, sizes = self.observe_pending()
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), observe:
            ok, _ = self.capture(routes)
        self.assertTrue(ok)
        pending = max(count for count, _ in sizes)
        self.assertGreaterEqual(pending, dc.MAX_PENDING)
        self.assertLessEqual(pending, dc.MAX_BUFFERED)
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 160)
        with patch.object(self, 'init', init):
            self.assert_source_timeline(fragments)
        self.decode()

    def test_live_window_advances_while_an_older_fragment_retries(self):
        routes, fragments, init = self.long_routes()
        published = []
        def live_playlist(_):
            if not published:
                published.append(time.monotonic())
            last = min(7, 1 + int((time.monotonic() - published[0]) / 0.1))
            first = max(0, last - 2)
            playlist = self.playlist(names=tuple(f's{i}' for i in range(first, last + 1)), end=last == 7)
            return playlist.replace(b'#EXT-X-MEDIA-SEQUENCE:0', f'#EXT-X-MEDIA-SEQUENCE:{first}'.encode())
        routes['/live'] = live_playlist
        routes['/s0'] = [_SlowResponse(fragments[0], 0.08), fragments[0]]
        remux = dc._ffmpeg
        def remux_without_audio_probe(directory, args, input_data=None, timeout=None):
            # Isolate ordering/capacity from decoder startup time. The output
            # is still fully decoded and its A/V timestamps checked below.
            if input_data is None:
                return remux(directory, args, timeout=timeout)
        observe, sizes = self.observe_pending()
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.65), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.25), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.12), \
                patch.object(dc, '_ffmpeg', remux_without_audio_probe), observe, self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 2)
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 160)
        self.assertFalse(any('left the playlist' in line for line in logs.output))
        buffered = max(count for _, count in sizes)
        self.assertGreater(buffered, dc.MAX_PENDING)
        self.assertLessEqual(buffered, dc.MAX_BUFFERED)
        with patch.object(self, 'init', init):
            self.assert_source_timeline(fragments)
        self.decode()

    def test_watchdog_allows_recovery_while_new_live_media_arrives(self):
        published = []
        def playlist(_):
            if not published:
                published.append(time.monotonic())
            advanced = time.monotonic() - published[0] >= 0.32
            return self.playlist(names=('s0', 's1') if advanced else ('s0',), end=advanced)
        routes = {'/live': playlist, '/init': self.init, '/s1': self.segments[1],
                  '/s0': [_SlowResponse(self.segments[0], 0.045), self.segments[0]]}
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), patch.object(dc, 'VIDEO_TIMEOUT', 0.1), \
                self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.assertFalse(any('supplied no new complete segments' in line for line in logs.output))
        self.assert_source_timeline(self.segments[:2])
        self.decode()

    def test_simultaneous_stalls_do_not_block_a_short_live_window(self):
        routes, fragments, init = self.long_routes()
        published = []
        def playlist(_):
            if not published:
                published.append(time.monotonic())
            last = min(7, 1 + int((time.monotonic() - published[0]) / 0.25))
            first = max(0, last - 2)
            return self.playlist(names=tuple(f's{i}' for i in range(first, last + 1)), end=last == 7).replace(
                b'#EXT-X-MEDIA-SEQUENCE:0', f'#EXT-X-MEDIA-SEQUENCE:{first}'.encode())
        def response(number, attempt):
            if number < 2 and attempt == 1:
                return _SlowResponse(fragments[number], 0.06)
            # Model real eviction: old media cannot be recovered indefinitely.
            last = min(7, 1 + int((time.monotonic() - published[0]) / 0.25))
            return 404 if number < last - 2 else fragments[number]
        routes['/live'] = playlist
        for number in range(8):
            routes[f'/s{number}'] = lambda attempt, number=number: response(number, attempt)
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.25), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.5), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1), self.assertLogs('dreamcam-test', 'INFO') as logs:
            ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.assertFalse(any('left the playlist' in line or ' unavailable,' in line for line in logs.output),
                         '\n'.join(logs.output))
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 160)
        with patch.object(self, 'init', init):
            self.assert_source_timeline(fragments)
        self.decode()

    def test_clean_exit_finishes_a_retry_after_the_first_http_deadline(self):
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init,
                  '/s0': [_SlowResponse(self.segments[0], 0.045), self.segments[0]]}
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.24), patch.object(dc, 'FRAGMENT_RETRY_TIMEOUT', 0.24), \
                patch.object(dc, 'FRAGMENT_SOCKET_TIMEOUT', 0.1):
            ok, calls = self.capture(routes, stop_on='/s0', clean_exit=True)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 2)
        self.assertIsNone(self.bot.stopDownload)
        self.assert_source_timeline(self.segments[:1])
        self.decode()

    def test_missing_playlist_does_not_restart_every_two_seconds(self):
        for status in (403, 404, 410):
            self.bot.running, self.bot.quitting = True, False
            self.bot.defer_download_attempt.reset_mock()
            ok, calls = self.capture({'/live': status})
            self.assertFalse(ok)
            self.assertEqual(calls['/live'], 1)
            self.bot.defer_download_attempt.assert_called_once_with(dc.VIDEO_TIMEOUT)
            self.assertFalse(list(self.directory.glob('.dreamcam-*')))

    def test_playlist_404_after_media_keeps_the_recording(self):
        routes = self.routes()
        routes['/live'] = [self.playlist(end=False), 404]
        ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.bot.defer_download_attempt.assert_not_called()
        self.assertTrue((self.directory / 'out.mp4').exists())
        self.decode()

    def test_invalid_aac_is_retried_without_dropping_recovered_video(self):
        routes = self.routes()
        data = bytearray(self.segments[1])
        moof = next(o for k, o, h, s in _iter_mp4_boxes(data) if k == b'moof')
        trun, end = list(walk(data, b'trun'))[1]
        offset = moof + int.from_bytes(data[trun + 8:trun + 12], 'big', signed=True)
        data[offset:offset + 8] = b'\xff' * 8
        # Structural MP4 and AVC validation alone cannot detect this.
        inspect_fragment(data, self.tracks)
        routes['/s1'] = [bytes(data), self.segments[1]]
        ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s1'], 2)
        self.assert_source_timeline(self.segments)
        self.decode()

    def test_valid_audio_keeps_its_budget_after_download_processing_delay(self):
        inspect = dc.inspect_fragment
        def delayed_inspection(data, tracks):
            result = inspect(data, tracks)
            # Simulate local scheduling/inspection consuming the time left
            # after HTTP completed, without making the downloaded bytes bad.
            time.sleep(0.35)
            return result
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init, '/s0': self.segments[0]}
        with patch.object(dc, 'FRAGMENT_TIMEOUT', 0.3), patch.object(dc, 'inspect_fragment', delayed_inspection):
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 1)
        self.assertFalse(list(self.directory.glob('.dreamcam-*')))
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 20)
        self.decode()

    def test_permanent_corruption_saves_rest_without_closing_gap(self):
        routes = self.routes()
        routes['/s1'] = self.corrupt_nal(self.segments[1])
        ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s1'], dc.FRAGMENT_ATTEMPTS)
        video = [float(p['pts_time']) for p in self.packets() if p['stream_index'] == 0]
        self.assertEqual(len(video), 40)
        self.assertGreater(max(b - a for a, b in zip(sorted(video), sorted(video)[1:])), 2)
        self.assertGreater(max(video), 5.8)
        self.assert_source_timeline([self.segments[0], self.segments[2]])
        self.decode()

    def test_received_timestamp_gap_is_preserved_for_both_tracks(self):
        routes = self.routes()
        routes['/s1'] = shift(self.segments[1], 13, self.tracks)
        routes['/s2'] = shift(self.segments[2], 13, self.tracks)
        with self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.assertTrue(any('video gaps=' in line for line in logs.output))
        self.assertTrue(any('audio gaps=' in line for line in logs.output))
        for index in (0, 1):
            packets = [p for p in self.packets() if p['stream_index'] == index]
            dts = [float(p['dts_time']) for p in packets]
            self.assertGreater(max(b - a for a, b in zip(dts, dts[1:])), 13)
        self.assert_source_timeline([self.segments[0], routes['/s1'], routes['/s2']])
        self.decode()

    def test_map_change_and_discontinuity_preserve_clock_and_av_offset(self):
        routes = self.routes()
        routes['/init2'] = self.init
        routes['/live'] = (b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n'
                           b'#EXT-X-MAP:URI="init"\n#EXTINF:2,\ns0\n#EXT-X-DISCONTINUITY\n'
                           b'#EXT-X-MAP:URI="init2"\n#EXTINF:2,\ns1\n#EXTINF:2,\ns2\n#EXT-X-ENDLIST\n')
        routes['/s1'] = shift(self.segments[1], 3, self.tracks)
        routes['/s2'] = shift(self.segments[2], 3, self.tracks)
        ok, _ = self.capture(routes)
        self.assertTrue(ok)
        packets = self.packets()
        video = sorted(float(p['pts_time']) for p in packets if p['stream_index'] == 0)
        self.assertEqual(len(video), 60)
        self.assertGreater(max(video), 8.8)
        self.assert_source_timeline([self.segments[0], routes['/s1'], routes['/s2']])
        self.decode()

    def test_contiguous_map_change_does_not_accumulate_av_drift(self):
        routes = self.routes()
        routes['/init2'] = self.init
        routes['/live'] = (b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n'
                           b'#EXT-X-MAP:URI="init"\n#EXTINF:2,\ns0\n'
                           b'#EXT-X-MAP:URI="init2"\n#EXTINF:2,\ns1\n#EXTINF:2,\ns2\n#EXT-X-ENDLIST\n')
        ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.assert_source_timeline(self.segments)
        self.decode()

    def test_clock_reset_is_retained_without_guessing_elapsed_time(self):
        routes = self.routes()
        routes['/init2'] = self.init
        routes['/live'] = (b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n'
                           b'#EXT-X-MAP:URI="init"\n#EXTINF:2,\ns0\n#EXT-X-DISCONTINUITY\n'
                           b'#EXT-X-MAP:URI="init2"\n#EXTINF:2,\ns1\n#EXTINF:2,\ns2\n#EXT-X-ENDLIST\n')
        routes['/s1'], routes['/s2'] = self.segments[0], self.segments[1]
        # Different initialization bytes avoid classifying the reset's first
        # segment as an already-saved replay, while retaining identical codecs.
        routes['/init2'] = self.init + b'\x00\x00\x00\x08free'
        with self.assertLogs('dreamcam-test', 'ERROR') as logs:
            ok, _ = self.capture(routes)
        self.assertFalse(ok)
        self.assertTrue(any('clock reset' in line for line in logs.output))
        retained = next(self.directory.glob('.dreamcam-*'))
        self.assertEqual(len(list(retained.glob('*.m4s'))), 3)

    def test_loss_discards_dependent_video_until_idr(self):
        routes = self.routes()
        # Change the IDR NAL to a non-IDR slice without changing any lengths.
        data = bytearray(self.segments[1])
        begin, end = next((o + h, o + s) for k, o, h, s in _iter_mp4_boxes(data) if k == b'mdat')
        cursor = begin
        while cursor + 4 < end:
            size = int.from_bytes(data[cursor:cursor + 4], 'big')
            cursor += 4
            if data[cursor] & 31 == 5:
                data[cursor] = (data[cursor] & 0xe0) | 1
                break
            cursor += size
        self.assertFalse(inspect_fragment(data, self.tracks)[1].keyframe)
        routes['/s0'], routes['/s1'] = 404, bytes(data)
        with self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 1)
        self.assertTrue(any('skipped until an IDR' in line for line in logs.output))
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 20)
        self.decode()

    def test_incompatible_init_fails_without_discarding_fragments(self):
        routes = self.routes()
        data = bytearray(self.init)
        # A changed avcC configuration must never be silently concatenated.
        position = data.index(b'avcC') + 4
        data[position + 3] ^= 1
        routes['/init2'] = bytes(data)
        routes['/live'] = (b'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n'
                           b'#EXT-X-MAP:URI="init"\n#EXTINF:2,\ns0\n'
                           b'#EXT-X-MAP:URI="init2"\n#EXTINF:2,\ns1\n#EXTINF:2,\ns2\n#EXT-X-ENDLIST\n')
        ok, _ = self.capture(routes)
        self.assertFalse(ok)
        retained = next(self.directory.glob('.dreamcam-*'))
        self.assertEqual(len(list(retained.glob('*.m4s'))), 3)
        self.assertEqual(len(list(retained.glob('init-*.mp4'))), 2)
        self.assertEqual(len(list(retained.glob('part-*.m3u8'))), 2)

    def test_advertised_gap_is_not_downloaded_or_hidden(self):
        routes = self.routes()
        routes['/live'] = self.playlist().replace(b'#EXTINF:2,\ns1', b'#EXT-X-GAP\n#EXTINF:2,\ns1')
        with self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, calls = self.capture(routes)
        self.assertTrue(ok)
        self.assertNotIn('/s1', calls)
        self.assertTrue(any('advertised GAP' in line for line in logs.output))
        self.assert_source_timeline([self.segments[0], self.segments[2]])
        self.decode()

    def test_shutdown_during_download_drains_and_assembles(self):
        started = time.monotonic()
        ok, calls = self.capture(self.routes(), slow_on='/s0', clean_exit=True)
        self.assertTrue(ok)
        self.assertEqual(calls['/s0'], 1)
        self.assertIsNone(self.bot.stopDownload)
        self.assertTrue((self.directory / 'out.mp4').exists())
        self.assertGreater(time.monotonic() - started, 5)
        self.decode()

    def test_shutdown_with_only_invalid_media_reports_failure(self):
        routes = self.routes()
        routes['/live'] = self.playlist(names=('s0',))
        routes['/s0'] = self.corrupt_nal(self.segments[0])
        ok, _ = self.capture(routes, stop_on='/s0')
        self.assertFalse(ok)
        self.assertFalse((self.directory / 'out.mp4').exists())
        retained = next(self.directory.glob('.dreamcam-*'))
        self.assertTrue((retained / 'segment-0.bad').exists())

    def test_existing_output_is_not_overwritten(self):
        target = self.directory / 'out.mp4'
        target.write_bytes(b'existing user recording')
        ok, _ = self.capture(self.routes())
        self.assertFalse(ok)
        self.assertEqual(target.read_bytes(), b'existing user recording')

    def test_segmented_output_is_published_after_assembly(self):
        with patch.object(dc, 'SEGMENT_TIME', '2'):
            ok, _ = self.capture(self.routes())
        self.assertTrue(ok)
        outputs = sorted(self.directory.glob('out_*.mp4'))
        self.assertEqual(len(outputs), 3)
        self.assertEqual(sum(len([p for p in self.packets(path) if p['stream_index'] == 0]) for path in outputs), 60)

    def test_assembly_failure_keeps_media_and_reports_failure(self):
        with patch.object(dc, '_assemble', side_effect=OSError('injected assembly failure')):
            ok, _ = self.capture(self.routes())
        self.assertFalse(ok)
        self.assertFalse((self.directory / 'out.mp4').exists())
        retained = next(self.directory.glob('.dreamcam-*'))
        self.assertEqual(len(list(retained.glob('*.m4s'))), 3)
        self.assertTrue((retained / 'init-1.mp4').exists())

    def test_duplicate_within_capture_is_not_appended(self):
        routes = self.routes()
        routes['/s1'] = self.segments[0]
        ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 40)
        self.decode()

    def test_stale_saved_fragment_does_not_leave_copies_and_resumes(self):
        ok, _ = self.capture(self.routes())
        self.assertTrue(ok)
        previous = self.directory / 'previous.mp4'
        (self.directory / 'out.mp4').rename(previous)
        previous_bytes = previous.read_bytes()
        routes = {'/live': self.playlist(names=('s0',)), '/init': self.init, '/s0': self.segments[0]}
        for _ in range(3):
            self.bot.running, self.bot.quitting = True, False
            self.bot.defer_download_attempt.reset_mock()
            ok, calls = self.capture(routes)
            self.assertFalse(ok)
            self.assertEqual(calls['/s0'], 1)
            self.bot.defer_download_attempt.assert_called_once_with(dc.VIDEO_TIMEOUT)
            self.assertFalse(list(self.directory.glob('.dreamcam-*')))
            self.assertFalse((self.directory / 'out.mp4').exists())
            self.assertEqual(previous.read_bytes(), previous_bytes)
        # An advancing source must still be accepted after duplicate-only runs.
        self.bot.running, self.bot.quitting = True, False
        self.bot.defer_download_attempt.reset_mock()
        routes['/s0'] = shift(self.segments[0], 6, self.tracks)
        ok, _ = self.capture(routes)
        self.assertTrue(ok)
        self.bot.defer_download_attempt.assert_not_called()
        self.assertEqual(len([p for p in self.packets() if p['stream_index'] == 0]), 20)
        self.assertFalse(list(self.directory.glob('.dreamcam-*')))
        self.decode()

    def test_stalled_live_playlist_of_saved_media_does_not_leave_copies(self):
        from hashlib import sha256
        self.bot._dreamcam_saved_fragments = ('/live', [sha256(self.init + self.segments[0]).digest()])
        routes = {'/live': self.playlist(names=('s0',), end=False), '/init': self.init, '/s0': self.segments[0]}
        with patch.object(dc, 'VIDEO_TIMEOUT', 0.4), self.assertLogs('dreamcam-test', 'WARNING') as logs:
            ok, calls = self.capture(routes)
        self.assertFalse(ok)
        self.assertGreater(calls['/live'], 1)
        self.assertEqual(calls['/s0'], 1)
        self.bot.defer_download_attempt.assert_called_once_with(0.4)
        self.assertTrue(any('no new complete segments' in line for line in logs.output))
        self.assertFalse(any('kept downloaded fragments' in line for line in logs.output))
        self.assertFalse(list(self.directory.glob('.dreamcam-*')))


if __name__ == '__main__':
    unittest.main()
