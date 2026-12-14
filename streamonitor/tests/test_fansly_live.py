import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock, patch

import requests
from requests.exceptions import Timeout

from streamonitor.bot import Bot
from streamonitor.enums import Status
from streamonitor.sites import fansly_live as fl


class FanslyTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(fl, 'monotonic', return_value=1000))
        self.gate = fl._FanslyApiLimiter()
        self.enterContext(patch.object(fl, '_API_LIMITER', self.gate))
        self.bot = self.new_bot()
        self.response = self.bot.session.get.return_value

    def new_bot(self):
        bot = object.__new__(fl.FanslyLive)
        bot.room_id = 'test-room'
        bot.username = 'test-user'
        bot.lastInfo = {'stream': {'playbackUrl': 'stale'}}
        bot.session = Mock()
        bot.logger = Mock()
        bot.session.get.return_value.status_code = 200
        bot.session.get.return_value.headers = {}
        bot.headers = {}
        bot.cookies = None
        bot.running = True
        bot.quitting = False
        bot.defer_download_attempt = Mock()
        return bot

    def payload(self, stream):
        self.response.json.return_value = {'success': True, 'response': {'accountId': 'test-room', 'stream': stream}}

    def status(self, stream):
        # Each call represents a new uncached API response, not a polling test.
        self.gate.next_request = 0
        self.bot._next_status_poll = 0
        self.payload(stream)
        return self.bot.getStatus()

    def test_inactive_is_offline_regardless_of_access(self):
        for access in (True, False):
            with self.subTest(access=access):
                self.assertEqual(self.status({'status': 1, 'access': access}), Status.OFFLINE)
                self.assertEqual(self.bot.lastInfo, {})

    def test_no_stream_is_offline(self):
        self.assertEqual(self.status(None), Status.OFFLINE)

    def test_public_retains_current_playback(self):
        stream = {'status': 2, 'access': True, 'playbackUrl': 'https://example.invalid/live.m3u8'}
        self.assertEqual(self.status(stream), Status.PUBLIC)
        self.assertEqual(self.bot.lastInfo['stream'], stream)
        self.response.json.assert_called_once_with()
        self.assertEqual(self.bot.session.get.call_args.kwargs['timeout'], 20)

    def test_access_denied_is_private(self):
        self.assertEqual(self.status({'status': 2, 'access': False}), Status.PRIVATE)

    def test_missing_playlist_or_access_is_unknown(self):
        for stream in ({'status': 2}, {'status': 2, 'access': True}, {'status': 2, 'access': True, 'playbackUrl': ''}):
            with self.subTest(stream=stream):
                self.assertEqual(self.status(stream), Status.UNKNOWN)
                self.assertEqual(self.bot.lastInfo, {})

    def test_unrecognized_or_malformed_stream_is_unknown(self):
        for stream in ([], {}, {'status': 99}):
            with self.subTest(stream=stream):
                self.assertEqual(self.status(stream), Status.UNKNOWN)

    def test_invalid_response_is_not_nonexistent(self):
        for payload in (None, [], {'success': False}, {'success': True, 'response': None}):
            with self.subTest(payload=payload):
                self.gate.next_request = self.bot._next_status_poll = 0
                self.response.json.return_value = payload
                self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)

    def test_http_failure_is_not_parsed(self):
        self.response.status_code = 503
        self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)
        self.response.json.assert_not_called()

    def test_json_and_network_failures_are_temporary(self):
        self.response.json.side_effect = ValueError('invalid')
        self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)
        self.clock.return_value += 30
        self.bot.session.get.side_effect = Timeout('https://example.invalid/?secret=SECRET')
        self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)
        self.assertNotIn('SECRET', str(self.bot.logger.mock_calls))

    def test_cached_status_avoids_five_second_polling(self):
        self.payload({'status': 2, 'access': False})
        for now in range(1000, 1030, 5):
            self.clock.return_value = now
            self.assertEqual(self.bot.getStatus(), Status.PRIVATE)
        self.bot.session.get.assert_called_once()
        self.clock.return_value = 1030
        self.bot.getStatus()
        self.assertEqual(self.bot.session.get.call_count, 2)

    def test_global_spacing_staggers_accounts(self):
        other = self.new_bot()
        self.payload(None)
        self.bot.getStatus()
        self.assertEqual(other.getStatus(), fl._FanslyStatus.WAITING_API)
        other.session.get.assert_not_called()
        self.clock.return_value += 5
        other.session.get.return_value.json.return_value = {'success': True, 'response': {'stream': None}}
        self.assertEqual(other.getStatus(), Status.OFFLINE)
        other.session.get.assert_called_once()

    def test_accounts_do_not_starve_when_polls_start_together(self):
        bots = [self.bot, self.new_bot(), self.new_bot()]
        for bot in bots:
            bot.session.get.return_value.json.return_value = {
                'success': True, 'response': {'stream': None},
            }
        for now in range(1000, 1090, 5):
            self.clock.return_value = now
            for bot in bots:
                bot.getStatus()
        self.assertEqual([bot.session.get.call_count for bot in bots], [3, 3, 3])

    def test_only_one_concurrent_request_slot(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.gate.acquire(), range(16)))
        self.assertEqual(sum(results), 1)

    def test_diagnostics_count_real_api_starts_in_rolling_minute(self):
        self.assertTrue(self.gate.acquire())
        self.assertFalse(self.gate.acquire())
        self.clock.return_value = 1005
        self.assertTrue(self.gate.acquire())
        self.assertEqual(self.gate.recent_requests(), 2)
        self.clock.return_value = 1060
        self.assertEqual(self.gate.recent_requests(), 1)
        self.clock.return_value = 1065
        self.assertEqual(self.gate.recent_requests(), 0)

    def test_429_pauses_all_accounts_and_lookups(self):
        self.response.status_code = 429
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.response.json.assert_not_called()
        other = self.new_bot()
        for now in (1005, 1100, 1179.9):
            self.clock.return_value = now
            self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
            self.assertEqual(other.getStatus(), Status.RATELIMIT)
            self.assertIsNone(other.getRoomIdFromUsername('test-user'))
        self.bot.session.get.assert_called_once()
        other.session.get.assert_not_called()
        self.clock.return_value = 1180
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.assertEqual(self.bot.session.get.call_count, 2)

    def test_backoff_doubles_and_caps(self):
        self.response.status_code = 429
        for delay in (180, 360, 720, 1440, 1800, 1800):
            self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
            self.assertEqual(self.gate.until, self.clock.return_value + delay)
            self.clock.return_value = self.gate.until

    def test_retry_after_seconds_and_date(self):
        self.response.status_code = 429
        self.response.headers = {'Retry-After': '3600'}
        self.bot.getStatus()
        self.assertEqual(self.gate.until, 4600)
        self.clock.return_value = 4600
        self.response.headers = {'Retry-After': 'Tue, 14 Nov 2023 22:23:20 GMT'}
        with patch.object(fl, 'time', return_value=1700000000):
            self.bot.getStatus()
        self.assertEqual(self.gate.until, 5200)

    def test_invalid_short_or_past_retry_after_uses_default(self):
        for header in ('', 'invalid', 'NaN', '-1', '5', 'Tue, 14 Nov 2023 21:00:00 GMT'):
            with self.subTest(header=header):
                self.gate.until = self.gate.next_request = self.gate.delay = 0
                self.response.status_code = 429
                self.response.headers = {'Retry-After': header}
                with patch.object(fl, 'time', return_value=1700000000):
                    self.bot.getStatus()
                self.assertEqual(self.gate.until, 1180)

    def test_one_success_does_not_erase_limit_history(self):
        self.response.status_code = 429
        self.bot.getStatus()
        self.clock.return_value = 1180
        self.response.status_code = 200
        self.assertEqual(self.status(None), Status.OFFLINE)
        self.clock.return_value += 30
        self.response.status_code = 429
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.assertEqual(self.gate.delay, 360)

    def test_stable_recovery_resets_backoff(self):
        self.gate.limited('')
        self.clock.return_value = 1180
        self.assertEqual(self.status(None), Status.OFFLINE)
        self.assertEqual(self.gate.delay, 180)
        self.clock.return_value = 1480
        self.assertEqual(self.status(None), Status.OFFLINE)
        self.assertEqual(self.gate.delay, 0)

    def test_time_spent_in_long_cooldown_is_not_successful_recovery(self):
        self.gate.limited('')
        self.clock.return_value = 1180
        self.gate.limited('')
        self.clock.return_value = 1540
        self.assertEqual(self.status(None), Status.OFFLINE)
        self.assertEqual(self.gate.delay, 360)
        self.clock.return_value = 1570
        self.response.status_code = 429
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.assertEqual(self.gate.delay, 720)

    def test_in_flight_success_cannot_cancel_other_accounts_limit(self):
        self.gate.limited('')
        self.gate.succeeded()
        self.assertEqual(self.gate.until, 1180)
        self.assertEqual(self.gate.delay, 180)

    def test_lookup_429_is_not_nonexistent(self):
        self.bot.room_id = None
        self.response.status_code = 429
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.assertIsNone(self.bot.room_id)

    def test_lookup_uses_budget_and_normalizes_username(self):
        self.bot.room_id = None
        self.response.json.return_value = {'success': True, 'response': [{'id': 'resolved', 'username': 'Test-User'}]}
        self.assertEqual(self.bot.getStatus(), fl._FanslyStatus.WAITING_API)
        self.assertEqual(self.bot.room_id, 'resolved')
        self.assertEqual(self.bot.username, 'Test-User')
        self.bot.session.get.assert_called_once()

    def test_scheduled_wait_has_its_own_message(self):
        self.gate.acquire()
        self.bot.sc = self.bot.getStatus()
        self.assertEqual(self.bot.sc, fl._FanslyStatus.WAITING_API)
        self.assertEqual(self.bot.status(), 'Waiting for Fansly API slot')
        self.bot.session.get.assert_not_called()

    def test_real_failure_after_scheduled_wait_is_still_unknown(self):
        self.gate.acquire()
        self.bot.sc = self.bot.getStatus()
        self.clock.return_value += 5
        self.response.status_code = 503
        self.bot.sc = self.bot.getStatus()
        self.assertEqual(self.bot.sc, Status.UNKNOWN)
        self.assertEqual(self.bot.status(), 'Unknown error')

    def test_startup_api_wait_does_not_sleep_for_five_minutes(self):
        self.payload(None)
        self.gate.acquire()
        self.bot.sc = Status.NOTRUNNING
        self.bot.previous_status = None
        self.bot.log = Mock()
        sleeps = []
        request_times = []
        def request(*args, **kwargs):
            request_times.append(self.clock.return_value)
            return self.response
        self.bot.session.get.side_effect = request
        def advance(seconds):
            sleeps.append(seconds)
            self.clock.return_value += seconds
            if request_times:
                self.bot.running = False
                self.bot.quitting = True
        with patch.object(Bot, '_sleep', side_effect=advance):
            Bot.run(self.bot)
        self.assertEqual(sleeps[0], 5)
        self.assertEqual(request_times, [1005])
        messages = [call.args[0] for call in self.bot.log.call_args_list]
        self.assertIn('Waiting for Fansly API slot', messages)
        self.assertNotIn('Unknown error', messages)

    def test_real_unknown_at_startup_retries_without_long_offline_sleep(self):
        self.bot.sc = Status.UNKNOWN
        with patch.object(Bot, '_sleep') as sleep:
            self.bot._sleep(300)
        sleep.assert_called_once_with(20)

    def test_confirmed_long_offline_sleep_is_preserved(self):
        self.bot.sc = Status.LONG_OFFLINE
        with patch.object(Bot, '_sleep') as sleep:
            self.bot._sleep(300)
        sleep.assert_called_once_with(300)

    def test_base_monitor_loop_does_not_send_requests_every_five_seconds(self):
        self.payload({'status': 2, 'access': True, 'playbackUrl': 'https://example.invalid/live.m3u8'})
        bot = self.bot
        bot.sc = Status.NOTRUNNING
        bot.previous_status = None
        bot.next_download_attempt_at = 1000000
        bot.download_attempt_deferred = lambda: True
        bot.log = Mock()
        times = []
        def request(*args, **kwargs):
            times.append(self.clock.return_value)
            return self.response
        bot.session.get.side_effect = request
        def advance(seconds):
            self.clock.return_value += seconds
            if self.clock.return_value >= 1120:
                bot.running = False
                bot.quitting = True
        bot._sleep = advance
        Bot.run(bot)
        self.assertEqual(times, [1000, 1030, 1060, 1090])

    def playlist(self, sequence=10, end=False, segment='part.ts'):
        return '#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:' + str(sequence) + '\n#EXTINF:2,\n' + segment + '\n' + ('#EXT-X-ENDLIST\n' if end else '')

    def media_setup(self, text):
        self.bot.lastInfo = {'stream': {'playbackUrl': 'https://example.invalid/live.m3u8'}}
        self.response.text = text
        self.bot.getWantedResolutionPlaylist = Mock(return_value='https://example.invalid/live.m3u8')

    def test_live_media_can_start_initially(self):
        self.media_setup(self.playlist())
        self.assertEqual(self.bot.getVideoUrl(), 'https://example.invalid/live.m3u8')

    def test_ended_playlist_does_not_start_another_short_recording(self):
        self.media_setup(self.playlist(end=True))
        self.assertIsNone(self.bot.getVideoUrl())
        self.assertEqual(self.bot.sc, Status.UNKNOWN)

    def test_empty_playlist_does_not_start(self):
        self.media_setup('#EXTM3U\n#EXT-X-TARGETDURATION:2\n')
        self.assertIsNone(self.bot.getVideoUrl())

    def test_restart_requires_progress_not_rotating_signature(self):
        self.bot._require_progress = True
        self.media_setup(self.playlist(segment='part.ts?token=old'))
        self.assertIsNone(self.bot.getVideoUrl())
        self.response.text = self.playlist(segment='part.ts?token=new')
        self.assertIsNone(self.bot.getVideoUrl())
        self.response.text = self.playlist(sequence=11, segment='next.ts')
        self.assertEqual(self.bot.getVideoUrl(), 'https://example.invalid/live.m3u8')
        self.assertFalse(self.bot._require_progress)

    def test_new_broadcast_with_reset_sequence_can_recover(self):
        self.bot._require_progress = True
        self.media_setup(self.playlist(sequence=100, segment='old.ts'))
        self.assertIsNone(self.bot.getVideoUrl())
        self.response.text = self.playlist(sequence=1, segment='new.ts')
        self.assertEqual(self.bot.getVideoUrl(), 'https://example.invalid/live.m3u8')

    def test_variant_selection_is_preserved_and_media_checked(self):
        master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n720.m3u8\n'
        self.media_setup(master)
        media_response = Mock(status_code=200, text=self.playlist())
        self.bot.session.get.side_effect = [self.response, media_response]
        self.bot.getWantedResolutionPlaylist.return_value = 'https://example.invalid/720.m3u8'
        self.assertEqual(self.bot.getVideoUrl(), 'https://example.invalid/720.m3u8')
        self.assertEqual(self.bot.session.get.call_count, 2)
        parsed = self.bot.getWantedResolutionPlaylist.call_args.kwargs['m3u_data']
        self.assertTrue(parsed.is_variant)

    def test_playlist_errors_are_not_private_or_leaked(self):
        self.media_setup('not m3u8 SECRET')
        self.assertIsNone(self.bot.getVideoUrl())
        self.assertEqual(self.bot.sc, Status.UNKNOWN)
        self.response.status_code = 403
        self.assertIsNone(self.bot.getVideoUrl())
        self.assertEqual(self.bot.sc, Status.UNKNOWN)
        self.assertNotIn('SECRET', str(self.bot.logger.mock_calls))

    def test_cdn_limit_also_pauses_fl_before_more_playlist_requests(self):
        self.media_setup(self.playlist())
        self.response.status_code = 429
        self.assertIsNone(self.bot.getVideoUrl())
        self.assertEqual(self.bot.sc, Status.RATELIMIT)
        self.assertIsNone(self.bot.getVideoUrl())
        self.bot.session.get.assert_called_once()

    def test_short_recorder_exit_refreshes_metadata_and_defers_restart(self):
        self.bot._next_status_poll = 9999
        with patch.object(fl, 'getVideoFfmpeg', return_value=True) as record:
            self.clock.side_effect = [1000, 1034]
            self.assertTrue(fl._get_video_fansly(self.bot, 'input', 'output'))
        record.assert_called_once_with(self.bot, 'input', 'output')
        self.assertEqual(self.bot.lastInfo, {})
        self.assertEqual(self.bot._next_status_poll, 0)
        self.assertTrue(self.bot._require_progress)
        self.bot.defer_download_attempt.assert_called_once_with(10)

    def test_repeated_short_exits_cap_retry_delay(self):
        with patch.object(fl, 'getVideoFfmpeg', return_value=True):
            for delay in (10, 20, 40, 60, 60):
                fl._get_video_fansly(self.bot, 'input', 'output')
                self.bot.defer_download_attempt.assert_called_with(delay)

    def test_long_recording_resets_short_exit_penalty(self):
        self.bot._short_restart_delay = 40
        self.clock.side_effect = [1000, 1400]
        with patch.object(fl, 'getVideoFfmpeg', return_value=True):
            fl._get_video_fansly(self.bot, 'input', 'output')
        self.assertEqual(self.bot._short_restart_delay, 0)
        self.bot.defer_download_attempt.assert_not_called()

    def test_stop_does_not_schedule_restart(self):
        self.bot.running = False
        with patch.object(fl, 'getVideoFfmpeg', return_value=True):
            fl._get_video_fansly(self.bot, 'input', 'output')
        self.bot.defer_download_attempt.assert_not_called()

    def test_recorder_exception_still_clears_stale_state(self):
        with patch.object(fl, 'getVideoFfmpeg', side_effect=OSError('test')):
            with self.assertRaises(OSError):
                fl._get_video_fansly(self.bot, 'input', 'output')
        self.assertEqual(self.bot.lastInfo, {})
        self.assertTrue(self.bot._require_progress)

    def test_local_http_hls_freeze_restart_and_end(self):
        # Exercise real HTTP and playlist parsing, with no external service or media.
        state = {'media': self.playlist(), 'requests': 0}
        master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\nvideo.m3u8\n'
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                state['requests'] += 1
                body = (master if self.path == '/master.m3u8' else state['media']).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        session = requests.Session()
        session.trust_env = False
        self.bot.session = session
        url = f'http://127.0.0.1:{server.server_port}/master.m3u8'
        info = {'stream': {'playbackUrl': url}}
        self.enterContext(patch('streamonitor.bot.WANTED_RESOLUTION_PREFERENCE', 'closest'))
        try:
            self.bot.lastInfo = info
            self.assertTrue(self.bot.getVideoUrl().endswith('/video.m3u8'))
            with patch.object(fl, 'getVideoFfmpeg', return_value=True):
                fl._get_video_fansly(self.bot, 'input', 'output')
            self.bot.lastInfo = info
            self.assertIsNone(self.bot.getVideoUrl())
            self.assertIsNone(self.bot.getVideoUrl())
            state['media'] = self.playlist(sequence=11, segment='new.ts')
            self.assertTrue(self.bot.getVideoUrl().endswith('/video.m3u8'))
            state['media'] = self.playlist(sequence=12, end=True)
            self.assertIsNone(self.bot.getVideoUrl())
            self.assertEqual(state['requests'], 10)
        finally:
            session.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
