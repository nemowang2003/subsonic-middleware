"""Single-user Subsonic gateway with on-demand metadata and audio."""

import argparse
import asyncio
import hashlib
import hmac
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from .lyrics import structured_lyrics
from .storage import Store
from .upstream import MEDIA_DOMAINS, NETEASE, RANGE, RESOLVERS, Audio, Catalog, UpstreamError

logger = logging.getLogger(__name__)
ID = re.compile(r"[1-9][0-9]{0,18}")
CATALOG_ID = re.compile(r"(album|artist)-([1-9][0-9]{0,18})")
SERVER_VERSION = "0.1.0"
MEDIA_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "etag", "last-modified")
MEDIA_METHODS = {"stream", "download", "getCoverArt"}
MEDIA_ERROR_STATUS = {10: 400, 40: 401, 50: 403, 70: 404}


@dataclass(frozen=True)
class Settings:
    username: str
    password: str
    database: Path
    providers: tuple[tuple[str, str], ...] = tuple(RESOLVERS.items())
    catalog_url: str = NETEASE
    media_domains: tuple[str, ...] = MEDIA_DOMAINS
    auth_required: bool = True
    media_mode: str = "proxy"

    @classmethod
    def from_env(cls):
        auth_mode = os.getenv("SUBSONIC_AUTH", "required")
        if auth_mode not in ("required", "disabled"):
            raise ValueError("SUBSONIC_AUTH must be required or disabled")
        password = os.getenv("SUBSONIC_PASSWORD", "")
        if auth_mode == "required" and not password:
            raise ValueError("Set SUBSONIC_PASSWORD before starting the server")
        media_mode = os.getenv("SUBSONIC_MEDIA_MODE", "proxy")
        if media_mode not in ("proxy", "redirect"):
            raise ValueError("SUBSONIC_MEDIA_MODE must be proxy or redirect")
        order = [name.strip() for name in os.getenv("SUBSONIC_SOURCES", "byfuns,gdstudio").split(",")]
        if any(name not in RESOLVERS for name in order) or len(order) != len(set(order)):
            raise ValueError("SUBSONIC_SOURCES must list distinct resolvers: byfuns,gdstudio")
        providers = []
        for name in order:
            url = os.getenv(f"SUBSONIC_{name.upper()}_URL", RESOLVERS[name])
            parsed = httpx.URL(url)
            if parsed.scheme != "https" or not parsed.host or parsed.userinfo:
                raise ValueError(f"The {name} resolver URL must use HTTPS")
            providers.append((name, url))
        return cls(
            os.getenv("SUBSONIC_USERNAME", "music"),
            password,
            Path(os.getenv("SUBSONIC_DATABASE", "subsonic.sqlite3")),
            tuple(providers),
            auth_required=auth_mode == "required",
            media_mode=media_mode,
        )


class SubsonicError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


def authorized(params, settings):
    if not settings.auth_required:
        return True
    username = params.get("u", "")
    if not hmac.compare_digest(username.encode(), settings.username.encode()):
        return False
    token, salt = params.get("t"), params.get("s")
    if token is not None or salt is not None:
        if not token or not salt:
            return False
        expected = hashlib.md5((settings.password + salt).encode(), usedforsecurity=False).hexdigest()
        return hmac.compare_digest(token.lower().encode(), expected.encode())
    password = params.get("p", "")
    if password.startswith("enc:"):
        try:
            password = bytes.fromhex(password[4:]).decode()
        except ValueError:
            return False
    return hmac.compare_digest(password.encode(), settings.password.encode())


def xml_fields(parent, fields):
    for key, value in fields.items():
        if isinstance(value, dict):
            xml_fields(ElementTree.SubElement(parent, key), value)
        elif isinstance(value, list):
            for entry in value:
                child = ElementTree.SubElement(parent, key)
                if isinstance(entry, dict):
                    xml_fields(child, entry)
                else:
                    child.text = str(entry)
        elif key == "value" and parent.tag == "line":
            parent.text = value
        elif value is not None:
            parent.set(key, str(value).lower() if isinstance(value, bool) else str(value))


def reply(params, payload=None, error=None, *, media_error=False):
    body = {
        "status": "failed" if error else "ok",
        "version": "1.16.1",
        "type": "subsonic-middleware",
        "serverVersion": SERVER_VERSION,
        "openSubsonic": True,
    }
    if error:
        body["error"] = {"code": error.code, "message": error.message}
    elif payload:
        body.update(payload)
    if params.get("f") == "json" and not media_error:
        return JSONResponse({"subsonic-response": body})
    root = ElementTree.Element("subsonic-response", xmlns="http://subsonic.org/restapi")
    xml_fields(root, body)
    return Response(
        ElementTree.tostring(root, encoding="utf-8", xml_declaration=True),
        media_type="text/xml" if media_error else "application/xml",
        status_code=MEDIA_ERROR_STATUS.get(error.code, 502) if media_error else 200,
    )


def track_id(value):
    if not value or not ID.fullmatch(value):
        raise SubsonicError(10, "A valid song ID is required")
    return value


def bounded_int(value, default, maximum):
    if value is None:
        return default
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise ValueError("Expected a non-negative integer")
    return min(int(value), maximum)


def public_metadata(item):
    return {key: value for key, value in item.items() if key != "coverUrl"}


def public_playlist(playlist, username, include_entries=False):
    result = {key: value for key, value in playlist.items() if key != "entry"}
    result["owner"] = username
    if include_entries:
        result["entry"] = [public_metadata(track) for track in playlist.get("entry", [])]
    return result


def media_response(response, extra_headers=None):
    headers = {name: response.headers[name] for name in MEDIA_HEADERS if name in response.headers}
    headers.update(extra_headers or {})

    async def chunks():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            await response.aclose()

    return StreamingResponse(chunks(), status_code=response.status_code, headers=headers)


def create_app(settings, *, transport=None):
    store = Store(settings.database)

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(9, connect=4),
            headers={"Accept-Encoding": "identity"},
            follow_redirects=False,
        ) as client:
            app.state.catalog = Catalog(client, settings.catalog_url)
            app.state.audio = Audio(client, settings.providers, settings.media_domains)
            yield

    async def track(catalog, song_id, *, cover=False):
        result = store.get_track(song_id)
        if result is None or cover and not result.get("coverUrl"):
            detail = await catalog.detail(song_id)
            if detail:
                store.save_tracks([detail])
                return detail
            if result is None:
                raise SubsonicError(70, "Song not found")
        return result

    async def search(catalog, params, response_key):
        query = params.get("query", "").strip()
        if len(query) > 200:
            raise ValueError("Search query is too long")
        results = {"song": [], "album": [], "artist": []}
        if query:
            kinds = tuple(results) if response_key == "searchResult3" else ("song",)
            requests = {}
            for kind in kinds:
                count = bounded_int(params.get(f"{kind}Count"), 20, 100)
                offset = bounded_int(params.get(f"{kind}Offset"), 0, 10000)
                if count:
                    requests[kind] = (offset, count)
            responses = await asyncio.gather(
                *(catalog.search(query, offset, count, kind) for kind, (offset, count) in requests.items()),
                return_exceptions=True,
            )
            errors = []
            for kind, response in zip(requests, responses, strict=True):
                if isinstance(response, UpstreamError):
                    errors.append(response)
                elif isinstance(response, BaseException):
                    raise response
                else:
                    results[kind] = response
            if errors and len(errors) == len(requests):
                raise errors[0]
            store.save_tracks(results["song"])
        else:
            count = bounded_int(params.get("songCount"), 20, 100)
            offset = bounded_int(params.get("songOffset"), 0, 10000)
            results["song"] = store.list_tracks(offset, count)
        return {response_key: {kind: [public_metadata(row) for row in rows] for kind, rows in results.items()}}

    async def catalog_item(catalog, item_id, *, kind=None, cover_only=False):
        match = CATALOG_ID.fullmatch(item_id or "")
        if not match or (kind is not None and kind != match[1]):
            raise SubsonicError(10, "A valid album or artist ID is required")
        result = await (
            catalog.album(match[2]) if match[1] == "album"
            else catalog.artist(match[2], include_albums=not cover_only)
        )
        if result is None:
            raise SubsonicError(70, "Album or artist not found")
        return result

    async def playlist_action(method, params, catalog):
        if method == "getPlaylists":
            return {"playlists": {"playlist": [public_playlist(p, settings.username) for p in store.playlists()]}}

        if method == "createPlaylist":
            song_ids = [track_id(value) for value in params.getlist("songId")]
            for song_id in dict.fromkeys(song_ids):
                await track(catalog, song_id)
            playlist = store.create_playlist(params.get("name"), song_ids, params.get("playlistId"))
            return {"playlist": public_playlist(playlist, settings.username, True)}

        playlist_id = params.get("playlistId") if method == "updatePlaylist" else params.get("id")
        if not playlist_id:
            raise SubsonicError(10, "Playlist ID is required")
        if method == "getPlaylist":
            playlist = store.playlist(playlist_id)
            if playlist is None:
                raise KeyError(playlist_id)
            return {"playlist": public_playlist(playlist, settings.username, True)}
        if method == "deletePlaylist":
            store.delete_playlist(playlist_id)
            return None

        song_ids = [track_id(value) for value in params.getlist("songIdToAdd")]
        public = params.get("public")
        if public is not None and public not in ("true", "false"):
            raise ValueError("public must be true or false")
        for song_id in dict.fromkeys(song_ids):
            await track(catalog, song_id)
        store.update_playlist(
            playlist_id,
            name=params.get("name"),
            comment=params.get("comment"),
            public=None if public is None else public == "true",
            remove=[bounded_int(value, 0, 999999999) for value in params.getlist("songIndexToRemove")],
            add=song_ids,
        )
        return None

    async def dispatch(request: Request, params, method):
        catalog = request.app.state.catalog
        audio = request.app.state.audio
        if method == "ping":
            return None
        if method in ("search2", "search3"):
            return await search(catalog, params, "searchResult" + method[-1])
        if method in ("getPlaylists", "getPlaylist", "createPlaylist", "updatePlaylist", "deletePlaylist"):
            return await playlist_action(method, params, catalog)
        if method == "getSong":
            return {"song": public_metadata(await track(catalog, track_id(params.get("id"))))}
        if method == "getLyricsBySongId":
            lrc = await catalog.lyrics(track_id(params.get("id")))
            return {"lyricsList": {"structuredLyrics": structured_lyrics(lrc)}}
        if method == "getAlbum":
            album, songs = await catalog_item(catalog, params.get("id"), kind="album")
            store.save_tracks(songs)
            return {"album": public_metadata(album) | {"song": [public_metadata(song) for song in songs]}}
        if method == "getArtist":
            artist, albums = await catalog_item(catalog, params.get("id"), kind="artist")
            return {"artist": public_metadata(artist) | {"album": [public_metadata(album) for album in albums]}}
        if method == "getCoverArt":
            item_id = params.get("id", "")
            if CATALOG_ID.fullmatch(item_id):
                cover_url = catalog.covers.get(item_id)
                if not cover_url:
                    item, _ = await catalog_item(catalog, item_id, cover_only=True)
                    cover_url = item.get("coverUrl")
            else:
                item = await track(catalog, track_id(item_id), cover=True)
                cover_url = item.get("coverUrl")
            if not cover_url:
                raise SubsonicError(70, "Cover art not found")
            return media_response(await audio.cover(cover_url))
        if method in ("stream", "download"):
            song = await track(catalog, track_id(params.get("id")))
            headers = {}
            byte_range = request.headers.get("range")
            if byte_range:
                if not RANGE.fullmatch(byte_range):
                    return Response(status_code=416)
                headers["Range"] = byte_range
                if request.headers.get("if-range"):
                    headers["If-Range"] = request.headers["if-range"]
            redirect = settings.media_mode == "redirect"
            if redirect and not byte_range:
                headers["Range"] = "bytes=0-0"
            provider, response = await audio.fetch(song, headers)
            extra = {"X-Audio-Source": provider}
            if redirect and response.status_code != 416:
                location = str(response.request.url)
                await response.aclose()
                return RedirectResponse(
                    location,
                    status_code=303 if request.method == "POST" else 307,
                    headers=extra | {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
            if method == "download" and response.status_code in (200, 206):
                mime = response.headers["content-type"].split(";", 1)[0].lower()
                extension = {"audio/mpeg": ".mp3", "audio/flac": ".flac", "application/flac": ".flac",
                             "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/ogg": ".ogg"}.get(mime, "")
                filename = song["title"] + extension
                extra["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(filename, safe="")
            return media_response(response, extra)
        if method == "getUser":
            username = params.get("username", settings.username)
            if username != settings.username:
                raise SubsonicError(50, "User access denied")
            return {"user": {"username": username, "streamRole": True, "downloadRole": True, "playlistRole": True}}
        if method == "getOpenSubsonicExtensions":
            return {"openSubsonicExtensions": [{"name": "songLyrics", "versions": [1]}]}
        if method == "getMusicFolders":
            return {"musicFolders": {"musicFolder": []}}
        if method in ("getArtists", "getIndexes", "getAlbumList", "getAlbumList2", "getRandomSongs", "getStarred", "getStarred2"):
            empty_keys = {"getArtists": "artists", "getIndexes": "indexes", "getAlbumList": "albumList",
                          "getAlbumList2": "albumList2", "getRandomSongs": "randomSongs",
                          "getStarred": "starred", "getStarred2": "starred2"}
            return {empty_keys[method]: {}}
        raise SubsonicError(0, "Endpoint not supported")

    async def rest(request: Request):
        method = request.path_params["method"].removesuffix(".view")
        params = request.query_params
        try:
            if request.method == "POST" and request.headers.get("content-type", "").split(";", 1)[0] == "application/x-www-form-urlencoded":
                async with request.form() as form:
                    params = FormData([*params.multi_items(), *form.multi_items()])
            if not authorized(params, settings):
                raise SubsonicError(40, "Wrong username or password")
            result = await dispatch(request, params, method)
            return result if isinstance(result, Response) else reply(params, result)
        except SubsonicError as exc:
            error = exc
        except KeyError:
            error = SubsonicError(70, "Playlist or song not found")
        except ValueError as exc:
            error = SubsonicError(10, str(exc))
        except (UpstreamError, httpx.HTTPError) as exc:
            logger.info("Upstream request failed (%s)", type(exc).__name__)
            error = SubsonicError(0, str(exc) if isinstance(exc, UpstreamError) else "Upstream service unavailable")
        return reply(params, error=error, media_error=method in MEDIA_METHODS)

    return Starlette(routes=[Route("/rest/{method}", rest, methods=["GET", "POST"])], lifespan=lifespan)


def main():
    parser = argparse.ArgumentParser(description="Serve NetEase search and on-demand audio via Subsonic")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4533)
    args = parser.parse_args()
    try:
        app = create_app(Settings.from_env())
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)
