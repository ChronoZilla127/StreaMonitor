import errno
import os
import re
import subprocess
import sys
from threading import Thread
from time import monotonic

import requests.cookies

from parameters import DEBUG, SEGMENT_TIME, CONTAINER, FFMPEG_PATH, FFMPEG_READRATE
from streamonitor.downloaders.ffmpeg import _format_return_code, _tail_file
from streamonitor.enums import Status


def _ffmpeg_input_has_no_video(details):
    details = details.lower()
    return 'stream map' in details and '0:v:0' in details and 'matches no streams' in details


def _playlist_failure_status(details):
    # An HLS reload failure can still produce a finalized MP4 and exit code 0.
    # Segment errors alone do not mean that the playlist needs a new key.
    if 'failed to reload playlist' not in details.lower():
        return None
    statuses = re.findall(r'(?:HTTP error|Server returned)\s+(401|404)\b', details, re.I)
    return int(statuses[-1]) if statuses else None


def getVideoFfmpegFlirt4Free(self, url, filename):
    cmd = [
        FFMPEG_PATH,
        '-user_agent', self.headers['User-Agent'],
    ]

    if type(self.cookies) is requests.cookies.RequestsCookieJar:
        cookies_text = ''
        for cookie in self.cookies:
            cookies_text += cookie.name + "=" + cookie.value + "; path=" + cookie.path + '; domain=' + cookie.domain + '\n'
        if len(cookies_text) > 10:
            cookies_text = cookies_text[:-1]
        cmd.extend([
            '-cookies', cookies_text
        ])

    if FFMPEG_READRATE:
        cmd.extend(['-readrate', f'{FFMPEG_READRATE!s}'])

    cmd.extend([
        '-seekable', '0',
        '-icy', '0',
        '-max_reload', '20',
        '-seg_max_retry', '20',
        '-m3u8_hold_counters', '20',
        '-i', url,
        '-map', '0:v:0',
        '-map', '0:a?',
        '-c', 'copy',
    ])

    suffix = ''
    if hasattr(self, 'filename_extra_suffix'):
        suffix = self.filename_extra_suffix

    if SEGMENT_TIME is not None:
        username = filename.rsplit('-', maxsplit=2)[0]
        cmd.extend([
            '-f', 'segment',
            '-reset_timestamps', '1',
            '-segment_time', str(SEGMENT_TIME),
            '-strftime', '1',
            f'{username}-%Y%m%d-%H%M%S{suffix}.{CONTAINER}'
        ])
    else:
        cmd.extend([
            os.path.splitext(filename)[0] + suffix + '.' + CONTAINER
        ])

    class _Stopper:
        def __init__(self):
            self.stop = False

        def pls_stop(self):
            self.stop = True

    stopping = _Stopper()
    error = False

    def execute(video_only=False):
        nonlocal error
        if video_only and (stopping.stop or not self.running or self.quitting):
            return
        process_cmd = cmd.copy()
        if video_only:
            audio_map = process_cmd.index('0:a?')
            process_cmd[audio_map - 1:audio_map + 1] = ['-an']
            output, extension = os.path.splitext(process_cmd[-1])
            process_cmd[-1] = output + '-video-only' + extension
        stderr_path = filename + ('.video-only' if video_only else '') + '.stderr.log'
        stderr = None
        process = None
        try:
            stderr = open(stderr_path, 'wb')
            startupinfo = None
            if sys.platform == "win32":
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            process = subprocess.Popen(
                args=process_cmd, stdin=subprocess.PIPE, stderr=stderr, stdout=subprocess.DEVNULL, startupinfo=startupinfo)
            started_at = monotonic()
            self.recordingProcessStarted()
        except OSError as e:
            if e.errno == errno.ENOENT:
                self.logger.error('FFMpeg executable not found!')
                error = True
                return
            self.logger.error("Got OSError, errno: " + str(e.errno))
            error = True
            return
        finally:
            if process is None and stderr is not None:
                stderr.close()

        while process.poll() is None:
            if stopping.stop:
                process.communicate(b'q')
                break
            try:
                process.wait(1)
            except subprocess.TimeoutExpired:
                pass

        if stderr is not None:
            stderr.close()

        details = _tail_file(stderr_path)
        http_status = _playlist_failure_status(details)
        if http_status and not stopping.stop and self.running and not self.quitting:
            self.handleRecordingPlaylistFailure(http_status, monotonic() - started_at)
            error = True
            return

        if process.returncode and process.returncode != 0 and process.returncode != 255:
            if (not video_only and 'sample rate not set' in details.lower()
                    and 'could not write header' in details.lower()
                    and not stopping.stop and self.running and not self.quitting
                    and self.sc == Status.PUBLIC):
                self.logger.warning(
                    'F4F audio parameters unavailable; retrying once without audio '
                    '(output filename ends in -video-only)'
                )
                execute(video_only=True)
                return
            return_code = _format_return_code(process.returncode)
            if details and _ffmpeg_input_has_no_video(details):
                self.logger.warning(
                    'F4F HLS input has no video stream; ending recording attempt'
                )
                self.sc = Status.OFFLINE
                error = True
                return
            if details:
                self.logger.error(
                    f'The process exited with an error. Return code: {return_code}\n{details}'
                )
            elif DEBUG:
                self.logger.error(
                    f'The process exited with an error. Return code: {return_code}. See {stderr_path}'
                )
            else:
                self.logger.error('The process exited with an error. Return code: ' + return_code)
            error = True
            return

        if not DEBUG:
            try:
                os.remove(stderr_path)
            except OSError:
                pass

    thread = Thread(target=execute)
    self.stopDownload = lambda: stopping.pls_stop()
    try:
        thread.start()
        thread.join()
    finally:
        self.stopDownload = None
    return not error
