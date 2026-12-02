import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from websocket import WebSocketConnectionClosedException, WebSocketTimeoutException
from streamonitor.downloaders import fmp4s_wss as vr


class WebSocketRecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / 'recording.mp4'
        self.raw = self.output.with_suffix('.tmp.mp4')
        self.bot = SimpleNamespace(debug=Mock())
        self.received = None

    def capture(self, messages, fail_mux=False):
        connection = Mock()
        incoming = iter(['{"url":"stream/qual"}', *messages])

        def receive():
            message = next(incoming)
            if isinstance(message, Exception):
                raise message
            return message() if callable(message) else message

        connection.recv.side_effect = receive

        def mux(**kwargs):
            self.received = self.raw.read_bytes()
            if fail_mux:
                raise OSError('injected mux failure')
            self.output.write_bytes(self.received)

        ffmpeg = Mock()
        ffmpeg.return_value.run.side_effect = mux
        with patch.object(vr, 'create_connection', return_value=connection), \
                patch.object(vr, 'FFmpeg', ffmpeg), patch.object(vr, 'CONTAINER', 'mp4'), \
                patch.object(vr, 'SEGMENT_TIME', None), patch.object(vr, 'DEBUG', False):
            result = vr.getVideoWSSVR(self.bot, 'fmp4s://example.invalid/live', str(self.output))
        return result, ffmpeg, connection

    def test_text_control_frames_are_not_written_as_video(self):
        result, _, conn = self.capture([b'init', '{"message":"ping"}', 'other control', b'media', ''])
        self.assertTrue(result)
        self.assertEqual(self.received, b'initmedia')
        self.assertFalse(self.raw.exists())
        conn.close.assert_called_once()
        self.assertIsNone(self.bot.stopDownload)

    def test_timeout_saves_partial_video_and_reports_failure(self):
        result, _, _ = self.capture([b'partial', WebSocketTimeoutException('timed out')])
        self.assertFalse(result)
        self.assertEqual(self.output.read_bytes(), b'partial')
        self.assertTrue(all(isinstance(call.args[0], str) for call in self.bot.debug.call_args_list))

    def test_closed_connection_finishes_without_appending_another_session(self):
        result, _, _ = self.capture([b'video', WebSocketConnectionClosedException('closed')])
        self.assertTrue(result)
        self.assertEqual(self.received, b'video')

    def test_unexpected_worker_exception_is_reported(self):
        result, _, _ = self.capture([b'partial', RuntimeError('unexpected')])
        self.assertFalse(result)
        self.assertEqual(self.received, b'partial')

    def test_no_media_does_not_run_ffmpeg(self):
        result, ffmpeg, _ = self.capture([''])
        self.assertFalse(result)
        ffmpeg.assert_not_called()

    def test_failed_mux_retains_temporary_video(self):
        result, _, _ = self.capture([b'video', ''], fail_mux=True)
        self.assertFalse(result)
        self.assertEqual(self.raw.read_bytes(), b'video')

    def test_handshake_failure_does_not_report_success(self):
        connection = Mock()
        connection.recv.return_value = 'not json'
        with patch.object(vr, 'create_connection', return_value=connection):
            self.assertFalse(vr.getVideoWSSVR(self.bot, 'wss://example.invalid', str(self.output)))

    def test_stop_finishes_received_media(self):
        def stop():
            self.bot.stopDownload()
            return b'last frame'

        result, _, _ = self.capture([b'first frame', stop])
        self.assertTrue(result)
        self.assertEqual(self.received, b'first framelast frame')


FFMPEG = os.environ.get('DREAMCAM_TEST_FFMPEG', shutil.which('ffmpeg'))
FFPROBE = os.environ.get('DREAMCAM_TEST_FFPROBE', shutil.which('ffprobe'))


@unittest.skipUnless(FFMPEG and FFPROBE, 'FFmpeg and FFprobe required')
class ActualRemuxTests(unittest.TestCase):
    def test_fmp4_with_text_messages_remuxes_to_readable_video(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source.mp4'
            target = Path(directory) / 'recording.mp4'
            subprocess.run([FFMPEG, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=64x64:rate=10', '-t', '1', '-c:v', 'libx264',
                            '-movflags', 'empty_moov+frag_keyframe', str(source)], check=True)
            connection = Mock()
            connection.recv.side_effect = ['{"url":"stream/qual"}', source.read_bytes(),
                                           '{"message":"ping"}', '']
            bot = SimpleNamespace(debug=Mock())
            with patch.object(vr, 'create_connection', return_value=connection), \
                    patch.object(vr, 'FFMPEG_PATH', FFMPEG), patch.object(vr, 'CONTAINER', 'mp4'), \
                    patch.object(vr, 'SEGMENT_TIME', None), patch.object(vr, 'DEBUG', False):
                self.assertTrue(vr.getVideoWSSVR(bot, 'wss://example.invalid', str(target)))
            probe = subprocess.run([FFPROBE, '-v', 'error', '-count_packets', '-show_entries',
                                    'stream=codec_name,nb_read_packets', '-of', 'json', str(target)],
                                   capture_output=True, text=True, check=True)
            self.assertIn('h264', probe.stdout)
            self.assertIn('"10"', probe.stdout)
            self.assertFalse(target.with_suffix('.tmp.mp4').exists())


if __name__ == '__main__':
    unittest.main()
