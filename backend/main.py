import base64
import hashlib
import hmac
import html
import json
import os
import re
import time
import traceback

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

VERSION = "1.2.0"
SECRET = os.getenv("TOKEN_SECRET", "melzo-default-secret").encode()
TOKEN_TTL = 6 * 3600

SPOTIFY_SP_DC = os.getenv("SPOTIFY_SP_DC", "").strip()
SPOTIFY_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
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
# Token signing / verification
# ------------------------------------------------------------------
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


# ------------------------------------------------------------------
# Spotify ID / URL / file ID helpers
# ------------------------------------------------------------------
def spotify_id_to_gid(spotify_id: str) -> str:
    num = 0
    for ch in spotify_id.strip():
        num = num * 62 + SPOTIFY_B62.index(ch)
    return f"{num:032x}"[-32:]


def gid_to_base62(hex_gid: str) -> str | None:
    try:
        num = int(hex_gid, 16)
    except Exception:
        return None
    chars = []
    while num > 0:
        num, rem = divmod(num, 62)
        chars.append(SPOTIFY_B62[rem])
    return "".join(reversed(chars)).zfill(22)


def resolve_short_url(url: str) -> str:
    if any(d in url for d in ("spotify.link", "spoti.fi")):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, allow_redirects=True, timeout=10)
            return r.url
        except Exception:
            return url
    return url


def parse_spotify_input(text: str):
    """
    Returns (kind, spotify_id) where kind is 'episode' or 'show', or (None, None).
    """
    s = resolve_short_url((text or "").strip())

    m = re.search(r"spotify:(episode|show):([A-Za-z0-9]{22})", s)
    if m:
        return m.group(1), m.group(2)

    m = re.search(r"/episode/([A-Za-z0-9]{22})", s)
    if m:
        return "episode", m.group(1)

    m = re.search(r"/show/([A-Za-z0-9]{22})", s)
    if m:
        return "show", m.group(1)

    if re.fullmatch(r"[A-Za-z0-9]{22}", s):
        # Try show metadata vs episode metadata later; default episode
        return "auto", s

    return None, None


def normalize_file_id(val) -> str | None:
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


def format_priority(fmt: str) -> tuple:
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


# ------------------------------------------------------------------
# Spotify API calls
# ------------------------------------------------------------------
def spotify_access_token(sp_dc: str) -> str:
    try:
        r = requests.get(
            "https://open.spotify.com/get_access_token?reason=transport&productType=web_player",
            headers={
                "Cookie": f"sp_dc={sp_dc}",
                "User-Agent": UA,
                "Accept": "application/json",
                "App-Platform": "WebPlayer",
            },
            timeout=15,
        )
    except Exception as e:
        raise HTTPException(502, f"Token request failed: {e}")

    if r.status_code != 200:
        raise HTTPException(401, f"Token endpoint returned {r.status_code}: {r.text[:200]}")

    data = r.json()
    token = data.get("accessToken")
    if not token or data.get("isAnonymous"):
        raise HTTPException(401, "SPOTIFY_SP_DC is invalid or expired")
    return token


def spotify_episode_metadata(gid: str, token: str) -> dict:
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

    raise HTTPException(502, f"Spotify episode metadata failed: {last_err}")


def spotify_show_metadata(gid: str, token: str) -> dict | None:
    for market in ("from_token", "IN", "US"):
        try:
            r = requests.get(
                f"https://spclient.wg.spotify.com/metadata/4/show/{gid}?market={market}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "App-Platform": "WebPlayer",
                    "User-Agent": UA,
                    "Accept": "application/json",
                },
                timeout=15,
            )
            if r.status_code == 200:
                return r.json()
        except Exception:
            continue
    return None


def spotify_storage_resolve(file_id_hex: str, token: str, country: str = "IN") -> str | None:
    urls = [
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive/{file_id_hex}?product=0&country={country}&alt=json",
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive_prefetch/{file_id_hex}?product=0&country={country}&alt=json",
        f"https://spclient.wg.spotify.com/storage-resolve/files/audio/interactive_prefetch/{file_id_hex}?product=0",
        f"https://spclient.wg.spotify.com/storage-resolve/files/audio/interactive/{file_id_hex}?product=0",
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


def spotify_webapi_show_episodes(show_id: str, token: str) -> list:
    """Try official Web API endpoint first for clean episode list."""
    out = []
    try:
        r = requests.get(
            f"https://api.spotify.com/v1/shows/{show_id}/episodes",
            params={"market": "IN", "limit": 50},
            headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json()
            for ep in data.get("items") or []:
                if not ep:
                    continue
                imgs = ep.get("images") or []
                out.append({
                    "id": ep.get("id"),
                    "title": ep.get("name") or "Episode",
                    "description": ep.get("description") or "",
                    "duration": int((ep.get("duration_ms") or 0) / 1000),
                    "release_date": ep.get("release_date") or "",
                    "image": imgs[0].get("url") if imgs else "",
                })
            if out:
                return out
    except Exception:
        pass
    return out


def spotify_webapi_show_info(show_id: str, token: str) -> dict | None:
    try:
        r = requests.get(
            f"https://api.spotify.com/v1/shows/{show_id}",
            params={"market": "IN"},
            headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
            timeout=15,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


# ------------------------------------------------------------------
# Episode resolve
# ------------------------------------------------------------------
def resolve_episode(episode_id: str, sp_dc: str, base: str, include_debug: bool = False) -> dict:
    if not sp_dc:
        raise HTTPException(401, "Missing SPOTIFY_SP_DC environment variable")

    token = spotify_access_token(sp_dc)
    gid = spotify_id_to_gid(episode_id)
    meta = spotify_episode_metadata(gid, token)

    if not isinstance(meta, dict):
        raise HTTPException(502, "Unexpected metadata response")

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
            headers={"User-Agent": UA, "Referer": "https://open.spotify.com/", "Accept": "*/*"},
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
        "gid": gid,
        "title": title,
        "artist": artist,
        "duration": duration,
        "image": image,
        "qualities": qualities,
        "files": files,
    }

    if include_debug:
        result["_debug"] = {
            "audio_formats": [a.get("format") for a in audio_items],
            "file_ids": [normalize_file_id(a.get("file_id")) for a in audio_items],
        }
    return result


# ------------------------------------------------------------------
# Show / podcast resolve
# ------------------------------------------------------------------
def resolve_show(show_id: str, sp_dc: str) -> dict:
    token = spotify_access_token(sp_dc)
    gid = spotify_id_to_gid(show_id)

    title = "Spotify Podcast"
    artist = ""
    image = ""
    episodes = []

    # 1. Web API show info + episodes (cleanest)
    info = spotify_webapi_show_info(show_id, token)
    if info:
        title = html.unescape(info.get("name") or title)
        artist = html.unescape(info.get("publisher") or "")
        imgs = info.get("images") or []
        if imgs:
            image = imgs[0].get("url") or ""

    episodes = spotify_webapi_show_episodes(show_id, token)

    # 2. Fallback to spclient show metadata
    if not episodes:
        meta = spotify_show_metadata(gid, token) or {}
        if not info and meta:
            title = html.unescape(meta.get("name") or title)
            pub = meta.get("publisher") or ""
            artist = html.unescape(pub)
            cover = meta.get("cover_art") or {}
            sources = cover.get("sources") if isinstance(cover, dict) else []
            if sources and isinstance(sources[0], dict):
                image = sources[0].get("url") or image

        raw_eps = meta.get("episode") or meta.get("episodes") or []
        for item in raw_eps:
            # could be hex gid string or dict
            ep_gid = None
            if isinstance(item, str):
                ep_gid = item if re.fullmatch(r"[0-9a-fA-F]{32}", item) else None
            elif isinstance(item, dict):
                ep_gid = normalize_file_id(item.get("gid") or item.get("id"))
            if not ep_gid:
                continue
            ep_b62 = gid_to_base62(ep_gid)
            if not ep_b62:
                continue
            episodes.append({
                "id": ep_b62,
                "title": f"Episode {len(episodes) + 1}",
                "duration": 0,
                "image": image,
            })

    # If still no episodes, try resolving show metadata via api-partner or error
    if not episodes:
        raise HTTPException(404, "No episodes found for this Spotify show")

    return {
        "type": "show",
        "source": "spotify",
        "id": show_id,
        "title": title,
        "artist": artist,
        "image": image,
        "episodes": episodes,
    }


# ------------------------------------------------------------------
# Search Spotify podcasts / episodes by keyword
# ------------------------------------------------------------------
def search_spotify(query: str, sp_dc: str) -> dict:
    token = spotify_access_token(sp_dc)
    r = requests.get(
        "https://api.spotify.com/v1/search",
        params={"q": query, "type": "show,episode", "market": "IN", "limit": 20},
        headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
        timeout=15,
    )
    if r.status_code != 200:
        raise HTTPException(502, f"Spotify search failed: HTTP {r.status_code}")

    data = r.json()
    shows = []
    episodes = []

    for s in (data.get("shows") or {}).get("items") or []:
        if not s:
            continue
        imgs = s.get("images") or []
        shows.append({
            "id": s.get("id"),
            "title": html.unescape(s.get("name") or ""),
            "publisher": html.unescape(s.get("publisher") or ""),
            "image": imgs[0].get("url") if imgs else "",
            "total_episodes": s.get("total_episodes") or 0,
        })

    for ep in (data.get("episodes") or {}).get("items") or []:
        if not ep:
            continue
        imgs = ep.get("images") or []
        episodes.append({
            "id": ep.get("id"),
            "title": html.unescape(ep.get("name") or ""),
            "show": html.unescape(((ep.get("show") or {}).get("name")) or ""),
            "duration": int((ep.get("duration_ms") or 0) / 1000),
            "image": imgs[0].get("url") if imgs else "",
        })

    return {
        "type": "search",
        "source": "spotify",
        "query": query,
        "shows": shows,
        "episodes": episodes,
    }


# ------------------------------------------------------------------
# Unified resolve
# ------------------------------------------------------------------
def resolve_any(text: str, sp_dc: str, base: str) -> dict:
    kind, sid = parse_spotify_input(text)

    if kind in ("episode", "auto") and sid:
        try:
            return resolve_episode(sid, sp_dc, base, include_debug=True)
        except HTTPException as e:
            if kind == "episode":
                raise
            # auto-detect might actually be a show ID
            try:
                return resolve_show(sid, sp_dc)
            except HTTPException:
                raise e

    if kind == "show" and sid:
        return resolve_show(sid, sp_dc)

    # Not a URL/ID -> search
    return search_spotify(text, sp_dc)


# ------------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------------
@app.get("/health")
def health():
    return {
        "ok": True,
        "version": VERSION,
        "has_sp_dc": bool(SPOTIFY_SP_DC),
        "has_secret": bool(os.getenv("TOKEN_SECRET")),
    }


@app.get("/api/spotify/resolve")
def api_spotify_resolve(request: Request, url: str = Query(..., min_length=1), sp_dc: str = ""):
    cookie = sp_dc.strip() or SPOTIFY_SP_DC
    if not cookie:
        raise HTTPException(401, "Missing SPOTIFY_SP_DC environment variable")
    base = str(request.base_url).rstrip("/")
    return resolve_any(url.strip(), cookie, base)


@app.get("/api/spotify/episode")
def api_spotify_episode(request: Request, url: str = "", id: str = "", sp_dc: str = ""):
    ep_id = id.strip() or (parse_spotify_input(url)[1] if parse_spotify_input(url)[0] == "episode" else None)
    if not ep_id:
        # fallback regex
        m = re.search(r"/episode/([A-Za-z0-9]{22})", url or "")
        if m:
            ep_id = m.group(1)
    if not ep_id:
        raise HTTPException(400, "Provide a valid Spotify episode URL or 22-char ID")
    cookie = sp_dc.strip() or SPOTIFY_SP_DC
    base = str(request.base_url).rstrip("/")
    return resolve_episode(ep_id, cookie, base, include_debug=True)


@app.get("/api/debug")
def api_debug(request: Request, url: str = "", sp_dc: str = ""):
    cookie = sp_dc.strip() or SPOTIFY_SP_DC
    kind, sid = parse_spotify_input(url)
    out = {
        "input": url,
        "kind": kind,
        "id": sid,
        "has_sp_dc": bool(cookie),
        "env_sp_dc": bool(SPOTIFY_SP_DC),
        "steps": {},
    }
    if not sid:
        out["error"] = "Not a Spotify episode/show link or ID"
        return out

    try:
        token = spotify_access_token(cookie)
        out["steps"]["token"] = "ok"
    except HTTPException as e:
        out["steps"]["token"] = f"failed: {e.detail}"
        return out

    gid = spotify_id_to_gid(sid)
    out["gid"] = gid

    try:
        if kind == "show":
            eps = spotify_webapi_show_episodes(sid, token)
            out["steps"]["show_webapi"] = f"episodes={len(eps)}"
            meta = spotify_show_metadata(gid, token) or {}
            out["steps"]["show_spclient"] = f"keys={list(meta.keys())[:8]}"
        else:
            meta = spotify_episode_metadata(gid, token)
            audio = meta.get("audio") or []
            out["steps"]["metadata"] = "ok"
            out["title"] = meta.get("name")
            out["audio_formats"] = [a.get("format") for a in audio if isinstance(a, dict)]
            out["file_ids"] = [normalize_file_id(a.get("file_id")) for a in audio if isinstance(a, dict)]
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

    out = {
        h: upstream.headers[h]
        for h in ("content-type", "content-length", "content-range", "accept-ranges")
        if upstream.headers.get(h)
    }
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


# ------------------------------------------------------------------
# Test webpage (any Spotify podcast link / name)
# ------------------------------------------------------------------
HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Melzo Spotify Podcast Tester</title>
<style>
  :root {
    --bg:#0b0d12; --panel:#141821; --panel2:#1b2030; --border:#262c3d;
    --text:#e6e8ee; --muted:#8b91a4; --accent:#ff2e63; --accent2:#8f5bff; --ok:#2ecc71;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
    background:radial-gradient(900px 450px at 15% -10%,#1a1230 0,transparent 60%),
               radial-gradient(800px 400px at 95% 0,#10243b 0,transparent 55%),
               var(--bg);
    color:var(--text); min-height:100vh;
  }
  .wrap { max-width:880px; margin:0 auto; padding:22px 14px 90px; }
  h1 {
    font-size:24px; margin:0 0 6px; font-weight:800;
    background:linear-gradient(90deg,#fff 10%,#ff9bb4 55%,#b48bff 95%);
    -webkit-background-clip:text; background-clip:text; color:transparent;
  }
  .sub { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .card {
    background:var(--panel); border:1px solid var(--border);
    border-radius:16px; padding:14px; margin-bottom:16px;
  }
  input {
    width:100%; padding:13px 14px; font-size:14px;
    background:#0f131b; color:var(--text);
    border:1px solid var(--border); border-radius:12px; outline:none;
  }
  input:focus { border-color:var(--accent2); }
  .row { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }
  button {
    padding:11px 16px; font-size:14px; font-weight:700; border-radius:11px;
    border:none; cursor:pointer; color:#fff;
    background:linear-gradient(135deg,var(--accent),var(--accent2));
  }
  button.ghost { background:var(--panel2); border:1px solid var(--border); }
  button.small { padding:8px 12px; font-size:12px; border-radius:9px; }
  button:disabled { opacity:.5; cursor:wait; }
  .error {
    display:none; padding:12px 14px; background:#3a1420;
    border:1px solid #6b2135; border-radius:12px; color:#ffb3c0;
    font-size:13px; margin-bottom:14px; white-space:pre-wrap;
  }
  .error.show { display:block; }
  .track { display:flex; gap:12px; align-items:center; padding:4px 0; }
  .thumb {
    width:78px; height:78px; border-radius:10px; object-fit:cover;
    background:#000; border:1px solid var(--border); flex-shrink:0;
  }
  .track h2 { margin:0 0 4px; font-size:16px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .who { color:var(--muted); font-size:12px; margin-bottom:6px; }
  .badge {
    display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px;
    background:var(--panel2); border:1px solid var(--border); color:var(--muted);
    margin-right:5px;
  }
  .q-row {
    display:flex; align-items:center; gap:10px; padding:10px;
    border:1px solid var(--border); border-radius:12px;
    background:#10141d; margin-top:8px; flex-wrap:wrap;
  }
  .q-left { flex:1; min-width:160px; }
  .q-name { font-weight:800; font-size:14px; }
  .q-meta { color:var(--muted); font-size:12px; margin-top:2px; }
  .q-size { font-weight:700; font-size:13px; color:#cbd5e1; }
  .dl-btn {
    padding:8px 12px; font-size:12px; font-weight:700; border-radius:9px;
    background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#fff;
    text-decoration:none; display:inline-block; border:none; cursor:pointer;
  }
  .ep-row {
    display:flex; gap:10px; align-items:center; padding:10px;
    border:1px solid var(--border); border-radius:12px;
    background:#10141d; margin-top:8px; cursor:pointer;
  }
  .ep-row:hover { border-color:var(--accent2); }
  .ep-thumb {
    width:52px; height:52px; border-radius:8px; object-fit:cover;
    background:#000; border:1px solid var(--border); flex-shrink:0;
  }
  .ep-info { flex:1; min-width:0; }
  .ep-info .ep-title { font-weight:700; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .ep-info .ep-meta { color:var(--muted); font-size:11px; margin-top:2px; }
  audio { width:100%; margin-top:12px; height:40px; }
  pre {
    background:#0f131b; border:1px solid var(--border); border-radius:10px;
    padding:12px; font-size:12px; overflow:auto; color:#cbd5e1; max-height:300px;
  }
  .sec-title {
    font-size:11px; text-transform:uppercase; letter-spacing:.08em;
    color:var(--muted); font-weight:700; margin:14px 0 4px;
  }
</style>
</head>
<body>
<div class="wrap">
  <h1>Melzo Spotify Podcast Tester</h1>
  <div class="sub">Paste any Spotify podcast link (episode, show, short link) or type a name to search.</div>

  <div class="card">
    <input id="url" value="https://open.spotify.com/episode/2SLCheBc9JasHCSbmHCNUX"
           placeholder="Spotify episode/show URL, spotify.link, or podcast name">
    <div class="row">
      <button id="fetchBtn" onclick="fetchAny()">Fetch</button>
      <button class="ghost" onclick="runDebug()">Diagnostics</button>
      <button class="ghost" onclick="checkHealth()">Health</button>
    </div>
  </div>

  <div class="error" id="error"></div>
  <div id="result"></div>
  <div id="debugBox"></div>

  <audio id="player" controls style="display:none"></audio>
</div>

<script>
const $ = (s) => document.querySelector(s);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[c]));
}

function fmtSize(bytes) {
  if (!bytes || bytes <= 0) return "—";
  if (bytes < 1024*1024) return (bytes/1024).toFixed(1) + " KB";
  if (bytes < 1024*1024*1024) return (bytes/(1024*1024)).toFixed(1) + " MB";
  return (bytes/(1024*1024*1024)).toFixed(2) + " GB";
}

function fmtDur(sec) {
  if (!sec) return "";
  const h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60), s = Math.floor(sec%60);
  return (h ? h + ":" + String(m).padStart(2,"0") : m) + ":" + String(s).padStart(2,"0");
}

function showError(msg) {
  const e = $("#error");
  e.textContent = msg;
  e.classList.add("show");
}
function clearError() { $("#error").classList.remove("show"); }

function playUrl(url, label) {
  const p = $("#player");
  p.src = url;
  p.style.display = "block";
  p.play().catch(()=>{});
}

function renderEpisode(data) {
  const rows = (data.qualities || []).map((q) => `
    <div class="q-row">
      <div class="q-left">
        <div class="q-name">${esc(q.label)}</div>
        <div class="q-meta">${esc((q.format || "m4a").toUpperCase())} · ${fmtDur(data.duration)}</div>
      </div>
      <div class="q-size">${fmtSize(q.size)}</div>
      <button class="small" onclick='window.__play(${JSON.stringify(q.stream_url)}, ${JSON.stringify(data.title)})'>Play</button>
      <a class="dl-btn" href="${q.download_url}">Download</a>
    </div>
  `).join("");

  $("#result").innerHTML = `
    <div class="card">
      <div class="track">
        <img class="thumb" src="${esc(data.image)}" alt="">
        <div>
          <h2>${esc(data.title)}</h2>
          <div class="who">${esc(data.artist)}</div>
          <span class="badge">Spotify Episode</span>
          <span class="badge">${fmtDur(data.duration)}</span>
        </div>
      </div>
      ${rows || '<div style="color:#8b91a4;padding:10px 0">No qualities returned</div>'}
    </div>
  `;
}

function renderShow(data) {
  const eps = (data.episodes || []).map((ep) => `
    <div class="ep-row" onclick='window.__openEpisode(${JSON.stringify(ep.id)})'>
      <img class="ep-thumb" src="${esc(ep.image || data.image)}" alt="">
      <div class="ep-info">
        <div class="ep-title">${esc(ep.title)}</div>
        <div class="ep-meta">${ep.duration ? fmtDur(ep.duration) + " · " : ""}Tap to load audio</div>
      </div>
      <button class="small">Get Audio</button>
    </div>
  `).join("");

  $("#result").innerHTML = `
    <div class="card">
      <div class="track">
        <img class="thumb" src="${esc(data.image)}" alt="">
        <div>
          <h2>${esc(data.title)}</h2>
          <div class="who">${esc(data.artist)}</div>
          <span class="badge">Spotify Podcast</span>
          <span class="badge">${(data.episodes || []).length} episodes</span>
        </div>
      </div>
      <div class="sec-title">Episodes</div>
      ${eps || '<div style="color:#8b91a4;padding:10px 0">No episodes found</div>'}
    </div>
  `;
}

function renderSearch(data) {
  const shows = (data.shows || []).map((s) => `
    <div class="ep-row" onclick='window.__openShow(${JSON.stringify(s.id)})'>
      <img class="ep-thumb" src="${esc(s.image)}" alt="">
      <div class="ep-info">
        <div class="ep-title">${esc(s.title)}</div>
        <div class="ep-meta">${esc(s.publisher)} · ${s.total_episodes || 0} episodes</div>
      </div>
      <button class="small">Open Show</button>
    </div>
  `).join("");

  const eps = (data.episodes || []).map((ep) => `
    <div class="ep-row" onclick='window.__openEpisode(${JSON.stringify(ep.id)})'>
      <img class="ep-thumb" src="${esc(ep.image)}" alt="">
      <div class="ep-info">
        <div class="ep-title">${esc(ep.title)}</div>
        <div class="ep-meta">${esc(ep.show)} · ${fmtDur(ep.duration)}</div>
      </div>
      <button class="small">Get Audio</button>
    </div>
  `).join("");

  $("#result").innerHTML = `
    ${shows ? `<div class="card"><div class="sec-title">Podcasts</div>${shows}</div>` : ""}
    ${eps ? `<div class="card"><div class="sec-title">Episodes</div>${eps}</div>` : ""}
    ${!shows && !eps ? '<div class="card">No results found</div>' : ""}
  `;
}

async function fetchAny() {
  clearError();
  $("#result").innerHTML = "";
  $("#debugBox").innerHTML = "";
  const btn = $("#fetchBtn");
  btn.disabled = true;
  btn.textContent = "Resolving...";

  try {
    const u = $("#url").value.trim();
    const r = await fetch("/api/spotify/resolve?url=" + encodeURIComponent(u));
    const data = await r.json().catch(() => null);
    if (!r.ok) {
      showError((data && data.detail) || ("HTTP " + r.status));
      return;
    }

    if (data.type === "episode") renderEpisode(data);
    else if (data.type === "show") renderShow(data);
    else if (data.type === "search") renderSearch(data);
    else showError("Unknown response type");
  } catch (e) {
    showError("Network error: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Fetch";
  }
}

async function openEpisode(id) {
  clearError();
  $("#debugBox").innerHTML = "";
  $("#result").innerHTML = '<div class="card">Loading episode audio...</div>';
  try {
    const r = await fetch("/api/spotify/episode?id=" + encodeURIComponent(id));
    const data = await r.json().catch(() => null);
    if (!r.ok) {
      showError((data && data.detail) || ("HTTP " + r.status));
      return;
    }
    renderEpisode(data);
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (e) {
    showError("Error loading episode: " + e.message);
  }
}

async function openShow(id) {
  $("#url").value = "https://open.spotify.com/show/" + id;
  fetchAny();
}

async function runDebug() {
  clearError();
  $("#result").innerHTML = "";
  const u = $("#url").value.trim();
  $("#debugBox").innerHTML = "<div class='card'><pre>Running diagnostics...</pre></div>";
  try {
    const r = await fetch("/api/debug?url=" + encodeURIComponent(u));
    const data = await r.json().catch(() => null);
    $("#debugBox").innerHTML = `<div class="card"><pre>${esc(JSON.stringify(data, null, 2))}</pre></div>`;
  } catch (e) {
    showError("Debug failed: " + e.message);
  }
}

async function checkHealth() {
  clearError();
  try {
    const r = await fetch("/health");
    const data = await r.json();
    $("#debugBox").innerHTML = `<div class="card"><pre>${esc(JSON.stringify(data, null, 2))}</pre></div>`;
  } catch (e) {
    showError("Health failed: " + e.message);
  }
}

window.__play = playUrl;
window.__openEpisode = openEpisode;
window.__openShow = openShow;

fetch("/health").catch(()=>{});
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE