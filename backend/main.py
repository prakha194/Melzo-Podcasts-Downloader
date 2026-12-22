import base64
import hashlib
import hmac
import html
import json
import os
import re
import struct
import time
import traceback
import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

VERSION = "1.3.0"
SECRET = os.getenv("TOKEN_SECRET", "melzo-default-secret").encode()
TOKEN_TTL = 6 * 3600

SPOTIFY_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

# Latest working TOTP secrets (newest first) from Spotify web-player bundle
TOTP_SECRETS = (
    (61, ',7/*F("rLJ2oxaKL^f+E1xvP@N'),
    (60, 'OmE{ZA.J^":0FG\\\\Uz?[@WW'),
    (59, "{iOFn;4}<1PFYKPV?5{%u14]M>/V0hDH"),
)

app = FastAPI(title="Melzo Podcasts Backend", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    print("UNHANDLED ERROR:", traceback.format_exc())
    return JSONResponse(status_code=500, content={"detail": str(exc)})


# ------------------------------------------------------------------
# TOTP token generation
# ------------------------------------------------------------------
def _totp_key(secret: str) -> bytes:
    """Derive key from Spotify web-player secret string."""
    return "".join(str(ord(c) ^ (i % 33 + 9)) for i, c in enumerate(secret)).encode()


def generate_totp(secret: str, timestamp_s: int) -> str:
    """Standard TOTP: HMAC-SHA1, 6 digits, 30s period."""
    key = _totp_key(secret)
    counter = int(timestamp_s) // 30
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    code = struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % 1_000_000).zfill(6)


def spotify_server_time() -> int:
    """Fetch Spotify's server timestamp (needs sp_dc cookie)."""
    sp_dc = os.getenv("SPOTIFY_SP_DC", "").strip()
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
    }
    if sp_dc:
        headers["Cookie"] = f"sp_dc={sp_dc}"

    r = requests.get(
        "https://open.spotify.com/api/server-time",
        headers=headers,
        timeout=10,
    )
    if r.status_code != 200:
        raise HTTPException(502, f"Server time endpoint returned {r.status_code}")
    data = r.json()
    return int(data.get("serverTime") or time.time())


def spotify_access_token() -> str:
    """Get non-anonymous Spotify access token via TOTP + sp_dc cookie."""
    sp_dc = os.getenv("SPOTIFY_SP_DC", "").strip()
    if not sp_dc:
        raise HTTPException(
            401,
            "SPOTIFY_SP_DC is not set in Render Environment. "
            "Exclusive podcasts need a logged-in sp_dc cookie."
        )

    server_ts = spotify_server_time()
    now_ts = int(time.time())

    last_err = None
    for version, secret in TOTP_SECRETS:
        totp_now = generate_totp(secret, now_ts)
        totp_server = generate_totp(secret, server_ts)

        url = "https://open.spotify.com/api/token"
        params = {
            "reason": "init",
            "productType": "web-player",
            "totp": totp_now,
            "totpServer": totp_server,
            "totpVer": str(version),
        }

        try:
            r = requests.get(
                url,
                params=params,
                headers={
                    "User-Agent": UA,
                    "Accept": "application/json",
                    "Referer": "https://open.spotify.com/",
                    "Cookie": f"sp_dc={sp_dc}",
                },
                timeout=15,
            )
        except Exception as e:
            last_err = f"request error: {e}"
            continue

        if r.status_code == 200:
            try:
                data = r.json()
                token = data.get("accessToken")
                if token and not data.get("isAnonymous"):
                    return token
                last_err = "anonymous token returned (sp_dc rejected or expired)"
            except Exception as e:
                last_err = f"bad JSON: {e}"
        else:
            last_err = f"HTTP {r.status_code} (v{version}): {r.text[:150]}"

    raise HTTPException(401, f"TOTP token failed: {last_err}")


# ------------------------------------------------------------------
# Remaining helpers (unchanged from previous version)
# ------------------------------------------------------------------
def make_token(url, headers=None, filename="", ttl=TOKEN_TTL):
    payload = {"u": url, "h": headers or {}, "f": filename or "", "e": int(time.time()) + ttl}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(SECRET, b64.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}"


def verify_token(token):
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


def spotify_id_to_gid(spotify_id):
    num = 0
    for ch in spotify_id.strip():
        num = num * 62 + SPOTIFY_B62.index(ch)
    return f"{num:032x}"[-32:]


def extract_spotify_episode_id(url_or_uri):
    s = (url_or_uri or "").strip()
    m = re.search(r"spotify:episode:([A-Za-z0-9]{22})", s)
    if m:
        return m.group(1)
    m = re.search(r"/episode/([A-Za-z0-9]{22})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", s):
        return s
    return None


def normalize_file_id(val):
    if not val:
        return None
    if isinstance(val, list) and all(isinstance(x, int) for x in val):
        return bytes(val).hex()
    s = str(val).strip()
    if re.fullmatch(r"[0-9a-fA-F]{32,40}", s):
        return s.lower()
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4))
        if len(raw) in (16, 20):
            return raw.hex()
    except Exception:
        pass
    return None


def format_priority(fmt):
    fmt = (fmt or "").upper()
    try:
        kbps = int(fmt.split("_")[-1])
    except Exception:
        kbps = 0
    if fmt.startswith("MP3_"):
        return (3, kbps)
    if fmt.startswith(("AAC_", "MP4_")):
        return (2, kbps)
    if fmt.startswith("OGG_"):
        return (1, kbps)
    return (0, kbps)


def spotify_episode_metadata(gid, token):
    last_err = None
    for market in ("from_token", "IN", "US"):
        try:
            r = requests.get(
                f"https://spclient.wg.spotify.com/metadata/4/episode/{gid}?market={market}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "App-Platform": "WebPlayer",
                    "User-Agent": UA,
                    "Accept": "application/json",
                },
                timeout=15,
            )
        except Exception as e:
            last_err = f"request error: {e}"
            continue
        if r.status_code == 200:
            try:
                return r.json()
            except Exception as e:
                last_err = f"non-JSON: {r.text[:200]}"
        else:
            last_err = f"HTTP {r.status_code} (market={market})"
    raise HTTPException(502, f"Spotify metadata failed: {last_err}")


def spotify_storage_resolve(file_id_hex, token, country="IN"):
    urls = [
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive/{file_id_hex}?product=0&country={country}&alt=json",
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive_prefetch/{file_id_hex}?product=0&country={country}&alt=json",
    ]
    for url in urls:
        try:
            r = requests.get(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "App-Platform": "WebPlayer",
                    "User-Agent": UA,
                    "Accept": "application/json",
                },
                timeout=15,
            )
            if r.status_code != 200:
                continue
            txt = r.text.strip()
            if txt.startswith("http"):
                return txt
            data = r.json()
            if isinstance(data, dict):
                for key in ("result", "urls", "url"):
                    val = data.get(key)
                    if isinstance(val, list) and val:
                        return val[0]
                    if isinstance(val, str) and val.startswith("http"):
                        return val
        except Exception:
            continue
    return None


def resolve_episode(episode_id, base, include_debug=False):
    token = spotify_access_token()
    gid = spotify_id_to_gid(episode_id)
    meta = spotify_episode_metadata(gid, token)

    title = html.unescape(meta.get("name") or "Spotify Episode")
    duration_ms = int(meta.get("duration") or 0)
    duration = int(duration_ms / 1000)

    show = meta.get("show") if isinstance(meta.get("show"), dict) else {}
    artist = html.unescape(show.get("publisher") or show.get("name") or "")

    cover_art = meta.get("cover_art") if isinstance(meta.get("cover_art"), dict) else {}
    covers = cover_art.get("sources") if isinstance(cover_art.get("sources"), list) else []
    image = covers[0].get("url") if covers and isinstance(covers[0], dict) else ""

    audio_items = meta.get("audio") if isinstance(meta.get("audio"), list) else []
    audio_items = sorted(
        [a for a in audio_items if isinstance(a, dict)],
        key=lambda a: format_priority(a.get("format", "")),
        reverse=True,
    )

    qualities = []
    files = []
    seen = set()

    for item in audio_items:
        fmt = str(item.get("format") or "").upper()
        if not fmt or fmt in seen:
            continue
        seen.add(fmt)

        cdn_url = item.get("url")
        if not cdn_url:
            fid = normalize_file_id(item.get("file_id"))
            if fid:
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

    result = {
        "type": "episode",
        "source": "spotify",
        "id": episode_id,
        "title": title,
        "artist": artist,
        "duration": duration,
        "image": image,
        "qualities": qualities,
        "files": files,
    }
    if include_debug:
        result["_debug"] = {"audio_formats": [a.get("format") for a in audio_items]}
    return result


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------
@app.get("/health")
def health():
    return {"ok": True, "version": VERSION, "has_secret": bool(os.getenv("TOKEN_SECRET"))}


@app.get("/api/spotify/episode")
def api_spotify_episode(request: Request, url: str = "", id: str = ""):
    ep_id = id.strip() or extract_spotify_episode_id(url)
    if not ep_id:
        raise HTTPException(400, "Provide a valid Spotify episode URL or 22-char ID")
    base = str(request.base_url).rstrip("/")
    return resolve_episode(ep_id, base, include_debug=True)


@app.get("/api/spotify/resolve")
def api_spotify_resolve(request: Request, url: str = Query(..., min_length=1)):
    # Simplified: try episode first, then show/search (same as before)
    ep_id = extract_spotify_episode_id(url)
    if ep_id:
        base = str(request.base_url).rstrip("/")
        return resolve_episode(ep_id, base, include_debug=True)
    raise HTTPException(400, "Provide a Spotify episode URL")


@app.get("/api/debug")
def api_debug(request: Request, url: str = ""):
    ep_id = extract_spotify_episode_id(url)
    out = {"episode_id": ep_id, "steps": {}}
    if not ep_id:
        out["error"] = "No valid episode id"
        return out
    try:
        token = spotify_access_token()
        out["steps"]["token"] = "ok"
    except HTTPException as e:
        out["steps"]["token"] = f"failed: {e.detail}"
        return out
    gid = spotify_id_to_gid(ep_id)
    out["gid"] = gid
    try:
        meta = spotify_episode_metadata(gid, token)
        out["steps"]["metadata"] = "ok"
        out["title"] = meta.get("name")
        audio = meta.get("audio") or []
        out["audio_formats"] = [a.get("format") for a in audio if isinstance(a, dict)]
    except HTTPException as e:
        out["steps"]["metadata"] = f"failed: {e.detail}"
    return out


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
    return StreamingResponse(gen(), status_code=upstream.status_code, headers=out,
                             media_type=upstream.headers.get("content-type", "application/octet-stream"))


# Minimal built-in test page
HTML_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Melzo Spotify Podcasts</title>
<style>body{background:#0b0d12;color:#e6e8ee;font-family:sans-serif;padding:20px}.card{background:#141821;border:1px solid #262c3d;border-radius:14px;padding:14px;margin-bottom:14px}input{width:100%;padding:12px;background:#0f131b;color:#fff;border:1px solid #262c3d;border-radius:10px}button{padding:10px 16px;margin-top:8px;border-radius:10px;border:none;background:linear-gradient(135deg,#ff2e63,#8f5bff);color:#fff;font-weight:700}.q{display:flex;justify-content:space-between;align-items:center;padding:10px;background:#10141d;border-radius:10px;margin-top:8px}.dl{padding:8px 12px;border-radius:8px;background:linear-gradient(135deg,#ff2e63,#8f5bff);color:#fff;text-decoration:none}</style></head><body>
<h2>Spotify Podcast Downloader</h2><div class="card"><input id="u" value="https://open.spotify.com/episode/2SLCheBc9JasHCSbmHCNUX"><button onclick="go()">Fetch</button></div><div id="out"></div>
<script>
async function go(){const o=document.getElementById('out');o.innerHTML='Loading...';try{const r=await fetch('/api/spotify/episode?url='+encodeURIComponent(document.getElementById('u').value));const d=await r.json();if(!r.ok){o.innerHTML='<div class="card">'+JSON.stringify(d,null,2)+'</div>';return}o.innerHTML='<div class="card"><h3>'+d.title+'</h3><p>'+d.artist+'</p>'+(d.qualities||[]).map(q=>'<div class="q"><span>'+q.label+'</span><a class="dl" href="'+q.download_url+'">Download</a></div>').join('')+'</div>'}catch(e){o.innerHTML='Error: '+e.message}}
</script></body></html>"""

@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE