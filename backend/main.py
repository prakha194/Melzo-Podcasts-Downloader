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
from curl_cffi import requests as cffi_requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

VERSION = "1.5.0"
SECRET = os.getenv("TOKEN_SECRET", "melzo-default-secret").encode()
TOKEN_TTL = 6 * 3600

SPOTIFY_SP_DC = os.getenv("SPOTIFY_SP_DC", "").strip()
SPOTIFY_PROXY = os.getenv("SPOTIFY_PROXY", "").strip()
SPOTIFY_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:152.0) "
    "Gecko/20100101 Firefox/152.0"
)
GENERIC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

TOTP_SECRETS = (
    (61, ',7/*F("rLJ2oxaKL^f+E1xvP@N'),
    (60, 'OmE{ZA.J^":0FG\\\\Uz?[@WW'),
    (59, "{iOFn;4}<1PFYKPV?5{%u14]M>/V0hDH"),
)

_token_cache = {"token": None, "exp": 0}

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
# Helpers
# ------------------------------------------------------------------
def clean_sp_dc(raw: str) -> str:
    v = (raw or "").strip().strip('"').strip("'")
    if v.startswith("sp_dc="):
        v = v[len("sp_dc="):]
    return v.strip()


def proxy_map():
    if SPOTIFY_PROXY:
        return {"http": SPOTIFY_PROXY, "https": SPOTIFY_PROXY}
    return None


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


def spotify_id_to_gid(spotify_id: str) -> str:
    num = 0
    for ch in spotify_id.strip():
        num = num * 62 + SPOTIFY_B62.index(ch)
    return f"{num:032x}"[-32:]


def extract_spotify_episode_id(url_or_uri: str):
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


def format_priority(fmt: str):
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
# TOTP token generation
# ------------------------------------------------------------------
def _totp_key(secret: str) -> bytes:
    return "".join(str(ord(c) ^ (i % 33 + 9)) for i, c in enumerate(secret)).encode()


def generate_totp(secret: str, timestamp_s: int) -> str:
    key = _totp_key(secret)
    counter = int(timestamp_s) // 30
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    code = struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % 1_000_000).zfill(6)


def spotify_server_time(sp_dc: str) -> int:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://open.spotify.com/",
        "Origin": "https://open.spotify.com",
        "App-Platform": "WebPlayer",
        "Cookie": f"sp_dc={sp_dc}",
    }
    r = cffi_requests.get(
        "https://open.spotify.com/api/server-time",
        headers=headers,
        impersonate="chrome",
        proxies=proxy_map(),
        timeout=12,
    )
    if r.status_code != 200:
        raise HTTPException(502, f"Server time endpoint returned {r.status_code}: {r.text[:120]}")
    return int(r.json().get("serverTime") or time.time())


def spotify_access_token(force: bool = False) -> str:
    now = time.time()
    if not force and _token_cache["token"] and _token_cache["exp"] > now:
        return _token_cache["token"]

    sp_dc = clean_sp_dc(os.getenv("SPOTIFY_SP_DC", "") or SPOTIFY_SP_DC)
    if not sp_dc:
        raise HTTPException(401, "SPOTIFY_SP_DC is not set in Render Environment")

    server_ts = spotify_server_time(sp_dc)
    now_ts = int(time.time())

    last_err = None
    for version, secret in TOTP_SECRETS:
        totp_now = generate_totp(secret, now_ts)
        totp_server = generate_totp(secret, server_ts)

        params = {
            "reason": "init",
            "productType": "web-player",
            "totp": totp_now,
            "totpServer": totp_server,
            "totpVer": str(version),
        }

        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://open.spotify.com/",
            "Origin": "https://open.spotify.com",
            "App-Platform": "WebPlayer",
            "Spotify-App-Version": "1.2.95.312.gda5d7e47",
            "Cookie": f"sp_dc={sp_dc}",
        }

        try:
            r = cffi_requests.get(
                "https://open.spotify.com/api/token",
                params=params,
                headers=headers,
                impersonate="chrome",
                proxies=proxy_map(),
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
                    _token_cache["token"] = token
                    _token_cache["exp"] = now + 600
                    return token
                last_err = "anonymous token returned (sp_dc rejected or IP/TLS flagged)"
            except Exception as e:
                last_err = f"bad JSON: {e}"
        else:
            last_err = f"HTTP {r.status_code} (v{version}): {r.text[:150]}"

    raise HTTPException(401, f"TOTP token failed: {last_err}")


# ------------------------------------------------------------------
# Spotify metadata / storage-resolve
# ------------------------------------------------------------------
def spotify_episode_metadata(gid: str, token: str) -> dict:
    last_err = None
    for market in ("from_token", "IN", "US"):
        try:
            r = cffi_requests.get(
                f"https://spclient.wg.spotify.com/metadata/4/episode/{gid}?market={market}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "App-Platform": "WebPlayer",
                    "User-Agent": GENERIC_UA,
                    "Accept": "application/json",
                },
                impersonate="chrome",
                proxies=proxy_map(),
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


def spotify_storage_resolve(file_id_hex: str, token: str, country: str = "IN"):
    urls = [
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive/{file_id_hex}?product=0&country={country}&alt=json",
        f"https://spclient.wg.spotify.com/storage-resolve/v2/files/audio/interactive_prefetch/{file_id_hex}?product=0&country={country}&alt=json",
        f"https://spclient.wg.spotify.com/storage-resolve/files/audio/interactive_prefetch/{file_id_hex}?product=0",
        f"https://spclient.wg.spotify.com/storage-resolve/files/audio/interactive/{file_id_hex}?product=0",
    ]
    for url in urls:
        try:
            r = cffi_requests.get(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "App-Platform": "WebPlayer",
                    "User-Agent": GENERIC_UA,
                    "Accept": "application/json",
                },
                impersonate="chrome",
                proxies=proxy_map(),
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


# ------------------------------------------------------------------
# Episode resolve
# ------------------------------------------------------------------
def resolve_episode(episode_id: str, base: str, include_debug: bool = False) -> dict:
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

        tok = make_token(
            cdn_url,
            headers={"User-Agent": GENERIC_UA, "Referer": "https://open.spotify.com/", "Accept": "*/*"},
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
        result["_debug"] = {"audio_formats": [a.get("format") for a in audio_items]}
    return result


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------
@app.get("/health")
def health():
    cookie = clean_sp_dc(os.getenv("SPOTIFY_SP_DC", "") or SPOTIFY_SP_DC)
    return {
        "ok": True,
        "version": VERSION,
        "has_sp_dc": bool(cookie),
        "sp_dc_len": len(cookie),
        "has_secret": bool(os.getenv("TOKEN_SECRET")),
        "proxy_enabled": bool(SPOTIFY_PROXY),
    }


@app.get("/api/spotify/episode")
def api_spotify_episode(request: Request, url: str = "", id: str = ""):
    ep_id = id.strip() or extract_spotify_episode_id(url)
    if not ep_id:
        raise HTTPException(400, "Provide a valid Spotify episode URL or 22-char ID")
    base = str(request.base_url).rstrip("/")
    return resolve_episode(ep_id, base, include_debug=True)


@app.get("/api/spotify/resolve")
def api_spotify_resolve(request: Request, url: str = Query(..., min_length=1)):
    ep_id = extract_spotify_episode_id(url)
    if ep_id:
        base = str(request.base_url).rstrip("/")
        return resolve_episode(ep_id, base, include_debug=True)
    raise HTTPException(400, "Provide a Spotify episode URL")


@app.get("/api/debug")
def api_debug(request: Request, url: str = ""):
    cookie = clean_sp_dc(os.getenv("SPOTIFY_SP_DC", "") or SPOTIFY_SP_DC)
    ep_id = extract_spotify_episode_id(url)
    out = {
        "episode_id": ep_id,
        "has_sp_dc": bool(cookie),
        "sp_dc_len": len(cookie),
        "sp_dc_prefix": cookie[:6] if cookie else "",
        "sp_dc_suffix": cookie[-4:] if cookie else "",
        "proxy_enabled": bool(SPOTIFY_PROXY),
        "steps": {},
    }
    if not ep_id:
        out["error"] = "No valid episode id"
        return out

    try:
        token = spotify_access_token(force=True)
        out["steps"]["token"] = "ok"
        out["token_len"] = len(token)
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
# Built-in test page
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
  audio { width:100%; margin-top:12px; height:40px; }
  pre {
    background:#0f131b; border:1px solid var(--border); border-radius:10px;
    padding:12px; font-size:12px; overflow:auto; color:#cbd5e1; max-height:320px;
  }
</style>
</head>
<body>
<div class="wrap">
  <h1>Melzo Spotify Podcast Tester</h1>
  <div class="sub">Test exclusive episode resolve, playback, and download directly against this backend.</div>

  <div class="card">
    <input id="url" value="https://open.spotify.com/episode/2SLCheBc9JasHCSbmHCNUX" placeholder="Spotify episode URL or ID">
    <div class="row">
      <button id="fetchBtn" onclick="fetchEpisode()">Fetch Episode</button>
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

async function fetchEpisode() {
  clearError();
  $("#result").innerHTML = "";
  $("#debugBox").innerHTML = "";
  const btn = $("#fetchBtn");
  btn.disabled = true;
  btn.textContent = "Resolving...";

  try {
    const u = $("#url").value.trim();
    const r = await fetch("/api/spotify/episode?url=" + encodeURIComponent(u));
    const data = await r.json().catch(() => null);
    if (!r.ok) {
      showError((data && data.detail) || ("HTTP " + r.status));
      return;
    }

    const rows = (data.qualities || []).map((q) => `
      <div class="q-row">
        <div class="q-left">
          <div class="q-name">${esc(q.label)}</div>
          <div class="q-meta">${esc(q.format.toUpperCase())} · ${fmtDur(data.duration)}</div>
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
            <span class="badge">Spotify Exclusive</span>
            <span class="badge">${fmtDur(data.duration)}</span>
          </div>
        </div>
        ${rows || '<div style="color:#8b91a4;padding:10px 0">No qualities returned</div>'}
      </div>
    `;
  } catch (e) {
    showError("Network error: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Fetch Episode";
  }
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

fetch("/health").catch(()=>{});
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE