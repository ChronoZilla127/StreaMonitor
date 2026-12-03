import unittest
from unittest.mock import Mock

from streamonitor.enums import Status
from streamonitor.sites.fansly_live import FanslyLive


class FanslyStatusTests(unittest.TestCase):
    def setUp(self):
        # Do not start monitoring, resolve an account, or touch recordings.
        self.bot = object.__new__(FanslyLive)
        self.bot.room_id = 'test-room'
        self.bot.lastInfo = {'stream': {'playbackUrl': 'stale-playlist'}}
        self.bot.session = Mock()
        self.response = self.bot.session.get.return_value
        self.response.status_code = 200

    def status(self, stream):
        self.response.json.return_value = {
            'success': True,
            'response': {'accountId': 'test-room', 'stream': stream},
        }
        return self.bot.getStatus()

    def test_inactive_stream_is_offline_regardless_of_access(self):
        for access in (True, False):
            with self.subTest(access=access):
                self.assertEqual(self.status({'status': 1, 'access': access}), Status.OFFLINE)
                self.assertEqual(self.bot.lastInfo, {})

    def test_channel_without_stream_is_offline(self):
        self.assertEqual(self.status(None), Status.OFFLINE)

    def test_public_stream_keeps_playlist_for_recording(self):
        stream = {'status': 2, 'access': True, 'playbackUrl': 'https://example.invalid/live.m3u8'}
        self.assertEqual(self.status(stream), Status.PUBLIC)
        self.assertEqual(self.bot.lastInfo['stream'], stream)
        self.response.json.assert_called_once_with()
        self.assertEqual(self.bot.session.get.call_args.kwargs['timeout'], 20)

    def test_active_stream_without_access_is_private(self):
        self.assertEqual(self.status({'status': 2, 'access': False}), Status.PRIVATE)
        self.assertEqual(self.bot.lastInfo, {})

    def test_missing_or_empty_playlist_is_not_a_private_show(self):
        for playlist in (None, ''):
            with self.subTest(playlist=playlist):
                self.assertEqual(self.status({
                    'status': 2, 'access': True, 'playbackUrl': playlist,
                }), Status.UNKNOWN)
                self.assertEqual(self.bot.lastInfo, {})

    def test_missing_access_is_not_assumed_private(self):
        self.assertEqual(self.status({'status': 2}), Status.UNKNOWN)

    def test_unrecognized_status_is_not_assumed_offline(self):
        self.assertEqual(self.status({'status': 99, 'access': True}), Status.UNKNOWN)

    def test_invalid_stream_shape_is_unknown(self):
        self.assertEqual(self.status([]), Status.UNKNOWN)

    def test_invalid_response_does_not_mark_account_nonexistent(self):
        for payload in (None, [], {'success': False}, {'success': True, 'response': None}):
            with self.subTest(payload=payload):
                self.response.json.return_value = payload
                self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)
                self.assertEqual(self.bot.lastInfo, {})

    def test_rate_limit_does_not_parse_error_body(self):
        self.response.status_code = 429
        self.assertEqual(self.bot.getStatus(), Status.RATELIMIT)
        self.response.json.assert_not_called()

    def test_http_failure_does_not_parse_error_body(self):
        self.response.status_code = 503
        self.assertEqual(self.bot.getStatus(), Status.UNKNOWN)
        self.response.json.assert_not_called()


if __name__ == '__main__':
    unittest.main()
