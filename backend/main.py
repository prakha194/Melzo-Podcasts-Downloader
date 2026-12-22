import base64
import hashlib
import hmac
import html
import json
import os
import pathlib
import re
import shutil
import tempfile
import time
from urllib.parse import parse_qs, urlparse

import requests
import yt_dlp
from Crypto.Cipher import DES
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

# ------------------------------------------------------------------
# Config
# ------------------------------------------------------------------
VERSION = "1.2.0"
SECRET = os.getenv("TOKEN_SECRET", "melzo-dev-secret-change-me").encode()
TOKEN_TTL = 6 * 3600

JIO_API = "https://www.jiosaavn.com/api.php"
JIO_DES_KEY = b"38346591"
JIO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)
JIO_HEADERS = {
    "User-Agent": JIO_UA,
    "Accept": "application/json",
    "Accept-Language": "en-IN,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.jiosaavn.com/",
    "Origin": "https://www.jiosaavn.com",
}

POT_URL = "http://127.0.0.1:4416"

YDL_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "retries": 1,
    "socket_timeout": 15,
    "extractor_args": {
        "youtube": {},
        # the plugin reads its own provider key, a sibling of "youtube", not a key inside it,
        # and the value is the URL itself (a list), not "base_url=<url>"
        "youtubepot-bgutilhttp": {"base_url": [POT_URL]},
    },
    "js_runtimes": {"node": {"path": "/usr/bin/node"}},
}

# Load cookies from Render env var (mobile-friendly, no secret file needed)
_cookie_text = os.getenv("YTDL_COOKIES_CONTENT", "").strip()
if _cookie_text:
    _cookie_path = "/tmp/ytdl-cookies.txt"
    pathlib.Path(_cookie_path).write_text(_cookie_text, encoding="utf-8")
    YDL_BASE["cookiefile"] = _cookie_path

YDL_INFO = {**YDL_BASE, "skip_download": True}

# Spotify exclusive podcasts
SPOTIFY_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
SPOTIFY_SP_DC = os.getenv("SPOTIFY_SP_DC", "").strip()

# ------------------------------------------------------------------
# App
# ------------------------------------------------------------------
app = FastAPI(title="Melzo Backend", version=VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ------------------------------------------------------------------
# Signed proxy tokens
# ------------------------------------------------------------------
def make_token(url: str, headers: dict | None = None, filename: str = "", ttl: int = TOKEN_TTL) -> str:
    payload = {
        "u": url,
        "h": headers or {},
        "f": filename or "",
        "e": int(time.time()) + ttl,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(SECRET, b64.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}"


def verify_token(token: str) -> dict | None:
    try:
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(SECRET, b64.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
        if data.get("e", 0) < time.time():
            return None
        return data
    except Exception:
        return None


# ------------------------------------------------------------------
# URL source detection
# ------------------------------------------------------------------
def detect_source(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    if host.endswith("youtube.com") or host.endswith("youtu.be"):
        return "youtube"
    if host.endswith("jiosaavn.com"):
        return "jiosaavn"
    if host.endswith("spotify.com") or url.startswith("spotify:episode:"):
        return "spotify"
    return None


# ==================================================================
# JioSaavn
# ==================================================================
def jio_extract_parts(url: str):
    m = re.search(r"/song/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "song", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/album/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "album", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/playlist/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "playlist", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/artist/([^/]+)/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "artist", m.group(2), m.group(1).replace("-", " ")

    m = re.search(r"/s/([A-Za-z0-9_-]{4,})", url)
    if m:
        return "song", m.group(1), None

    qs = parse_qs(urlparse(url).query)
    if "song" in qs:
        return "song", qs["song"][0], None

    return None, None, None


def jio_des_decrypt(text: str) -> str:
    if not text:
        return ""
    raw = base64.b64decode(text + "=" * (-len(text) % 4))
    dec = DES.new(JIO_DES_KEY, DES.MODE_ECB).decrypt(raw)
    pad = dec[-1]
    if 1 <= pad <= 8:
        dec = dec[:-pad]
    url = dec.decode("utf-8", "ignore").strip()
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def jio_api_call(params: dict, timeout: int = 12):
    r = requests.get(JIO_API, params=params, headers=JIO_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def jio_details(song_id: str) -> dict | None:
    if not song_id:
        return None

    # 1. song.getDetails
    for ctx in ("web6dot0", "android"):
        try:
            body = jio_api_call({
                "__call": "song.getDetails",
                "pids": song_id,
                "_format": "json",
                "_marker": 0,
                "api_version": 4,
                "ctx": ctx,
                "cc": "in",
            })
            songs = body.get("songs") or {}
            if isinstance(songs, dict):
                song = songs.get(song_id) or (list(songs.values())[0] if songs else None)
                if song:
                    return song
            elif isinstance(songs, list) and songs:
                return songs[0]
        except Exception:
            pass

    # 2. webapi.get fallback
    try:
        body = jio_api_call({
            "__call": "webapi.get",
            "token": song_id,
            "type": "song",
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
            "cc": "in",
        })
        songs = body.get("songs")
        if isinstance(songs, list) and songs:
            return songs[0]
    except Exception:
        pass

    return None


def jio_album_details(token: str) -> dict:
    return jio_api_call({
        "__call": "album.getAlbumDetails",
        "albumid": token,
        "_format": "json",
        "_marker": 0,
        "api_version": 4,
        "ctx": "web6dot0",
    })


def jio_playlist_details(token: str) -> dict:
    return jio_api_call({
        "__call": "playlist.getDetails",
        "listid": token,
        "_format": "json",
        "_marker": 0,
        "api_version": 4,
        "ctx": "web6dot0",
    })


def jio_artist_details(token: str) -> dict:
    return jio_api_call({
        "__call": "artist.getArtistPageDetails",
        "artistId": token,
        "_format": "json",
        "_marker": 0,
        "api_version": 4,
        "ctx": "web6dot0",
    })


def jio_search_results(query: str, limit: int = 10) -> list:
    body = jio_api_call({
        "__call": "search.getResults",
        "q": query,
        "_format": "json",
        "_marker": 0,
        "api_version": 4,
        "ctx": "web6dot0",
        "p": 1,
        "n": limit,
    })
    results = body.get("results") or []
    if isinstance(results, dict):
        results = results.get("results") or []
    return results


def jio_build_url(base_url: str, kbps: int) -> str:
    m = re.search(r"_(12|48|96|160|320)\.(mp4|aac|mp3)(?=[?#]|$)", base_url, re.I)
    if not m:
        return base_url
    return base_url[: m.start()] + f"_{kbps}.{m.group(2)}" + base_url[m.end():]


def jio_song_payload(song: dict, base: str) -> dict | None:
    if not song:
        return None

    song_id = song.get("id")
    if not song_id:
        return None

    info = song.get("more_info") or {}
    enc = info.get("encrypted_media_url") or song.get("encrypted_media_url")

    if not enc and song_id:
        more = jio_details(song_id)
        if more:
            song = more
            info = song.get("more_info") or {}
            enc = info.get("encrypted_media_url") or song.get("encrypted_media_url")

    if not enc:
        return None

    try:
        base_url = jio_des_decrypt(enc)
    except Exception:
        return None

    base_url = base_url.split("?")[0].replace("preview.saavncdn.com", "aac.saavncdn.com")

    try:
        duration = int(float(info.get("duration") or song.get("duration") or 0))
    except Exception:
        duration = 0

    supports_320 = str(info.get("320kbps") or song.get("320kbps") or "").lower() == "true"
    max_kbps = 320 if supports_320 else 160

    title = html.unescape(song.get("title") or song.get("song") or "Unknown")
    qualities = []

    for kbps in (320, 160, 96):
        if kbps > max_kbps:
            continue
        stream_url = jio_build_url(base_url, kbps)
        size = int(kbps * 1000 / 8 * duration) if duration else 0

        token = make_token(
            stream_url,
            headers={"User-Agent": JIO_UA, "Referer": "https://www.jiosaavn.com/"},
            filename=f"{title}.m4a",
        )

        qualities.append({
            "label": f"{kbps} kbps",
            "kbps": kbps,
            "format": "m4a",
            "size": size,
            "playable": True,
            "downloadable": True,
            "stream_url": f"{base}/api/proxy?t={token}",
            "download_url": f"{base}/api/proxy?t={token}&dl=1",
        })

    if not qualities:
        return None

    image = (info.get("image") or song.get("image") or "").replace("150x150", "500x500").replace("50x50", "500x500")

    return {
        "id": song_id,
        "title": title,
        "artist": html.unescape(
            info.get("primary_artists") or song.get("subtitle") or info.get("singers") or ""
        ),
        "album": html.unescape(info.get("album") or song.get("album") or ""),
        "duration": duration,
        "image": image,
        "qualities": qualities,
    }


def analyze_jiosaavn(url: str, base: str) -> dict:
    kind, token, slug = jio_extract_parts(url)
    if not kind or not token:
        raise HTTPException(400, "Could not extract JioSaavn id from URL")

    if kind == "album":
        data = jio_album_details(token)
        songs = [x for s in (data.get("songs") or []) if (x := jio_song_payload(s, base))]
        if not songs:
            raise HTTPException(404, "Album has no playable songs")
        return {
            "source": "jiosaavn",
            "type": "album",
            "id": token,
            "title": html.unescape(data.get("title") or data.get("name") or ""),
            "artist": html.unescape(data.get("primary_artists") or data.get("subtitle") or ""),
            "duration": sum(s["duration"] for s in songs),
            "image": (data.get("image") or "").replace("150x150", "500x500"),
            "songs": songs,
        }

    if kind == "playlist":
        data = jio_playlist_details(token)
        songs = [x for s in (data.get("songs") or []) if (x := jio_song_payload(s, base))]
        if not songs:
            raise HTTPException(404, "Playlist has no playable songs")
        return {
            "source": "jiosaavn",
            "type": "playlist",
            "id": token,
            "title": html.unescape(data.get("title") or data.get("listname") or ""),
            "artist": html.unescape(data.get("subtitle") or ""),
            "duration": sum(s["duration"] for s in songs),
            "image": (data.get("image") or "").replace("150x150", "500x500"),
            "songs": songs,
        }

    if kind == "artist":
        data = jio_artist_details(token)
        raw_songs = data.get("topSongs") or data.get("songs") or []
        songs = [x for s in raw_songs if (x := jio_song_payload(s, base))]
        if not songs:
            raise HTTPException(404, "Artist has no playable top songs")
        return {
            "source": "jiosaavn",
            "type": "artist",
            "id": token,
            "title": html.unescape(data.get("name") or data.get("artistName") or ""),
            "artist": html.unescape(data.get("subtitle") or ""),
            "duration": sum(s["duration"] for s in songs),
            "image": (data.get("image") or "").replace("150x150", "500x500"),
            "songs": songs,
        }

    # song
    song = jio_details(token)
    if not song and slug:
        for r in jio_search_results(slug, 5):
            if r.get("id"):
                song = jio_details(r["id"])
                if song:
                    break

    if not song:
        raise HTTPException(404, "Song not found on JioSaavn")

    payload = jio_song_payload(song, base)
    if not payload:
        raise HTTPException(404, "No encrypted media URL found for this song")

    return {"source": "jiosaavn", "type": "song", **payload}


# ==================================================================
# YouTube / YouTube Music
# ==================================================================
def yt_size(f: dict, duration: int) -> int:
    if f.get("filesize"):
        return int(f["filesize"])
    if f.get("filesize_approx"):
        return int(f["filesize_approx"])
    tbr = f.get("tbr") or f.get("abr") or 0
    if tbr and duration:
        return int(tbr * 1000 / 8 * duration)
    return 0


def yt_extract(url: str) -> dict:
    low = url.lower()
    if "music.youtube.com" in low:
        clients = ["web_music", "tv", "ios"]
    else:
        clients = ["tv", "ios", "android_vr"]

    opts = dict(YDL_INFO)
    opts["extractor_args"] = {
        "youtube": {"player_client": clients},
        "youtubepot-bgutilhttp": {"base_url": [POT_URL]},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def analyze_youtube(url: str, base: str) -> dict:
    try:
        info = yt_extract(url)
    except Exception as e:
        msg = str(e)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            raise HTTPException(502, "YouTube blocked this server IP (bot check).")
        raise HTTPException(502, f"YouTube extraction failed: {msg}")

    duration = int(info.get("duration") or 0)
    formats = info.get("formats") or []

    video = []
    audio = []
    seen_v = set()
    seen_a = set()

    for f in formats:
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        has_v = vcodec != "none"
        has_a = acodec != "none"
        size = yt_size(f, duration)
        headers = f.get("http_headers") or {}

        if has_v:
            height = int(f.get("height") or 0)
            mode = "progressive" if has_a else "video-only"
            key = (height, mode)
            if key in seen_v:
                continue
            seen_v.add(key)

            item = {
                "label": f"{height}p" if height else "video",
                "height": height,
                "mode": mode,
                "ext": f.get("ext") or "mp4",
                "size": size,
                "fps": f.get("fps"),
                "vcodec": vcodec,
                "acodec": acodec,
                "playable": mode == "progressive",
                "downloadable": True,
                "note": "video + audio" if mode == "progressive" else "video only · merged with audio on download",
            }

            if mode == "progressive" and f.get("url"):
                token = make_token(f["url"], headers=headers, filename=f"video-{height}p.{f.get('ext', 'mp4')}")
                item["stream_url"] = f"{base}/api/proxy?t={token}"
                item["download_url"] = f"{base}/api/proxy?t={token}&dl=1"
            else:
                item["stream_url"] = None
                item["download_url"] = f"{base}/api/merge?video_id={info['id']}&format_id={f['format_id']}"

            video.append(item)

        elif has_a:
            abr = int(round(f.get("abr") or 0))
            ext = f.get("ext") or "m4a"
            key = (ext, abr)
            if key in seen_a:
                continue
            seen_a.add(key)

            item = {
                "label": f"{abr} kbps" if abr else "audio",
                "abr": abr,
                "ext": ext,
                "size": size,
                "acodec": acodec,
                "playable": True,
                "downloadable": True,
                "note": "audio only",
            }

            if f.get("url"):
                token = make_token(f["url"], headers=headers, filename=f"audio-{abr}kbps.{ext}")
                item["stream_url"] = f"{base}/api/proxy?t={token}"
                item["download_url"] = f"{base}/api/proxy?t={token}&dl=1"

            audio.append(item)

    video.sort(key=lambda x: x["height"], reverse=True)
    audio.sort(key=lambda x: x["abr"], reverse=True)

    return {
        "source": "youtube",
        "id": info.get("id"),
        "title": info.get("title"),
        "artist": info.get("uploader"),
        "duration": duration,
        "image": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url"),
        "video": video,
        "audio": audio,
    }


def yt_merge_download(video_id: str, format_id: str):
    tmp = tempfile.mkdtemp(prefix="ytmerge_")
    try:
        opts = dict(YDL_BASE)
        opts.update({
            "format": f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/{format_id}",
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(tmp, "merged.%(ext)s"),
        })
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
        files = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("merged.")]
        if not files:
            raise HTTPException(500, "Merge failed")
        path = files[0]
    except HTTPException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(500, f"Merge failed: {e}")

    return FileResponse(
        path,
        media_type="video/mp4",
        filename="video.mp4",
        background=BackgroundTask(shutil.rmtree, tmp, True),
    )


# ==================================================================
# Spotify Exclusive Podcasts
# ==================================================================
def spotify_id_to_gid(spotify_id: str) -> str:
    num = 0
    for ch in spotify_id.strip():
        num = num * 62 + SPOTIFY_B62.index(ch)
    return f"{num:032x}"[-32:]


def normalize_file_id(val) -> str | None:
    if not val:
        return None
    if isinstance(val, list) and all(isinstance(x, int) for x in val):
        return bytes(val).hex()
    s = str(val).strip()
    if re.fullmatch(r"[0-9a-fA-F]{32}", s):
        return s.lower()
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4))
        if len(raw) == 16:
            return raw.hex()
    except Exception:
        pass
    return None


def spotify_access_token(sp_dc: str):
    r = requests.get(
        "https://open.spotify.com/get_access_token?reason=transport&productType=web_player",
        headers={
            "Cookie": f"sp_dc={sp_dc}",
            "User-Agent": JIO_UA,
            "Accept": "application/json",
            "App-Platform": "WebPlayer",
        },
        timeout=12,
    )
    r.raise_for_status()
    data = r.json()
    token = data.get("accessToken")
    if not token or data.get("isAnonymous"):
        raise HTTPException(401, "Invalid or expired Spotify sp_dc cookie")
    return token


def spotify_episode_metadata(gid: str, token: str) -> dict:
    r = requests.get(
        f"https://spclient.wg.spotify.com/metadata/4/episode/{gid}?market=from_token",
        headers={
            "Authorization": f"Bearer {token}",
            "App-Platform": "WebPlayer",
            "User-Agent": JIO_UA,
            "Accept": "application/json",
        },
        timeout=12,
    )
    if r.status_code != 200:
        raise HTTPException(502, f"Spotify metadata failed ({r.status_code})")
    return r.json()


def spotify_storage_resolve(file_id_hex: str, token: str, country: str = "IN") -> str | None:
    r = requests.get(
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive/"
        f"{file_id_hex}?product=0&country={country}&alt=json",
        headers={
            "Authorization": f"Bearer {token}",
            "App-Platform": "WebPlayer",
            "User-Agent": JIO_UA,
            "Accept": "application/json",
        },
        timeout=12,
    )
    if r.status_code != 200:
        return None
    data = r.json()
    res = data.get("result") or []
    return res[0] if res else None


def spotify_format_priority(fmt: str) -> tuple:
    fmt = (fmt or "").upper()
    if fmt.startswith("MP3_"):
        return (3, int(fmt.split("_")[-1]))
    if fmt.startswith(("AAC_", "MP4_")):
        return (2, int(fmt.split("_")[-1]))
    if fmt.startswith("OGG_"):
        return (1, int(fmt.split("_")[-1]))
    return (0, 0)


def spotify_resolve_episode(episode_id: str, sp_dc: str, base: str) -> dict:
    if not sp_dc:
        raise HTTPException(401, "Missing Spotify sp_dc cookie")

    token = spotify_access_token(sp_dc)
    gid = spotify_id_to_gid(episode_id)
    meta = spotify_episode_metadata(gid, token)

    title = html.unescape(meta.get("name") or "Spotify Episode")
    duration_ms = int(meta.get("duration") or 0)
    duration = int(duration_ms / 1000)

    show = meta.get("show") or {}
    artist = html.unescape(show.get("publisher") or show.get("name") or "")

    cover_sources = (meta.get("cover_art") or {}).get("sources") or []
    image = cover_sources[0].get("url") if cover_sources else ""

    audio_items = sorted(
        meta.get("audio") or [],
        key=lambda a: spotify_format_priority(a.get("format", "")),
        reverse=True,
    )

    qualities = []
    files = []
    seen = set()

    for item in audio_items:
        fmt = (item.get("format") or "").upper()
        if not fmt or fmt in seen:
            continue
        seen.add(fmt)

        cdn_url = item.get("url")
        if not cdn_url:
            fid = normalize_file_id(item.get("file_id"))
            if not fid:
                continue
            cdn_url = spotify_storage_resolve(fid, token)
        if not cdn_url:
            continue

        if fmt.startswith("MP3"):
            ext = "mp3"
        elif fmt.startswith(("AAC", "MP4")):
            ext = "m4a"
        else:
            ext = "mp3"

        try:
            kbps = int(fmt.split("_")[-1])
        except Exception:
            kbps = 128

        size = int(kbps * 1000 / 8 * duration) if duration else 0

        token_str = make_token(
            cdn_url,
            headers={"User-Agent": JIO_UA, "Referer": "https://open.spotify.com/"},
            filename=f"{title}.{ext}",
        )

        qualities.append({
            "label": f"{kbps} kbps ({fmt})",
            "kbps": kbps,
            "format": ext,
            "size": size,
            "playable": True,
            "downloadable": True,
            "stream_url": f"{base}/api/proxy?t={token_str}",
            "download_url": f"{base}/api/proxy?t={token_str}&dl=1",
        })

        files.append({
            "url": f"{base}/api/proxy?t={token_str}&dl=1",
            "format": ext,
            "provider": "Spotify Exclusive",
            "bitrate": kbps * 1000,
        })

    if not files:
        raise HTTPException(404, "No playable audio found for this episode")

    return {
        "source": "spotify",
        "type": "episode",
        "id": episode_id,
        "title": title,
        "artist": artist,
        "duration": duration,
        "image": image,
        "qualities": qualities,
        "files": files,
    }


def extract_spotify_episode_id(url_or_uri: str) -> str | None:
    s = url_or_uri.strip()
    m = re.search(r"spotify:episode:([A-Za-z0-9]{22})", s)
    if m:
        return m.group(1)
    m = re.search(r"/episode/([A-Za-z0-9]{22})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", s):
        return s
    return None


# ==================================================================
# Routes
# ==================================================================
@app.get("/health")
def health():
    return {"ok": True, "version": VERSION}


@app.get("/")
def root():
    return {
        "name": "Melzo Backend",
        "version": VERSION,
        "endpoints": {
            "analyze": "/api/analyze?url=<url>",
            "jiosaavn_search": "/api/jiosaavn/search?q=<query>",
            "spotify_episode": "/api/spotify/episode?url=<episode_url>",
            "proxy": "/api/proxy?t=<token>",
            "merge": "/api/merge?video_id=<id>&format_id=<id>",
            "health": "/health",
        },
    }


@app.get("/api/analyze")
def analyze(request: Request, url: str = Query(..., min_length=4)):
    url = url.strip()
    source = detect_source(url)
    base = str(request.base_url).rstrip("/")

    if source == "youtube":
        return analyze_youtube(url, base)
    if source == "jiosaavn":
        return analyze_jiosaavn(url, base)
    if source == "spotify":
        ep_id = extract_spotify_episode_id(url)
        if not ep_id:
            raise HTTPException(400, "Provide a Spotify episode link")
        return spotify_resolve_episode(ep_id, SPOTIFY_SP_DC, base)

    raise HTTPException(400, "Unsupported URL. Provide YouTube, JioSaavn, or Spotify episode link.")


@app.get("/api/jiosaavn/search")
def api_jiosaavn_search(request: Request, q: str = Query(..., min_length=1)):
    results = jio_search_results(q, 8)
    if not results:
        raise HTTPException(404, f"No JioSaavn match found for: {q}")
    base = str(request.base_url).rstrip("/")
    for item in results:
        sid = item.get("id")
        if not sid:
            continue
        try:
            return analyze_jiosaavn(f"https://www.jiosaavn.com/song/x/{sid}", base)
        except HTTPException:
            continue
    raise HTTPException(404, "No playable JioSaavn match found")


@app.get("/api/spotify/episode")
def api_spotify_episode(request: Request, id: str = "", url: str = "", sp_dc: str = ""):
    ep_id = extract_spotify_episode_id(id or url)
    if not ep_id:
        raise HTTPException(400, "Provide a valid Spotify episode id or URL")
    cookie = sp_dc.strip() or SPOTIFY_SP_DC
    base = str(request.base_url).rstrip("/")
    return spotify_resolve_episode(ep_id, cookie, base)


@app.get("/api/proxy")
def proxy(t: str, request: Request, dl: int = 0):
    data = verify_token(t)
    if not data:
        raise HTTPException(403, "Invalid or expired token")

    upstream_headers = dict(data.get("h") or {})
    range_header = request.headers.get("range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        upstream = requests.get(data["u"], headers=upstream_headers, stream=True, timeout=45)
    except Exception as e:
        raise HTTPException(502, f"Upstream error: {e}")

    if upstream.status_code >= 400:
        upstream.close()
        raise HTTPException(502, f"Upstream returned {upstream.status_code}")

    out_headers = {}
    for h in ("content-type", "content-length", "content-range", "accept-ranges", "etag"):
        if upstream.headers.get(h):
            out_headers[h] = upstream.headers[h]

    if dl:
        filename = data.get("f") or "download"
        out_headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    def gen():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return StreamingResponse(
        gen(),
        status_code=upstream.status_code,
        headers=out_headers,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
    )


@app.get("/api/merge")
def merge(video_id: str, format_id: str):
    return yt_merge_download(video_id, format_id)