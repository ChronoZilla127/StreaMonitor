from streamonitor.bot import RoomIdBot
from streamonitor.enums import Status


class FanslyLive(RoomIdBot):
    site = 'FanslyLive'
    siteslug = 'FL'

    def getWebsiteURL(self):
        return "https://fansly.com/live/" + self.username

    def getVideoUrl(self):
        return self.getWantedResolutionPlaylist(self.lastInfo['stream']['playbackUrl'])

    def getUsernameFromRoomId(self, room_id):
        r = self.session.get(f'https://apiv3.fansly.com/api/v1/account?ids={room_id}&ngsw-bypass=true')
        data = r.json()
        for streamer in data.get('response', []):
            if streamer.get('id') == room_id:
                self.username = streamer['username']
                return streamer.get('username')
        return None

    def getRoomIdFromUsername(self, username):
        r = self.session.get(f'https://apiv3.fansly.com/api/v1/account?usernames={username}&ngsw-bypass=true')
        data = r.json()
        for streamer in data.get('response', []):
            if streamer.get('username').lower() == username.lower():
                self.username = streamer['username']
                return streamer.get('id')
        return None

    def getStatus(self):
        self.lastInfo = {}
        if self.room_id is None:
            self.room_id = self.getRoomIdFromUsername(self.username)
        if self.room_id is None:
            return Status.NOTEXIST

        r = self.session.get(
            f'https://apiv3.fansly.com/api/v1/streaming/channel/{self.room_id}?ngsw-bypass=true',
            timeout=20,
        )
        if r.status_code == 429:
            return Status.RATELIMIT
        if r.status_code != 200:
            return Status.UNKNOWN
        data = r.json()
        if not isinstance(data, dict) or data.get('success') is not True:
            return Status.UNKNOWN

        info = data.get('response')
        if not isinstance(info, dict) or not info:
            return Status.UNKNOWN

        stream = info.get('stream')
        if stream is None:
            return Status.OFFLINE
        if not isinstance(stream, dict):
            return Status.UNKNOWN

        if stream.get('status') == 1:
            return Status.OFFLINE
        if stream.get('status') == 2:
            if stream.get('access') is False:
                return Status.PRIVATE
            if stream.get('access') is True and stream.get('playbackUrl'):
                self.lastInfo = info
                return Status.PUBLIC
        return Status.UNKNOWN
