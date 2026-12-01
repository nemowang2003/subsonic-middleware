import hashlib
import os
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs
from xml.etree import ElementTree

import httpx
from starlette.testclient import TestClient

from subsonic_middleware.app import Settings, create_app
from subsonic_middleware.storage import Store


class AudioBytes(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"abcd"


class GatewayTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(
            dir=os.environ.get("SUBSONIC_TEST_TMPDIR"),
            prefix=f"subsonic-middleware-{date.today():%Y-%m-%d}-",
        )
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            "music", "secret", Path(directory.name) / "songs.sqlite3",
            (("byfuns", "https://primary.test/"), ("gdstudio", "https://backup.test/")),
            "https://catalog.test",
            ("cdn.test",),
        )
        self.calls = []
        self.client = self.enterContext(
            TestClient(create_app(self.settings, transport=httpx.MockTransport(self.upstream)))
        )

    def upstream(self, request):
        self.calls.append((request.url.host, request.url.path))
        if request.url.host == "catalog.test":
            artist = {"id": 789, "name": "歌手", "albumSize": 2, "picUrl": "https://cdn.test/artist.jpg"}
            album = {"id": 123, "name": "専輯", "artists": [artist], "size": 2,
                     "publishTime": 1577836800000, "picUrl": "https://cdn.test/album.jpg"}
            song = {"id": 123, "name": "曲名", "ar": [artist], "al": album, "dt": 60000}
            other = dict(song, id=456, name="別の曲")
            params = parse_qs(request.content.decode())
            if request.url.path == "/api/song/lyric":
                self.assertEqual(params["lv"], ["-1"])
                lyrics = {
                    "123": {"lrc": {"lyric": "\ufeff[ar:歌手]\n[offset:-15]\n[00:03.012]次の行\n"
                                             "[00:01.02][00:05]最初の & 行\n[00:04.1]"}},
                    "456": {"lrc": {"lyric": "[ti:曲名]\n時刻のない行\n二行目"}},
                    "789": {"nolyric": True},
                }[params["id"][0]]
                return httpx.Response(200, json={"code": 200, **lyrics})
            if request.url.path == "/api/search/get":
                kind = params["type"][0]
                result = {
                    "1": {"songs": [song, other]},
                    "10": {"albums": [album]},
                    "100": {"artists": [artist]},
                }[kind]
                if kind == "10":
                    self.assertEqual(params["offset"], ["2"])
                return httpx.Response(200, json={"code": 200, "result": result})
            if request.url.path == "/api/v1/album/123":
                return httpx.Response(200, json={"code": 200, "album": album, "songs": [song, other]})
            if request.url.path == "/api/artist/albums/789":
                offset = int(params["offset"][0])
                albums = [album] if offset == 0 else [dict(album, id=456)]
                return httpx.Response(200, json={"code": 200, "artist": artist, "hotAlbums": albums, "more": offset == 0})
            return httpx.Response(200, json={"code": 200, "songs": [song, other]})
        if request.url.host == "primary.test":
            return httpx.Response(504)
        if request.url.host == "backup.test":
            return httpx.Response(200, json={"url": "https://cdn.test/song.mp3", "size": 8})
        if request.url.path.endswith(".jpg"):
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, stream=AudioBytes())
        if request.headers.get("range") in ("bytes=0-0", "bytes=4-7"):
            first_byte = request.headers["range"] == "bytes=0-0"
            length = "1" if first_byte else "4"
            content_range = "bytes 0-0/8" if first_byte else "bytes 4-7/8"
            return httpx.Response(
                206, headers={"Content-Type": "audio/mpeg", "Content-Length": length,
                              "Content-Range": content_range}, stream=AudioBytes(),
            )
        return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, stream=AudioBytes())

    def call(self, endpoint, **params):
        return self.client.get(
            f"/rest/{endpoint}.view", params={"u": "music", "p": "secret", "f": "json", **params},
        ).json()["subsonic-response"]

    def test_playlist_survives_reopen_and_preserves_order(self):
        songs = self.call("search3", query="曲名", albumCount=0, artistCount=0)["searchResult3"]["song"]
        self.assertEqual([song["id"] for song in songs], ["123", "456"])
        response = self.client.post(
            "/rest/createPlaylist", content="u=music&p=secret&f=json&name=Test&songId=123&songId=456&songId=123",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).json()["subsonic-response"]
        playlist_id = response["playlist"]["id"]
        self.assertEqual(self.call("updatePlaylist", playlistId=playlist_id, songIndexToRemove=1,
                                   songIdToAdd=456, name="Renamed")["status"], "ok")
        playlist = Store(self.settings.database).playlist(playlist_id)
        self.assertEqual(playlist["name"], "Renamed")
        self.assertEqual([entry["id"] for entry in playlist["entry"]], ["123", "123", "456"])
        reorder = self.client.post(
            "/rest/createPlaylist", content=f"u=music&p=secret&f=json&playlistId={playlist_id}&songId=456&songId=123",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).json()["subsonic-response"]
        self.assertEqual([entry["id"] for entry in reorder["playlist"]["entry"]], ["456", "123"])
        self.assertEqual(self.call("deletePlaylist", id=playlist_id)["status"], "ok")
        self.assertEqual(self.call("getPlaylist", id=playlist_id)["error"]["code"], 70)

    def test_catalog_search_links_to_album_tracks_artist_albums_and_covers(self):
        result = self.call("search3", query="歌手", albumOffset=2)["searchResult3"]
        album_id = result["album"][0]["id"]
        artist_id = result["artist"][0]["id"]
        self.assertEqual(album_id, "album-123")
        self.assertEqual(artist_id, "artist-789")
        self.assertEqual(result["song"][0]["albumId"], album_id)
        self.assertEqual(result["song"][0]["artistId"], artist_id)
        self.assertNotIn("coverUrl", result["album"][0])
        album = self.call("getAlbum", id=album_id)["album"]
        self.assertEqual([song["id"] for song in album["song"]], ["123", "456"])
        self.assertEqual(album["duration"], 120)
        artist = self.call("getArtist", id=artist_id)["artist"]
        self.assertEqual([item["id"] for item in artist["album"]], [album_id, "album-456"])
        for cover in (album["coverArt"], artist["coverArt"]):
            response = self.client.get("/rest/getCoverArt", params={"u": "music", "p": "secret", "id": cover})
            self.assertEqual(response.headers["content-type"], "image/jpeg")

    def test_fallback_range_and_download(self):
        params = {"u": "music", "p": "secret", "id": "123"}
        response = self.client.get("/rest/stream", params=params, headers={"Range": "bytes=4-7"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers["content-range"], "bytes 4-7/8")
        self.assertEqual(response.headers["x-audio-source"], "gdstudio")
        self.assertEqual(response.content, b"abcd")
        self.assertIn(("primary.test", "/"), self.calls)
        download = self.client.get("/rest/download", params=params)
        self.assertEqual(download.content, b"abcd")
        self.assertTrue(download.headers["content-disposition"].endswith(".mp3"))
        self.assertEqual(self.calls.count(("primary.test", "/")), 1)

    def test_token_authentication_and_xml(self):
        token = hashlib.md5(b"secretsalt", usedforsecurity=False).hexdigest()
        response = self.client.get("/rest/ping", params={"u": "music", "t": token, "s": "salt"})
        self.assertIn('status="ok"', response.text)
        self.assertEqual(self.call("ping", p="bad")["error"]["code"], 40)
        anonymous = self.client.get("/rest/ping", params={"f": "json"}).json()
        self.assertEqual(anonymous["subsonic-response"]["error"]["code"], 40)

    def test_synchronized_lyrics_are_discoverable_and_encode_in_json_and_xml(self):
        self.assertIs(self.call("ping")["openSubsonic"], True)
        self.assertIn({"name": "songLyrics", "versions": [1]},
                      self.call("getOpenSubsonicExtensions")["openSubsonicExtensions"])
        lyrics = self.call("getLyricsBySongId", id="123")["lyricsList"]["structuredLyrics"]
        self.assertEqual(lyrics, [{"lang": "und", "offset": -15, "synced": True, "line": [
            {"start": 1020, "value": "最初の & 行"},
            {"start": 3012, "value": "次の行"},
            {"start": 4100, "value": ""},
            {"start": 5000, "value": "最初の & 行"},
        ]}])
        xml = self.client.get("/rest/getLyricsBySongId", params={"u": "music", "p": "secret", "id": "123"})
        root = ElementTree.fromstring(xml.content)
        line = root.find(".//{*}line")
        self.assertEqual(line.attrib, {"start": "1020"})
        self.assertEqual(line.text, "最初の & 行")
        self.assertEqual(self.calls, [("catalog.test", "/api/song/lyric")] * 2)

    def test_plain_and_missing_lyrics(self):
        plain = self.call("getLyricsBySongId", id="456")["lyricsList"]["structuredLyrics"]
        self.assertEqual(plain, [{"lang": "und", "synced": False, "line": [
            {"value": "時刻のない行"}, {"value": "二行目"},
        ]}])
        self.assertEqual(self.call("getLyricsBySongId", id="789")["lyricsList"], {"structuredLyrics": []})
        self.assertEqual(self.call("getLyricsBySongId", id="album-123")["error"]["code"], 10)

    def test_redirect_keeps_fallback_and_does_not_redirect_post_bodies(self):
        settings = replace(self.settings, media_mode="redirect")
        with TestClient(create_app(settings, transport=httpx.MockTransport(self.upstream)),
                        follow_redirects=False) as client:
            stream = client.get("/rest/stream", params={"u": "music", "p": "secret", "id": "123"},
                                headers={"Range": "bytes=4-7"})
            self.assertEqual(stream.status_code, 307)
            self.assertEqual(stream.headers["location"], "https://cdn.test/song.mp3")
            self.assertEqual(stream.headers["x-audio-source"], "gdstudio")
            self.assertEqual(stream.content, b"")
            self.assertIn(("primary.test", "/"), self.calls)
            download = client.post("/rest/download", data={"u": "music", "p": "secret", "id": "123"})
            self.assertEqual(download.status_code, 303)
            self.assertEqual(download.headers["location"], stream.headers["location"])

    def test_explicitly_disabled_auth_accepts_anonymous_requests(self):
        with patch.dict(os.environ, {"SUBSONIC_AUTH": "disabled"}, clear=True):
            settings = replace(Settings.from_env(), database=self.settings.database)
        with TestClient(create_app(settings, transport=httpx.MockTransport(self.upstream))) as client:
            response = client.get("/rest/ping.view", params={"f": "json"})
            self.assertEqual(response.json()["subsonic-response"]["status"], "ok")
            playlist = client.post("/rest/createPlaylist", data={"name": "Test", "f": "json"})
            self.assertEqual(playlist.json()["subsonic-response"]["playlist"]["owner"], "music")

    def test_auth_configuration_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "SUBSONIC_PASSWORD"):
                Settings.from_env()
        with patch.dict(os.environ, {"SUBSONIC_AUTH": "typo"}, clear=True):
            with self.assertRaisesRegex(ValueError, "SUBSONIC_AUTH"):
                Settings.from_env()

    def test_failed_download_is_not_saved_as_successful_audio(self):
        self.client.app.state.audio.providers = (self.settings.providers[0],)
        response = self.client.get("/rest/download", params={"u": "music", "p": "secret",
                                                               "id": "123", "f": "json"})
        self.assertEqual(response.status_code, 502)
        self.assertTrue(response.headers["content-type"].startswith("text/xml"))
        self.assertIn('status="failed"', response.text)
