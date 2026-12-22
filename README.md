<p align="center">
  <img src="icon.png" alt="Spotify Podcast Downloader (RSS)" width="140">
</p>

<h1 align="center">Spotify Podcast Downloader (RSS)</h1>

<p align="center">
  <b>Podcast episodes for Melzo, from the podcast's own feed.</b><br>
  No Spotify login, no DRM: the episode is matched to the show's public RSS feed and that
  feed's audio file is what gets downloaded.
</p>

---

## Install

1. Melzo → **Settings → Extensions → Store**, install from
   `https://github.com/prakha194/Melzo-Podcasts-Downloader`
2. Play a podcast episode and use **Download**.

## How it works

The extension does no matching of its own: it hands the episode to the backend and plays or
downloads what comes back.

1. **Episode id** — read from `track.uri` (`spotify:episode:<22 chars>`), `track.id`, or an
   `open.spotify.com/episode/…` URL.
2. **Backend** — `GET https://melzo-podcasts-downloader.onrender.com/api/spotify/episode?id=…`
   returns the episode's title, artist, duration, `qualities` and `files`. Those are signed
   `/api/proxy` links, so the audio is fetched through the backend.
3. **Playback** — the `audio-source` hook answers with the first quality and announces
   `codec: aac`, `expiresInMs: 600000`.
4. **Download** — the `download-source` hook returns the backend's files, `m4a` or `mp3`.
5. **Status** — `GET /health` every few minutes; a backend that is down marks the extension
   inactive instead of failing each song.

## Permissions

| Action | Why |
|---|---|
| Play audio from elsewhere (**critical**) | Plays exclusive podcast audio in Melzo player |
| Provide downloads (**critical**) | Fetches exclusive podcast audio from your Render backend |
| Use the internet | Connects to your Render backend |

Hosts: `melzo-podcasts-downloader.onrender.com` — that has to be the exact hostname of your
Render service, and it must match `BACKEND_URL` in `main.js`.

## Backend

`backend/` is the podcast server: it resolves a Spotify episode to its audio and proxies it.
No Docker — it runs on Render's Python runtime.

```
backend/
├── main.py           /health, /api/spotify/episode, /api/spotify/resolve, /api/proxy (signed),
│                     /api/debug
└── requirements.txt  fastapi, uvicorn, requests
```

Render → **New → Web Service** → this repo, with:

| Setting | Value |
|---|---|
| Root Directory | `backend` |
| Runtime | Python 3 |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `uvicorn main:app --host 0.0.0.0 --port $PORT` |
| Health Check Path | `/health` |

Environment: `TOKEN_SECRET` (signs the proxy tokens — set it, or the code falls back to a
development string) and `SPOTIFY_SP_DC` (the `sp_dc` cookie of a logged-in Spotify session; the
episode route needs it).

## Files

```
manifest.json   id, name, version, actions, hosts
main.js         the download-source hook
icon.png        256 × 256
backend/        the server above
```

## Licence

The code is the author's own. No third-party code is included.
