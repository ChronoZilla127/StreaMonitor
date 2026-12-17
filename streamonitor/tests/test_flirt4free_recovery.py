import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from websocket import WebSocketTimeoutException

from streamonitor.bot import Bot
from streamonitor.downloaders import ffmpeg_flirt4free as downloader
from streamonitor.enums import Status
from streamonitor.sites.flirt4free import Flirt4Free


class Flirt4FreeRecoveryTests(unittest.TestCase):
    def make_bot(self):
        bot = Flirt4Free.__new__(Flirt4Free)
        bot.logger = Mock()
        bot.headers = {'User-Agent': 'test'}
        bot.cookies = None
        bot.running, bot.quitting = True, False
        bot.sc = Status.PUBLIC
        bot.lastInfo = {'video_url': 'https://example.test/expired'}
        bot.next_download_attempt_at = 0
        bot.previous_status = None
        bot.cookie_update_interval = 0
        bot.cache_file_list = Mock()
        return bot

    def test_playlist_errors_are_distinguished_from_segment_errors(self):
        self.assertEqual(downloader._playlist_failure_status(
            "Server returned 401 Unauthorized when parsing playlist\nFailed to reload playlist 0"), 401)
        self.assertEqual(downloader._playlist_failure_status(
            'HTTP error 404 Not Found\nFailed to reload playlist 0'), 404)
        self.assertIsNone(downloader._playlist_failure_status(
            'HTTP error 404 Not Found\nFailed to open segment 10'))
        self.assertIsNone(downloader._playlist_failure_status('video:100KiB audio:10KiB'))

    def test_quick_failures_back_off_and_long_recording_resets_budget(self):
        bot = self.make_bot()
        with patch('streamonitor.bot.monotonic', return_value=100):
            deadlines = []
            for _ in range(7):
                bot.next_download_attempt_at = 0
                bot.handleRecordingPlaylistFailure(401, 0.5)
                deadlines.append(bot.next_download_attempt_at)
            self.assertEqual(deadlines, [101, 102, 104, 108, 160, 160, 160])
            bot.next_download_attempt_at = 0
            bot.handleRecordingPlaylistFailure(404, 120)
            self.assertEqual(bot.next_download_attempt_at, 101)
        self.assertEqual(bot.lastInfo, {})

    def run_bot_with_cut(self, http_status, next_status=Status.PUBLIC, stopped=False, returncode=0):
        bot = self.make_bot()
        clock = [100.0]
        calls = []

        def sleep(seconds):
            clock[0] += seconds
            if bot.sc != Status.PUBLIC:
                bot.running, bot.quitting = False, True

        def status():
            bot.lastInfo = {'video_url': f'https://example.test/fresh-{len(calls)}'}
            return next_status if calls else Status.PUBLIC

        def popen(**kwargs):
            calls.append(kwargs['args'])
            process = Mock(returncode=returncode)
            process.poll.return_value = returncode
            if len(calls) == 1:
                kwargs['stderr'].write((
                    f'Server returned {http_status} when parsing playlist\n'
                    'Failed to reload playlist 0\nvideo:100KiB audio:10KiB\n'
                ).encode())
                if stopped:
                    bot.stopDownload()
                    bot.running, bot.quitting = False, True
            else:
                kwargs['stderr'].write(b'video:100KiB audio:10KiB\n')
                bot.running, bot.quitting = False, True
            return process

        bot._sleep = sleep
        bot.getStatus = status
        bot.getVideoUrl = lambda: bot.lastInfo['video_url']
        bot.getVideo = downloader.getVideoFfmpegFlirt4Free
        with tempfile.TemporaryDirectory() as folder:
            counter = iter(range(20))
            bot.genOutFilename = lambda: str(Path(folder) / f'test-{next(counter)}.mp4')
            with patch.object(downloader.subprocess, 'Popen', side_effect=popen), \
                    patch.object(downloader, 'DEBUG', False), \
                    patch.object(downloader, 'SEGMENT_TIME', None), \
                    patch('streamonitor.bot.monotonic', side_effect=lambda: clock[0]), \
                    patch('streamonitor.sites.flirt4free.monotonic', side_effect=lambda: clock[0]), \
                    patch.object(downloader, 'monotonic', side_effect=lambda: clock[0]):
                Bot.run(bot)
            logs = list(Path(folder).glob('*.stderr.log'))
        return bot, calls, logs, clock[0]

    def test_zero_exit_code_still_refreshes_url_and_restarts_in_new_file(self):
        for code in (401, 404):
            with self.subTest(http_status=code):
                bot, calls, logs, now = self.run_bot_with_cut(code)
                self.assertEqual(len(calls), 2)
                urls = [cmd[cmd.index('-i') + 1] for cmd in calls]
                self.assertEqual(urls, ['https://example.test/fresh-0', 'https://example.test/fresh-1'])
                self.assertNotEqual(calls[0][-1], calls[1][-1])
                self.assertEqual(len(logs), 1)  # Preserve evidence for the interrupted attempt.
                self.assertGreaterEqual(now, 101)
                self.assertIsNone(bot.stopDownload)
                bot.logger.error.assert_not_called()

    def test_nonzero_exit_code_also_uses_playlist_recovery(self):
        _, calls, _, _ = self.run_bot_with_cut(401, returncode=1)
        self.assertEqual(len(calls), 2)

    def test_no_restart_when_room_becomes_private_or_offline(self):
        for state in (Status.PRIVATE, Status.OFFLINE):
            with self.subTest(state=state):
                _, calls, _, _ = self.run_bot_with_cut(401, next_status=state)
                self.assertEqual(len(calls), 1)

    def test_manual_stop_does_not_schedule_recovery(self):
        bot, calls, _, _ = self.run_bot_with_cut(401, stopped=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(bot.next_download_attempt_at, 0)
        self.assertFalse(hasattr(bot, '_playlist_failures'))


class Flirt4FreeAudioFallbackTests(unittest.TestCase):
    audio_error = 'Audio: aac, 0 channels\nsample rate not set\nCould not write header\nConversion failed!'

    def record(self, outcomes, stop=False):
        bot = Mock(headers={'User-Agent': 'test'}, cookies=None, running=True, quitting=False,
                   sc=Status.PUBLIC, filename_extra_suffix='')
        commands = []

        def popen(**kwargs):
            commands.append(kwargs['args'])
            code, details = outcomes[min(len(commands) - 1, len(outcomes) - 1)]
            kwargs['stderr'].write(details.encode())
            if stop:
                bot.stopDownload()
            process = Mock(returncode=code)
            process.poll.return_value = code
            return process

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(downloader.subprocess, 'Popen', side_effect=popen), \
                patch.object(downloader, 'DEBUG', False), \
                patch.object(downloader, 'SEGMENT_TIME', None):
            result = downloader.getVideoFfmpegFlirt4Free(
                bot, 'https://example.test/live', str(Path(folder) / 'test.mp4'))
        return result, commands, bot

    def test_invalid_audio_retries_once_as_video_only(self):
        result, commands, bot = self.record([(1, self.audio_error), (0, '')])
        self.assertTrue(result)
        self.assertEqual(len(commands), 2)
        self.assertIn('0:a?', commands[0])
        self.assertNotIn('0:a?', commands[1])
        self.assertIn('-an', commands[1])
        self.assertIn('0:v:0', commands[1])
        self.assertTrue(commands[1][-1].endswith('-video-only.mp4'))
        self.assertNotEqual(commands[0][-1], commands[1][-1])
        bot.logger.warning.assert_called_once()

    def test_fallback_does_not_repeat_when_second_attempt_fails(self):
        result, commands, _ = self.record([(1, self.audio_error)])
        self.assertFalse(result)
        self.assertEqual(len(commands), 2)

    def test_normal_recording_and_other_errors_do_not_disable_audio(self):
        for code, message in [(0, ''), (1, 'Could not write header: Permission denied')]:
            with self.subTest(code=code):
                result, commands, _ = self.record([(code, message)])
                self.assertEqual(result, code == 0)
                self.assertEqual(len(commands), 1)
                self.assertIn('0:a?', commands[0])

    def test_manual_stop_prevents_audio_fallback(self):
        _, commands, _ = self.record([(1, self.audio_error)], stop=True)
        self.assertEqual(len(commands), 1)


class Flirt4FreeDiagnosticsTests(unittest.TestCase):
    def make_bot(self):
        bot = Flirt4Free.__new__(Flirt4Free)
        bot.room_id = '123'
        bot.logger, bot.session = Mock(), Mock()
        bot.headers, bot.cookies = {}, None
        bot._getRoomInfo = Mock(return_value={'config': {'room': {'status': 'O'}}})
        bot._getRoomState = Mock(return_value={'room_state': 'O', 'state': 'O', 'video_key': 'secret'})
        bot._getStreamUrls = Mock(return_value={'code': 0, 'data': {'hls': [
            {'url': 'https://example.test/master.m3u8?key=secret'}]}})
        return bot

    def test_offline_causes_are_distinct_without_changing_status(self):
        scenarios = [
            ('_getRoomInfo', {'message': 'Invalid Model'}, 'Invalid Model'),
            ('_getRoomState', None, 'websocket returned no room state'),
            ('_getRoomState', {'room_state': 'F', 'state': 'N'}, 'room_state=offline, state=closed'),
            ('_getRoomState', {'room_state': 'O', 'state': 'O'}, 'no stream key'),
            ('_getStreamUrls', {'code': 7}, 'code 7'),
            ('_getStreamUrls', {'code': 0}, 'no playlist URLs'),
            ('_getStreamUrls', {'code': 0, 'data': {'hls': [{'url': '/master?key=nil'}]}}, 'key=nil'),
        ]
        for method, response, reason in scenarios:
            with self.subTest(reason=reason):
                bot = self.make_bot()
                getattr(bot, method).return_value = response
                self.assertEqual(bot.getStatus(), Status.OFFLINE)
                self.assertIn(reason, bot.logger.info.call_args.args[0])

    def test_http_exception_does_not_expose_url_or_response_body(self):
        bot = self.make_bot()
        response = requests.Response()
        response.status_code = 401
        bot._getStreamUrls.side_effect = requests.HTTPError(
            'https://example.test/?key=secret response: private body', response=response)
        self.assertEqual(bot.getStatus(), Status.UNKNOWN)
        message = bot.logger.info.call_args.args[0]
        self.assertIn('stream URL request failed: HTTP 401', message)
        self.assertNotIn('secret', message)
        self.assertNotIn('private body', message)

    def test_websocket_failure_is_visible_without_debug_or_token(self):
        bot = self.make_bot()
        del bot._getRoomState
        bot._getRoomInfo.return_value = {'config': {'room': {'host': 'chat.test', 'port': 443}},
                                        'token_enc': 'secret'}
        with patch('streamonitor.sites.flirt4free.create_connection',
                   side_effect=WebSocketTimeoutException('secret signed URL')):
            self.assertEqual(bot.getStatus(), Status.OFFLINE)
        message = bot.logger.info.call_args.args[0]
        self.assertIn('WebSocketTimeoutException', message)
        self.assertNotIn('secret', message)

    def test_repeated_cause_is_logged_once_and_public_resets_it(self):
        bot = self.make_bot()
        bot._getRoomState.return_value = None
        bot.getStatus()
        bot.getStatus()
        self.assertEqual(bot.logger.info.call_count, 1)
        bot._statusWithReason(Status.PUBLIC, None)
        bot.getStatus()
        self.assertEqual(bot.logger.info.call_count, 2)

    def test_playlist_http_and_empty_media_have_distinct_reasons(self):
        for status, body, reason in [(401, '', 'variant playlist HTTP 401'),
                                     (200, '#EXTM3U\n', 'no variants or media segments')]:
            with self.subTest(status=status):
                bot = self.make_bot()
                bot.session.get.return_value = Mock(status_code=status, content=body.encode())
                self.assertEqual(bot.getStatus(), Status.OFFLINE)
                self.assertIn(reason, bot.logger.info.call_args.args[0])
                self.assertNotIn('secret', str(bot.logger.mock_calls))
        bot = self.make_bot()
        bot.session.get.return_value = Mock(status_code=404)
        bot._playlistHasMediaSegments('https://example.test/?key=secret')
        self.assertEqual(bot._playlist_diagnostics, ['media playlist HTTP 404'])

    def test_public_playlist_parsing_and_url_selection_are_preserved(self):
        bot = self.make_bot()
        master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080\nvideo.m3u8\n'
        media = '#EXTM3U\n#EXTINF:2,\nsegment.ts\n'
        bot.session.get.side_effect = [Mock(status_code=200, content=master.encode()),
                                       Mock(status_code=200, text=media)]
        self.assertEqual(bot.getStatus(), Status.PUBLIC)
        self.assertEqual(bot.lastInfo['video_url'], 'https://example.test/video.m3u8')
        self.assertEqual(bot._last_status_diagnostic, (Status.PUBLIC, None))


if __name__ == '__main__':
    unittest.main()
