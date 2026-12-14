from collections import deque
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from threading import Lock
from time import monotonic, time
from urllib.parse import urlsplit

from requests.exceptions import RequestException

from streamonitor.bot import RoomIdBot
from streamonitor.downloaders.ffmpeg import getVideoFfmpeg
from streamonitor.enums import Status


class _FanslyApiLimiter:
    """One request budget for all FL bots in this process, including lookups."""

    def __init__(self):
        self.lock = Lock()
        self.next_request = 0.0
        self.until = 0.0
        self.delay = 0
        self.last_limit = None
        self.recovered_since = None
        self.request_times = deque()

    def _trim_requests(self, now):
        while self.request_times and self.request_times[0] <= now - 60:
            self.request_times.popleft()

    def recent_requests(self):
        with self.lock:
            self._trim_requests(monotonic())
            return len(self.request_times)

    def remaining(self):
        with self.lock:
            return max(0, self.until - monotonic())

    def acquire(self):
        with self.lock:
            now = monotonic()
            if now < max(self.until, self.next_request):
                return False
            # Conservative local spacing, not a claim about Fansly's quota.
            self.next_request = now + 2
            self._trim_requests(now)
            self.request_times.append(now)
            return True

    def limited(self, retry_after):
        with self.lock:
            now = monotonic()
            self.delay = min(max(180, self.delay * 2), 1800)
            wait = self.delay
            if isinstance(retry_after, str):
                retry_after = retry_after.strip()
                try:
                    if retry_after.isascii() and retry_after.isdigit():
                        server_wait = int(retry_after)
                    else:
                        retry_at = parsedate_to_datetime(retry_after)
                        if retry_at.tzinfo is None:
                            retry_at = retry_at.replace(tzinfo=timezone.utc)
                        server_wait = retry_at.timestamp() - time()
                    wait = max(wait, float(server_wait))
                except (ValueError, TypeError, OverflowError):
                    pass
            self.until = max(self.until, now + wait)
            self.last_limit = now
            self.recovered_since = None
            return self.until - now

    def succeeded(self):
        with self.lock:
            now = monotonic()
            # An occasional HTTP 200 must not erase repeated 429 history.
            if self.last_limit is not None and now >= self.until:
                if self.recovered_since is None:
                    self.recovered_since = now
                elif now - self.recovered_since >= 300:
                    self.delay = 0
                    self.last_limit = None
                    self.recovered_since = None


_API_LIMITER = _FanslyApiLimiter()


class _FanslyStatus(Enum):
    WAITING_API = 102


def _get_video_fansly(bot, url, filename):
    started = monotonic()
    try:
        return getVideoFfmpeg(bot, url, filename)
    finally:
        elapsed = monotonic() - started
        # A normal ffmpeg exit can also mean a stalled/ended HLS input.
        bot._next_status_poll = 0
        bot._cached_status = Status.UNKNOWN
        bot.lastInfo = {}
        bot._require_progress = True
        bot._progress_edge = None
        if bot.running and not bot.quitting:
            if elapsed < 60:
                bot._short_restart_delay = min(max(10, bot._short_restart_delay * 2), 60)
                bot.defer_download_attempt(bot._short_restart_delay)
                bot.logger.warning(
                    'FL recorder ended after %.1fs; refreshing channel and checking HLS progress '
                    'before retry (minimum %ss)', elapsed, bot._short_restart_delay,
                )
            else:
                bot._short_restart_delay = 0


class FanslyLive(RoomIdBot):
    site = 'FanslyLive'
    siteslug = 'FL'
    status_messages = {
        **RoomIdBot.status_messages,
        _FanslyStatus.WAITING_API: 'Waiting for Fansly API slot',
    }
    _next_status_poll = 0.0
    _cached_status = Status.UNKNOWN
    _lookup_failed = False
    _api_wait_status = Status.UNKNOWN
    _api_deferred = False
    _require_progress = False
    _progress_edge = None
    _short_restart_delay = 0
    _wait_reason = None
    status_poll_interval = 30

    def __init__(self, username, room_id=None):
        super().__init__(username, room_id)
        self.getVideo = _get_video_fansly
        if self._lookup_failed:
            self.sc = self._api_wait_status

    def getWebsiteURL(self):
        return 'https://fansly.com/live/' + self.username

    def _sleep(self, seconds):
        # Bot.run initializes the offline timer above its long-offline threshold.
        # A pending request is not proof of a long offline period.
        if self.sc == _FanslyStatus.WAITING_API:
            seconds = min(seconds, self.sleep_on_offline)
        elif self.sc == Status.UNKNOWN:
            seconds = min(seconds, self.sleep_on_error)
        super()._sleep(seconds)

    def _handle_rate_limit(self, response, source='API'):
        delay = _API_LIMITER.limited(response.headers.get('Retry-After', ''))
        self.lastInfo = {}
        self._next_status_poll = 0
        self.logger.warning(
            'Fansly %s HTTP 429: FL API/preflight cooldown %.0fs; '
            'local API requests in last 60s: %s', source, delay, _API_LIMITER.recent_requests(),
        )
        return Status.RATELIMIT

    def _request_api(self, path):
        self._api_wait_status = Status.UNKNOWN
        self._api_deferred = False
        if not _API_LIMITER.acquire():
            self._api_deferred = True
            self._api_wait_status = _FanslyStatus.WAITING_API
            if _API_LIMITER.remaining():
                self._api_wait_status = Status.RATELIMIT
            return None
        try:
            response = self.session.get('https://apiv3.fansly.com/api/v1/' + path, timeout=20)
        except RequestException as error:
            self.logger.debug('Fansly API request failed (%s)', type(error).__name__)
            return None
        if response.status_code != 200:
            self.logger.debug('Fansly API %s: HTTP %s', path.split('?')[0].split('/')[0], response.status_code)
        if response.status_code == 429:
            self._api_wait_status = self._handle_rate_limit(response)
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get('success') is not True:
            return None
        _API_LIMITER.succeeded()
        return data

    def _lookup(self, query):
        data = self._request_api('account?' + query + '&ngsw-bypass=true')
        rows = data.get('response') if data else None
        self._lookup_failed = not isinstance(rows, list)
        return rows if isinstance(rows, list) else []

    def getUsernameFromRoomId(self, room_id):
        for account in self._lookup('ids=' + str(room_id)):
            if isinstance(account, dict) and str(account.get('id')) == str(room_id):
                return account.get('username')
        return None

    def getRoomIdFromUsername(self, username):
        for account in self._lookup('usernames=' + username):
            if isinstance(account, dict) and str(account.get('username', '')).lower() == username.lower():
                self.username = account['username']
                return account.get('id')
        return None

    def _remember_status(self, status):
        self._cached_status = status
        self._next_status_poll = monotonic() + self.status_poll_interval
        return status

    def getStatus(self):
        if _API_LIMITER.remaining():
            self.lastInfo = {}
            self._next_status_poll = 0
            return Status.RATELIMIT
        if monotonic() < self._next_status_poll:
            return self._cached_status
        self.lastInfo = {}
        if self.room_id is None:
            self.room_id = self.getRoomIdFromUsername(self.username)
            if self.room_id is None:
                if self._lookup_failed:
                    if self._api_deferred:
                        return self._api_wait_status
                    return self._remember_status(self._api_wait_status)
                return self._remember_status(Status.NOTEXIST)
            # The lookup used the request slot. Query the channel on a later loop.
            return _FanslyStatus.WAITING_API

        data = self._request_api('streaming/channel/' + str(self.room_id) + '?ngsw-bypass=true')
        if data is None:
            if self._api_deferred or self._api_wait_status == Status.RATELIMIT:
                return self._api_wait_status
            return self._remember_status(Status.UNKNOWN)
        info = data.get('response')
        if not isinstance(info, dict) or not info:
            return self._remember_status(Status.UNKNOWN)
        stream = info.get('stream')
        if stream is None:
            return self._remember_status(Status.OFFLINE)
        if not isinstance(stream, dict):
            return self._remember_status(Status.UNKNOWN)
        if stream.get('status') == 1:
            return self._remember_status(Status.OFFLINE)
        if stream.get('status') == 2:
            if stream.get('access') is False:
                return self._remember_status(Status.PRIVATE)
            if stream.get('access') is True and stream.get('playbackUrl'):
                self.lastInfo = info
                return self._remember_status(Status.PUBLIC)
        return self._remember_status(Status.UNKNOWN)

    def _playlist(self, url):
        try:
            response = self.session.get(url, headers=self.headers, cookies=self.cookies, timeout=20)
            if response.status_code == 429:
                self.sc = self._handle_rate_limit(response, source='HLS')
                return None
            if response.status_code != 200:
                self._wait_for_media('playlist HTTP ' + str(response.status_code))
                return None
            if not response.text.lstrip().startswith('#EXTM3U'):
                self._wait_for_media('invalid HLS response')
                return None
            return self._load_m3u8(response.text)
        except (RequestException, ValueError, KeyError):
            self._wait_for_media('playlist request or parsing failed')
            return None

    def _wait_for_media(self, reason):
        self.sc = Status.UNKNOWN
        if self._wait_reason != reason:
            self.logger.info('FL waiting for usable live media: %s', reason)
            self._wait_reason = reason
        return None

    def getVideoUrl(self):
        if _API_LIMITER.remaining():
            self.sc = Status.RATELIMIT
            return None
        url = self.lastInfo.get('stream', {}).get('playbackUrl')
        if not url:
            return self._wait_for_media('no playback URL')
        master = self._playlist(url)
        if master is None:
            return None
        selected = self.getWantedResolutionPlaylist(url, m3u_data=master)
        if not selected:
            return self._wait_for_media('no matching resolution')
        media = self._playlist(selected) if master.is_variant else master
        if media is None:
            return None
        if media.is_endlist or not media.segments:
            return self._wait_for_media('ended or empty playlist')
        if self._require_progress:
            edge = (media.media_sequence + len(media.segments) - 1,
                    urlsplit(media.segments[-1].uri).path)
            previous = self._progress_edge
            self._progress_edge = edge
            if previous is None or edge == previous:
                return self._wait_for_media('playlist has not advanced since recorder exit')
            self._require_progress = False
        self._wait_reason = None
        return selected
