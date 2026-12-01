"""NetEase metadata and independently configurable playback resolvers."""

import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)
NETEASE = "https://music.163.com"
RESOLVERS = {
    "byfuns": "https://api.byfuns.top/1/",
    "gdstudio": "https://music-api.gdstudio.xyz/api.php",
}
MEDIA_DOMAINS = ("music.126.net", "music.163.com")
SEARCH_TYPES = {"song": (1, "songs"), "album": (10, "albums"), "artist": (100, "artists")}
RANGE = re.compile(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)")
CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")


class UpstreamError(Exception):
    pass


def normalize_song(song):
    album = song.get("al") or song.get("album") or {}
    artists = song.get("ar") or song.get("artists") or []
    song_id = str(song["id"])
    result = {
        "id": song_id,
        "title": song["name"],
        "artist": ", ".join(artist["name"] for artist in artists),
        "album": album.get("name", ""),
        "duration": int((song.get("dt") or song.get("duration") or 0) / 1000),
        "coverArt": song_id,
        "isDir": False,
        "isVideo": False,
        "type": "music",
    }
    if album.get("picUrl"):
        result["coverUrl"] = album["picUrl"]
    if album.get("id"):
        result["albumId"] = f"album-{album['id']}"
    if artists and artists[0].get("id"):
        result["artistId"] = f"artist-{artists[0]['id']}"
    if song.get("no"):
        result["track"] = song["no"]
    return result


def normalize_album(album):
    album_id = f"album-{album['id']}"
    artists = album.get("artists") or ([album["artist"]] if album.get("artist") else [])
    release = datetime.fromtimestamp((album.get("publishTime") or 0) / 1000, UTC)
    result = {
        "id": album_id,
        "name": album["name"],
        "artist": ", ".join(artist["name"] for artist in artists),
        "coverArt": album_id,
        "songCount": album.get("size") or 0,
        "duration": 0,
        "created": release.isoformat(),
    }
    if album.get("publishTime"):
        result["year"] = release.year
    if artists and artists[0].get("id"):
        result["artistId"] = f"artist-{artists[0]['id']}"
    if album.get("picUrl"):
        result["coverUrl"] = album["picUrl"]
    return result


def normalize_artist(artist):
    artist_id = f"artist-{artist['id']}"
    result = {
        "id": artist_id,
        "name": artist["name"],
        "coverArt": artist_id,
        "albumCount": artist.get("albumSize") or 0,
    }
    if cover := artist.get("picUrl") or artist.get("img1v1Url"):
        result["coverUrl"] = cover
    return result


class Catalog:
    def __init__(self, client, base_url=NETEASE):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.covers = OrderedDict()

    def remember_covers(self, items):
        for item in items:
            if cover := item.get("coverUrl"):
                self.covers[item["id"]] = cover
                self.covers.move_to_end(item["id"])
        while len(self.covers) > 512:
            self.covers.popitem(last=False)

    async def _request(self, path, data, *, allow_missing=False):
        try:
            response = await self.client.post(self.base_url + path, data=data)
            if allow_missing and response.status_code == 404:
                return None
            response.raise_for_status()
            payload = response.json()
            if allow_missing and isinstance(payload, dict) and payload.get("code") == 404:
                return None
            if not isinstance(payload, dict) or payload.get("code") != 200:
                raise UpstreamError("NetEase rejected the metadata request")
            return payload
        except (httpx.HTTPError, ValueError) as exc:
            raise UpstreamError("NetEase metadata is unavailable") from exc

    async def search(self, query, offset, count, kind="song"):
        if count == 0:
            return []
        search_type, result_key = SEARCH_TYPES[kind]
        normalize = {"song": normalize_song, "album": normalize_album, "artist": normalize_artist}[kind]
        payload = await self._request(
            "/api/search/get",
            {"s": query, "type": search_type, "limit": count, "offset": offset},
        )
        results = [normalize(item) for item in (payload.get("result") or {}).get(result_key) or []]
        if kind != "song":
            self.remember_covers(results)
        return results

    async def detail(self, song_id):
        payload = await self._request("/api/v3/song/detail", {"c": '[{"id":' + song_id + '}]'})
        for song in payload.get("songs") or []:
            if str(song["id"]) == song_id:
                return normalize_song(song)
        return None

    async def lyrics(self, song_id):
        payload = await self._request(
            "/api/song/lyric", {"id": song_id, "lv": -1}, allow_missing=True,
        )
        if not payload or payload.get("nolyric") or payload.get("uncollected"):
            return ""
        lrc = payload.get("lrc")
        if isinstance(lrc, dict) and isinstance(lrc.get("lyric"), str):
            return lrc["lyric"]
        return ""

    async def album(self, album_id):
        payload = await self._request(f"/api/v1/album/{album_id}", {}, allow_missing=True)
        if not payload or not payload.get("album"):
            return None
        album = normalize_album(payload["album"])
        songs = [normalize_song(song) for song in payload.get("songs") or []]
        album["songCount"] = len(songs)
        album["duration"] = sum(song["duration"] for song in songs)
        self.remember_covers([album])
        return album, songs

    async def artist(self, artist_id, *, include_albums=True):
        limit = 100 if include_albums else 1
        offset = 0
        albums = {}
        while True:
            payload = await self._request(
                f"/api/artist/albums/{artist_id}", {"limit": limit, "offset": offset}, allow_missing=True,
            )
            if not payload or not payload.get("artist"):
                return None
            artist = normalize_artist(payload["artist"])
            self.remember_covers([artist])
            if not include_albums:
                return artist, []
            page = payload.get("hotAlbums") or []
            previous_count = len(albums)
            for item in page:
                album = normalize_album(item)
                albums[album["id"]] = album
            if not payload.get("more") or len(albums) == previous_count:
                results = list(albums.values())
                self.remember_covers(results)
                return artist, results
            offset += len(page)


@dataclass(frozen=True)
class Media:
    provider: str
    url: str
    expected_size: int | None = None


class Audio:
    def __init__(self, client, providers, media_domains=MEDIA_DOMAINS):
        self.client = client
        self.providers = providers
        self.media_domains = media_domains
        self.representations = OrderedDict()
        self.locks = [asyncio.Lock() for _ in range(32)]

    def _media_url(self, url):
        if not isinstance(url, str):
            raise UpstreamError("Resolver returned an invalid media URL")
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            if (
                parts.scheme in ("https", "http")
                and parts.username is None
                and parts.password is None
                and parts.port in (None, 443)
                and not parts.fragment
                and any(host == domain or host.endswith("." + domain) for domain in self.media_domains)
            ):
                return parts._replace(scheme="https").geturl()
        except ValueError:
            pass
        raise UpstreamError("Resolver returned an untrusted media URL")

    async def _resolve(self, name, endpoint, song_id):
        if name == "byfuns":
            params = {"id": song_id, "level": "standard"}
        else:
            params = {"types": "url", "source": "netease", "id": song_id, "br": 128}
        response = await self.client.get(endpoint, params=params)
        response.raise_for_status()
        if name == "byfuns":
            return Media(name, self._media_url(response.text.strip()))
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("url") or payload.get("freeTrialInfo"):
            raise UpstreamError("Resolver did not return a full track")
        size = payload.get("size")
        return Media(name, self._media_url(payload["url"]), size if isinstance(size, int) and size > 0 else None)

    async def open(self, media, headers, content_prefix):
        request = self.client.build_request("GET", media.url, headers=headers)
        response = await self.client.send(request, stream=True)
        mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if response.status_code == 416 and "Range" in headers and content_prefix == "audio/":
            return response
        if response.status_code not in (200, 206) or not (
            mime.startswith(content_prefix)
            or content_prefix == "audio/" and mime in ("application/octet-stream", "application/flac")
        ):
            await response.aclose()
            raise UpstreamError("CDN did not return the requested media")
        return response

    async def _open_audio(self, media, track, headers):
        response = await self.open(media, headers, "audio/")
        if response.status_code == 416:
            return response
        content_range = CONTENT_RANGE.fullmatch(response.headers.get("content-range", ""))
        length = response.headers.get("content-length", "")
        total = int(content_range[3]) if content_range else int(length) if length.isdecimal() else None
        if content_range:
            start, end, total = (int(value) for value in content_range.groups())
            if not 0 <= start <= end < total or (length.isdecimal() and int(length) != end - start + 1):
                await response.aclose()
                raise UpstreamError("CDN returned an invalid byte range")
        if (
            "Range" in headers and "If-Range" not in headers and response.status_code != 206
            or response.status_code == 206 and content_range is None
            or total == 0
            or media.expected_size and total and media.expected_size != total
            # Both configured resolvers request standard quality. A tiny object for
            # a long track can be a preview even when a resolver omits that flag.
            or total and track["duration"] >= 90 and total < track["duration"] * 4000
        ):
            await response.aclose()
            raise UpstreamError("CDN returned an incompatible or truncated audio representation")
        return response

    async def fetch(self, track, headers):
        async with self.locks[int(track["id"]) % len(self.locks)]:
            return await self._fetch(track, headers)

    async def _fetch(self, track, headers):
        song_id = track["id"]
        cached = self.representations.get(song_id)
        rejected = set()
        continuing = "Range" in headers and not headers["Range"].startswith("bytes=0-")
        if cached and (continuing or cached[0] > time.monotonic()):
            media = cached[1]
            try:
                return media.provider, await self._open_audio(media, track, headers)
            except (UpstreamError, httpx.HTTPError):
                if continuing:
                    raise UpstreamError("Audio source changed, restart playback or download")
                rejected.add(media.provider)

        for provider, endpoint in self.providers:
            if provider in rejected:
                continue
            try:
                media = await self._resolve(provider, endpoint, song_id)
                response = await self._open_audio(media, track, headers)
            except (UpstreamError, httpx.HTTPError, ValueError) as exc:
                logger.info("Audio provider %s failed for track %s (%s)", provider, song_id, type(exc).__name__)
                continue
            self.representations[song_id] = (time.monotonic() + 900, media)
            self.representations.move_to_end(song_id)
            if len(self.representations) > 256:
                self.representations.popitem(last=False)
            return provider, response
        raise UpstreamError("No configured source returned playable audio")

    async def cover(self, url):
        return await self.open(Media("netease", self._media_url(url)), {}, "image/")
