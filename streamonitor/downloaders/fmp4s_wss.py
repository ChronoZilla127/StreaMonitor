import json
import os
import subprocess
from threading import Thread
from websocket import create_connection, WebSocketConnectionClosedException
from contextlib import closing, ExitStack
from ffmpy import FFmpeg, FFRuntimeError
from parameters import DEBUG, CONTAINER, SEGMENT_TIME, FFMPEG_PATH


def getVideoWSSVR(self, url, filename):
    self.stopDownloadFlag = False
    error = False
    url = url.replace('fmp4s://', 'wss://')

    suffix = ''
    if hasattr(self, 'filename_extra_suffix'):
        suffix = self.filename_extra_suffix

    basefilename = filename[:-len('.' + CONTAINER)]
    filename = basefilename + suffix + '.' + CONTAINER
    tmpfilename = basefilename + '.tmp.mp4'

    def debug_(message):
        self.debug(str(message), filename + '.log')

    def execute():
        nonlocal error
        try:
            with open(tmpfilename, 'wb') as outfile:
                if not self.stopDownloadFlag:
                    with closing(create_connection(url, timeout=10)) as conn:
                        conn.send('{"url":"stream/hello","version":"0.0.1"}')
                        while not self.stopDownloadFlag:
                            t = conn.recv()
                            try:
                                tj = json.loads(t)
                                if 'url' in tj:
                                    if tj['url'] == 'stream/qual':
                                        conn.send('{"quality":"test","url":"stream/play","version":"0.0.1"}')
                                        debug_('Connection opened')
                                        break
                                if 'message' in tj:
                                    if tj['message'] == 'ping':
                                        debug_('Server is not ready or there was a change')
                                        error = True
                                        return
                            except (ValueError, TypeError):
                                debug_('Failed to open the connection')
                                error = True
                                return

                        while not self.stopDownloadFlag:
                            message = conn.recv()
                            if isinstance(message, bytes):
                                outfile.write(message)
                            elif message == '':
                                # websocket-client returns empty text for a close frame.
                                break
                            else:
                                # Text frames are control messages, never MP4 data.
                                debug_('Received WebSocket text control message')
        except WebSocketConnectionClosedException:
            # End this capture rather than append a new MP4 initialization on reconnect.
            debug_('WebSocket connection closed; finishing current capture')
        except Exception as exc:
            # Exceptions in a worker thread do not propagate through join().
            error = True
            debug_('Error when downloading: ' + str(exc))

    def terminate():
        self.stopDownloadFlag = True

    process = Thread(target=execute)
    self.stopDownload = terminate
    try:
        process.start()
        process.join()
    finally:
        self.stopDownload = None

    if not os.path.exists(tmpfilename) or os.path.getsize(tmpfilename) == 0:
        debug_('No video data received')
        return False

    # Post-processing
    try:
        output_str = '-c:a copy -c:v copy'
        if SEGMENT_TIME is not None:
            output_str += f' -f segment -reset_timestamps 1 -segment_time {str(SEGMENT_TIME)}'
            filename = basefilename + '_%03d' + suffix + '.' + CONTAINER
        with ExitStack() as stack:
            stdout = stack.enter_context(open(filename + '.postprocess_stdout.log', 'w+')) if DEBUG else subprocess.DEVNULL
            stderr = stack.enter_context(open(filename + '.postprocess_stderr.log', 'w+')) if DEBUG else subprocess.DEVNULL
            ff = FFmpeg(executable=FFMPEG_PATH, global_options='-nostdin -n',
                        inputs={tmpfilename: '-ignore_editlist 1'}, outputs={filename: output_str})
            ff.run(stdout=stdout, stderr=stderr)
        os.remove(tmpfilename)
    except (FFRuntimeError, OSError) as exc:
        debug_('Post-processing failed; temporary video retained: ' + str(exc))
        return False

    if error:
        debug_('Partial recording saved after download error')
    return not error
