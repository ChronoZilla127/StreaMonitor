import itertools
import json
import os.path
import random
import re
import requests
import base64
import hashlib
from time import monotonic
from urllib.parse import quote

from streamonitor.bot import RoomIdBot
from streamonitor.downloaders.hls import getVideoNativeHLS
from streamonitor.enums import Status, Gender, COUNTRIES


class StripChat(RoomIdBot):
    site = 'StripChat'
    siteslug = 'SC'

    bulk_update = True
    status_request_attempts = 3
    status_request_timeout = (10, 20)
    status_lookup_retry_delay = 60
    _static_data = None
    _mouflon_cache_filename = 'stripchat_mouflon_keys.json'
    _mouflon_keys: dict = None
    _cached_keys: dict[str, bytes] = None
    _PRIVATE_STATUSES = frozenset(["private", "groupShow", "p2p", "virtualPrivate", "p2pVoice"])
    _OFFLINE_STATUSES = frozenset(["off", "idle"])

    _GENDER_MAP = {
        'female': Gender.FEMALE,
        'male': Gender.MALE,
        'maleFemale': Gender.BOTH
    }

    if os.path.exists(_mouflon_cache_filename):
        with open(_mouflon_cache_filename) as f:
            try:
                if not isinstance(_mouflon_keys, dict):
                    _mouflon_keys = {}
                _mouflon_keys.update(json.load(f))
                print('Loaded StripChat mouflon key cache')
            except Exception as e:
                print('Error loading mouflon key cache:', e)

    def __init__(self, username, room_id=None):
        self._last_lookup_status = None
        self._next_status_lookup_at = 0
        if StripChat._static_data is None:
            StripChat._static_data = {}
            try:
                self.getInitialData()
            except Exception as e:
                print('Error initializing StripChat static data:', e)

        super().__init__(username, room_id)
        if self.room_id is None and self._last_lookup_status != Status.NOTEXIST:
            # A rejected request does not establish that the account is missing.
            self.sc = Status.NOTRUNNING
        self._id = None
        self.vr = False
        self.getVideo = lambda _, url, filename: getVideoNativeHLS(
            self,
            url,
            filename,
            lambda content: StripChat.m3u_decoder(content, self.logger),
        )

    @classmethod
    def getInitialData(cls):
        session = requests.Session()
        r = session.get('https://stripchat.com/api/front/v3/config/static', headers=cls.headers)
        if r.status_code != 200:
            raise Exception("Failed to fetch static data from StripChat")
        StripChat._static_data = r.json().get('static')

    @classmethod
    def m3u_decoder(cls, content, logger=None):
        _mouflon_filename = 'media.mp4'

        def _decode(encrypted_b64: str, key: str) -> str:
            if cls._cached_keys is None:
                cls._cached_keys = {}
            hash_bytes = cls._cached_keys[key] if key in cls._cached_keys \
                else cls._cached_keys.setdefault(key, hashlib.sha256(key.encode("utf-8")).digest())
            encrypted_data = base64.b64decode(encrypted_b64 + "==")
            return bytes(a ^ b for (a, b) in zip(encrypted_data, itertools.cycle(hash_bytes))).decode("utf-8")

        psch, pkey, pdkey = StripChat._getMouflonFromM3U(content)

        if pdkey is None:
            message = 'Failed to decode StripChat HLS playlist: missing mouflon decryption key'
            if pkey:
                message += f' for pkey {pkey}'
            if logger:
                logger.error(message)
            return None

        if psch == 'v1':
            _mouflon_file_attr = "#EXT-X-MOUFLON:FILE:"
        elif psch == 'v2':
            _mouflon_file_attr = "#EXT-X-MOUFLON:URI:"
        else:
            if logger:
                logger.error(f'Failed to decode StripChat HLS playlist: unsupported mouflon scheme {psch}')
            return None

        decoded = ''
        lines = content.splitlines()
        last_decoded_file = None
        for line in lines:
            if line.startswith(_mouflon_file_attr):
                if psch == 'v1':
                    last_decoded_file = _decode(line[len(_mouflon_file_attr):], pdkey)
                elif psch == 'v2':
                    uri = line[len(_mouflon_file_attr):]
                    encoded_part = uri.split('_')[-2]
                    decoded_part = _decode(encoded_part[::-1], pdkey)
                    last_decoded_file = uri.replace(encoded_part, decoded_part).split('/', maxsplit=4)[4]
            elif line.endswith(_mouflon_filename) and last_decoded_file:
                decoded += (line.replace(_mouflon_filename, last_decoded_file)) + '\n'
                last_decoded_file = None
            else:
                decoded += line + '\n'
        return decoded

    @classmethod
    def getMouflonDecKey(cls, pkey):
        if cls._mouflon_keys is None:
            cls._mouflon_keys = {}
        if pkey in cls._mouflon_keys:
            return cls._mouflon_keys[pkey]
        # else: find pdkey
        return None

    @staticmethod
    def _getMouflonFromM3U(m3u8_doc):
        _start = 0
        _needle = '#EXT-X-MOUFLON:'
        while _needle in (_doc := m3u8_doc[_start:]):
            _mouflon_start = _doc.find(_needle)
            if _mouflon_start > 0:
                _mouflon = _doc[_mouflon_start:m3u8_doc.find('\n', _mouflon_start)].strip().split(':')
                psch = _mouflon[2]
                pkey = _mouflon[3]
                pdkey = StripChat.getMouflonDecKey(pkey)
                if pdkey:
                    return psch, pkey, pdkey
            _start += _mouflon_start + len(_needle)
        return None, None, None

    def getWebsiteURL(self):
        return "https://stripchat.com/" + self.username

    def getVideoUrl(self):
        return self.getWantedResolutionPlaylist(None)

    def getPlaylistVariants(self, url=None, m3u_data=None):
        hosts = ['org', 'com', 'net']
        random.shuffle(hosts)
        result = None
        attempts = []
        status_codes = []
        for host_suffix in hosts:
            url = "https://edge-hls.{host}/hls/{id}{vr}/master/{id}{vr}{auto}.m3u8".format(
                    host='doppiocdn.' + host_suffix,
                    id=self.room_id,
                    vr='_vr' if self.vr else '',
                    auto='_auto' if not self.vr else ''
                )
            try:
                result = self.session.get(url, headers=self.headers, cookies=self.cookies, timeout=20)
            except requests.exceptions.RequestException as e:
                attempts.append(f'{host_suffix}:{e}')
                continue
            attempts.append(f'{host_suffix}:HTTP {result.status_code}')
            status_codes.append(result.status_code)
            if result.status_code == 200:
                break
        if result is None or result.status_code != 200:
            if status_codes and all(status_code in (404, 410) for status_code in status_codes):
                self.sc = Status.OFFLINE
                self.logger.warning(f'StripChat playlist is unavailable on all hosts: {", ".join(attempts)}')
                return None
            if status_codes and all(status_code == 403 for status_code in status_codes):
                self.sc = Status.PRIVATE
                self.logger.warning(f'StripChat playlist is private on all hosts: {", ".join(attempts)}')
                return None
            if 429 in status_codes:
                self.sc = Status.RATELIMIT
                self.ratelimit = True
                self.logger.warning(f'StripChat playlist is rate limited: {", ".join(attempts)}')
                return None
            self.logger.error(f'Failed to fetch StripChat playlist from all hosts: {", ".join(attempts)}')
            return None
        m3u8_doc = result.content.decode("utf-8")
        psch, pkey, pdkey = StripChat._getMouflonFromM3U(m3u8_doc)
        if pdkey is None:
            if pkey:
                self.log(f'Failed to get mouflon decryption key for pkey {pkey}')
            else:
                self.log('Failed to get mouflon decryption key; playlist did not expose a pkey')
            return []
        variants = super().getPlaylistVariants(m3u_data=m3u8_doc)
        return [variant | {'url': f'{variant["url"]}{"&" if "?" in variant["url"] else "?"}psch={psch}&pkey={pkey}'}
                for variant in variants]

    @staticmethod
    def uniq(length=16):
        chars = ''.join(chr(i) for i in range(ord('a'), ord('z')+1))
        chars += ''.join(chr(i) for i in range(ord('0'), ord('9')+1))
        return ''.join(random.choice(chars) for _ in range(length))

    def _getStatusData(self, username):
        model_id = self.room_id if username == self.username else None
        if model_id is None and username.isnumeric():
            model_id = username
        if model_id is None:
            model_id = self._resolveRoomId(username)
            if model_id is None:
                if self._last_lookup_status == Status.NOTEXIST:
                    return {'error': 'Not Found'}
                return None
            if username == self.username:
                self.room_id = model_id
        return self._requestStatusJson(
            f'https://stripchat.com/api/front/v2/models/{model_id}/cam'
        )

    def _resolveRoomId(self, username):
        data = self._requestStatusJson(
            f'https://stripchat.com/api/front/users/user-ids/{quote(username, safe="")}'
        )
        self._last_lookup_status = None
        if data is None:
            return None
        model_id = data.get('id')
        if isinstance(model_id, (str, int)) and not isinstance(model_id, bool):
            if str(model_id).isdigit() and int(model_id) > 0:
                return str(model_id)
        if data.get('error') == 'Not Found':
            self._last_lookup_status = Status.NOTEXIST
        else:
            self.logger.warning('StripChat username lookup did not return a valid ID')
        return None

    def _requestStatusJson(self, url):
        self._next_status_lookup_at = monotonic() + self.status_lookup_retry_delay
        for attempt in range(1, self.status_request_attempts + 1):
            try:
                r = self.session.get(
                    f'{url}?uniq={StripChat.uniq()}',
                    headers=self.headers,
                    timeout=self.status_request_timeout
                )
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                if attempt == self.status_request_attempts:
                    self.logger.warning(
                        f'StripChat status request failed after {attempt} attempts: {e}'
                    )
                    return None

                delay = 2 ** (attempt - 1)
                self.logger.warning(
                    f'StripChat status request failed (attempt {attempt}/'
                    f'{self.status_request_attempts}); retrying in {delay}s: {e}'
                )
                session_headers = self.session.headers.copy()
                session_cookies = self.session.cookies.copy()
                self.session.close()
                self.session = requests.Session()
                self.session.headers.update(session_headers)
                self.session.cookies.update(session_cookies)
                self._sleep(delay)

        if not r.ok:
            self.logger.warning(
                'StripChat status request failed: HTTP %s', r.status_code,
            )
            if r.status_code != 404:
                return None

        try:
            data = r.json()
        except requests.exceptions.JSONDecodeError:
            self.logger.warning('Failed to parse StripChat status response')
            return None
        if not isinstance(data, dict):
            self.logger.warning('StripChat status response has an unexpected JSON structure')
            return None
        return data

    def _update_lastInfo(self, data):
        if data is None:
            return None
        if 'cam' not in data:
            if 'error' in data:
                error = data['error']
                if error == 'Not Found':
                    return Status.NOTEXIST
                self.logger.warn(f'Status returned error: {error}')
            return Status.UNKNOWN

        user = data.get('user')
        if not isinstance(user, dict) or not isinstance(user.get('user'), dict):
            return Status.UNKNOWN

        self.lastInfo = {'model': data['user']['user']}
        if isinstance(data['cam'], dict):
            self.lastInfo |= data['cam']
        return None

    def getRoomIdFromUsername(self, username):
        if username == self.username and self.room_id is not None:
            return self.room_id
        return self._resolveRoomId(username)

    def getUsernameFromRoomId(self, room_id):
        data = self._getStatusData(room_id)
        self._last_lookup_status = self._update_lastInfo(data)
        if data is None or self._last_lookup_status:
            return None
        return self.lastInfo.get('model', {}).get('username')

    def getStatus(self):
        data = self._getStatusData(self.username)
        if data is None:
            return Status.UNKNOWN

        error = self._update_lastInfo(data)
        if error:
            return error

        if self.room_id is None and self.lastInfo['model'].get('id') is not None:
            self.room_id = str(self.lastInfo['model']['id'])

        if 'user' in data and 'user' in data['user']:
            model_data = data['user']['user']
            if model_data.get('gender'):
                self.gender = StripChat._GENDER_MAP.get(model_data.get('gender'))

            if model_data.get('country'):
                self.country = model_data.get('country', '').upper()
            elif model_data.get('languages'):
                for lang in model_data['languages']:
                    if lang.upper() in COUNTRIES:
                        self.country = lang.upper()
                        break

        status = self.lastInfo['model'].get('status')
        if (status == "public" and self.lastInfo.get("isCamAvailable")
                and self.lastInfo.get("isCamActive", True)):
            return Status.PUBLIC
        if status in self._PRIVATE_STATUSES:
            return Status.PRIVATE
        if status in self._OFFLINE_STATUSES:
            return Status.OFFLINE
        if self.lastInfo['model'].get('isDeleted') is True:
            return Status.NOTEXIST
        if data['user'].get('isGeoBanned') is True:
            return Status.RESTRICTED
        self.logger.warn(f'Got unknown status: {status}')
        return Status.UNKNOWN

    @classmethod
    def getStatusBulk(cls, streamers):
        model_ids = {}
        for streamer in streamers:
            if not isinstance(streamer, StripChat):
                continue
            if streamer.room_id:
                model_ids[streamer.room_id] = streamer
            elif monotonic() >= streamer._next_status_lookup_at:
                streamer.setStatus(streamer.getStatus())

        base_url = 'https://stripchat.com/api/front/models/list?'
        batch_num = 100
        data_map = {}
        model_id_list = list(model_ids)
        for _batch_ids in [model_id_list[i:i+batch_num] for i in range(0, len(model_id_list), batch_num)]:
            session = requests.Session()
            session.headers.update(cls.headers)
            r = session.get(base_url + '&'.join(f'modelIds[]={model_id}' for model_id in _batch_ids), timeout=10)

            try:
                data = r.json()
            except requests.exceptions.JSONDecodeError:
                print('Failed to parse JSON response')
                return
            data_map |= {str(model['id']): model for model in data.get('models', [])}

        for model_id, streamer in model_ids.items():
            model_data = data_map.get(model_id)
            if not model_data:
                streamer.setStatus(Status.OFFLINE)
                continue
            if model_data.get('gender'):
                streamer.gender = cls._GENDER_MAP.get(model_data.get('gender'))
            if model_data.get('country'):
                streamer.country = model_data.get('country', '').upper()
            status = model_data.get('status')
            if status == "public":
                if model_data.get("isOnline", model_data.get("isCamAvailable", True)):
                    streamer.setStatus(Status.PUBLIC)
                else:
                    streamer.setStatus(Status.OFFLINE)
            elif status in cls._PRIVATE_STATUSES:
                streamer.setStatus(Status.PRIVATE)
            elif status in cls._OFFLINE_STATUSES:
                streamer.setStatus(Status.OFFLINE)
            else:
                print(f'[{streamer.siteslug}] {streamer.username}: Bulk update got unknown status: {status}')
                streamer.setStatus(Status.UNKNOWN)
