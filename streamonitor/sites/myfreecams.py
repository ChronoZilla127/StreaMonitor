import json
import random
import re
import urllib.parse
import uuid
import warnings
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import InsecureRequestWarning
from websocket import WebSocketException, create_connection

from streamonitor.bot import Bot
from streamonitor.enums import Status
from streamonitor.downloaders.ffmpeg import getVideoFfmpeg


class MyFreeCams(Bot):
    site = 'MyFreeCams'
    siteslug = 'MFC'
    status_request_attempts = 3
    status_request_timeout = (10, 20)
    retry_initial = 15
    retry_max = 120
    status_poll_interval = 30

    def __init__(self, username):
        super().__init__(username)
        self.attrs = {}
        self.videoUrl = None
        self.getVideo = self._downloadVideo

    def _downloadVideo(self, bot, url, filename):
        started = monotonic()
        try:
            return getVideoFfmpeg(bot, url, filename)
        finally:
            self.videoUrl = None
            finished = monotonic()
            if finished - started < 60:
                failures = min(getattr(self, '_short_downloads', 0) + 1, 4)
                self._short_downloads = failures
                delay = min(self.retry_initial * 2 ** (failures - 1), self.retry_max)
                self.defer_download_attempt(delay)
                self._download_retry_at = finished + delay
            else:
                self._short_downloads = 0
                self._download_retry_at = 0

    def getPlaylistVariants(self, url=None, m3u_data=None):
        # Keep transient CDN failures in the status diagnostic instead of logging
        # an error on every poll. The status loop logs changes once.
        if m3u_data is None:
            try:
                response = self.session.get(url, headers=self.headers, cookies=self.cookies, timeout=20)
            except requests.exceptions.RequestException as e:
                self._playlist_failure = f'playlist request failed: {type(e).__name__}'
                return None
            if response.status_code != 200:
                self._playlist_failure = f'playlist unavailable (HTTP {response.status_code})'
                return None
            m3u_data = response.text
        return super().getPlaylistVariants(url, m3u_data=m3u_data)

    def getWebsiteURL(self):
        return "https://www.myfreecams.com/#" + self.username

    def _unknownStatus(self, reason):
        if reason != getattr(self, '_last_unknown_reason', None):
            self._last_unknown_reason = reason
            if getattr(self, 'sc', None) == Status.UNKNOWN:
                self.previous_status = None
        return Status.UNKNOWN

    def status(self):
        if self.sc == Status.UNKNOWN and getattr(self, '_last_unknown_reason', None):
            return f'Unknown error: {self._last_unknown_reason}'
        return super().status()

    def getVideoUrl(self, refresh=False):
        if not refresh:
            return self.videoUrl

        if 'data-cam-preview-model-id-value' not in self.attrs:
            return None

        sid = self.attrs['data-cam-preview-server-id-value']
        mid = 100000000 + int(self.attrs['data-cam-preview-model-id-value'])
        a = 'a_' if self.attrs['data-cam-preview-is-wzobs-value'] == 'true' else ''
        playlist_url = f"https://previews.myfreecams.com/hls/NxServer/{sid}/ngrp:mfc_{a}{mid}.f4v_mobile_mhp1080_previewurl/playlist.m3u8"
        try:
            r = self.session.get(playlist_url, timeout=20)
        except requests.exceptions.SSLError:
            try:
                # MFC preview CDN can serve an expired certificate; keep the bypass scoped here.
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', InsecureRequestWarning)
                    r = self.session.get(playlist_url, timeout=20, verify=False)
            except requests.exceptions.RequestException as e:
                self.logger.warning(f'Failed to fetch MFC preview playlist: {e}')
                return None
        except requests.exceptions.RequestException as e:
            self.logger.warning(f'Failed to fetch MFC preview playlist: {e}')
            return None
        if r.status_code != 200:
            return None
        return self.getWantedResolutionPlaylist(playlist_url, m3u_data=r.text)

    def _getGuestRoomInfo(self, servers):
        # Query the public room state using the site's anonymous chat protocol.
        hosts = [host for host, protocol in servers.get('websocket_servers', {}).items()
                 if protocol == 'rfc6455' and re.fullmatch(r'wchat\d+', host)]
        if not hosts or not re.fullmatch(r'\w+', self.username):
            raise ValueError('missing chat server or invalid username')
        host = random.choice(hosts)
        with closing(create_connection(f'wss://{host}.myfreecams.com/fcsl', timeout=10,
                                       origin='https://www.myfreecams.com')) as conn:
            conn.send('hello fcserver\n\0')
            conn.send(f'1 0 0 20071025 0 {uuid.uuid4().hex}@guest:guest\n')
            buffer = ''
            deadline = monotonic() + 20
            while monotonic() < deadline:
                conn.settimeout(max(0.1, deadline - monotonic()))
                chunk = conn.recv()
                if not chunk:
                    raise ValueError('chat connection closed before room response')
                buffer += chunk.decode('utf-8') if isinstance(chunk, bytes) else chunk
                if len(buffer) > 1048576:
                    raise ValueError('chat response too large')
                while len(buffer) >= 6:
                    size = int(buffer[:6])
                    if size <= 0 or size > 1048576:
                        raise ValueError('invalid chat message size')
                    if len(buffer) < size + 6:
                        break
                    message, buffer = buffer[6:size + 6], buffer[size + 6:]
                    parts = urllib.parse.unquote(message).strip().split(' ', 5)
                    if parts[0] == '1':
                        conn.send(f'10 0 0 20 0 {self.username}\n')
                    elif parts[0] == '10' and len(parts) == 6:
                        data = json.loads(parts[5])
                        if not isinstance(data, dict) or str(data.get('nm', '')).casefold() != self.username.casefold():
                            raise ValueError('room response does not match username')
                        return data
            raise ValueError('chat room response timed out')

    def _getStatusWithoutPreview(self):
        self.attrs, self.videoUrl = {}, None
        stage = 'server configuration request'
        try:
            if monotonic() - getattr(self, '_server_config_at', float('-inf')) >= 300:
                response = self.session.get('https://www.myfreecams.com/_js/serverconfig.js',
                                            timeout=self.status_request_timeout)
                response.raise_for_status()
                self._server_config = response.json()
                self._server_config_at = monotonic()
            servers = self._server_config
            stage = 'guest room lookup'
            room = self._getGuestRoomInfo(servers)
            state = room.get('vs')
            if state in (12, 13):
                return Status.PRIVATE
            # RX_IDLE (90) is connected without a broadcasting video state.
            if state in (2, 90, 127):
                return Status.OFFLINE
            if state != 0:
                value = state if isinstance(state, int) else 'missing or invalid'
                return self._unknownStatus(f'unrecognized room state vs={value}')
            server_id = str(room.get('u', {}).get('camserv', ''))
            host = servers.get('h5video_servers', {}).get(server_id)
            prefix = ''
            if not host:
                host = servers.get('wzobs_servers', {}).get(server_id)
                prefix = 'a_'
            if not host or not re.fullmatch(r'[a-zA-Z0-9-]+', host):
                value = server_id if server_id.isdigit() else 'missing or invalid'
                return self._unknownStatus(f'public room has no supported video server (camserv={value})')
            model_id = int(room['uid']) + 100000000
            playlist = (f'https://{host}.myfreecams.com/NxServer/'
                        f'ngrp:mfc_{prefix}{model_id}.f4v_mobile/playlist.m3u8')
            stage = 'public playlist lookup'
            self.videoUrl = self.getWantedResolutionPlaylist(playlist)
            if self.videoUrl:
                return Status.PUBLIC
            return self._unknownStatus(getattr(self, '_playlist_failure', None)
                                       or 'public room has no usable video playlist')
        except (requests.exceptions.RequestException, OSError, ValueError, KeyError, WebSocketException) as e:
            response = getattr(e, 'response', None)
            http = f' (HTTP {response.status_code})' if response is not None else ''
            return self._unknownStatus(f'{stage} failed: {type(e).__name__}{http}')

    def getStatus(self):
        # The main loop checks the download deadline before using videoUrl.
        # Avoid fetching/logging the same resolution during that cooldown.
        if monotonic() < getattr(self, '_download_retry_at', 0):
            return Status.PUBLIC
        if monotonic() < getattr(self, '_status_retry_at', 0):
            return getattr(self, '_status_retry_status', Status.UNKNOWN)
        self.attrs, self.videoUrl = {}, None
        self._playlist_failure = None
        status = self._getStatus()
        if status == Status.UNKNOWN:
            failures = min(getattr(self, '_status_failures', 0) + 1, 4)
            self._status_failures = failures
            self._status_retry_status = Status.UNKNOWN
            self._status_retry_at = monotonic() + min(self.retry_initial * 2 ** (failures - 1), self.retry_max)
        elif status == Status.RATELIMIT:
            self._status_retry_status = Status.RATELIMIT
            self._status_retry_at = monotonic() + self._rate_limit_delay
            self._last_unknown_reason = None
        else:
            self._status_failures = 0
            self._status_retry_status = status
            self._status_retry_at = (monotonic() + self.status_poll_interval
                                     if status in (Status.OFFLINE, Status.PRIVATE) else 0)
            if status == Status.PUBLIC:
                self._share_rate_limits = 0
            self._last_unknown_reason = None
        return status

    def _getStatus(self):
        url = f'https://share.myfreecams.com/{self.username}'
        for attempt in range(1, self.status_request_attempts + 1):
            try:
                r = self.session.get(url, timeout=self.status_request_timeout)
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if attempt == self.status_request_attempts:
                    return self._unknownStatus(
                        f'Share request failed after {attempt} attempts: {type(e).__name__}'
                    )

                delay = 2 ** (attempt - 1)
                self.logger.warning(
                    f'MFC status request failed (attempt {attempt}/'
                    f'{self.status_request_attempts}); retrying in {delay}s: {e}'
                )
                self._sleep(delay)

        if r.status_code == 429:
            # Keep the budget across brief offline responses; otherwise a single
            # non-429 response immediately restores aggressive retries.
            failures = min(getattr(self, '_share_rate_limits', 0) + 1, 4)
            self._share_rate_limits = failures
            delay = min(self.sleep_on_ratelimit * 2 ** (failures - 1), 900)
            retry_after = r.headers.get('Retry-After', '')
            try:
                seconds = int(retry_after)
            except (TypeError, ValueError):
                try:
                    seconds = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    seconds = 0
            self._rate_limit_delay = max(delay, seconds)
            return Status.RATELIMIT
        if r.status_code == 404:
            # A model can broadcast publicly without a Share page. Confirm the
            # room state rather than treating a missing Share profile as offline.
            return self._getStatusWithoutPreview()
        if r.status_code != 200:
            return self._unknownStatus(f'Share page returned HTTP {r.status_code}')

        doc = r.content
        parsed_doc = BeautifulSoup(doc, 'html.parser')
        params = parsed_doc.find(class_='campreview')

        # Missing Share previews do not establish the live room's state.
        # Some online models have a Share page without a preview at all.
        if not params:
            return self._getStatusWithoutPreview()

        startpos = doc.find(b'https://www.myfreecams.com/php/tracking.php?')
        if startpos < 0:
            return self._unknownStatus('preview page is missing its tracking URL')

        endpos = doc.find(b'"', startpos)
        if endpos < 0:
            return self._unknownStatus('preview page has an invalid tracking URL')

        url = urllib.parse.urlparse(doc[startpos:endpos])
        qs = urllib.parse.parse_qs(url.query)
        if b'model_id' not in qs:
            return self._unknownStatus('preview page is missing model_id')

        self.attrs = params.attrs
        self.videoUrl = self.getVideoUrl(refresh=True)
        if self.videoUrl:
            return Status.PUBLIC
        # A missing preview can also mean a transition or a CDN failure.
        # Only the room state can establish whether the show is private.
        return self._getStatusWithoutPreview()
