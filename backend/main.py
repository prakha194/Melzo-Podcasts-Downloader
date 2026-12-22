import base64
import hashlib
import hmac
import html
import json
import os
import re
import time
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

VERSION = "1.0.0"
SECRET = os.getenv("TOKEN_SECRET", "change-me-melzo").encode()
TOKEN_TTL = 6 * 3600

SPOTIFY_SP_DC = os.getenv("SPOTIFY_SP_DC", "").strip()
SPOTIFY_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

app = FastAPI(title="Spotify Podcast Backend", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def make_token(url: str, headers: dict | None = None, filename: str = "", ttl: int = TOKEN_TTL) -> str:
    payload = {"u": url, "h": headers or {}, "f": filename or "", "e": int(time.time()) + ttl}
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


def spotify_id_to_gid(spotify_id: str) -> str:
    num = 0
    for ch in spotify_id.strip():
        num = num * 62 + SPOTIFY_B62.index(ch)
    return f"{num:032x}"[-32:]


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


def spotify_access_token(sp_dc: str) -> str:
    r = requests.get(
        "https://open.spotify.com/get_access_token?reason=transport&productType=web_player",
        headers={
            "Cookie": f"sp_dc={sp_dc}",
            "User-Agent": UA,
            "Accept": "application/json",
            "App-Platform": "WebPlayer",
        },
        timeout=12,
    )
    r.raise_for_status()
    data = r.json()
    token = data.get("accessToken")
    if not token or data.get("isAnonymous"):
        raise HTTPException(401, "Invalid or expired SPOTIFY_SP_DC cookie")
    return token


def spotify_episode_metadata(gid: str, token: str) -> dict:
    r = requests.get(
        f"https://spclient.wg.spotify.com/metadata/4/episode/{gid}?market=from_token",
        headers={
            "Authorization": f"Bearer {token}",
            "App-Platform": "WebPlayer",
            "User-Agent": UA,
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
            "User-Agent": UA,
            "Accept": "application/json",
        },
        timeout=12,
    )
    if r.status_code != 200:
        return None
    res = (r.json().get("result") or [])
    return res[0] if res else None


def format_priority(fmt: str) -> tuple:
    fmt = (fmt or "").upper()
    if fmt.startswith("MP3_"):
        return (3, int(fmt.split("_")[-1]))
    if fmt.startswith(("AAC_", "MP4_")):
        return (2, int(fmt.split("_")[-1]))
    if fmt.startswith("OGG_"):
        return (1, int(fmt.split("_")[-1]))
    return (0, 0)


def resolve_episode(episode_id: str, sp_dc: str, base: str) -> dict:
    if not sp_dc:
        raise HTTPException(401, "Missing SPOTIFY_SP_DC environment variable")

    token = spotify_access_token(sp_dc)
    gid = spotify_id_to_gid(episode_id)
    meta = spotify_episode_metadata(gid, token)

    title = html.unescape(meta.get("name") or "Spotify Episode")
    duration_ms = int(meta.get("duration") or 0)
    duration = int(duration_ms / 1000)

    show = meta.get("show") or {}
    artist = html.unescape(show.get("publisher") or show.get("name") or "")

    covers = (meta.get("cover_art") or {}).get("sources") or []
    image = covers[0].get("url") if covers else ""

    items = sorted(meta.get("audio") or [], key=lambda a: format_priority(a.get("format", "")), reverse=True)

    qualities = []
    files = []
    seen = set()

    for item in items:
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

        ext = "mp3" if fmt.startswith("MP3") else "m4a" if fmt.startswith(("AAC", "MP4")) else "mp3"
        try:
            kbps = int(fmt.split("_")[-1])
        except Exception:
            kbps = 128
        size = int(kbps * 1000 / 8 * duration) if duration else 0

        tok = make_token(
            cdn_url,
            headers={"User-Agent": UA, "Referer": "https://open.spotify.com/"},
            filename=f"{title}.{ext}",
        )

        qualities.append({
            "label": f"{kbps} kbps ({fmt})",
            "kbps": kbps,
            "format": ext,
            "size": size,
            "stream_url": f"{base}/api/proxy?t={tok}",
            "download_url": f"{base}/api/proxy?t={tok}&dl=1",
        })
        files.append({
            "url": f"{base}/api/proxy?t={tok}&dl=1",
            "format": ext,
            "provider": "Spotify",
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


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION}


@app.get("/")
def root():
    return {"name": "Spotify Podcast Backend", "version": VERSION, "episode": "/api/spotify/episode?url=<episode_url>"}


@app.get("/api/spotify/episode")
def api_spotify_episode(request: Request, url: str = "", id: str = "", sp_dc: str = ""):
    ep_id = extract_spotify_episode_id(url or id)
    if not ep_id:
        raise HTTPException(400, "Provide a valid Spotify episode URL or ID")
    cookie = sp_dc.strip() or SPOTIFY_SP_DC
    base = str(request.base_url).rstrip("/")
    return resolve_episode(ep_id, cookie, base)


@app.get("/api/proxy")
def proxy(t: str, request: Request, dl: int = 0):
    data = verify_token(t)
    if not data:
        raise HTTPException(403, "Invalid or expired token")

    headers = dict(data.get("h") or {})
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    try:
        upstream = requests.get(data["u"], headers=headers, stream=True, timeout=45)
    except Exception as e:
        raise HTTPException(502, f"Upstream error: {e}")

    if upstream.status_code >= 400:
        upstream.close()
        raise HTTPException(502, f"Upstream returned {upstream.status_code}")

    out = {h: upstream.headers[h] for h in ("content-type", "content-length", "content-range", "accept-ranges") if upstream.headers.get(h)}
    if dl:
        out["Content-Disposition"] = f'attachment; filename="{data.get("f") or "episode"}"'

    def gen():
        try:
            for chunk in upstream.iter_content(65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return StreamingResponse(
        gen(),
        status_code=upstream.status_code,
        headers=out,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
    )